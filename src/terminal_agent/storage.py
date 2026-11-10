import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .models import STOPPED, TRANSITIONS, RawWindow, Status, TaskRequest, now_iso


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Store:
    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS terminals (
                terminal_id TEXT PRIMARY KEY, hwnd INTEGER, pid INTEGER,
                process_name TEXT, process_created REAL, title TEXT, visible INTEGER,
                window_token INTEGER NOT NULL DEFAULT 0,
                present INTEGER NOT NULL, first_seen TEXT, last_seen TEXT,
                updated_at TEXT, agent TEXT DEFAULT 'unknown',
                screen_state TEXT DEFAULT 'unknown', confidence REAL DEFAULT 0,
                reason TEXT DEFAULT 'not sampled'
            );
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY, terminal_id TEXT NOT NULL REFERENCES terminals,
                agent TEXT NOT NULL, instruction TEXT NOT NULL, status TEXT NOT NULL,
                reserved INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, sent_at TEXT, started_at TEXT, completed_at TEXT,
                duration_seconds REAL, time_basis TEXT, timeout_seconds INTEGER,
                summary TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                result_summary TEXT NOT NULL DEFAULT ''
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_task_per_terminal
                ON tasks(terminal_id) WHERE reserved=1;
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY, task_id TEXT REFERENCES tasks,
                status TEXT, at TEXT, reason TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, message_id TEXT UNIQUE NOT NULL,
                task_id TEXT NOT NULL REFERENCES tasks, received_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY, at TEXT, task_id TEXT, terminal_id TEXT,
                action TEXT, detail TEXT
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, task_id TEXT REFERENCES tasks, payload TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                delivered_at TEXT, last_error TEXT NOT NULL DEFAULT ''
            );
        """)
        if "window_token" not in {
            row[1] for row in self.db.execute("PRAGMA table_info(terminals)")
        }:
            self.db.execute(
                "ALTER TABLE terminals ADD COLUMN window_token INTEGER NOT NULL DEFAULT 0"
            )

        if "result_summary" not in {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}:
            self.db.execute("ALTER TABLE tasks ADD COLUMN result_summary TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.rollback()
                raise
            else:
                self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    def _rows(self, query, parameters=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(query, parameters).fetchall()]

    def sync_windows(self, windows: list[RawWindow]):
        timestamp = now_iso()
        ids = []
        with self.transaction():
            old = self._rows("SELECT * FROM terminals WHERE present=1")
            self.db.execute("UPDATE terminals SET present=0")
            for window in windows:
                previous = next(
                    (
                        row
                        for row in old
                        if (
                            row["hwnd"] == window.hwnd
                            and row["pid"] == window.pid
                            and row["process_created"] == window.process_created
                            and row["window_token"] == window.window_token
                        )
                    ),
                    None,
                )
                terminal_id = (
                    previous["terminal_id"] if previous else f"terminal-{uuid.uuid4().hex[:12]}"
                )
                if previous:
                    self.db.execute(
                        "UPDATE terminals SET title=?,visible=?,present=1,last_seen=? "
                        "WHERE terminal_id=?",
                        (window.title, window.visible, timestamp, terminal_id),
                    )
                else:
                    self.db.execute(
                        "INSERT INTO terminals(terminal_id,hwnd,pid,process_name,"
                        "process_created,title,visible,window_token,present,"
                        "first_seen,last_seen,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,1,?,?,?)",
                        (
                            terminal_id,
                            window.hwnd,
                            window.pid,
                            window.process_name,
                            window.process_created,
                            window.title,
                            window.visible,
                            window.window_token,
                            timestamp,
                            timestamp,
                            timestamp,
                        ),
                    )
                ids.append(terminal_id)
        return [self.get_terminal(terminal_id) for terminal_id in ids]

    def list_terminals(self, include_closed=False):
        return self._rows(
            "SELECT t.*, k.task_id AS current_task_id FROM terminals t "
            "LEFT JOIN tasks k ON k.terminal_id=t.terminal_id AND k.reserved=1 "
            + ("" if include_closed else "WHERE t.present=1 ")
            + "ORDER BY t.first_seen"
        )

    def get_terminal(self, terminal_id):
        rows = self._rows("SELECT * FROM terminals WHERE terminal_id=?", (terminal_id,))
        if not rows:
            raise NotFound("terminal not found")
        return rows[0]

    def observation(self, terminal_id, observation):
        with self.lock:
            self.db.execute(
                "UPDATE terminals SET agent=?,screen_state=?,confidence=?,reason=?,updated_at=? "
                "WHERE terminal_id=?",
                (
                    observation.agent,
                    observation.state,
                    observation.confidence,
                    observation.reason,
                    now_iso(),
                    terminal_id,
                ),
            )

    def create_task(self, request: TaskRequest, *, event_id=None, message_id=None):
        with self.transaction():
            if event_id is not None:
                if not message_id:
                    raise ValueError("message_id required with event_id")
                rows = self._rows(
                    "SELECT task_id FROM events WHERE event_id=? OR message_id=?",
                    (event_id, message_id),
                )
                if rows:
                    return self.get_task(rows[0]["task_id"]), False
            terminal = self.get_terminal(request.terminal_id)
            if not terminal["present"]:
                raise Conflict("terminal is closed")
            task_id = request.task_id or uuid.uuid4().hex
            timestamp = now_iso()
            try:
                self.db.execute(
                    "INSERT INTO tasks(task_id,terminal_id,agent,instruction,status,"
                    "created_at,updated_at,timeout_seconds) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        task_id,
                        request.terminal_id,
                        request.agent,
                        request.instruction,
                        Status.RECEIVED,
                        timestamp,
                        timestamp,
                        request.timeout_seconds,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("terminal is reserved or task_id already exists") from exc
            if event_id is not None:
                self.db.execute(
                    "INSERT INTO events VALUES(?,?,?,?)", (event_id, message_id, task_id, timestamp)
                )
            self._record(task_id, Status.RECEIVED, "task accepted", timestamp)
            return self.get_task(task_id), True

    def get_task(self, task_id):
        rows = self._rows("SELECT * FROM tasks WHERE task_id=?", (task_id,))
        if not rows:
            raise NotFound("task not found")
        return rows[0]

    def list_tasks(self, *, status=None, terminal_id=None, limit=100):
        conditions, parameters = [], []
        for column, value in (("status", status), ("terminal_id", terminal_id)):
            if value:
                conditions.append(f"{column}=?")
                parameters.append(value)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return self._rows(
            "SELECT * FROM tasks" + where + " ORDER BY created_at DESC LIMIT ?",
            (*parameters, limit),
        )

    def active_tasks(self):
        placeholders = ",".join("?" for _ in STOPPED)
        return self._rows(
            f"SELECT * FROM tasks WHERE status NOT IN ({placeholders})", tuple(STOPPED)
        )

    def _record(self, task_id, status, reason, timestamp):
        task = self.get_task(task_id)
        self.db.execute(
            "INSERT INTO history(task_id,status,at,reason) VALUES(?,?,?,?)",
            (task_id, status, timestamp, reason),
        )
        self.audit(task_id, task["terminal_id"], "state_changed", f"{status}: {reason}")
        # Fixed status summaries only: no instruction, terminal output, or exception text.
        payload = {
            key: task[key]
            for key in (
                "task_id",
                "agent",
                "terminal_id",
                "status",
                "started_at",
                "sent_at",
                "completed_at",
                "duration_seconds",
                "time_basis",
                "summary",
            )
        }
        self.db.execute(
            "INSERT INTO outbox(task_id,payload) VALUES(?,?)",
            (task_id, json.dumps(payload, ensure_ascii=False)),
        )

    def transition(self, task_id, status: Status, reason: str, *, result_summary=None):
        with self.transaction():
            task = self.get_task(task_id)
            old = Status(task["status"])
            if old == status:
                return task
            exceptional = {
                Status.FAILED,
                Status.TIMEOUT,
                Status.NEEDS_MANUAL_CHECK,
                Status.CANCELLED,
            }
            if old in STOPPED or (
                status not in exceptional and status not in TRANSITIONS.get(old, set())
            ):
                raise Conflict(f"invalid transition {old} -> {status}")
            timestamp = now_iso()
            completed = timestamp if status in STOPPED else None
            duration = None
            if completed and task["sent_at"]:
                duration = max(
                    0,
                    (
                        datetime.fromisoformat(timestamp) - datetime.fromisoformat(task["sent_at"])
                    ).total_seconds(),
                )
            self.db.execute(
                "UPDATE tasks SET status=?,updated_at=?,completed_at=?,duration_seconds=?,"
                "summary=?,error=?,reserved=? WHERE task_id=?",
                (
                    status,
                    timestamp,
                    completed,
                    duration,
                    reason,
                    reason if status in exceptional else "",
                    0 if status == Status.COMPLETED else task["reserved"],
                    task_id,
                ),
            )
            if status == Status.RUNNING and task["time_basis"] != "observed_running":
                self.db.execute(
                    "UPDATE tasks SET started_at=?,time_basis='observed_running' WHERE task_id=?",
                    (timestamp, task_id),
                )
            if result_summary is not None:
                self.db.execute(
                    "UPDATE tasks SET result_summary=? WHERE task_id=?",
                    (result_summary[:2000], task_id),
                )
            self._record(task_id, status, reason, timestamp)
            return self.get_task(task_id)

    def mark_sent(self, task_id):
        with self.transaction():
            task = self.get_task(task_id)
            if task["status"] != Status.SENDING or task["sent_at"]:
                raise Conflict("task cannot be sent again")
            timestamp = now_iso()
            self.db.execute(
                "UPDATE tasks SET sent_at=?,started_at=?,time_basis='sent_at',"
                "updated_at=? WHERE task_id=?",
                (timestamp, timestamp, timestamp, task_id),
            )
            self.audit(task_id, task["terminal_id"], "sent", "input backend returned successfully")

    def recover(self):
        for task in self.active_tasks():
            self.transition(
                task["task_id"],
                Status.NEEDS_MANUAL_CHECK,
                "service restarted; inspect terminal before releasing reservation",
            )

    def release(self, task_id, reason):
        with self.transaction():
            task = self.get_task(task_id)
            if Status(task["status"]) not in STOPPED:
                raise Conflict("stop tracking before releasing reservation")
            self.db.execute(
                "UPDATE tasks SET reserved=0,updated_at=? WHERE task_id=?", (now_iso(), task_id)
            )
            self.audit(task_id, task["terminal_id"], "reservation_released", reason)
        return self.get_task(task_id)

    def history(self, task_id):
        self.get_task(task_id)
        return self._rows("SELECT * FROM history WHERE task_id=? ORDER BY id", (task_id,))

    def audit(self, task_id, terminal_id, action, detail):
        with self.lock:
            self.db.execute(
                "INSERT INTO audit(at,task_id,terminal_id,action,detail) VALUES(?,?,?,?,?)",
                (now_iso(), task_id, terminal_id, action, detail),
            )

    def logs(self, *, task_id=None, terminal_id=None, since=None, limit=100):
        clauses, parameters = [], []
        for column, operator, value in (
            ("task_id", "=", task_id),
            ("terminal_id", "=", terminal_id),
            ("at", ">=", since),
        ):
            if value:
                clauses.append(f"{column}{operator}?")
                parameters.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return self._rows(
            "SELECT * FROM audit" + where + " ORDER BY id DESC LIMIT ?", (*parameters, limit)
        )

    def pending_notifications(self, now, limit=20):
        return self._rows(
            "SELECT * FROM outbox WHERE delivered_at IS NULL AND next_attempt<=? "
            "ORDER BY id LIMIT ?",
            (now, limit),
        )

    def notification_result(self, notification_id, *, error=None, retry_at=0):
        with self.lock:
            self.db.execute(
                "UPDATE outbox SET attempts=attempts+1,delivered_at=?,last_error=?,"
                "next_attempt=? WHERE id=?",
                (None if error else now_iso(), error or "", retry_at, notification_id),
            )

    def notification_stats(self):
        return self._rows(
            "SELECT COUNT(*) AS pending, SUM(attempts>0) AS retrying "
            "FROM outbox WHERE delivered_at IS NULL"
        )[0]
