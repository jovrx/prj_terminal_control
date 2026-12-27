import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows

ADMIN = {"Authorization": "Bearer root-test"}
TEAM = "/api/team"


@pytest.fixture
def team(tmp_path):
    settings = Settings(database_path=str(tmp_path / "team.db"), api_token="root-test")
    store = Store(settings.database_path)
    manager = Manager(settings, store, FakeWindows())
    tid = manager.rescan()[0]["terminal_id"]
    pid = store.create_project("Demo", str(tmp_path), str(tmp_path))["project_id"]
    store.assign_project(tid, pid)
    with TestClient(create_app(settings, store=store, manager=manager, background=False)) as api:
        yield api, store, manager, pid, tid
    store.close()


def grant(team, role="developer", **extra):
    api, _, _, pid, tid = team
    data = dict(name="Lin", role=role, project_id=pid)
    if role == "developer":
        data["terminal_id"] = tid
    response = api.post(TEAM + "/members", headers=ADMIN, json=data | extra)
    assert response.status_code == 201, response.text
    member = response.json()
    return member["member_id"], {"Authorization": "Bearer " + member["token"]}


def test_team_roles_scope_audit_and_revocation(team):
    api, store, manager, pid, tid = team
    mid, dev = grant(team)
    _, reader = grant(team, "observer")
    for path in ("/api/settings", "/api/tasks", TEAM + "/members", TEAM + "/audit"):
        assert api.get(path, headers=dev).status_code == 401
    assert api.get(TEAM + "/me").status_code == 401
    assert api.get(TEAM + "/me", headers=ADMIN).json()["role"] == "admin"
    assert api.get(TEAM + "/me", headers=reader).json()["terminal_id"] is None
    assert api.get(TEAM + "/me", headers=dev).json()["project_id"] == pid
    secret = dev["Authorization"].split()[1]
    assert secret not in api.get(TEAM + "/members", headers=ADMIN).text
    assert secret not in str(store._rows("SELECT * FROM team_members"))
    path = TEAM + "/tasks"
    body = {"instruction": "private instruction"}
    assert api.post(path, headers=reader, json=body).status_code == 403
    assert api.post(path, headers=dev, json=body | {"terminal_id": tid}).status_code == 422
    assert api.post(path, headers=dev, json={"instruction": "/resume"}).status_code == 422
    sent = api.post(path, headers=dev, json=body)
    assert sent.status_code == 201, sent.text
    task_id = sent.json()["task_id"]
    assert store.get_task(task_id)["task_project_id"] == pid
    assert "private instruction" not in api.get(path, headers=reader).text
    audit = api.get(TEAM + "/audit", headers=ADMIN)
    assert secret not in audit.text and "private instruction" not in audit.text
    assert any(item["result"] == "denied" for item in audit.json())
    assert any(item["actor"] == mid and item["target"] == task_id for item in audit.json())
    assert api.delete(TEAM + "/members/" + mid, headers=ADMIN).is_success
    assert api.get(TEAM + "/me", headers=dev).status_code == 401
    manager.tick()
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"
    assert not manager.backend.sent


def test_team_rejects_rebound_terminal_and_lost_feishu_binding(team):
    api, store, _, pid, tid = team
    store.bind_feishu("app", "ou", "chat")
    _, dev = grant(team, app_id="app", user_id="ou")
    other = store.create_project("Other", "other", "other")["project_id"]
    store.assign_project(tid, other)
    response = api.post(TEAM + "/tasks", headers=dev, json={"instruction": "task"})
    assert response.status_code == 409
    assert not store.list_tasks()
    store.assign_project(tid, pid)
    store.db.execute("DELETE FROM feishu_bindings")
    assert api.get(TEAM + "/me", headers=dev).status_code == 401


def test_team_metrics_distinguish_completion_and_checks(team):
    api, store, _, pid, tid = team
    _, reader = grant(team, "observer")
    url = TEAM + "/metrics"
    empty = api.get(url, headers=reader).json()
    assert empty["completion_rate"] is None and empty["independent_rate"] is None
    assert empty["tokens"] is None and empty["cost"] is None
    other = store.create_project("Other", "other", "other")["project_id"]
    assert api.get(url + "?project_id=" + other, headers=reader).status_code == 403
    db = store.db
    at = "2026-12-27T01:00:00+00:00"
    db.execute(
        "INSERT INTO autonomous_runs(run_id,project_id,terminal_id,agent,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        ("r", pid, tid, "codex", "COMPLETED", at, at),
    )
    for i, status in enumerate(("COMPLETED", "COMPLETED", "COMPLETED", "FAILED", "RUNNING")):
        db.execute(
            "INSERT INTO tasks(task_id,terminal_id,task_project_id,agent,instruction,"
            "status,reserved,created_at,updated_at,duration_seconds,time_basis) "
            "VALUES(?,?,?,'codex','private',?,0,?,?,5,'observed_running')",
            (str(i), tid, pid, status, at, at),
        )
    for i, verdict in enumerate(("FAIL", "PASS", "PASS")):
        db.execute(
            "INSERT INTO version_attempts VALUES(?,?,?,?,?,?)",
            (str(i), "r", i // 2, verdict, "", "2026-12-27T01:01:00+00:00"),
        )
        if i < 2:
            db.execute(
                "INSERT INTO version_checks(task_id,policy,status,updated_at) VALUES(?,?,?,?)",
                (str(i), "p", verdict, at),
            )
    data = api.get(url, headers=reader).json()
    assert data["completion_rate"] == 0.75 and data["finished_tasks"] == 4
    assert data["independent_rate"] == 0.5 and data["independent_attempts"] == 2
    assert data["first_pass_rate"] == 0.5 and data["avg_repairs"] == 0.5
    assert data["observed_seconds"] == 20 and data["avg_delivery_seconds"] == 60
    assert data == api.get(url + "?project_id=" + pid, headers=ADMIN).json()


def test_knowledge_is_project_scoped_and_pinned_on_dispatch(team):
    api, store, _, pid, _ = team
    _, dev = grant(team)
    _, reader = grant(team, "observer")
    url = TEAM + "/knowledge"
    owner = url + "?project_id=" + pid
    body = {"title": "Checks", "content": "use pytest", "source": "README"}
    assert api.post(url, headers=dev, json=body).status_code == 403
    created = api.post(owner, headers=ADMIN, json=body)
    assert created.status_code == 201, created.text
    note = created.json()
    assert note["revision"] == 1 and note["updated_at"]
    assert api.get(url, headers=reader).json() == [note]
    other = store.create_project("Other", "other", "other")["project_id"]
    assert not api.get(url + "?project_id=" + other, headers=ADMIN).json()
    ref = {"note_id": note["note_id"], "revision": 1}
    change = url + "/" + ref["note_id"] + "?project_id=" + pid
    updated = body | {"content": "run ruff", "revision": 1}
    assert api.put(change, headers=ADMIN, json=updated).is_success
    assert api.put(change, headers=ADMIN, json=updated).status_code == 409
    task = {"instruction": "check", "knowledge": ref}
    assert api.post(TEAM + "/tasks", headers=dev, json=task).status_code == 409
    ref["revision"] = 2
    sent = api.post(TEAM + "/tasks", headers=dev, json=task)
    assert sent.is_success, sent.text
    assert api.delete(change + "&revision=2", headers=ADMIN).is_success
    assert not api.get(url, headers=reader).json()
    text = store.get_task(sent.json()["task_id"])["instruction"]
    assert "run ruff" in text and "README" in text and "use pytest" not in text


def test_issue_intake_approval_result_and_replay(team):
    api, store, manager, pid, tid = team
    _, bot = grant(team, "integration")
    _, other = grant(team, "integration")
    _, dev = grant(team)
    url = TEAM + "/issues"
    for path in ("/tasks", "/knowledge", "/metrics", "/issues"):
        assert api.get(TEAM + path, headers=bot).status_code == 403
    body = dict(provider="github", external_id="org/demo#3", title="Fix", description="untrusted")
    assert api.post(url, headers=dev, json=body).status_code == 403
    result = api.post(url, headers=bot, json=body)
    assert result.is_success, result.text
    item = result.json()
    assert item["status"] == "PENDING" and not store.list_tasks()
    assert api.post(url, headers=bot, json=body).json() == item
    assert api.post(url, headers=bot, json=body | {"title": "changed"}).status_code == 409
    path = url + "/" + item["issue_id"]
    assert api.get(path, headers=other).status_code == 404
    assert (
        api.get(url + "?project_id=" + pid, headers=ADMIN).json()[0]["description"] == "untrusted"
    )
    approve = path + "/approve?project_id=" + pid
    decision = dict(terminal_id=tid, agent="codex", title="Reviewed", instruction="safe task")
    assert api.post(approve, headers=bot, json=decision).status_code == 403
    accepted = api.post(approve, headers=ADMIN, json=decision)
    assert accepted.is_success, accepted.text
    assert api.post(approve, headers=ADMIN, json=decision).status_code == 409
    task_id = accepted.json()["task_id"]
    assert "untrusted" not in store.get_task(task_id)["instruction"]
    assert "safe task" in store.get_task(task_id)["instruction"]
    store.db.execute(
        "UPDATE tasks SET status='COMPLETED',reserved=0,completed_at=updated_at,"
        "result_summary=? WHERE task_id=?",
        ("private result\nTERMLOOPER: PASS", task_id),
    )
    manager.autonomous.reconcile()
    status = api.get(path, headers=bot)
    assert "private" not in status.text
    assert status.json()["status"] == "COMPLETED"
    assert status.json()["verdict"] == "PASS" and not status.json()["independent"]
    assert api.post(url, headers=bot, json=body).json() == status.json()
    assert len(store.list_tasks()) == 1


def test_team_task_reaches_only_ready_agent_and_conflict_is_audited(team):
    api, store, manager, pid, _ = team
    mid, dev = grant(team)
    body = {"instruction": "run tests"}
    response = api.post(TEAM + "/tasks", headers=dev, json=body)
    assert response.is_success
    assert api.post(TEAM + "/tasks", headers=dev, json=body).status_code == 409
    for _ in range(manager.settings.stable_samples + 2):
        manager.tick()
    assert manager.backend.sent == ["run tests"]
    assert store.get_task(response.json()["task_id"])["sent_at"]
    events = api.get(TEAM + "/audit?project_id=" + pid, headers=ADMIN).json()
    assert any(e["actor"] == mid and e["result"] == "failed" for e in events)


def test_issue_rejection_and_independent_failure(team, tmp_path):
    import sys

    from terminal_agent.config import ProjectChecks

    api, store, manager, pid, tid = team
    manager.settings.autonomous_checks[pid] = ProjectChecks(
        directory=tmp_path, commands=[[sys.executable, "-c", "raise SystemExit(7)"]]
    )
    _, bot = grant(team, "integration")
    url = TEAM + "/issues"
    body = dict(provider="webhook", external_id="a", title="a")
    rejected = api.post(url, headers=bot, json=body).json()["issue_id"]
    query = "?project_id=" + pid
    assert api.post(f"{url}/{rejected}/reject" + query, headers=ADMIN).is_success
    assert api.get(f"{url}/{rejected}", headers=bot).json()["status"] == "REJECTED"
    assert not store.list_tasks()
    key = api.post(url, headers=bot, json=body | {"external_id": "b"}).json()["issue_id"]
    path = f"{url}/{key}"
    decision = dict(terminal_id=tid, agent="codex", title="check", instruction="run tests")
    result = api.post(path + "/approve" + query, headers=ADMIN, json=decision)
    assert result.is_success, result.text
    task_id = result.json()["task_id"]
    store.db.execute(
        "UPDATE tasks SET status='COMPLETED',reserved=0,completed_at=updated_at,"
        "result_summary='TERMLOOPER: PASS' WHERE task_id=?",
        (task_id,),
    )
    manager.autonomous.reconcile()
    assert api.get(path, headers=bot).json()["verdict"] is None
    manager.acceptance.tick()
    manager.autonomous.reconcile()
    outcome = api.get(path, headers=bot).json()
    assert outcome["status"] == "FAILED" and outcome["verdict"] == "FAIL" and outcome["independent"]
    stats = api.get(TEAM + "/metrics" + query, headers=ADMIN).json()
    assert stats["completion_rate"] == 1 and stats["independent_rate"] == 0


def test_github_only_accepts_signed_opened_issues_for_configured_repo(team, monkeypatch):
    import hmac
    import json

    api, store, _, pid, _ = team
    mid, bot = grant(team, "integration")
    url = TEAM + "/github"
    for name in ("SECRET", "REPO", "TOKEN"):
        monkeypatch.delenv("TERMLOOPER_GITHUB_" + name, raising=False)
    assert api.post(url).status_code == 503
    monkeypatch.setenv("TERMLOOPER_GITHUB_SECRET", "github-webhook-secret")
    monkeypatch.setenv("TERMLOOPER_GITHUB_REPO", "org/project")
    monkeypatch.setenv("TERMLOOPER_GITHUB_TOKEN", bot["Authorization"].split()[1])

    def post(repo="org/project", action="opened", tamper=False):
        body = json.dumps(
            {
                "action": action,
                "repository": {"full_name": repo},
                "issue": {"number": 32, "title": "New issue", "body": None},
            }
        ).encode()
        sig = "sha256=" + hmac.digest(b"github-webhook-secret", body, "sha256").hex()
        return api.post(
            url,
            content=body + (b" " if tamper else b""),
            headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "issues"},
        )

    assert post(tamper=True).status_code == 403
    assert post(repo="other/repo").status_code == 403
    assert post(action="closed").json() == {"ignored": True}
    assert post().json() == {"received": True}
    assert post().json() == {"received": True}
    items = api.get(TEAM + "/issues?project_id=" + pid, headers=ADMIN).json()
    assert len(items) == 1 and items[0]["external_id"] == "org/project#32"
    assert not store.list_tasks()
    result = api.get(TEAM + "/issues/" + items[0]["issue_id"], headers=bot)
    assert result.is_success
    lookup = TEAM + "/issues/lookup"
    query = {"provider": "github", "external_id": "org/project#32"}
    assert api.get(lookup, params=query, headers=bot).json() == result.json()
    _, other = grant(team, "integration")
    assert api.get(lookup, params=query, headers=other).status_code == 404
    api.delete(TEAM + "/members/" + mid, headers=ADMIN)
    assert post().status_code == 401
