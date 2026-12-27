import hashlib
import json
import socket
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .agent_discovery import AGENTS
from .command_catalog import DEVELOPMENT_RESET_COMMAND, input_kind
from .models import (
    FLEET_GROUP_SOURCE,
    STOPPED,
    TRANSITIONS,
    RawWindow,
    Status,
    TaskRequest,
    now_iso,
)
from .terminal_names import git_branch

FEISHU_CARD_NO_EXPIRY = -1
# Only workspaces launched with the creation-time default use a fixed title.
_CREATION_TIME_TITLE = (
    "EXISTS(SELECT 1 FROM terminal_launches l "
    "JOIN development_workspaces w ON w.launch_id=l.request_id "
    "WHERE l.terminal_id=t.terminal_id AND l.project_id=t.project_id "
    "AND l.status='opened' "
    "AND (substr(l.display_name,-13)=' '||strftime('%Y%m%d%H%M',substr(l.created_at,1,16)) "
    "OR l.display_name=replace(substr(l.created_at,1,19),'T',' '))) AS uses_creation_time"
)


def accepts_follow_ups(task):
    return task["reserved"] and task["status"] not in STOPPED and task["input_kind"] == "task"


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Store:
    def __init__(self, path: str | Path, *, machine_id="local", machine_name=None):
        path = Path(path)
        self.path = path.absolute()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.machine_id = machine_id
        self.machine_name = machine_name or (
            socket.gethostname() if machine_id != "local" else "本机"
        )
        self.capturing_windows = set()
        self.developing_windows = set()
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
                present INTEGER NOT NULL, first_seen TEXT, last_seen TEXT, closed_at TEXT,
                updated_at TEXT, agent TEXT DEFAULT 'unknown',
                screen_state TEXT DEFAULT 'unknown', confidence REAL DEFAULT 0,
                reason TEXT DEFAULT 'not sampled'
            );
            CREATE TABLE IF NOT EXISTS machines (
                machine_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                endpoint TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'node',
                status TEXT NOT NULL DEFAULT 'online',
                last_seen TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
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
            -- Reverse scans include the implicit rowid tie-breaker for list_tasks.
            CREATE INDEX IF NOT EXISTS tasks_created ON tasks(created_at);
            CREATE INDEX IF NOT EXISTS tasks_terminal_created ON tasks(terminal_id, created_at);
            CREATE TABLE IF NOT EXISTS task_monitoring (
                task_id TEXT PRIMARY KEY REFERENCES tasks, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY, task_id TEXT REFERENCES tasks,
                status TEXT, at TEXT, reason TEXT
            );
            CREATE INDEX IF NOT EXISTS history_task ON history(task_id);
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, message_id TEXT UNIQUE NOT NULL,
                task_id TEXT NOT NULL REFERENCES tasks, received_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_bindings (
                app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                PRIMARY KEY(app_id, user_id, chat_id)
            );
            CREATE TABLE IF NOT EXISTS feishu_terminal_targets (
                app_id TEXT PRIMARY KEY, terminal_id TEXT NOT NULL REFERENCES terminals,
                agent TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_project_targets (
                app_id TEXT PRIMARY KEY, project_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_card_contexts (
                token TEXT PRIMARY KEY, payload TEXT NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_capture_requests (
                request_id TEXT PRIMARY KEY, created_at REAL NOT NULL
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
            CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(id) WHERE delivered_at IS NULL;
            CREATE TABLE IF NOT EXISTS runtime_settings (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_screenshots (
                task_id TEXT PRIMARY KEY REFERENCES tasks, png BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_result_texts (
                task_id TEXT PRIMARY KEY REFERENCES tasks ON DELETE CASCADE,
                text TEXT NOT NULL, truncated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feishu_settings (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), encrypted BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY, name TEXT NOT NULL, directory TEXT NOT NULL,
                directory_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, machine_id TEXT
            );
            CREATE TABLE IF NOT EXISTS feishu_project_directories (
                app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                directory TEXT NOT NULL, PRIMARY KEY(app_id, user_id, chat_id)
            );
            CREATE TABLE IF NOT EXISTS feishu_project_creations (
                submission TEXT PRIMARY KEY, app_id TEXT NOT NULL, user_id TEXT NOT NULL,
                chat_id TEXT NOT NULL, project_id TEXT REFERENCES projects ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS terminal_launches (
                request_id TEXT PRIMARY KEY,
                project_id TEXT REFERENCES projects ON DELETE CASCADE,
                directory TEXT NOT NULL, display_name TEXT NOT NULL, marker TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending', terminal_id TEXT REFERENCES terminals,
                created_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS terminal_close_requests (
                request_id TEXT PRIMARY KEY, terminal_id TEXT NOT NULL REFERENCES terminals,
                identity TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS task_pool_items (
                pool_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                instruction TEXT NOT NULL,
                project_id TEXT REFERENCES projects(project_id) ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS task_pool_items_project_created
                ON task_pool_items(project_id, created_at, pool_id);
            CREATE TABLE IF NOT EXISTS task_pool_history (
                id INTEGER PRIMARY KEY,
                pool_id TEXT NOT NULL,
                title TEXT NOT NULL,
                instruction TEXT NOT NULL,
                project_id TEXT,
                project_name TEXT NOT NULL DEFAULT '',
                task_id TEXT REFERENCES tasks(task_id),
                action TEXT NOT NULL,
                at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS task_pool_history_task ON task_pool_history(task_id);
        """)
        if "sort_order" not in {r[1] for r in self.db.execute("PRAGMA table_info(projects)")}:
            self.db.execute("ALTER TABLE projects ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
        project_columns = {r[1] for r in self.db.execute("PRAGMA table_info(projects)")}
        if "machine_id" not in project_columns:
            self.db.execute("ALTER TABLE projects ADD COLUMN machine_id TEXT")
        machine_columns = {r[1] for r in self.db.execute("PRAGMA table_info(machines)")}
        if "endpoint" not in machine_columns:
            self.db.execute("ALTER TABLE machines ADD COLUMN endpoint TEXT NOT NULL DEFAULT ''")
        terminal_columns = {r[1] for r in self.db.execute("PRAGMA table_info(terminals)")}
        if "closed_at" not in terminal_columns:
            self.db.execute("ALTER TABLE terminals ADD COLUMN closed_at TEXT")
            if "last_seen" in terminal_columns:
                self.db.execute("UPDATE terminals SET closed_at=last_seen WHERE present=0")
        launch_columns = {r[1] for r in self.db.execute("PRAGMA table_info(terminal_launches)")}
        for name, definition in (
            ("agent", "TEXT"),
            ("startup_command", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in launch_columns:
                self.db.execute(f"ALTER TABLE terminal_launches ADD COLUMN {name} {definition}")
        if any(
            r[1] == "project_id" and r[3]
            for r in self.db.execute("PRAGMA table_info(terminal_launches)")
        ):
            with self.transaction():
                self.db.execute("""CREATE TABLE terminal_launches_nullable (
                    request_id TEXT PRIMARY KEY,
                    project_id TEXT REFERENCES projects ON DELETE CASCADE,
                    directory TEXT NOT NULL, display_name TEXT NOT NULL,
                    marker TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending', terminal_id TEXT REFERENCES terminals,
                    created_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                    agent TEXT, startup_command TEXT NOT NULL DEFAULT '')""")
                self.db.execute(
                    "INSERT INTO terminal_launches_nullable SELECT * FROM terminal_launches"
                )
                self.db.execute("DROP TABLE terminal_launches")
                self.db.execute(
                    "ALTER TABLE terminal_launches_nullable RENAME TO terminal_launches"
                )
        # Create after the legacy terminal_launches table rebuild above.
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS launches_opened_terminal "
            "ON terminal_launches(terminal_id, project_id) WHERE status='opened'"
        )
        if "window_token" not in {
            row[1] for row in self.db.execute("PRAGMA table_info(terminals)")
        }:
            self.db.execute(
                "ALTER TABLE terminals ADD COLUMN window_token INTEGER NOT NULL DEFAULT 0"
            )

        terminal_columns = {row[1] for row in self.db.execute("PRAGMA table_info(terminals)")}
        for name, definition in (
            ("project_id", "TEXT REFERENCES projects(project_id) ON DELETE SET NULL"),
            ("display_name", "TEXT"),
            ("git_branch", "TEXT"),
            ("machine_id", "TEXT"),
        ):
            if name not in terminal_columns:
                self.db.execute(f"ALTER TABLE terminals ADD COLUMN {name} {definition}")

        # Keep ungrouped legacy bindings until the user chooses a project explicitly.
        with self.transaction():
            now = now_iso()
            self.db.execute(
                "INSERT INTO machines(machine_id,name,last_seen,created_at,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(machine_id) DO UPDATE SET name=excluded.name,"
                "status='online',last_seen=excluded.last_seen,updated_at=excluded.updated_at",
                (self.machine_id, self.machine_name, now, now, now),
            )
            for table in ("projects", "terminals"):
                self.db.execute(
                    f"UPDATE {table} SET machine_id=? "
                    "WHERE machine_id IS NULL OR machine_id='local'",
                    (self.machine_id,),
                )
            self.db.execute(
                "INSERT OR IGNORE INTO feishu_project_targets(app_id,project_id) "
                "SELECT f.app_id,t.project_id FROM feishu_terminal_targets f "
                "JOIN terminals t ON t.terminal_id=f.terminal_id WHERE t.project_id IS NOT NULL"
            )
            self.db.execute(
                "DELETE FROM feishu_terminal_targets WHERE app_id IN "
                "(SELECT app_id FROM feishu_project_targets)"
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
            ("pool_id", "TEXT"),
            ("pool_title", "TEXT"),
            ("pool_project_id", "TEXT"),
            ("pool_project_name", "TEXT"),
            ("task_project_id", "TEXT"),
            ("task_directory_key", "TEXT"),
            ("task_project_name", "TEXT"),
            ("source", "TEXT NOT NULL DEFAULT 'manual'"),
            ("completion_source", "TEXT NOT NULL DEFAULT ''"),
            ("recovery_started_at", "REAL"),
            ("recovery_next_at", "REAL"),
            ("recovery_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("tracking_overdue", "INTEGER NOT NULL DEFAULT 0"),
            ("follow_up_to", "TEXT REFERENCES tasks(task_id)"),
        ):
            if name not in columns:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
        route_columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(feishu_task_routes)")
        }
        if "overdue_notified" not in route_columns:
            self.db.execute(
                "ALTER TABLE feishu_task_routes ADD COLUMN "
                "overdue_notified INTEGER NOT NULL DEFAULT 0"
            )
        # Routing subscriptions can be revoked; provenance must survive their deletion.
        self.db.execute(
            "UPDATE tasks SET feishu_managed=1 WHERE feishu_managed=0 AND "
            "(task_id IN (SELECT task_id FROM feishu_task_routes) "
            "OR task_id IN (SELECT task_id FROM events))"
        )
        from .recovery import initialize_recovery

        initialize_recovery(self)
        from .development import initialize

        initialize(self)
        from .acceptance import initialize as initialize_acceptance
        from .autonomous import initialize as initialize_autonomous
        from .roles import initialize as initialize_roles
        from .team import initialize as initialize_team

        initialize_team(self)
        initialize_roles(self)
        initialize_autonomous(self)
        initialize_acceptance(self)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(tasks)")}
        for name in ("development_workspace", "development_branch"):
            if name not in columns:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} TEXT")

    @contextmanager
    def transaction(self):
        with self.lock:
            # Channel receipt, task creation and reply routing must commit atomically.
            savepoint = "nested_" + uuid.uuid4().hex if self.db.in_transaction else None
            self.db.execute(f"SAVEPOINT {savepoint}" if savepoint else "BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                if savepoint:
                    self.db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.db.rollback()
                raise
            else:
                if savepoint:
                    self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    def register_machine(self, machine_id, name, *, endpoint="", role="node", status="online"):
        now = now_iso()
        with self.transaction():
            self.db.execute(
                "INSERT INTO machines(machine_id,name,endpoint,role,status,last_seen,"
                "created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(machine_id) DO UPDATE SET name=excluded.name,"
                "endpoint=excluded.endpoint,role=excluded.role,status=excluded.status,last_seen=excluded.last_seen,"
                "updated_at=excluded.updated_at",
                (machine_id, name, endpoint, role, status, now, now, now),
            )
        return self.get_machine(machine_id)

    def touch_machine(self, machine_id, *, status="online"):
        now = now_iso()
        with self.transaction():
            changed = self.db.execute(
                "UPDATE machines SET status=?,last_seen=?,updated_at=? WHERE machine_id=?",
                (status, now, now, machine_id),
            ).rowcount
        if not changed:
            raise NotFound("机器不存在")
        return self.get_machine(machine_id)

    def get_machine(self, machine_id):
        rows = self._rows("SELECT * FROM machines WHERE machine_id=?", (machine_id,))
        if not rows:
            raise NotFound("机器不存在")
        return rows[0]

    def list_machines(self):
        return self._rows("SELECT * FROM machines ORDER BY name,machine_id")

    def _rows(self, query, parameters=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(query, parameters).fetchall()]

    def sync_windows(self, windows: list[RawWindow]):
        timestamp = now_iso()
        ids = []
        with self.transaction():
            old = self._rows("SELECT * FROM terminals WHERE present=1 OR window_token>0")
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
                            and row["process_name"].lower() == window.process_name.lower()
                        )
                    ),
                    None,
                )
                terminal_id = (
                    previous["terminal_id"] if previous else f"terminal-{uuid.uuid4().hex[:12]}"
                )
                if previous:
                    self.db.execute(
                        "UPDATE terminals SET title=?,visible=?,present=1,last_seen=?,machine_id=?,"
                        "closed_at=NULL WHERE terminal_id=?",
                        (window.title, window.visible, timestamp, self.machine_id, terminal_id),
                    )
                else:
                    self.db.execute(
                        "INSERT INTO terminals(terminal_id,hwnd,pid,process_name,"
                        "process_created,title,visible,window_token,present,"
                        "first_seen,last_seen,updated_at,machine_id) "
                        "VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?)",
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
                            self.machine_id,
                        ),
                    )
                ids.append(terminal_id)
            self.db.execute(
                "UPDATE terminals SET closed_at=? WHERE present=0 AND closed_at IS NULL",
                (timestamp,),
            )
            self._associate_launches(ids, timestamp)
        return [self.get_terminal(terminal_id) for terminal_id in ids]

    def list_terminals(self, include_closed=False, *, project_id=None):
        conditions, parameters = [], []
        if not include_closed:
            conditions.append("t.present=1")
        if project_id is not None:
            conditions.append("t.project_id=?")
            parameters.append(project_id)
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        rows = self._rows(
            "SELECT t.*,p.name AS title_project_name,k.task_id AS current_task_id,"
            f"{_CREATION_TIME_TITLE} "
            "FROM terminals t LEFT JOIN projects p ON p.project_id=t.project_id "
            "LEFT JOIN tasks k ON k.terminal_id=t.terminal_id AND k.reserved=1 "
            f"{where} ORDER BY t.first_seen",
            parameters,
        )
        return [self._with_terminal_display_name(row) for row in rows]

    @staticmethod
    def _with_terminal_display_name(row):
        project_name = row.pop("title_project_name")
        branch = row.pop("git_branch")
        uses_creation_time = row.pop("uses_creation_time")
        if project_name and branch and not uses_creation_time:
            row["display_name"] = f"{project_name} · {branch}"
        return row

    def get_terminal(self, terminal_id):
        rows = self._rows(
            f"SELECT t.*,p.name AS title_project_name,{_CREATION_TIME_TITLE} FROM terminals t "
            "LEFT JOIN projects p ON p.project_id=t.project_id WHERE t.terminal_id=?",
            (terminal_id,),
        )
        if not rows:
            raise NotFound("terminal not found")
        return self._with_terminal_display_name(rows[0])

    def terminal_title_targets(self, terminal_id=None):
        return self._rows(
            "SELECT t.*,p.name AS project_name,l.directory AS launch_directory,"
            f"{_CREATION_TIME_TITLE} "
            "FROM terminals t JOIN projects p ON p.project_id=t.project_id "
            "LEFT JOIN terminal_launches l ON l.terminal_id=t.terminal_id "
            "AND l.project_id=t.project_id AND l.status='opened' "
            "WHERE t.present=1 AND t.visible=1 AND (? IS NULL OR t.terminal_id=?) "
            "ORDER BY l.directory IS NULL,t.first_seen",
            (terminal_id, terminal_id),
        )

    def set_terminal_branch(self, terminal, branch):
        with self.lock:
            self.db.execute(
                "UPDATE terminals SET git_branch=? WHERE terminal_id=? AND present=1 "
                "AND project_id=? AND git_branch IS ?",
                (branch, terminal["terminal_id"], terminal["project_id"], terminal["git_branch"]),
            )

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

    def list_projects(self):
        return self._rows("SELECT * FROM projects ORDER BY sort_order, created_at, rowid")

    def fleet_projects_by_activity(self):
        return self._rows("""
            WITH project_activity(project_id,used_at) AS (
                SELECT CASE WHEN tasks.task_project_name IS NULL THEN terminals.project_id
                            ELSE tasks.task_project_id END AS activity_project,
                       max(unixepoch(tasks.sent_at)) AS used_at
                FROM tasks JOIN terminals USING (terminal_id)
                WHERE tasks.sent_at IS NOT NULL
                GROUP BY activity_project
                UNION ALL
                SELECT project_id, max(unixepoch(created_at))
                FROM terminal_launches WHERE status='opened' AND project_id IS NOT NULL
                GROUP BY project_id
            ), latest AS (
                SELECT project_id, max(used_at) AS last_used_at
                FROM project_activity GROUP BY project_id
            )
            SELECT projects.project_id, projects.name, unixepoch(projects.created_at) AS created_at,
                   latest.last_used_at
            FROM projects LEFT JOIN latest USING (project_id)
            WHERE projects.machine_id=?
            ORDER BY latest.last_used_at DESC, unixepoch(projects.created_at) DESC,
                     projects.project_id
            LIMIT 500
        """, (self.machine_id,))

    def claim_capture_request(self, request_id, timestamp, *, ttl_seconds=86400):
        with self.transaction():
            self.db.execute(
                "DELETE FROM feishu_capture_requests WHERE created_at<?", (timestamp - 86400,)
            )
            self.db.execute(
                "DELETE FROM feishu_capture_requests WHERE request_id=? AND created_at<=?",
                (request_id, timestamp - ttl_seconds),
            )
            return (
                self.db.execute(
                    "INSERT OR IGNORE INTO feishu_capture_requests VALUES(?,?)",
                    (request_id, timestamp),
                ).rowcount
                == 1
            )

    def release_capture_request(self, request_id):
        with self.transaction():
            self.db.execute("DELETE FROM feishu_capture_requests WHERE request_id=?", (request_id,))

    def get_project(self, project_id):
        rows = self._rows("SELECT * FROM projects WHERE project_id=?", (project_id,))
        if not rows:
            raise NotFound("项目不存在")
        return rows[0]

    def create_project(self, name, directory, directory_key, sort_order=0, machine_id=None):
        with self.transaction():
            project_id = self._insert_project(
                name, directory, directory_key, sort_order, machine_id or self.machine_id
            )
        return self.get_project(project_id)

    def _insert_project(self, name, directory, directory_key, sort_order=0, machine_id=None):
        project_id = f"project-{uuid.uuid4().hex[:12]}"
        timestamp = now_iso()
        try:
            self.db.execute(
                "INSERT INTO projects "
                "(project_id,name,directory,directory_key,created_at,updated_at,"
                "sort_order,machine_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    project_id,
                    name,
                    directory,
                    directory_key,
                    timestamp,
                    timestamp,
                    sort_order,
                    machine_id or self.machine_id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise Conflict("该目录已配置项目") from exc
        return project_id

    def last_feishu_project_directory(self, app_id, user_id, chat_id):
        rows = self._rows(
            "SELECT directory FROM feishu_project_directories "
            "WHERE app_id=? AND user_id=? AND chat_id=?",
            (app_id, user_id, chat_id),
        )
        return rows[0]["directory"] if rows else None

    def feishu_project_creation(self, app_id, user_id, chat_id, submission):
        previous = self._rows(
            "SELECT * FROM feishu_project_creations WHERE submission=?", (submission,)
        )
        if not previous:
            return None
        row = previous[0]
        if (row["app_id"], row["user_id"], row["chat_id"]) != (app_id, user_id, chat_id):
            raise Conflict("此创建请求属于其他会话")
        if not row["project_id"]:
            raise Conflict("此请求创建的项目已删除，请重新打开新建项目")
        return self.get_project(row["project_id"])

    def create_feishu_project(
        self, app_id, user_id, chat_id, submission, name, directory, directory_key
    ):
        with self.transaction():
            if project := self.feishu_project_creation(app_id, user_id, chat_id, submission):
                return project
            project_id = self._insert_project(
                name, directory, directory_key, machine_id=self.machine_id
            )
            self.db.execute(
                "INSERT INTO feishu_project_creations VALUES(?,?,?,?,?)",
                (submission, app_id, user_id, chat_id, project_id),
            )
            self.db.execute(
                "INSERT INTO feishu_project_directories VALUES(?,?,?,?) "
                "ON CONFLICT(app_id,user_id,chat_id) DO UPDATE SET directory=excluded.directory",
                (app_id, user_id, chat_id, directory),
            )
            return self.get_project(project_id)

    def update_project(self, project_id, changes):
        with self.transaction():
            project = self.get_project(project_id)
            project.update(changes)
            try:
                self.db.execute(
                    "UPDATE projects SET name=?,directory=?,directory_key=?,"
                    "updated_at=?,sort_order=?,machine_id=? "
                    "WHERE project_id=?",
                    (
                        project["name"],
                        project["directory"],
                        project["directory_key"],
                        now_iso(),
                        project["sort_order"],
                        project.get("machine_id") or self.machine_id,
                        project_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("该目录已配置项目") from exc
        return self.get_project(project_id)

    def delete_project(self, project_id):
        with self.transaction():
            self.get_project(project_id)
            if self._rows(
                "SELECT 1 FROM terminal_launches WHERE project_id=? "
                "AND status IN ('pending','unassociated')",
                (project_id,),
            ):
                raise Conflict("项目仍有新建终端等待关联，请稍后再试")
            if self._rows(
                "SELECT t.terminal_id FROM terminals t WHERE t.project_id=? AND "
                "(t.present=1 OR EXISTS(SELECT 1 FROM tasks k "
                "WHERE k.terminal_id=t.terminal_id AND k.reserved=1))",
                (project_id,),
            ):
                raise Conflict("项目仍有打开或被任务预留的终端，请先关闭并释放")
            self.db.execute(
                "UPDATE task_pool_items SET project_id=NULL,updated_at=? WHERE project_id=?",
                (now_iso(), project_id),
            )
            self.db.execute("DELETE FROM projects WHERE project_id=?", (project_id,))
        return {"deleted": True}

    def automation_targets(self, terminal_id=None):
        """Pin a plan to the registered project and managed checkout, without sharing paths."""
        rows = self._rows(
            "SELECT t.terminal_id,p.project_id,p.directory_key,w.workspace_id,w.path,w.branch "
            "FROM terminals t JOIN projects p ON p.project_id=t.project_id "
            "LEFT JOIN (terminal_launches l JOIN development_workspaces w "
            "ON w.launch_id=l.request_id) ON l.terminal_id=t.terminal_id "
            "WHERE p.machine_id=? AND "
            + ("t.terminal_id=?" if terminal_id else "t.present=1 AND t.visible=1"),
            (self.machine_id, terminal_id) if terminal_id else (self.machine_id,),
        )
        targets = {}
        for row in rows:
            key = row["terminal_id"]
            # More than one checkout for the same terminal is ambiguous.
            if key in targets:
                targets[key] = None
            else:
                data = json.dumps(row, sort_keys=True).encode()
                targets[key] = hashlib.sha256(data).hexdigest()
        return targets

    def task_target_matches(self, task, terminal):
        # Old rows have no snapshot; never guess the destination of an unsent task.
        if (task["terminal_id"] != terminal["terminal_id"]
                or task["task_project_name"] is None
                or task["task_project_id"] != terminal["project_id"]):
            return False
        if not task["task_project_id"]:
            return True
        workspace = self._rows(
            "SELECT w.workspace_id,w.branch,w.path,w.project_id FROM development_workspaces w "
            "JOIN terminal_launches l ON w.launch_id=l.request_id WHERE l.terminal_id=?",
            (task["terminal_id"],),
        )
        if workspace or task["development_workspace"]:
            if len(workspace) != 1:
                return False
            current = workspace[0]
            if (
                current["workspace_id"] != task["development_workspace"]
                or current["project_id"] != task["task_project_id"]
                or current["branch"] != task["development_branch"]
                or git_branch(current["path"]) != current["branch"]
            ):
                return False
        project = self.get_project(task["task_project_id"])
        return (
            project["machine_id"] == self.machine_id
            and task["task_directory_key"] == project["directory_key"]
        )

    def assign_project(self, terminal_id, project_id):
        with self.transaction():
            self.get_terminal(terminal_id)
            if project_id is not None:
                self.get_project(project_id)
            self.db.execute(
                "UPDATE terminals SET git_branch=CASE WHEN project_id IS ? THEN git_branch END, "
                "project_id=? WHERE terminal_id=?",
                (project_id, project_id, terminal_id),
            )
        return self.get_terminal(terminal_id)

    @staticmethod
    def _validate_pool_text(title, instruction):
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            raise ValueError("任务池标题不能为空且不能超过120字")
        if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 1000:
            raise ValueError("任务池正文不能为空且不能超过1000字")
        if any(ord(char) < 32 and char not in "\r\n\t" for char in title + instruction):
            raise ValueError("任务池内容不能包含终端控制字符")

    def _pool_record(self, pool_id):
        rows = self._rows(
            "SELECT i.*, COALESCE(p.name, '未分组') AS project_name "
            "FROM task_pool_items i LEFT JOIN projects p ON p.project_id=i.project_id "
            "WHERE i.pool_id=?",
            (pool_id,),
        )
        if not rows:
            raise NotFound("任务池模板不存在")
        return rows[0]

    def list_task_pool(self, *, terminal_id=None):
        parameters = []
        where = ""
        if terminal_id:
            terminals = self._rows(
                "SELECT project_id FROM terminals WHERE terminal_id=?", (terminal_id,)
            )
            if not terminals:
                return []
            where = "WHERE i.project_id IS NULL OR i.project_id=?"
            parameters.append(terminals[0]["project_id"])
        return self._rows(
            "SELECT i.*, COALESCE(p.name, '未分组') AS project_name "
            "FROM task_pool_items i LEFT JOIN projects p ON p.project_id=i.project_id "
            f"{where} ORDER BY i.project_id IS NULL, i.created_at, i.rowid",
            parameters,
        )

    def create_task_pool(self, title, instruction, project_id=None):
        self._validate_pool_text(title, instruction)
        with self.transaction():
            if project_id is not None:
                self.get_project(project_id)
            pool_id = f"pool-{uuid.uuid4().hex[:12]}"
            timestamp = now_iso()
            self.db.execute(
                "INSERT INTO task_pool_items(pool_id,title,instruction,project_id,created_at,"
                "updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (pool_id, title, instruction, project_id, timestamp, timestamp),
            )
        return self._pool_record(pool_id)

    def update_task_pool(self, pool_id, changes):
        with self.transaction():
            current = self._pool_record(pool_id)
            values = {key: current[key] for key in ("title", "instruction", "project_id")}
            unknown = set(changes) - set(values)
            if unknown:
                raise ValueError("不支持修改的任务池字段")
            values.update(changes)
            self._validate_pool_text(values["title"], values["instruction"])
            if values["project_id"] is not None:
                self.get_project(values["project_id"])
            self.db.execute(
                "UPDATE task_pool_items SET title=?,instruction=?,project_id=?,updated_at=? "
                "WHERE pool_id=?",
                (
                    values["title"],
                    values["instruction"],
                    values["project_id"],
                    now_iso(),
                    pool_id,
                ),
            )
        return self._pool_record(pool_id)

    def delete_task_pool(self, pool_id):
        with self.transaction():
            self._pool_record(pool_id)
            self.db.execute("DELETE FROM task_pool_items WHERE pool_id=?", (pool_id,))
        return {"deleted": True, "pool_id": pool_id}

    def get_launch(self, request_id):
        rows = self._rows("SELECT * FROM terminal_launches WHERE request_id=?", (request_id,))
        if not rows:
            raise NotFound("终端创建记录不存在")
        return rows[0]

    def list_launches(self):
        return self._rows("SELECT * FROM terminal_launches ORDER BY created_at DESC LIMIT 100")

    def reserve_launch(
        self,
        project_id,
        request_id,
        display_name=None,
        *,
        directory=None,
        agent=None,
        startup_command="",
        parallel=False,
    ):
        with self.transaction():
            existing = self._rows(
                "SELECT * FROM terminal_launches WHERE request_id=?", (request_id,)
            )
            if existing:
                if existing[0]["project_id"] != project_id:
                    raise Conflict("该创建请求已用于其他项目")
                if existing[0]["agent"] != agent:
                    raise Conflict("该创建请求已用于其他 Agent，请重新打开新建表单。")
                return existing[0], False
            if parallel:
                managed = self._rows(
                    "SELECT path FROM development_workspaces WHERE launch_id=? AND project_id=?",
                    (request_id, project_id),
                )
                if not managed or directory != managed[0]["path"]:
                    raise Conflict("并行终端必须使用系统创建的开发工作区")
            else:
                directory = self.get_project(project_id)["directory"] if project_id else directory
            if not directory:
                raise ValueError("未分组终端需要工作目录")
            created_at = now_iso()
            if not display_name and parallel:
                project = self.get_project(project_id)
                stamp = datetime.fromisoformat(created_at).strftime("%Y%m%d%H%M")
                display_name = f"{project['name']} {stamp}"
            elif not display_name:
                count = self.db.execute(
                    "SELECT COUNT(*) FROM terminal_launches WHERE project_id IS ?", (project_id,)
                ).fetchone()[0]
                display_name = f"终端 {count + 1}"
            self.db.execute(
                "INSERT INTO terminal_launches(request_id,project_id,directory,display_name,"
                "marker,created_at,agent,startup_command) VALUES(?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    project_id,
                    directory,
                    display_name,
                    f"{'并行 ' if parallel else ''}tam-{uuid.uuid4().hex}",
                    created_at,
                    agent,
                    startup_command,
                ),
            )
        return self.get_launch(request_id), True

    def get_close_request(self, request_id):
        rows = self._rows("SELECT * FROM terminal_close_requests WHERE request_id=?", (request_id,))
        if not rows:
            raise NotFound("关闭请求不存在")
        return rows[0]

    def claim_close(self, terminal_id, request_id, identity):
        with self.transaction():
            if terminal_id in self.developing_windows or self._rows(
                "SELECT 1 FROM development_terminal_locks WHERE terminal_id=?", (terminal_id,)
            ):
                raise Conflict("终端正在提交代码或切换需求，请稍后关闭。")
            rows = self._rows(
                "SELECT * FROM terminal_close_requests WHERE request_id=?", (request_id,)
            )
            if rows:
                if rows[0]["terminal_id"] != terminal_id:
                    raise Conflict("关闭请求已用于其他终端")
                return rows[0], False
            if self._rows("SELECT 1 FROM tasks WHERE terminal_id=? AND reserved=1", (terminal_id,)):
                raise Conflict("终端仍有任务占用，请先处理任务后再关闭。")
            if terminal_id in self.capturing_windows:
                raise Conflict("终端正在截取多屏，暂不能关闭。")
            if self.closing_terminal(terminal_id):
                raise Conflict("终端已在关闭中，请在电脑上检查窗口或关闭确认框。")
            self.db.execute(
                "INSERT INTO terminal_close_requests(request_id,terminal_id,identity,created_at) "
                "VALUES(?,?,?,?)",
                (request_id, terminal_id, json.dumps(identity), now_iso()),
            )
        return self.get_close_request(request_id), True

    def closing_terminal(self, terminal_id):
        return bool(
            self._rows(
                "SELECT 1 FROM terminal_close_requests WHERE terminal_id=? "
                "AND status IN ('pending','requested','uncertain')",
                (terminal_id,),
            )
        )

    def finish_close(self, request_id, status, error=""):
        with self.lock:
            self.db.execute(
                "UPDATE terminal_close_requests SET status=?,error=? WHERE request_id=?",
                (status, error, request_id),
            )
        return self.get_close_request(request_id)

    def fail_launch(self, request_id, *, uncertain=False):
        with self.lock:
            self.db.execute(
                "UPDATE terminal_launches SET status=?,error=? WHERE request_id=? "
                "AND status='pending'",
                (
                    "unassociated" if uncertain else "failed",
                    "窗口可能已打开，尚未关联；请检查未分组终端，勿重复创建"
                    if uncertain
                    else "无法启动 Windows Terminal，请确认已安装并可运行 wt.exe",
                    request_id,
                ),
            )

    def _associate_launches(self, terminal_ids, timestamp):
        """Runs inside sync_windows' transaction; title markers never authorize input."""
        terminals = [self.get_terminal(item) for item in terminal_ids]
        launches = self._rows(
            "SELECT * FROM terminal_launches WHERE status IN ('pending','unassociated')"
        )
        for launch in launches:
            age = (
                datetime.fromisoformat(timestamp) - datetime.fromisoformat(launch["created_at"])
            ).total_seconds()
            matches = [
                t for t in terminals if t["window_token"] > 0 and t["title"] == launch["marker"]
            ]
            if age > 300:
                self.db.execute(
                    "UPDATE terminal_launches SET status='failed',error=? WHERE request_id=?",
                    ("未能关联新窗口，请检查未分组终端并手动归属项目", launch["request_id"]),
                )
            elif len(matches) == 1:
                terminal_id = matches[0]["terminal_id"]
                self.db.execute(
                    "UPDATE terminals SET project_id=?,display_name=?,git_branch=NULL "
                    "WHERE terminal_id=?",
                    (launch["project_id"], launch["display_name"], terminal_id),
                )
                self.db.execute(
                    "UPDATE terminal_launches SET status='opened',terminal_id=?,error='' "
                    "WHERE request_id=?",
                    (terminal_id, launch["request_id"]),
                )
            elif age > 20:
                self.db.execute(
                    "UPDATE terminal_launches SET status='unassociated',error=? WHERE request_id=?",
                    (
                        "窗口可能已打开，尚未关联；请检查未分组终端，勿重复创建",
                        launch["request_id"],
                    ),
                )

    def create_task(
        self,
        request: TaskRequest,
        *,
        pool_id=None,
        event_id=None,
        message_id=None,
        feishu_origin=None,
        event_namespace=None,
        development_operation_id=None,
        follow_up_to=None,
        source=None,
    ):
        if event_namespace and event_id is not None:
            event_id = json.dumps([event_namespace, event_id], separators=(",", ":"))
            message_id = json.dumps([event_namespace, message_id], separators=(",", ":"))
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
            effective_pool_id = pool_id if pool_id is not None else request.pool_id
            if request.task_id:
                existing = self._rows("SELECT * FROM tasks WHERE task_id=?", (request.task_id,))
                if existing:
                    previous = existing[0]
                    if (
                        previous["terminal_id"],
                        previous["agent"],
                        previous["instruction"],
                        previous["pool_id"] if "pool_id" in previous.keys() else None,
                    ) != (
                        request.terminal_id,
                        request.agent,
                        request.instruction,
                        effective_pool_id,
                    ):
                        raise Conflict("task_id 已用于其他任务")
                    return previous, False
            terminal = self.get_terminal(request.terminal_id)
            if self._rows(
                "SELECT 1 FROM version_checks c JOIN tasks t USING(task_id) "
                "WHERE t.terminal_id=? AND c.status IN "
                "('PENDING','RUNNING','CANCELLING','REVIEWING')",
                (request.terminal_id,),
            ):
                raise Conflict("终端正在验收，请稍后再发送任务。")
            if self._rows(
                "SELECT 1 FROM development_terminal_locks WHERE terminal_id=?",
                (request.terminal_id,),
            ):
                raise Conflict("主分支正在合入代码，请稍后再发送任务。")
            development_busy = self._rows(
                "SELECT o.operation_id FROM development_operations o "
                "JOIN development_workspaces w ON o.workspace_id=w.workspace_id "
                "JOIN terminal_launches l ON l.request_id=w.launch_id "
                "WHERE l.terminal_id=? AND o.status='running' "
                "AND o.action IN ('submit','next','reset')",
                (request.terminal_id,),
            )
            if any(op["operation_id"] != development_operation_id for op in development_busy):
                raise Conflict("终端正在提交代码或切换需求，请稍后再发送任务。")
            workspace = self._rows(
                "SELECT w.workspace_id,w.branch,w.reset_required FROM development_workspaces w "
                "JOIN terminal_launches l ON w.launch_id=l.request_id WHERE l.terminal_id=?",
                (request.terminal_id,),
            )
            if (
                workspace and workspace[0]["reset_required"]
                and request.instruction.strip() != DEVELOPMENT_RESET_COMMAND
            ):
                raise Conflict("分支已切换，请先在开发卡片重建新会话后发送任务。")
            if request.terminal_id in self.developing_windows:
                raise Conflict("终端正在提交代码或切换需求，请稍后再发送任务。")
            if request.terminal_id in self.capturing_windows:
                raise Conflict("终端正在截取多屏截图，请稍后再发送任务。")
            if self.closing_terminal(request.terminal_id):
                raise Conflict("终端正在关闭，请先在电脑上确认窗口已关闭。")
            if not terminal["present"]:
                raise Conflict("terminal is closed")
            kind = input_kind(request.agent, request.instruction)
            if follow_up_to is not None:
                previous = self.get_task(follow_up_to)
                route = self.feishu_task_route(follow_up_to)
                if (
                    not accepts_follow_ups(previous)
                    or previous["terminal_id"] != request.terminal_id
                    or previous["agent"] != request.agent
                    or not route
                    or not feishu_origin
                    or any(route[key] != value for key, value in feishu_origin.items())
                    or not self.feishu_bound(
                        route["app_id"], route["user_id"], route["chat_id"]
                    )
                ):
                    raise Conflict("当前任务已结束或会话已变化，请刷新状态后重新发送。")
                if kind != "task" or effective_pool_id is not None:
                    raise Conflict("追加需求仅支持任务正文。")
            pool = None
            if effective_pool_id is not None:
                pool = self._pool_record(effective_pool_id)
                if terminal["agent"] not in ("shell", request.agent) or not terminal["visible"]:
                    raise Conflict("终端 Agent 或可见状态已变化，请刷新后重试")
                if pool["project_id"] != terminal["project_id"] and pool["project_id"] is not None:
                    raise Conflict("任务池模板不属于当前终端项目，请刷新后重试")
            source = source or ("task_pool" if pool else "manual")
            project_id = terminal["project_id"]
            project = self.get_project(project_id) if project_id else {}
            project_name = project.get("name", "")
            task_id = request.task_id or uuid.uuid4().hex
            timestamp = now_iso()
            status = Status.QUEUED if follow_up_to is not None else Status.RECEIVED
            try:
                self.db.execute(
                    "INSERT INTO tasks(task_id,terminal_id,agent,instruction,status,"
                    "created_at,updated_at,timeout_seconds,feishu_managed,input_kind,"
                    "pool_id,pool_title,pool_project_id,pool_project_name,source,reserved,"
                    "follow_up_to,task_project_id,task_project_name,task_directory_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        task_id,
                        request.terminal_id,
                        request.agent,
                        request.instruction,
                        status,
                        timestamp,
                        timestamp,
                        request.timeout_seconds,
                        int(feishu_origin is not None or event_id is not None),
                        kind,
                        pool["pool_id"] if pool else None,
                        pool["title"] if pool else None,
                        pool["project_id"] if pool else None,
                        pool["project_name"] if pool else None,
                        source,
                        int(follow_up_to is None),
                        follow_up_to,
                        project_id,
                        project_name,
                        project.get("directory_key"),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("terminal is reserved or task_id already exists") from exc
            if workspace:
                self.db.execute(
                    "UPDATE tasks SET development_workspace=?,development_branch=? WHERE task_id=?",
                    (workspace[0]["workspace_id"], workspace[0]["branch"], task_id),
                )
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
            self._record(task_id, status, "task accepted", timestamp)
            if pool:
                self.db.execute(
                    "INSERT INTO task_pool_history(pool_id,title,instruction,project_id,"
                    "project_name,"
                    "task_id,action,at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        pool["pool_id"],
                        pool["title"],
                        pool["instruction"],
                        pool["project_id"],
                        pool["project_name"],
                        task_id,
                        "consumed",
                        timestamp,
                    ),
                )
                if (
                    self.db.execute(
                        "DELETE FROM task_pool_items WHERE pool_id=?", (pool["pool_id"],)
                    ).rowcount
                    != 1
                ):
                    raise Conflict("任务池模板已被领取，请刷新后重试")
            return self.get_task(task_id), True

    def get_task(self, task_id):
        rows = self._rows("SELECT * FROM tasks WHERE task_id=?", (task_id,))
        if not rows:
            raise NotFound("task not found")
        task = rows[0]
        if task["pool_id"]:
            snapshots = self._rows(
                "SELECT * FROM task_pool_history WHERE task_id=? AND action='consumed' ORDER BY id",
                (task_id,),
            )
            task["pool_snapshot"] = snapshots[0] if snapshots else None
        return task

    def task_result_text(self, task):
        rows = self._rows(
            "SELECT text,truncated FROM task_result_texts WHERE task_id=?", (task["task_id"],)
        )
        if rows:
            return {
                "text": rows[0]["text"], "source": "terminal_diff",
                "truncated": bool(rows[0]["truncated"]),
            }
        if task["result_summary"]:
            return {"text": task["result_summary"], "source": "legacy_summary", "truncated": None}
        return None

    def feishu_task(self, event_id, message_id, *, event_namespace=None):
        if event_namespace:
            event_id = json.dumps([event_namespace, event_id], separators=(",", ":"))
            message_id = json.dumps([event_namespace, message_id], separators=(",", ":"))
        rows = self._rows(
            "SELECT task_id FROM events WHERE event_id=? OR message_id=?", (event_id, message_id)
        )
        return rows[0]["task_id"] if rows else None

    def bind_feishu(self, app_id, user_id, chat_id):
        with self.transaction():
            self.db.execute(
                "INSERT OR IGNORE INTO feishu_bindings VALUES(?,?,?)", (app_id, user_id, chat_id)
            )

    def feishu_project(self, app_id):
        rows = self._rows(
            "SELECT project_id FROM feishu_project_targets WHERE app_id=?", (app_id,)
        )
        return rows[0] if rows else None

    def set_feishu_project(self, app_id, project_id, *, expected):
        with self.transaction():
            current = self.feishu_project(app_id)
            desired = {"project_id": project_id}
            if current != expected and current != desired:
                raise Conflict("绑定项目已更换，请重新打开项目列表。")
            self.get_project(project_id)
            if current == desired:
                return
            self.db.execute(
                "INSERT INTO feishu_project_targets VALUES(?,?) "
                "ON CONFLICT(app_id) DO UPDATE SET project_id=excluded.project_id",
                (app_id, project_id),
            )
            self.db.execute("DELETE FROM feishu_terminal_targets WHERE app_id=?", (app_id,))
            self.db.execute(
                "DELETE FROM feishu_card_contexts WHERE json_extract(payload,'$.app_id')=?",
                (app_id,),
            )

    def clear_feishu_project(self, app_id, *, expected):
        with self.transaction():
            if not expected or self.feishu_project(app_id) != expected:
                raise Conflict("绑定项目已变化，请重新点击「解绑项目」。")
            self.db.execute("DELETE FROM feishu_project_targets WHERE app_id=?", (app_id,))
            self.db.execute(
                "DELETE FROM feishu_card_contexts WHERE json_extract(payload,'$.app_id')=?",
                (app_id,),
            )

    def feishu_terminal(self, app_id):
        rows = self._rows(
            "SELECT terminal_id,agent FROM feishu_terminal_targets WHERE app_id=?", (app_id,)
        )
        return rows[0] if rows else None

    def set_feishu_terminal(self, app_id, terminal_id, agent, *, expected):
        with self.transaction():
            current = self.feishu_terminal(app_id)
            desired = {"terminal_id": terminal_id, "agent": agent}
            if current != expected and current != desired:
                raise Conflict("固定终端已更换，请重新打开控制台后选择。")
            target = self.get_terminal(terminal_id)
            if not target["present"] or not target["visible"] or target["agent"] != agent:
                raise Conflict("终端已关闭或身份已变化，请重新选择终端。")
            if agent not in AGENTS:
                raise Conflict("请先将终端识别为受支持的 Agent，再固定到机器人。")
            self.db.execute(
                "INSERT INTO feishu_terminal_targets VALUES(?,?,?) "
                "ON CONFLICT(app_id) DO UPDATE SET terminal_id=excluded.terminal_id,"
                "agent=excluded.agent",
                (app_id, terminal_id, agent),
            )

    def clear_feishu_terminal(self, app_id, *, expected):
        with self.transaction():
            if not expected or self.feishu_terminal(app_id) != expected:
                raise Conflict("固定终端已变化，请重新点击「解绑终端」。")
            self.db.execute("DELETE FROM feishu_terminal_targets WHERE app_id=?", (app_id,))
            self.db.execute(
                "DELETE FROM feishu_card_contexts WHERE json_extract(payload,'$.app_id')=?",
                (app_id,),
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
            self.db.execute(
                "DELETE FROM feishu_card_contexts WHERE expires!=? AND expires<=?",
                (FEISHU_CARD_NO_EXPIRY, now),
            )
            self.db.execute(
                "INSERT INTO feishu_card_contexts VALUES(?,?,?)",
                (token, json.dumps(payload), expires),
            )

    def feishu_card(self, token, now):
        rows = self._rows(
            "SELECT payload FROM feishu_card_contexts WHERE token=? AND (expires=? OR expires>?)",
            (token, FEISHU_CARD_NO_EXPIRY, now),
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

    def pending_feishu_results(self, app_id, now, limit=1, *, allowed_users=(), allowed_chats=()):
        users = ",".join("?" for _ in allowed_users) or "NULL"
        chats = ",".join("?" for _ in allowed_chats) or "NULL"
        return self._rows(
            "SELECT r.*,t.status FROM feishu_task_routes r JOIN tasks t USING(task_id) "
            "WHERE r.app_id=? AND r.next_attempt<=? "
            "AND (EXISTS(SELECT 1 FROM feishu_bindings b WHERE b.app_id=r.app_id "
            "AND b.user_id=r.user_id AND b.chat_id=r.chat_id) "
            f"OR (r.user_id IN ({users}) AND (?=0 OR r.chat_id IN ({chats})))) "
            "AND NOT EXISTS (SELECT 1 FROM recovery_notifications n WHERE n.app_id=r.app_id "
            "AND n.user_id=r.user_id AND n.chat_id=r.chat_id AND n.delivered_at IS NULL) "
            "AND ((r.last_status!=t.status AND t.status IN "
            "('COMPLETED','COMMAND_SENT','FAILED','TIMEOUT','NEEDS_MANUAL_CHECK',"
            "'CANCELLED','WAITING_APPROVAL')) "
            "OR (t.tracking_overdue=1 AND r.overdue_notified=0 "
            "AND t.status IN ('SENDING','RUNNING'))) "
            "ORDER BY t.updated_at LIMIT ?",
            (app_id, now, *allowed_users, len(allowed_chats), *allowed_chats, limit),
        )

    def scope_legacy_feishu_events(self, default_app_id):
        """Keep retries idempotent when upgrading the former singleton database."""
        if not default_app_id:
            return
        with self.transaction():
            for row in self._rows(
                "SELECT e.*,r.app_id FROM events e LEFT JOIN feishu_task_routes r USING(task_id)"
            ):
                if row["event_id"].startswith('["'):
                    continue
                app_id = row["app_id"] or default_app_id
                self.db.execute(
                    "UPDATE events SET event_id=?,message_id=? WHERE event_id=?",
                    (
                        json.dumps([app_id, row["event_id"]], separators=(",", ":")),
                        json.dumps([app_id, row["message_id"]], separators=(",", ":")),
                        row["event_id"],
                    ),
                )

    def feishu_result_image(self, task_id, image_key):
        with self.lock:
            self.db.execute(
                "UPDATE feishu_task_routes SET image_key=? WHERE task_id=?", (image_key, task_id)
            )

    def feishu_result_attempt(self, task_id, *, status=None, next_attempt=0):
        with self.lock:
            if status == "LONG_RUNNING":
                self.db.execute(
                    "UPDATE feishu_task_routes SET overdue_notified=1,attempts=0,next_attempt=0 "
                    "WHERE task_id=?",
                    (task_id,),
                )
            elif status is not None:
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
            self._revoke_feishu_bindings(app_id)

    def _revoke_feishu_bindings(self, app_id):
        self.db.execute("DELETE FROM feishu_bindings WHERE app_id=?", (app_id,))
        self.db.execute("DELETE FROM feishu_project_targets WHERE app_id=?", (app_id,))
        self.db.execute("DELETE FROM feishu_terminal_targets WHERE app_id=?", (app_id,))
        self.db.execute(
            "DELETE FROM feishu_card_contexts WHERE json_extract(payload,'$.app_id')=?",
            (app_id,),
        )
        self.db.execute("DELETE FROM feishu_task_routes WHERE app_id=?", (app_id,))

    def list_tasks(self, *, status=None, terminal_id=None, limit=100, local_only=False):
        conditions, parameters = [], []
        for column, value in (("status", status), ("terminal_id", terminal_id)):
            if value:
                conditions.append(f"k.{column}=?")
                parameters.append(value)
        if local_only:
            conditions.append("k.source NOT IN (?,?)")
            parameters.extend(("fleet", FLEET_GROUP_SOURCE))
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return self._rows(
            "SELECT k.*,CASE WHEN k.task_project_name IS NULL "
            "THEN COALESCE(k.pool_project_id,t.project_id) "
            "ELSE k.task_project_id END AS project_id,"
            "COALESCE(k.task_project_name,"
            "CASE WHEN k.pool_project_id IS NOT NULL THEN k.pool_project_name END,p.name,'') "
            "AS project_name,"
            "COALESCE(NULLIF(t.display_name,''),NULLIF(t.title,''),k.terminal_id) AS terminal_name "
            "FROM tasks k LEFT JOIN terminals t ON t.terminal_id=k.terminal_id "
            "LEFT JOIN projects p ON p.project_id=t.project_id"
            + where + " ORDER BY k.created_at DESC,k.rowid DESC LIMIT ?",
            (*parameters, limit),
        )

    def latest_project_tasks_by_terminal(self, project_id):
        rows = self._rows(
            "SELECT k.terminal_id,k.task_id,k.status,k.reserved FROM terminals t "
            "JOIN tasks k ON k.rowid=(SELECT rowid FROM tasks WHERE terminal_id=t.terminal_id "
            "ORDER BY created_at DESC,rowid DESC LIMIT 1) "
            "WHERE t.project_id=? AND t.present=1",
            (project_id,),
        )
        return {row["terminal_id"]: row for row in rows}

    def active_tasks(self):
        placeholders = ",".join("?" for _ in STOPPED)
        return self._rows(
            f"SELECT * FROM tasks WHERE reserved=1 AND status NOT IN ({placeholders})",
            tuple(STOPPED),
        )

    def _advance_follow_ups(self, task, status):
        if not task["reserved"] or status not in STOPPED:
            return
        queued = self._rows(
            "SELECT task_id FROM tasks WHERE terminal_id=? AND reserved=0 AND status=? "
            "AND follow_up_to IS NOT NULL ORDER BY rowid",
            (task["terminal_id"], Status.QUEUED),
        )
        if status == Status.COMPLETED:
            if queued:
                # Transfer the reservation before committing completion, in submission order.
                self.db.execute(
                    "UPDATE tasks SET reserved=1,updated_at=? WHERE task_id=?",
                    (now_iso(), queued[0]["task_id"]),
                )
            return
        for item in queued:
            self.transition(
                item["task_id"], Status.CANCELLED, "前一条任务未完成，已取消排队的追加需求。"
            )

    def timed_out_reservations(self):
        return self._rows(
            "SELECT * FROM tasks WHERE status='TIMEOUT' AND reserved=1 AND sent_at IS NOT NULL"
        )

    def _record(self, task_id, status, reason, timestamp, *, notify=True):
        task = self.get_task(task_id)
        self.db.execute(
            "INSERT INTO history(task_id,status,at,reason) VALUES(?,?,?,?)",
            (task_id, status, timestamp, reason),
        )
        self.audit(task_id, task["terminal_id"], "state_changed", f"{status}: {reason}")
        if not notify or task["source"] == FLEET_GROUP_SOURCE:
            return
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
        result_text=None,
        screenshot=None,
        screenshot_error="",
        completion_source="keyword",
        notify=True,
        recovery_notice=None,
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
            if result_text:
                self.db.execute(
                    "INSERT INTO task_result_texts(task_id,text,truncated) VALUES(?,?,0)",
                    (task_id, result_text),
                )
                result_summary = "\n".join(result_text.splitlines()[-20:])[-2000:]
            if result_summary is not None:
                self.db.execute(
                    "UPDATE tasks SET result_summary=? WHERE task_id=?",
                    (result_summary[:2000], task_id),
                )
            if status == Status.COMPLETED:
                if completion_source not in {"hook", "keyword", "manual"}:
                    raise ValueError("invalid completion source")
                self.db.execute(
                    "UPDATE tasks SET completion_source=? WHERE task_id=?",
                    (completion_source, task_id),
                )
                if (
                    task["development_workspace"]
                    and task["instruction"].strip() == DEVELOPMENT_RESET_COMMAND
                ):
                    self.db.execute(
                        "UPDATE development_workspaces SET reset_required=0 "
                        "WHERE workspace_id=? AND branch=?",
                        (task["development_workspace"], task["development_branch"]),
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
            self._record(task_id, status, reason, timestamp, notify=notify)
            self._advance_follow_ups(task, status)
            if recovery_notice is not None:
                from .recovery import record_notice

                record_notice(self, task_id, **recovery_notice)
            return self.get_task(task_id)

    def task_screenshot(self, task_id):
        rows = self._rows(
            "SELECT t.screenshot_status,s.png FROM tasks t "
            "LEFT JOIN task_screenshots s USING(task_id) WHERE t.task_id=?", (task_id,),
        )
        if not rows:
            raise NotFound("task not found")
        task = rows[0]
        if task["screenshot_status"] == "pruned":
            raise NotFound("结果截图已按保留天数清理。")
        if task["png"] is None:
            raise NotFound("task screenshot not available")
        return task["png"]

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

    def monitoring(self, task_id):
        rows = self._rows("SELECT payload FROM task_monitoring WHERE task_id=?", (task_id,))
        return json.loads(rows[0]["payload"]) if rows else None

    def save_monitoring(self, task_id, payload):
        with self.lock:
            self.db.execute(
                "INSERT INTO task_monitoring(task_id,payload) VALUES(?,?) "
                "ON CONFLICT(task_id) DO UPDATE SET payload=excluded.payload",
                (task_id, json.dumps(payload)),
            )

    def mark_tracking_overdue(self, task_id):
        """Persist a reminder without ending monitoring or releasing the terminal."""
        with self.transaction():
            updated = self.db.execute(
                "UPDATE tasks SET tracking_overdue=1,updated_at=? WHERE task_id=? "
                "AND tracking_overdue=0 AND reserved=1 AND sent_at IS NOT NULL "
                "AND status IN ('SENDING','RUNNING','WAITING_APPROVAL')",
                (now_iso(), task_id),
            )
            if updated.rowcount:
                task = self.get_task(task_id)
                self.audit(
                    task_id, task["terminal_id"], "tracking_overdue",
                    "task time limit reached; monitoring continues without resending input",
                )

    def tracking_summary(self, task_id, summary):
        # A monitoring observation is not a task transition or a result notification.
        with self.lock:
            self.db.execute(
                "UPDATE tasks SET summary=? WHERE task_id=? AND reserved=1 "
                "AND status IN ('SENDING','RUNNING','WAITING_APPROVAL') AND summary!=?",
                (summary, task_id, summary),
            )

    def recover(self):
        with self.transaction():
            self.db.execute(
                "UPDATE development_merges SET status='failed',detail=? "
                "WHERE bundle_json IS NOT NULL AND status='preparing'",
                ("服务中断，请检查隔离工作区后重新预览集成。",),
            )
        for task in self.active_tasks():
            if task["follow_up_to"] and task["status"] == Status.QUEUED:
                continue
            if task["status"] == Status.WAITING_RECOVERY and self._rows(
                "SELECT 1 FROM task_recoveries WHERE task_id=?", (task["task_id"],)
            ):
                continue
            if (
                task["sent_at"]
                and task["status"] in {Status.SENDING, Status.RUNNING, Status.WAITING_APPROVAL}
                and self.monitoring(task["task_id"]) is not None
            ):
                self.audit(
                    task["task_id"], task["terminal_id"], "monitoring_restored",
                    "service restarted; resume observation only; never resend input",
                )
                continue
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
                self._advance_follow_ups(task, Status.CANCELLED)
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

    def save_feishu_settings(self, encrypted, *, revoke_app_ids=()):
        with self.transaction():
            for app_id in revoke_app_ids:
                self._revoke_feishu_bindings(app_id)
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
