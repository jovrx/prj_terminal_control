"""Local project grants. Member credentials never authorize management endpoints."""

import hashlib
import hmac
import secrets
import uuid
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import team_issues, team_knowledge
from .models import TaskRequest, now_iso
from .storage import Conflict, NotFound
from .team_metrics import metrics


def initialize(store):
    team_issues.initialize(store)
    team_knowledge.initialize(store)
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS team_members (
            member_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
            token_hash TEXT UNIQUE, project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
            machine_id TEXT NOT NULL, directory_key TEXT NOT NULL,
            terminal_id TEXT, agent TEXT, stamp TEXT,
            app_id TEXT, user_id TEXT, chat_id TEXT, created_at TEXT NOT NULL, revoked_at TEXT
        );
        CREATE TABLE IF NOT EXISTS team_tasks (
            task_id TEXT PRIMARY KEY REFERENCES tasks ON DELETE CASCADE, member_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS team_audit (
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL,
            action TEXT NOT NULL, project_id TEXT NOT NULL,
            target TEXT NOT NULL, result TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS team_activity ON team_audit(project_id,id);
    """)


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=50)
    role: Literal["developer", "observer", "integration"]
    project_id: str = Field(min_length=1, max_length=80)
    terminal_id: str | None = Field(None, min_length=1, max_length=80)
    app_id: str | None = Field(None, min_length=1, max_length=128)
    user_id: str | None = Field(None, min_length=1, max_length=128)


class Dispatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    knowledge: team_knowledge.Reference | None = None
    instruction: str = Field(min_length=1, max_length=1000)

    @field_validator("instruction")
    @classmethod
    def task_only(cls, value):
        text = TaskRequest.safe_text(value).strip()
        if text.startswith("/") or "\n" in text or "\r" in text or "\t" in text:
            raise ValueError("团队任务仅支持单行正文，不接受终端命令。")
        return text


def audit(store, actor, action, pid, target, result="ok"):
    store.db.execute(
        "INSERT INTO team_audit(at,actor,action,project_id,target,result) VALUES(?,?,?,?,?,?)",
        (now_iso(), actor, action, pid, target, result),
    )


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def active(store, member):
    if member["revoked_at"] or member["machine_id"] != store.machine_id:
        return False
    project = store.get_project(member["project_id"])
    if any(member[k] != project[k] for k in ("machine_id", "directory_key")):
        return False
    return not member["app_id"] or store.feishu_bound(
        member["app_id"], member["user_id"], member["chat_id"]
    )


def target_matches(store, member):
    tid = member["terminal_id"]
    return bool(member["stamp"] and store.automation_targets(tid).get(tid) == member["stamp"])


def can_send(store, task):
    rows = store._rows(
        "SELECT m.* FROM team_tasks t JOIN team_members m USING(member_id) WHERE task_id=?",
        (task["task_id"],),
    )
    if not rows:
        return False
    member = rows[0]
    return (
        member["role"] == "developer"
        and member["terminal_id"] == task["terminal_id"]
        and member["agent"] == task["agent"]
        and active(store, member)
        and target_matches(store, member)
    )


def issue(store, data):
    project = store.get_project(data.project_id)
    if project["machine_id"] != store.machine_id:
        raise Conflict("只能授权本机项目。")
    if bool(data.terminal_id) != (data.role == "developer"):
        raise Conflict("开发者必须指定终端，其他角色不能指定终端。")
    agent = stamp = chat = None
    if data.terminal_id:
        terminal = store.get_terminal(data.terminal_id)
        agent = terminal["agent"]
        stamp = store.automation_targets().get(data.terminal_id)
        if (
            not stamp
            or terminal["project_id"] != data.project_id
            or agent not in ("codex", "claude", "deepseek")
        ):
            raise Conflict("请选择本项目可识别的 Agent 终端。")
    if data.app_id or data.user_id:
        chat = store.feishu_private_chat(data.app_id, data.user_id)
        if not chat:
            raise Conflict("请核对已绑定的飞书应用和用户。")
    mid, token = uuid.uuid4().hex, "tlm_" + secrets.token_urlsafe(32)
    store.db.execute(
        "INSERT INTO team_members(member_id,name,role,token_hash,project_id,machine_id,"
        "directory_key,terminal_id,agent,stamp,app_id,user_id,chat_id,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid,
            data.name,
            data.role,
            digest(token),
            data.project_id,
            store.machine_id,
            project["directory_key"],
            data.terminal_id,
            agent,
            stamp,
            data.app_id,
            data.user_id,
            chat,
            now_iso(),
        ),
    )
    audit(store, "admin", "grant", data.project_id, mid)
    return {"member_id": mid, "token": token}


def enqueue(store, member, instruction):
    if not target_matches(store, member):
        raise Conflict("授权终端或工作区已变化。")
    terminal = store.get_terminal(member["terminal_id"])
    if (
        not terminal["present"]
        or not terminal["visible"]
        or terminal["agent"] != member["agent"]
        or terminal["screen_state"] != "ready"
    ):
        raise Conflict("授权终端未就绪。")
    task, _ = store.create_task(
        TaskRequest(
            agent=member["agent"],
            terminal_id=member["terminal_id"],
            instruction=instruction,
        ),
        source="team",
    )
    store.db.execute("INSERT INTO team_tasks VALUES(?,?)", (task["task_id"], member["member_id"]))
    return {"task_id": task["task_id"], "status": task["status"]}


def router(manager, protected):
    store = manager.store
    bearer = HTTPBearer(auto_error=False)

    def private(response: Response):
        response.headers["Cache-Control"] = "private, no-store"

    api = APIRouter(prefix="/api/team", dependencies=[Depends(private)])

    @api.post("/members", dependencies=protected, status_code=201)
    def create(data: Grant):
        with store.transaction():
            return issue(store, data)

    @api.get("/members", dependencies=protected)
    def members():
        return store._rows(
            "SELECT member_id,name,role,project_id,terminal_id,agent,app_id,user_id,created_at,"
            "revoked_at FROM team_members ORDER BY rowid DESC"
        )

    @api.delete("/members/{member_id}", dependencies=protected)
    def revoke(member_id: str):
        with manager.lock, store.transaction():
            row = store.db.execute(
                "UPDATE team_members SET revoked_at=?,token_hash=NULL "
                "WHERE member_id=? AND revoked_at IS NULL RETURNING project_id",
                (now_iso(), member_id),
            ).fetchone()
            if not row:
                raise NotFound("授权不存在或已撤销。")
            audit(store, "admin", "revoke", row["project_id"], member_id)
            return {"revoked": True}

    @api.get("/audit", dependencies=protected)
    def events(project_id: str = "", before: int = 0, limit: int = Query(100, ge=1, le=500)):
        return store._rows(
            "SELECT * FROM team_audit WHERE (?='' OR project_id=?) AND (?=0 OR id<?) "
            "ORDER BY id DESC LIMIT ?",
            (project_id, project_id, before, before, limit),
        )

    def auth(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if not manager.settings.api_token:
            raise HTTPException(503, "请先启用管理 API。")
        if not credentials:
            raise HTTPException(401, "Bearer token required")
        token = credentials.credentials
        if hmac.compare_digest(token.encode(), manager.settings.api_token.encode()):
            return ("admin", request.query_params.get("project_id"))
        return (digest(token), request.query_params.get("project_id"))

    Identity = Annotated[tuple[str, str | None], Depends(auth)]

    @contextmanager
    def scope(identity, action="", roles=("admin", "developer", "observer")):
        key, requested = identity
        with store.transaction():
            if key == "admin":
                project = store.get_project(requested)
                if project["machine_id"] != store.machine_id:
                    raise Conflict("请选择本机项目。")
                member = dict(
                    member_id="admin",
                    project_id=requested,
                    name="管理员",
                    role="admin",
                    terminal_id=None,
                    agent=None,
                )
            else:
                rows = store._rows("SELECT * FROM team_members WHERE token_hash=?", (key,))
                if not rows or not active(store, rows[0]):
                    raise HTTPException(401, "授权已失效。")
                member = rows[0]
            pid = member["project_id"]
            if (requested and requested != pid) or (roles and member["role"] not in roles):
                audit(store, member["member_id"], action or "read", pid, pid, "denied")
                failure = HTTPException(403, "无此操作权限。")
            else:
                # Roll back a failed mutation but commit its audit outcome. Never log payloads.
                try:
                    with store.transaction():
                        yield member
                    return
                except (Conflict, NotFound, HTTPException) as exc:
                    if not action:
                        raise
                    audit(store, member["member_id"], action, pid, pid, "failed")
                    failure = exc
        raise failure

    @api.get("/me")
    def me(identity: Identity):
        if identity == ("admin", None):
            return {"role": "admin"}
        with scope(identity) as member:
            project = store.get_project(member["project_id"])
            return {
                **{
                    k: member[k]
                    for k in ("member_id", "name", "role", "project_id", "terminal_id", "agent")
                },
                "project_name": project["name"],
                "machine_id": store.machine_id,
            }

    @api.get("/tasks")
    def tasks(identity: Identity):
        with scope(identity) as member:
            return store._rows(
                "SELECT task_id,agent,status,created_at,completed_at FROM tasks "
                "WHERE task_project_id=? ORDER BY rowid DESC LIMIT 50",
                (member["project_id"],),
            )

    @api.post("/tasks", status_code=201)
    def dispatch(body: Dispatch, identity: Identity):
        with scope(identity, "dispatch", ("developer",)) as member:
            text = team_knowledge.attach(
                store, member["project_id"], body.instruction, body.knowledge
            )
            task = enqueue(store, member, text)
            audit(store, member["member_id"], "dispatch", member["project_id"], task["task_id"])
            return task

    @api.get("/metrics")
    def project_metrics(identity: Identity):
        with scope(identity) as member:
            return metrics(store, member["project_id"])

    team_knowledge.routes(api, store, Identity, scope, audit)
    team_issues.routes(api, manager, Identity, scope, audit, digest)
    return api
