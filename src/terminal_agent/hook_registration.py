"""Project-scoped registration for CLI sessions started outside the controller."""

import secrets
import uuid
from pathlib import Path
from typing import Literal

import psutil
from pydantic import BaseModel, ConfigDict, Field

from .hook_reporter import digest
from .models import now_iso
from .project_hooks import atomic_write, read_hook_config
from .storage import Conflict, NotFound


class RegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=80)
    agent: Literal["codex", "claude"]
    session_id: str = Field(min_length=1, max_length=200)
    cwd: str = Field(min_length=1, max_length=4096)
    reporter_pid: int = Field(ge=1)


class ConfirmRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    terminal_id: str = Field(min_length=1, max_length=80)


def process_alive(pid, created):
    try:
        return psutil.Process(pid).create_time() == created
    except psutil.Error:
        return False


def inspect_process(reporter_pid, agent):
    """Resolve identity on the server, never trust a client-supplied Agent/WT PID."""
    try:
        reporter = psutil.Process(reporter_pid)
        if reporter.username().casefold() != psutil.Process().username().casefold():
            raise Conflict("Hook 上报进程不属于当前用户。")
        parents = reporter.parents()
        process = None
        for parent in parents:
            name = parent.name().lower()
            if name == agent + ".exe":
                process = parent
                break
            if name in {"node.exe", "node"}:
                args = " ".join(parent.cmdline()).replace("\\", "/").lower()
                package = "@openai/codex/" if agent == "codex" else "@anthropic-ai/claude-code/"
                if package in args:
                    process = parent
                    break
        if process is None:
            raise Conflict("无法验证 Hook 的 Agent 父进程，请从本机 CLI 触发。")
        hosts = [
            p
            for p in process.parents()
            if p.name().lower()
            in {
                "windowsterminal.exe",
                "windowsterminalpreview.exe",
            }
        ]
        host = hosts[0] if hosts else None
        # WT shares a PID across windows/tabs/panes. A sole HWND is not enough:
        # only an exclusive console host can be bound without a human choice.
        consoles = (
            [p for p in host.children() if p.name().lower() == "openconsole.exe"] if host else []
        )
        return {
            "process_id": process.pid,
            "process_created": process.create_time(),
            "host_pid": host.pid if host else 0,
            "host_created": host.create_time() if host else 0,
            "exclusive": len(consoles) == 1,
        }
    except psutil.Error as exc:
        raise Conflict("Hook 进程已退出或身份无法读取，请在下一次事件时重试。") from exc


class HookRegistrations:
    def __init__(self, hooks):
        self.hooks, self.store = hooks, hooks.store
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_hook_registrations (
                registration_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
                directory TEXT NOT NULL, agent TEXT NOT NULL, session_id TEXT NOT NULL,
                process_id INTEGER NOT NULL, process_created REAL NOT NULL,
                host_pid INTEGER NOT NULL, host_created REAL NOT NULL,
                terminal_id TEXT REFERENCES terminals, token_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL, reason TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(project_id,agent,session_id,process_id,process_created)
            );
            CREATE TABLE IF NOT EXISTS agent_hook_external_turns (
                token_hash TEXT PRIMARY KEY REFERENCES agent_hook_bindings ON DELETE CASCADE,
                session_id TEXT NOT NULL, native_turn TEXT NOT NULL, turn_key TEXT NOT NULL,
                occurred_at REAL NOT NULL
            );
        """)

    def authorized(self, project_id, token):
        if not token or len(token) > 100:
            return False
        try:
            project = self.store.get_project(project_id)
            if not read_hook_config(project)["enabled"]:
                return False
            path = Path(project["directory"]) / ".terminal-agent/registration.token"
            if not path.resolve().is_relative_to(Path(project["directory"]).resolve()):
                return False
            return secrets.compare_digest(path.read_text(encoding="utf-8").strip(), token)
        except (NotFound, OSError):
            return False

    def _get(self, registration_id):
        rows = self.store._rows(
            "SELECT * FROM agent_hook_registrations WHERE registration_id=?", (registration_id,)
        )
        if not rows:
            raise NotFound("Hook 注册记录不存在。")
        return rows[0]

    def _check(self, row):
        try:
            project = self.store.get_project(row["project_id"])
            valid = (
                project["directory"] == row["directory"] and read_hook_config(project)["enabled"]
            )
            if row["terminal_id"]:
                terminal = self.store.get_terminal(row["terminal_id"])
                valid = (
                    valid and terminal["present"] and terminal["project_id"] == row["project_id"]
                )
            valid = valid and process_alive(row["process_id"], row["process_created"])
        except NotFound:
            valid = False
        if not valid and row["status"] != "stale":
            self.store.db.execute(
                "UPDATE agent_hook_registrations SET status='stale',reason=?,updated_at=? "
                "WHERE registration_id=?",
                ("进程已退出，或项目/终端归属已变化。", now_iso(), row["registration_id"]),
            )
            row = self._get(row["registration_id"])
        return row

    def binding(self, token_hash):
        rows = self.store._rows(
            "SELECT * FROM agent_hook_registrations WHERE token_hash=?", (token_hash,)
        )
        if not rows:
            return None
        row = self._check(rows[0])
        if row["status"] != "active":
            raise Conflict("Hook 自动注册会话已失效，请重新绑定。")
        return row

    @staticmethod
    def _public(row):
        return {
            k: row[k]
            for k in (
                "registration_id",
                "project_id",
                "agent",
                "session_id",
                "process_id",
                "terminal_id",
                "status",
                "reason",
                "created_at",
                "updated_at",
            )
        }

    def list(self):
        with self.store.lock:
            return [
                self._public(self._check(row))
                for row in self.store._rows(
                    "SELECT * FROM agent_hook_registrations ORDER BY created_at DESC LIMIT 100"
                )
            ]

    def _activate(self, row, terminal):
        if row["status"] == "active" and row["terminal_id"] != terminal["terminal_id"]:
            raise Conflict("活动会话不能更换终端，请先解除旧绑定。")
        if not terminal["present"] or terminal["project_id"] != row["project_id"]:
            raise Conflict("请选择该项目中仍打开的终端。")
        other = self.store._rows(
            "SELECT * FROM agent_hook_registrations WHERE terminal_id=? AND status='active' "
            "AND registration_id!=?",
            (terminal["terminal_id"], row["registration_id"]),
        )
        if any(self._check(item)["status"] == "active" for item in other):
            raise Conflict("该终端已绑定其他活动会话，请先解除旧绑定。")
        self.store.db.execute(
            "INSERT INTO agent_hook_bindings "
            "(token_hash,project_id,directory,agent,terminal_id,session_id,created_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(token_hash) DO UPDATE "
            "SET terminal_id=excluded.terminal_id",
            (
                row["token_hash"],
                row["project_id"],
                row["directory"],
                row["agent"],
                terminal["terminal_id"],
                row["session_id"],
                now_iso(),
            ),
        )
        self.store.db.execute(
            "UPDATE agent_hook_registrations SET terminal_id=?,status='active',"
            "reason='',updated_at=? "
            "WHERE registration_id=?",
            (terminal["terminal_id"], now_iso(), row["registration_id"]),
        )
        return self._get(row["registration_id"])

    def register(self, request):
        project = self.store.get_project(request.project_id)
        if (
            not read_hook_config(project)["enabled"]
            or Path(request.cwd).resolve() != Path(project["directory"]).resolve()
        ):
            raise Conflict("Hook 注册目录与项目不匹配。")
        identity = inspect_process(request.reporter_pid, request.agent)
        with self.store.transaction():
            rows = self.store._rows(
                "SELECT * FROM agent_hook_registrations WHERE project_id=? AND agent=? "
                "AND session_id=? AND process_id=? AND process_created=?",
                (
                    request.project_id,
                    request.agent,
                    request.session_id,
                    identity["process_id"],
                    identity["process_created"],
                ),
            )
            if rows:
                row = self._check(rows[0])
            else:
                previous = self.store._rows(
                    "SELECT * FROM agent_hook_registrations WHERE project_id=? AND agent=? "
                    "AND process_id=? AND process_created=? AND status='active'",
                    (
                        request.project_id,
                        request.agent,
                        identity["process_id"],
                        identity["process_created"],
                    ),
                )
                previous = [r for r in previous if self._check(r)["status"] == "active"]
                # /new and resumed sessions cannot keep using the old session's credential.
                self.store.db.execute(
                    "UPDATE agent_hook_registrations SET status='stale',reason=?,updated_at=? "
                    "WHERE project_id=? AND agent=? AND process_id=? AND process_created=?",
                    (
                        "Agent 已切换会话。",
                        now_iso(),
                        request.project_id,
                        request.agent,
                        identity["process_id"],
                        identity["process_created"],
                    ),
                )
                token, registration_id = secrets.token_urlsafe(32), uuid.uuid4().hex
                token_hash = digest(token)
                path = (
                    Path(project["directory"])
                    / ".terminal-agent/bindings"
                    / (token_hash + ".token")
                )
                if not path.resolve().is_relative_to(Path(project["directory"]).resolve()):
                    raise Conflict("Hook 凭证目录必须位于项目内。")
                atomic_write(path, token)
                self.store.db.execute(
                    "INSERT INTO agent_hook_registrations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        registration_id,
                        request.project_id,
                        project["directory"],
                        request.agent,
                        request.session_id,
                        identity["process_id"],
                        identity["process_created"],
                        identity["host_pid"],
                        identity["host_created"],
                        None,
                        token_hash,
                        "pending",
                        "无法唯一识别终端，请选择窗口确认绑定。",
                        now_iso(),
                        now_iso(),
                    ),
                )
                row = self._get(registration_id)
                # A verified process lifetime stays in its confirmed terminal across /new.
                if len(previous) == 1:
                    row = self._activate(row, self.store.get_terminal(previous[0]["terminal_id"]))
            if row["status"] == "pending" and identity["exclusive"]:
                # Count ALL host windows, including other/ungrouped projects.
                candidates = self.store._rows(
                    "SELECT * FROM terminals WHERE present=1 AND pid=? AND process_created=?",
                    (identity["host_pid"], identity["host_created"]),
                )
                if len(candidates) == 1 and candidates[0]["project_id"] == request.project_id:
                    occupied = self.store._rows(
                        "SELECT * FROM agent_hook_registrations WHERE terminal_id=? "
                        "AND status='active'",
                        (candidates[0]["terminal_id"],),
                    )
                    if not any(self._check(r)["status"] == "active" for r in occupied):
                        row = self._activate(row, candidates[0])
            result = self._public(row)
            if row["status"] == "active":
                path = (
                    Path(row["directory"])
                    / ".terminal-agent/bindings"
                    / (row["token_hash"] + ".token")
                )
                if not path.resolve().is_relative_to(Path(row["directory"]).resolve()):
                    raise Conflict("Hook 凭证目录必须位于项目内。")
                result["token"] = path.read_text(encoding="utf-8").strip()
            return result

    def confirm(self, registration_id, terminal_id):
        with self.store.transaction():
            row = self._check(self._get(registration_id))
            if row["status"] == "stale":
                raise Conflict("会话已失效，请重新启动 Agent 或触发新会话。")
            return self._public(self._activate(row, self.store.get_terminal(terminal_id)))

    def revoke(self, registration_id):
        with self.store.transaction():
            row = self._get(registration_id)
            self.store.db.execute(
                "UPDATE agent_hook_registrations SET status='stale',reason=?,updated_at=? "
                "WHERE registration_id=?",
                ("绑定已由用户解除。", now_iso(), registration_id),
            )
            return self._public(self._get(row["registration_id"]))
