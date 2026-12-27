"""Explicitly published knowledge; never execute stored text or inject it by default."""

import uuid

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import TaskRequest, now_iso
from .storage import Conflict


def initialize(store):
    store.db.execute("""CREATE TABLE IF NOT EXISTS team_knowledge (
        note_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
        title TEXT NOT NULL, source TEXT NOT NULL, content TEXT NOT NULL,
        revision INTEGER NOT NULL, updated_at TEXT NOT NULL
    )""")


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=80)
    source: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("title", "source", "content")
    @classmethod
    def validate_text(cls, value):
        return TaskRequest.safe_text(value)


class Edit(Note):
    revision: int = Field(ge=1)


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note_id: str = Field(pattern="^[a-f0-9]{32}$")
    revision: int = Field(ge=1)


def attach(store, pid, instruction, ref):
    if not ref:
        return instruction
    rows = store._rows(
        "SELECT * FROM team_knowledge WHERE project_id=? AND note_id=? AND revision=?",
        (pid, ref.note_id, ref.revision),
    )
    if not rows:
        raise Conflict("知识已更新或不可用，请重新选择。")
    note = rows[0]
    text = (
        f"【项目知识：{note['title']} · v{ref.revision} · {note['source']}】\n"
        f"{note['content']}\n\n任务：{instruction}"
    )
    if len(text) > 1000:
        raise HTTPException(422, "知识与任务合计不得超过 1000 字符。")
    return text


def routes(api, store, identity_type, scope, audit):
    @api.get("/knowledge")
    def knowledge(identity: identity_type):
        with scope(identity) as member:
            return store._rows(
                "SELECT * FROM team_knowledge WHERE project_id=? "
                "ORDER BY updated_at DESC,rowid DESC",
                (member["project_id"],),
            )

    @api.post("/knowledge", status_code=201)
    def publish(body: Note, identity: identity_type):
        with scope(identity, "publish", ("admin",)) as member:
            pid, key = member["project_id"], uuid.uuid4().hex
            row = store.db.execute(
                "INSERT INTO team_knowledge VALUES(?,?,?,?,?,1,?) RETURNING *",
                (key, pid, body.title, body.source, body.content, now_iso()),
            ).fetchone()
            audit(store, "admin", "publish", pid, key)
            return dict(row)

    @api.put("/knowledge/{note_id}")
    def edit(note_id: str, body: Edit, identity: identity_type):
        with scope(identity, "edit", ("admin",)) as member:
            pid = member["project_id"]
            row = store.db.execute(
                "UPDATE team_knowledge SET title=?,source=?,content=?,"
                "revision=revision+1,updated_at=? WHERE project_id=? "
                "AND note_id=? AND revision=? RETURNING *",
                (body.title, body.source, body.content, now_iso(), pid, note_id, body.revision),
            ).fetchone()
            if not row:
                raise Conflict("知识已变化，请刷新。")
            audit(store, "admin", "edit", pid, note_id)
            return dict(row)

    @api.delete("/knowledge/{note_id}")
    def remove(note_id: str, identity: identity_type, revision: int = Query(ge=1)):
        with scope(identity, "remove", ("admin",)) as member:
            pid = member["project_id"]
            if not store.db.execute(
                "DELETE FROM team_knowledge WHERE project_id=? AND note_id=? AND revision=?",
                (pid, note_id, revision),
            ).rowcount:
                raise Conflict("知识已变化，请刷新。")
            audit(store, "admin", "remove", pid, note_id)
            return {"deleted": True}
