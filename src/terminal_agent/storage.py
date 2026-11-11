import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .command_catalog import input_kind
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
            CREATE TABLE IF NOT EXISTS feishu_bindings (
                app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                PRIMARY KEY(app_id, user_id, chat_id)
            );
            CREATE TABLE IF NOT EXISTS feishu_card_contexts (
                token TEXT PRIMARY KEY, payload TEXT NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_task_routes (
                task_id TEXT PRIMARY KEY REFERENCES tasks,
                app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                last_status TEXT NOT NULL DEFAULT '', image_key TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0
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
            CREATE TABLE IF NOT EXISTS runtime_settings (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_screenshots (
                task_id TEXT PRIMARY KEY REFERENCES tasks, png BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_settings (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), encrypted BLOB NOT NULL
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
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}
        for name, definition in (
            ("input_kind", "TEXT NOT NULL DEFAULT 'task'"),
            ("feishu_managed", "INTEGER NOT NULL DEFAULT 0"),
            ("screenshot_status", "TEXT NOT NULL DEFAULT 'not_captured'"),
            ("screenshot_at", "TEXT"),
            ("screenshot_error", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
        # Routing subscriptions can be revoked; provenance must survive their deletion.
        self.db.execute(
            "UPDATE tasks SET feishu_managed=1 WHERE feishu_managed=0 AND "
            "(task_id IN (SELECT task_id FROM feishu_task_routes) "
            "OR task_id IN (SELECT task_id FROM events))"
        )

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

    def create_task(
        self, request: TaskRequest, *, event_id=None, message_id=None, feishu_origin=None
    ):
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
                    "created_at,updated_at,timeout_seconds,feishu_managed,input_kind) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        task_id,
                        request.terminal_id,
                        request.agent,
                        request.instruction,
                        Status.RECEIVED,
                        timestamp,
                        timestamp,
                        request.timeout_seconds,
                        int(feishu_origin is not None or event_id is not None),
                        input_kind(request.agent, request.instruction),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("terminal is reserved or task_id already exists") from exc
            if event_id is not None:
                self.db.execute(
                    "INSERT INTO events VALUES(?,?,?,?)", (event_id, message_id, task_id, timestamp)
                )
            if feishu_origin is not None:
                self.db.execute(
                    "INSERT INTO feishu_task_routes(task_id,app_id,user_id,chat_id) "
                    "VALUES(?,?,?,?)",
                    (
                        task_id,
                        feishu_origin["app_id"],
                        feishu_origin["user_id"],
                        feishu_origin["chat_id"],
                    ),
                )
            self._record(task_id, Status.RECEIVED, "task accepted", timestamp)
            return self.get_task(task_id), True

    def get_task(self, task_id):
        rows = self._rows("SELECT * FROM tasks WHERE task_id=?", (task_id,))
        if not rows:
            raise NotFound("task not found")
        return rows[0]

    def feishu_task(self, event_id, message_id):
        rows = self._rows(
            "SELECT task_id FROM events WHERE event_id=? OR message_id=?", (event_id, message_id)
        )
        return rows[0]["task_id"] if rows else None

    def bind_feishu(self, app_id, user_id, chat_id):
        with self.transaction():
            self.db.execute(
                "INSERT OR IGNORE INTO feishu_bindings VALUES(?,?,?)", (app_id, user_id, chat_id)
            )

    def feishu_bound(self, app_id, user_id, chat_id):
        return bool(
            self._rows(
                "SELECT 1 FROM feishu_bindings WHERE app_id=? AND user_id=? AND chat_id=?",
                (app_id, user_id, chat_id),
            )
        )

    def feishu_binding_count(self, app_id):
        return self._rows("SELECT COUNT(*) AS n FROM feishu_bindings WHERE app_id=?", (app_id,))[0][
            "n"
        ]

    def feishu_private_chat(self, app_id, user_id):
        rows = self._rows(
            "SELECT chat_id FROM feishu_bindings WHERE app_id=? AND user_id=? LIMIT 2",
            (app_id, user_id),
        )
        return rows[0]["chat_id"] if len(rows) == 1 else None

    def save_feishu_card(self, token, payload, expires, now):
        with self.transaction():
            self.db.execute("DELETE FROM feishu_card_contexts WHERE expires<=?", (now,))
            self.db.execute(
                "INSERT INTO feishu_card_contexts VALUES(?,?,?)",
                (token, json.dumps(payload), expires),
            )

    def feishu_card(self, token, now):
        rows = self._rows(
            "SELECT payload FROM feishu_card_contexts WHERE token=? AND expires>?", (token, now)
        )
        return json.loads(rows[0]["payload"]) if rows else None

    def feishu_task_route(self, task_id):
        rows = self._rows("SELECT * FROM feishu_task_routes WHERE task_id=?", (task_id,))
        return rows[0] if rows else None

    def recent_feishu_tasks(self, app_id, user_id, chat_id):
        return self._rows(
            "SELECT t.* FROM feishu_task_routes r JOIN tasks t USING(task_id) "
            "WHERE r.app_id=? AND r.user_id=? AND r.chat_id=? ORDER BY t.created_at DESC LIMIT 4",
            (app_id, user_id, chat_id),
        )

    def pending_feishu_results(self, app_id, now, limit=1):
        return self._rows(
            "SELECT r.*,t.status FROM feishu_task_routes r JOIN tasks t USING(task_id) "
            "JOIN feishu_bindings b ON b.app_id=r.app_id AND b.user_id=r.user_id "
            "AND b.chat_id=r.chat_id WHERE r.app_id=? AND r.next_attempt<=? "
            "AND r.last_status!=t.status AND t.status IN "
            "('COMPLETED','COMMAND_SENT','FAILED','TIMEOUT','NEEDS_MANUAL_CHECK',"
            "'CANCELLED','WAITING_APPROVAL') "
            "ORDER BY t.updated_at LIMIT ?",
            (app_id, now, limit),
        )

    def feishu_result_image(self, task_id, image_key):
        with self.lock:
            self.db.execute(
                "UPDATE feishu_task_routes SET image_key=? WHERE task_id=?", (image_key, task_id)
            )

    def feishu_result_attempt(self, task_id, *, status=None, next_attempt=0):
        with self.lock:
            if status is not None:
                self.db.execute(
                    "UPDATE feishu_task_routes SET last_status=?,attempts=0,next_attempt=0 "
                    "WHERE task_id=?",
                    (status, task_id),
                )
            else:
                self.db.execute(
                    "UPDATE feishu_task_routes SET attempts=attempts+1,next_attempt=? "
                    "WHERE task_id=?",
                    (next_attempt, task_id),
                )

    def revoke_feishu_bindings(self, app_id):
        with self.transaction():
            self.db.execute("DELETE FROM feishu_bindings WHERE app_id=?", (app_id,))
            self.db.execute(
                "DELETE FROM feishu_card_contexts WHERE json_extract(payload,'$.app_id')=?",
                (app_id,),
            )
            self.db.execute("DELETE FROM feishu_task_routes WHERE app_id=?", (app_id,))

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

    def transition(
        self,
        task_id,
        status: Status,
        reason: str,
        *,
        result_summary=None,
        screenshot=None,
        screenshot_error="",
    ):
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
                    0 if status in {Status.COMPLETED, Status.COMMAND_SENT} else task["reserved"],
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
            if screenshot is not None or screenshot_error:
                if status != Status.COMPLETED:
                    raise ValueError("result screenshot requires a completed task")
                if screenshot is not None:
                    if (
                        not screenshot.startswith(b"\x89PNG\r\n\x1a\n")
                        or len(screenshot) > 20_000_000
                    ):
                        raise ValueError("invalid result screenshot")
                    self.db.execute(
                        "INSERT INTO task_screenshots(task_id,png) VALUES(?,?)",
                        (task_id, screenshot),
                    )
                self.db.execute(
                    "UPDATE tasks SET screenshot_status=?,screenshot_at=?,screenshot_error=? "
                    "WHERE task_id=?",
                    (
                        "captured" if screenshot is not None else "failed",
                        timestamp if screenshot is not None else None,
                        screenshot_error,
                        task_id,
                    ),
                )
            self._record(task_id, status, reason, timestamp)
            return self.get_task(task_id)

    def task_screenshot(self, task_id):
        self.get_task(task_id)
        rows = self._rows("SELECT png FROM task_screenshots WHERE task_id=?", (task_id,))
        if not rows:
            raise NotFound("task screenshot not available")
        return rows[0]["png"]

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

    def force_release(self, task_id, terminal_id, reason):
        """Atomically stop tracking and release only the confirmed reservation."""
        with self.transaction():
            task = self.get_task(task_id)
            if task["terminal_id"] != terminal_id:
                raise Conflict("confirmed task does not belong to this terminal")
            if not task["reserved"]:
                return task
            timestamp = now_iso()
            if Status(task["status"]) not in STOPPED:
                duration = None
                if task["sent_at"]:
                    duration = max(
                        0,
                        (
                            datetime.fromisoformat(timestamp)
                            - datetime.fromisoformat(task["sent_at"])
                        ).total_seconds(),
                    )
                self.db.execute(
                    "UPDATE tasks SET status=?,updated_at=?,completed_at=?,duration_seconds=?,"
                    "summary=?,error=? WHERE task_id=?",
                    (Status.CANCELLED, timestamp, timestamp, duration, reason, reason, task_id),
                )
                self._record(task_id, Status.CANCELLED, reason, timestamp)
            self.db.execute(
                "UPDATE tasks SET reserved=0,updated_at=? WHERE task_id=?", (timestamp, task_id)
            )
            self.audit(task_id, terminal_id, "reservation_force_released", reason)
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

    def get_runtime_settings(self):
        rows = self._rows("SELECT payload FROM runtime_settings WHERE singleton=1")
        return json.loads(rows[0]["payload"]) if rows else {}

    def get_feishu_settings(self):
        rows = self._rows("SELECT encrypted FROM feishu_settings WHERE singleton=1")
        return rows[0]["encrypted"] if rows else None

    def save_feishu_settings(self, encrypted):
        with self.transaction():
            self.db.execute(
                "INSERT INTO feishu_settings(singleton,encrypted) VALUES(1,?) "
                "ON CONFLICT(singleton) DO UPDATE SET encrypted=excluded.encrypted",
                (encrypted,),
            )
            self.audit(
                None, None, "feishu_settings_updated", "local encrypted Feishu settings saved"
            )

    def save_runtime_settings(self, values):
        with self.transaction():
            self.db.execute(
                "INSERT INTO runtime_settings(singleton,payload) VALUES(1,?) "
                "ON CONFLICT(singleton) DO UPDATE SET payload=excluded.payload",
                (json.dumps(values, ensure_ascii=False),),
            )
            self.audit(None, None, "settings_updated", "non-secret runtime settings saved")
