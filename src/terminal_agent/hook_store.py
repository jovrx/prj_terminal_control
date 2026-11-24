"""Project/session/turn correlation for passive lifecycle events."""

import json
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .agent_discovery import AGENTS
from .hook_reporter import digest, prompt_digest
from .models import STOPPED, now_iso
from .project_hooks import atomic_write, read_hook_config, session_command
from .storage import Conflict, NotFound


class HookEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    project_id: str = Field(min_length=1, max_length=80)
    agent: Literal["codex", "claude"]
    session_id: str = Field(min_length=1, max_length=200)
    event: Literal["started", "resumed", "waiting_approval", "completed", "failed", "interrupted"]
    event_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    occurred_at: float
    cwd: str = Field(min_length=1, max_length=4096)
    native_turn: str = Field(default="", max_length=200)
    task_id: str | None = Field(default=None, max_length=80)
    turn_key: str | None = Field(default=None, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    prompt_hash: str = Field(default="", max_length=64)


class HookStore:
    def __init__(self, store):
        self.store = store
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_hook_bindings (
                token_hash TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
                directory TEXT NOT NULL, agent TEXT NOT NULL,
                terminal_id TEXT REFERENCES terminals,
                launch_id TEXT,
                session_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_hook_turns (
                task_id TEXT PRIMARY KEY REFERENCES tasks,
                token_hash TEXT NOT NULL REFERENCES agent_hook_bindings ON DELETE CASCADE,
                session_id TEXT NOT NULL, native_turn TEXT NOT NULL,
                turn_key TEXT NOT NULL, event TEXT NOT NULL, occurred_at REAL NOT NULL,
                received_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_hook_events (
                event_id TEXT PRIMARY KEY, body_hash TEXT NOT NULL,
                response TEXT NOT NULL, received_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_hook_history (
                id INTEGER PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                project_id TEXT NOT NULL, terminal_id TEXT NOT NULL,
                terminal_name TEXT NOT NULL, task_id TEXT NOT NULL,
                agent TEXT NOT NULL, session_id TEXT NOT NULL, event TEXT NOT NULL,
                occurred_at REAL NOT NULL, received_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS hook_history_terminal ON agent_hook_history(terminal_id,id);
            CREATE INDEX IF NOT EXISTS hook_history_project ON agent_hook_history(project_id,id);
        """)
        from .hook_registration import HookRegistrations

        self.registrations = HookRegistrations(self)

    def bind(self, project, agent, *, terminal_id=None, launch_id=None):
        if agent not in {"codex", "claude"} or bool(terminal_id) == bool(launch_id):
            raise ValueError("a hook must bind exactly one terminal or launch")
        token = secrets.token_urlsafe(32)
        path = Path(project["directory"]) / ".terminal-agent/bindings" / (digest(token) + ".token")
        if not path.resolve().is_relative_to(Path(project["directory"]).resolve()):
            raise OSError("project credential directory points outside project")
        atomic_write(path, token)
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO agent_hook_bindings(token_hash,project_id,directory,agent,"
                "terminal_id,launch_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    digest(token),
                    project["project_id"],
                    project["directory"],
                    agent,
                    terminal_id,
                    launch_id,
                    now_iso(),
                ),
            )
        return path

    def command(self, command, project_id, agent, *, terminal_id=None, launch_id=None):
        if not project_id or agent not in {"codex", "claude"}:
            return command
        project = self.store.get_project(project_id)
        if not read_hook_config(project)["enabled"]:
            return command
        try:
            path = self.bind(project, agent, terminal_id=terminal_id, launch_id=launch_id)
        except OSError:
            # Monitoring is optional; failing to write credentials cannot block an Agent start.
            return command
        return session_command(command, path)

    def authenticated(self, token):
        return bool(
            token
            and len(token) <= 100
            and self.store._rows(
                "SELECT 1 FROM agent_hook_bindings WHERE token_hash=?", (digest(token),)
            )
        )

    def _binding(self, token_hash):
        self.registrations.binding(token_hash)
        rows = self.store._rows(
            "SELECT * FROM agent_hook_bindings WHERE token_hash=?", (token_hash,)
        )
        if not rows:
            raise Conflict("Hook 会话不存在或已失效。")
        binding = rows[0]
        try:
            project = self.store.get_project(binding["project_id"])
            cfg = read_hook_config(project)
            terminal_id = binding["terminal_id"]
            if not terminal_id:
                launch = self.store.get_launch(binding["launch_id"])
                terminal_id = launch["terminal_id"]
            terminal = self.store.get_terminal(terminal_id)
        except NotFound as exc:
            raise Conflict("Hook 目标窗口未关联或已失效。") from exc
        if (
            not cfg["enabled"]
            or project["directory"] != binding["directory"]
            or terminal["project_id"] != binding["project_id"]
            or not terminal["present"]
        ):
            raise Conflict("Hook 项目或窗口归属已变化。")
        return binding, terminal, cfg

    def receive(self, token, event: HookEvent):
        if not -5 <= time.time() - event.occurred_at <= 120:
            raise Conflict("Hook 事件已过期。")
        token_hash = digest(token)
        body_hash = digest(token_hash + event.model_dump_json())
        with self.store.transaction():
            binding, terminal, cfg = self._binding(token_hash)
            automatic = self.registrations.binding(token_hash)
            # A reset may change session_id. Only a fully validated new started event
            # below may rebind it; other callbacks must still match the current session.
            if (
                event.project_id != binding["project_id"]
                or event.agent != binding["agent"]
                or event.event not in cfg["events"]
                or (automatic and automatic["session_id"] != event.session_id)
                or (
                    event.event != "started"
                    and binding["session_id"]
                    and binding["session_id"] != event.session_id
                )
                or Path(event.cwd).resolve() != Path(binding["directory"]).resolve()
            ):
                raise Conflict("Hook 事件与项目会话不匹配。")
            previous = self.store._rows(
                "SELECT * FROM agent_hook_events WHERE event_id=?", (event.event_id,)
            )
            if previous:
                if previous[0]["body_hash"] != body_hash:
                    raise Conflict("Hook 事件 ID 已被其他事件使用。")
                return json.loads(previous[0]["response"])
            tasks = self.store._rows(
                "SELECT * FROM tasks WHERE terminal_id=? AND reserved=1 AND status IN "
                "('SENDING','RUNNING','WAITING_APPROVAL','RECOVERING')",
                (terminal["terminal_id"],),
            )
            if automatic:
                from .recovery import CONTINUE_PROMPT

                expected = (
                    CONTINUE_PROMPT
                    if tasks and tasks[0]["status"] == "RECOVERING"
                    else tasks[0]["instruction"]
                    if tasks
                    else ""
                )
                if (
                    not tasks
                    or tasks[0]["agent"] != event.agent
                    or (event.event == "started" and event.prompt_hash != prompt_digest(expected))
                    or (event.event != "started" and event.task_id == "")
                ):
                    return self._external_event(token_hash, event, terminal, body_hash)
            if not tasks or tasks[0]["agent"] != event.agent:
                raise Conflict("Hook 没有匹配的执行中任务。")
            task = tasks[0]
            rows = self.store._rows(
                "SELECT * FROM agent_hook_turns WHERE task_id=?", (task["task_id"],)
            )
            current = rows[0] if rows else None
            if current and current["event"] == "superseded":
                raise Conflict("本任务的 Hook 回合已被手动输入替换。")
            if event.event == "started":
                dispatch = self.store._rows(
                    "SELECT at FROM history WHERE task_id=? AND status IN ('SENDING','RECOVERING') "
                    "ORDER BY id DESC LIMIT 1",
                    (task["task_id"],),
                )
                if (
                    not dispatch
                    or event.occurred_at < datetime.fromisoformat(dispatch[0]["at"]).timestamp()
                ):
                    raise Conflict("Hook 事件早于本次任务发送。")
                if event.native_turn and self.store._rows(
                    "SELECT 1 FROM agent_hook_turns WHERE token_hash=? AND session_id=? "
                    "AND native_turn=? AND task_id!=?",
                    (token_hash, event.session_id, event.native_turn, task["task_id"]),
                ):
                    raise Conflict("Hook 回合已属于其他任务。")
                from .recovery import CONTINUE_PROMPT

                expected = (
                    CONTINUE_PROMPT if task["status"] == "RECOVERING" else task["instruction"]
                )
                if event.prompt_hash != prompt_digest(expected):
                    raise Conflict("Hook 指令与当前任务不匹配。")
                if current:
                    if (
                        current["token_hash"] != token_hash
                        or current["session_id"] != event.session_id
                        or current["native_turn"] != event.native_turn
                    ):
                        raise Conflict("任务已绑定其他 Hook 回合。")
                    response = {"task_id": task["task_id"], "turn_key": current["turn_key"]}
                else:
                    response = {"task_id": task["task_id"], "turn_key": secrets.token_urlsafe(24)}
                    self.store.db.execute(
                        "INSERT INTO agent_hook_turns VALUES(?,?,?,?,?,?,?,?)",
                        (
                            task["task_id"],
                            token_hash,
                            event.session_id,
                            event.native_turn,
                            response["turn_key"],
                            event.event,
                            event.occurred_at,
                            time.time(),
                        ),
                    )
            else:
                if (
                    not current
                    or event.task_id != task["task_id"]
                    or current["token_hash"] != token_hash
                    or event.session_id != current["session_id"]
                    or event.native_turn != current["native_turn"]
                    or not secrets.compare_digest(event.turn_key or "", current["turn_key"])
                    or event.occurred_at < current["occurred_at"]
                ):
                    raise Conflict("Hook 回合不匹配或事件乱序。")
                self.store.db.execute(
                    "UPDATE agent_hook_turns SET event=?,occurred_at=?,received_at=? "
                    "WHERE task_id=?",
                    (event.event, event.occurred_at, time.time(), task["task_id"]),
                )
                response = {"task_id": task["task_id"], "turn_key": current["turn_key"]}
            self.store.db.execute(
                "UPDATE agent_hook_bindings SET session_id=? WHERE token_hash=?",
                (event.session_id, token_hash),
            )
            self._record_event(event, terminal, body_hash, response)
            self.store.audit(task["task_id"], task["terminal_id"], "agent_hook", event.event)
        return response

    def _record_event(self, event, terminal, body_hash, response):
        self.store.db.execute(
            "INSERT INTO agent_hook_events VALUES(?,?,?,?)",
            (event.event_id, body_hash, json.dumps(response), time.time()),
        )
        self.store.db.execute(
            "INSERT INTO agent_hook_history "
            "(event_id,project_id,terminal_id,terminal_name,task_id,agent,session_id,event,"
            "occurred_at,received_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                event.event_id,
                event.project_id,
                terminal["terminal_id"],
                terminal["display_name"] or terminal["title"] or terminal["terminal_id"],
                response["task_id"],
                event.agent,
                event.session_id,
                event.event,
                event.occurred_at,
                time.time(),
            ),
        )

    def _external_event(self, token_hash, event, terminal, body_hash):
        rows = self.store._rows(
            "SELECT * FROM agent_hook_external_turns WHERE token_hash=?", (token_hash,)
        )
        current = rows[0] if rows else None
        if event.event == "started":
            if current and event.occurred_at < current["occurred_at"]:
                raise Conflict("Hook 外部会话事件乱序。")
            # Manual input replaced this process's managed turn. A delayed Stop from
            # that turn must never complete the controller's reserved task.
            self.store.db.execute(
                "UPDATE agent_hook_turns SET event='superseded',received_at=0 WHERE token_hash=? "
                "AND task_id IN (SELECT task_id FROM tasks WHERE reserved=1)",
                (token_hash,),
            )
            response = {"task_id": "", "turn_key": secrets.token_urlsafe(24)}
            self.store.db.execute(
                "INSERT INTO agent_hook_external_turns VALUES(?,?,?,?,?) "
                "ON CONFLICT(token_hash) DO UPDATE SET session_id=excluded.session_id,"
                "native_turn=excluded.native_turn,turn_key=excluded.turn_key,"
                "occurred_at=excluded.occurred_at",
                (
                    token_hash,
                    event.session_id,
                    event.native_turn,
                    response["turn_key"],
                    event.occurred_at,
                ),
            )
        else:
            if (
                not current
                or event.task_id != ""
                or event.session_id != current["session_id"]
                or event.native_turn != current["native_turn"]
                or not secrets.compare_digest(event.turn_key or "", current["turn_key"])
                or event.occurred_at < current["occurred_at"]
            ):
                raise Conflict("Hook 外部会话回合不匹配或事件乱序。")
            response = {"task_id": "", "turn_key": current["turn_key"]}
            self.store.db.execute(
                "UPDATE agent_hook_external_turns SET occurred_at=? WHERE token_hash=?",
                (event.occurred_at, token_hash),
            )
        self._record_event(event, terminal, body_hash, response)
        return response

    def history(
        self, *, terminal_id=None, project_id=None, before=None, limit=50, exclude_resumed=False,
    ):
        clauses, values = [], []
        for field, value in (("terminal_id", terminal_id), ("project_id", project_id)):
            if value is not None:
                clauses.append(f"{field}=?")
                values.append(value)
        if before is not None:
            clauses.append("id<?")
            values.append(before)
        if exclude_resumed:
            clauses.append("event != 'resumed'")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return self.store._rows(
            "SELECT * FROM agent_hook_history" + where + " ORDER BY id DESC LIMIT ?",
            (*values, limit),
        )

    def turn(self, task_id):
        rows = self.store._rows("SELECT * FROM agent_hook_turns WHERE task_id=?", (task_id,))
        if not rows:
            return None
        turn = rows[0]
        if turn["event"] == "superseded":
            return None
        try:
            _, _, cfg = self._binding(turn["token_hash"])
        except Conflict:
            return None
        turn["fresh"] = time.time() - turn["received_at"] <= cfg["fallback_seconds"]
        return turn

    def project_status(self, project_id):
        project = self.store.get_project(project_id)
        terminals = [
            t
            for t in self.store.list_terminals(include_closed=True)
            if t["project_id"] == project_id
        ]
        counts = dict.fromkeys(
            [
                "ready",
                "running",
                "waiting_approval",
                "waiting_recovery",
                "recovering",
                "completed",
                "failed",
                "unknown",
                "offline",
            ],
            0,
        )
        for terminal in terminals:
            state = "unknown"
            tasks = self.store._rows(
                "SELECT * FROM tasks WHERE terminal_id=? ORDER BY created_at DESC LIMIT 1",
                (terminal["terminal_id"],),
            )
            task = tasks[0] if tasks else None
            if not terminal["present"]:
                state = "offline"
            elif task and task["status"] in {"WAITING_RECOVERY", "RECOVERING"}:
                state = task["status"].lower()
            elif (
                task and task["reserved"] and task["status"] in {"NEEDS_MANUAL_CHECK", "CANCELLED"}
            ):
                state = "unknown"
            elif task and task["reserved"] and task["status"] not in STOPPED:
                turn = self.turn(task["task_id"])
                if turn and turn["fresh"]:
                    state = (
                        "waiting_approval"
                        if turn["event"] == "waiting_approval"
                        else "failed"
                        if turn["event"] in {"failed", "interrupted"}
                        else "running"
                    )
                else:
                    state = (
                        "waiting_approval" if task["status"] == "WAITING_APPROVAL" else "running"
                    )
            elif terminal["screen_state"] in {"busy", "approval", "error"}:
                state = {"busy": "running", "approval": "waiting_approval", "error": "failed"}[
                    terminal["screen_state"]
                ]
            elif task and task["status"] == "COMPLETED":
                state = "completed"
            elif task and task["status"] in {"FAILED", "TIMEOUT"}:
                state = "failed"
            elif terminal["screen_state"] == "ready" and terminal["agent"] in AGENTS:
                state = "ready"
            terminal["execution_state"] = state
            counts[state] += 1
        return {
            "project_id": project_id,
            "hook": read_hook_config(project),
            "counts": counts,
            "terminals": terminals,
        }
