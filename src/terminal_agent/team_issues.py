"""Normalized issue inbox. Only reviewed text can become a one-step development run."""

import hmac
import os
import uuid
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .models import now_iso
from .storage import Conflict, NotFound


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS team_issues (
            issue_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
            member_id TEXT NOT NULL, provider TEXT NOT NULL, external_id TEXT NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL, created_at TEXT NOT NULL,
            decision TEXT NOT NULL DEFAULT 'PENDING', run_id TEXT,
            UNIQUE(member_id,provider,external_id)
        );
        CREATE INDEX IF NOT EXISTS team_inbox ON team_issues(project_id,decision);
    """)


class Issue(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: Literal["github", "gitlab", "feishu", "webhook"]
    external_id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(max_length=5000, default="")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Literal["codex", "claude", "deepseek"]
    title: str = Field(min_length=1, max_length=100)
    instruction: str = Field(min_length=1, max_length=900)


def status(store, member, key):
    rows = store._rows(
        """
        SELECT i.issue_id,i.provider,i.external_id,i.run_id,s.task_id,a.verdict,
               COALESCE(r.status,CASE WHEN i.run_id IS NULL THEN i.decision ELSE 'UNKNOWN' END)
                   AS status,
               c.status AS check_status
        FROM team_issues i LEFT JOIN autonomous_runs r ON r.run_id=i.run_id
        LEFT JOIN autonomous_steps s ON s.run_id=r.run_id AND s.step_no=0
        LEFT JOIN version_attempts a ON a.task_id=s.task_id
        LEFT JOIN version_checks c ON c.task_id=s.task_id
        WHERE i.project_id=? AND i.issue_id=? AND (?='admin' OR i.member_id=?)
    """,
        (member["project_id"], key, member["role"], member["member_id"]),
    )
    if not rows:
        raise NotFound("需求不存在。")
    row = rows[0]
    return row | {"independent": row["check_status"] in ("PASS", "FAIL")}


class Repository(BaseModel):
    full_name: str


class GitHubIssue(BaseModel):
    number: int = Field(strict=True, gt=0)
    title: str
    body: str | None = None


class GitHubEvent(BaseModel):
    action: str
    repository: Repository
    issue: GitHubIssue


async def github_issue(request, secret, repo):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 262144:
            raise HTTPException(413, "Webhook payload too large")
        body.extend(chunk)
    signature = request.headers.get("X-Hub-Signature-256", "").encode()
    expected = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    if not hmac.compare_digest(signature, expected.encode()):
        raise HTTPException(403, "Invalid webhook signature")
    if request.headers.get("X-GitHub-Event") != "issues":
        return None
    try:
        event = GitHubEvent.model_validate_json(body)
        if event.repository.full_name.casefold() != repo.casefold():
            raise HTTPException(403, "Unexpected repository")
        if event.action != "opened":
            return None
        return Issue(
            provider="github",
            external_id=f"{repo}#{event.issue.number}",
            title=event.issue.title,
            description=event.issue.body or "",
        )
    except ValidationError as exc:
        raise HTTPException(422, "Invalid issue or text exceeds inbox limits") from exc


def routes(api, manager, identity_type, scope, audit, digest):
    store = manager.store

    @api.post("/issues")
    def receive(body: Issue, identity: identity_type):
        with scope(identity, "receive", ("integration",)) as member:
            pid, actor = member["project_id"], member["member_id"]
            existing = store._rows(
                "SELECT * FROM team_issues WHERE member_id=? AND provider=? AND external_id=?",
                (actor, body.provider, body.external_id),
            )
            if existing:
                row = existing[0]
                if row["title"] != body.title or row["description"] != body.description:
                    raise Conflict("外部编号已使用，内容变更请提交新编号。")
                return status(store, member, row["issue_id"])
            key = uuid.uuid4().hex
            store.db.execute(
                "INSERT INTO team_issues(issue_id,project_id,member_id,provider,"
                "external_id,title,description,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    key,
                    pid,
                    actor,
                    body.provider,
                    body.external_id,
                    body.title,
                    body.description,
                    now_iso(),
                ),
            )
            audit(store, actor, "receive", pid, key)
            return status(store, member, key)

    @api.post("/github")
    async def github(request: Request):
        secret = os.environ.get("TERMLOOPER_GITHUB_SECRET")
        repo = os.environ.get("TERMLOOPER_GITHUB_REPO")
        token = os.environ.get("TERMLOOPER_GITHUB_TOKEN")
        if not (manager.settings.api_token and secret and repo and token) or token == secret:
            raise HTTPException(503, "GitHub intake not configured")
        issue = await github_issue(request, secret, repo)
        if issue is None:
            return {"ignored": True}
        await run_in_threadpool(receive, issue, (digest(token), None))
        return {"received": True}

    @api.get("/issues")
    def inbox(identity: identity_type):
        with scope(identity, "inbox", ("admin",)) as member:
            return store._rows(
                "SELECT * FROM team_issues WHERE project_id=? AND decision='PENDING' "
                "ORDER BY rowid LIMIT 100",
                (member["project_id"],),
            )

    @api.get("/issues/lookup")
    def lookup(provider: str, external_id: str, identity: identity_type):
        with scope(identity, "lookup", ("integration",)) as member:
            rows = store._rows(
                "SELECT issue_id FROM team_issues WHERE member_id=? "
                "AND provider=? AND external_id=?",
                (member["member_id"], provider, external_id),
            )
            if not rows:
                raise NotFound("需求不存在。")
            return status(store, member, rows[0]["issue_id"])

    @api.get("/issues/{issue_id}")
    def poll(issue_id: str, identity: identity_type):
        with scope(identity, "poll", ("admin", "integration")) as member:
            return status(store, member, issue_id)

    def decide(member, key, decision, run_id=None):
        pid = member["project_id"]
        if not store.db.execute(
            "UPDATE team_issues SET decision=?,run_id=? WHERE project_id=? "
            "AND issue_id=? AND decision='PENDING'",
            (decision, run_id, pid, key),
        ).rowcount:
            raise Conflict("需求已处理或不存在。")
        audit(store, "admin", decision, pid, key)
        return status(store, member, key)

    @api.post("/issues/{issue_id}/reject")
    def reject(issue_id: str, identity: identity_type):
        with scope(identity, "reject", ("admin",)) as member:
            return decide(member, issue_id, "REJECTED")

    @api.post("/issues/{issue_id}/approve")
    def approve(issue_id: str, body: Decision, identity: identity_type):
        with scope(identity, "approve", ("admin",)) as member:
            if status(store, member, issue_id)["status"] != "PENDING":
                raise Conflict("需求已处理。")
            terminal = store.get_terminal(body.terminal_id)
            if (
                terminal["agent"] != body.agent
                or not terminal["present"]
                or not terminal["visible"]
                or terminal["screen_state"] != "ready"
            ):
                raise Conflict("终端状态已变化，请刷新。")
            try:
                run = manager.autonomous.create(
                    member["project_id"],
                    body.terminal_id,
                    body.agent,
                    [{"title": body.title, "instruction": body.instruction}],
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return decide(member, issue_id, "APPROVED", run["run_id"])
