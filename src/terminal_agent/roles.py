"""Reusable local role templates. Resolve only at submission; queued text is immutable."""

import uuid

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .command_catalog import input_kind
from .models import TaskRequest
from .storage import Conflict, NotFound


class Role(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=40)
    scope: str = Field(min_length=1, max_length=120)
    responsibilities: str = Field(min_length=1, max_length=120)
    prompt: str = Field(min_length=1, max_length=300)

    @field_validator("name", "scope", "responsibilities", "prompt")
    @classmethod
    def check_text(cls, value):
        return TaskRequest.safe_text(value).strip()


class RoleUpdate(Role):
    revision: int = Field(ge=1)


class RoleRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_id: str = Field(pattern=r"^role-[a-f0-9]{12}$")
    revision: int = Field(ge=1)


class WebTask(TaskRequest):
    role: RoleRef | None = None


def initialize(store):
    store.db.execute("""CREATE TABLE IF NOT EXISTS agent_roles (
        role_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE, scope TEXT NOT NULL,
        responsibilities TEXT NOT NULL, prompt TEXT NOT NULL
    )""")


def present(row):
    return {
        **row,
        "prefix": (
            f"【角色：{row['name']}】\n职责：{row['responsibilities']}\n范围：{row['scope']}\n"
            f"提示：{row['prompt']}\n\n任务："
        ),
    }


def get(store, role_id, revision=None):
    rows = store._rows("SELECT * FROM agent_roles WHERE role_id=?", (role_id,))
    if not rows:
        raise NotFound("角色已删除或不存在，请重新选择。")
    if revision is not None and rows[0]["revision"] != revision:
        raise Conflict("角色已更新，请刷新后重新确认。")
    return present(rows[0])


def prefix(store, ref):
    return get(store, ref.role_id, ref.revision)["prefix"] if ref else ""


def submit(store, body):
    with store.transaction():
        if body.role and input_kind(body.agent, body.instruction) == "command":
            raise ValueError("原生命令不能使用角色模板。")
        instruction = prefix(store, body.role) + body.instruction
        if len(instruction) > 1000:
            raise ValueError("角色和任务合计不能超过 1000 字符。")
        task = TaskRequest(
            **body.model_dump(exclude={"role", "instruction"}), instruction=instruction
        )
        return store.create_task(task, pool_id=task.pool_id)[0]


def router(store, protected):
    api = APIRouter(prefix="/api/agent-roles", dependencies=protected)

    @api.get("")
    def roles():
        return [present(row) for row in store._rows("SELECT * FROM agent_roles ORDER BY name")]

    def unique(name, role_id):
        if store._rows("SELECT 1 FROM agent_roles WHERE name=? AND role_id!=?", (name, role_id)):
            raise Conflict("角色名称已存在。")

    @api.post("", status_code=201)
    def create(body: Role):
        with store.transaction():
            role_id = "role-" + uuid.uuid4().hex[:12]
            unique(body.name, role_id)
            store.db.execute(
                "INSERT INTO agent_roles VALUES(?,1,?,?,?,?)",
                (role_id, body.name, body.scope, body.responsibilities, body.prompt),
            )
            return get(store, role_id)

    @api.put("/{role_id}")
    def update(role_id: str, body: RoleUpdate):
        with store.transaction():
            get(store, role_id, body.revision)
            unique(body.name, role_id)
            store.db.execute(
                "UPDATE agent_roles SET name=?,scope=?,responsibilities=?,prompt=?,"
                "revision=revision+1 WHERE role_id=?",
                (body.name, body.scope, body.responsibilities, body.prompt, role_id),
            )
            return get(store, role_id)

    @api.delete("/{role_id}")
    def delete(role_id: str, revision: int = Query(ge=1)):
        with store.transaction():
            old = get(store, role_id, revision)
            store.db.execute("DELETE FROM agent_roles WHERE role_id=?", (role_id,))
            return old

    return api
