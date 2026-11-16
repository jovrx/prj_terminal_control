import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.hook_reporter import prompt_digest
from terminal_agent.models import RawWindow, TaskRequest
from terminal_agent.project_hooks import install_hooks
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows

AUTH = {"Authorization": "Bearer admin-test"}


@pytest.fixture
def automatic(tmp_path, monkeypatch):
    from terminal_agent import hook_registration

    store = Store(tmp_path / "auto.db")
    backend = FakeWindows()
    settings = Settings(api_token="admin-test")
    manager = Manager(settings, store, backend)
    manager.refresh()
    project = store.create_project("local", str(tmp_path), str(tmp_path))
    install_hooks(project, settings)
    terminal = store.list_terminals()[0]
    store.assign_project(terminal["terminal_id"], project["project_id"])
    identity = {
        "process_id": 200,
        "process_created": 2.0,
        "host_pid": 100,
        "host_created": 1.0,
        "exclusive": True,
    }
    monkeypatch.setattr(hook_registration, "inspect_process", lambda *_: identity.copy())
    monkeypatch.setattr(hook_registration, "process_alive", lambda *_: True)
    app = create_app(settings, store=store, manager=manager, background=False)
    body = {
        "project_id": project["project_id"],
        "agent": "codex",
        "session_id": "session-auto",
        "cwd": project["directory"],
        "reporter_pid": 201,
    }
    secret = (tmp_path / ".terminal-agent/registration.token").read_text().strip()
    with TestClient(app) as client:
        yield client, store, manager, project, terminal, body, secret, identity
    store.close()


def register(ctx, **changes):
    client, _, _, _, _, body, secret, _ = ctx
    return client.post(
        "/api/agent-hooks/register",
        json={**body, **changes},
        headers={"Authorization": "Bearer " + secret},
    )


def send(ctx, token, name, context=None, **changes):
    client, _, _, _, _, body, _, _ = ctx
    return client.post(
        "/api/agent-hooks/events",
        headers={"Authorization": "Bearer " + token},
        json={
            **{k: body[k] for k in ("project_id", "agent", "session_id", "cwd")},
            "event": name,
            "event_id": uuid.uuid4().hex,
            "occurred_at": time.time(),
            "native_turn": "turn-auto",
            "prompt_hash": prompt_digest("manual prompt"),
            **(context or {}),
            **changes,
        },
    )


def test_automatic_registration_is_idempotent_and_records_manual_turn(automatic):
    client, store, _, _, terminal, *_ = automatic
    first = register(automatic)
    assert first.status_code == 200
    result = first.json()
    assert result["status"] == "active" and result["terminal_id"] == terminal["terminal_id"]
    assert register(automatic).json() == result
    context = send(automatic, result["token"], "started").json()
    assert context["task_id"] == "" and context["turn_key"]
    assert send(automatic, result["token"], "completed", context).status_code == 200
    history = client.get("/api/agent-hooks/history", headers=AUTH).json()
    assert [row["event"] for row in history] == ["completed", "started"]
    assert all(row["task_id"] == "" for row in history)
    assert store._rows("SELECT * FROM tasks") == []
    registrations = client.get("/api/agent-hooks/registrations", headers=AUTH).json()
    assert len(registrations) == 1
    assert result["token"] not in json.dumps(registrations)
    assert "token_hash" not in json.dumps(registrations)


def test_ambiguous_windows_require_confirmation_and_do_not_guess_by_project(automatic):
    client, store, manager, project, terminal, *_ = automatic
    manager.backend.windows.append(RawWindow(11, 100, "WindowsTerminal.exe", 1.0, "Other"))
    manager.refresh()
    pending = register(automatic).json()
    assert pending["status"] == "pending" and "token" not in pending
    assert store._rows("SELECT * FROM agent_hook_bindings") == []
    route = f"/api/agent-hooks/registrations/{pending['registration_id']}/confirm"
    assert client.post(route, json={"terminal_id": terminal["terminal_id"]}).status_code == 401
    wrong = store.list_terminals()[1]
    assert (
        client.post(route, json={"terminal_id": wrong["terminal_id"]}, headers=AUTH).status_code
        == 409
    )
    assert (
        client.post(route, json={"terminal_id": terminal["terminal_id"]}, headers=AUTH).status_code
        == 200
    )
    active = register(automatic).json()
    assert active["status"] == "active"
    assert send(automatic, active["token"], "started").status_code == 200


def test_multitab_host_does_not_autobind_even_with_one_window(automatic):
    *_, identity = automatic
    identity["exclusive"] = False
    assert register(automatic).json()["status"] == "pending"


def test_registration_authentication_and_project_scope(automatic):
    client, _, _, _, _, body, *_ = automatic
    route = "/api/agent-hooks/register"
    assert client.post(route, json=body).status_code == 401
    assert client.post(route, json=body, headers=AUTH).status_code == 401
    assert register(automatic, cwd="C:/other").status_code == 409
    assert register(automatic, project_id="missing").status_code == 401
    assert client.get("/api/agent-hooks/registrations").status_code == 401


def test_concurrent_registration_creates_one_binding(automatic):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: register(automatic).json(), range(4)))
    assert all(r == results[0] for r in results)
    assert len(automatic[1]._rows("SELECT * FROM agent_hook_bindings")) == 1


def test_closed_or_reassigned_terminal_invalidates_binding(automatic):
    _, store, _, _, terminal, *_ = automatic
    active = register(automatic).json()
    store.assign_project(terminal["terminal_id"], None)
    assert send(automatic, active["token"], "started").status_code == 409
    assert register(automatic).json()["status"] == "stale"


def test_dead_process_invalidates_binding_and_cannot_be_confirmed(automatic, monkeypatch):
    from terminal_agent import hook_registration

    client, *_ = automatic
    active = register(automatic).json()
    monkeypatch.setattr(hook_registration, "process_alive", lambda *_: False)
    assert send(automatic, active["token"], "started").status_code == 409
    rows = client.get("/api/agent-hooks/registrations", headers=AUTH).json()
    assert rows[0]["status"] == "stale"


def test_manual_turn_cannot_finish_unrelated_managed_task(automatic):
    _, store, manager, _, terminal, *_ = automatic
    token = register(automatic).json()["token"]
    external = send(automatic, token, "started").json()
    task = store.create_task(
        TaskRequest(
            agent="codex",
            terminal_id=terminal["terminal_id"],
            instruction="managed prompt",
        )
    )[0]
    manager.tick()
    manager.tick()
    assert send(automatic, token, "completed", external).status_code == 200
    assert manager.hooks.turn(task["task_id"]) is None
    assert store.get_task(task["task_id"])["status"] != "COMPLETED"
    managed = send(
        automatic,
        token,
        "started",
        native_turn="managed-turn",
        prompt_hash=prompt_digest("managed prompt"),
    ).json()
    assert managed["task_id"] == task["task_id"]
    assert (
        send(automatic, token, "completed", managed, native_turn="managed-turn").status_code == 200
    )
    assert manager.hooks.turn(task["task_id"])["event"] == "completed"


def test_old_manual_turn_and_changed_duplicate_are_rejected(automatic):
    token = register(automatic).json()["token"]
    old = send(automatic, token, "started").json()
    send(automatic, token, "started", native_turn="turn-next")
    assert send(automatic, token, "completed", old).status_code == 409
    now = time.time()
    first = send(automatic, token, "started", event_id="duplicate", occurred_at=now)
    assert (
        send(automatic, token, "started", event_id="duplicate", occurred_at=now).json()
        == first.json()
    )
    assert (
        send(
            automatic,
            token,
            "started",
            event_id="duplicate",
            occurred_at=now,
            prompt_hash=prompt_digest("different"),
        ).status_code
        == 409
    )


def test_project_registration_secret_is_stable_ignored_and_not_public(automatic):
    client, _, manager, project, _, _, secret, _ = automatic
    install_hooks(project, manager.settings)
    from pathlib import Path

    local = Path(project["directory"]) / ".terminal-agent"
    assert (local / "registration.token").read_text().strip() == secret
    assert "registration.token" in (local / ".gitignore").read_text().splitlines()
    status = client.get(f"/api/projects/{project['project_id']}/status", headers=AUTH).text
    assert secret not in status


def test_reporter_registers_without_environment_token_and_keeps_manual_context(
    automatic, monkeypatch
):
    import io
    from pathlib import Path
    from types import SimpleNamespace
    from urllib.error import HTTPError
    from urllib.parse import urlparse

    from terminal_agent import hook_reporter

    client, _, _, project, *_ = automatic
    requests = []

    def post(request, **_):
        path = urlparse(request.full_url).path
        requests.append(path)
        response = client.post(path, content=request.data, headers=dict(request.header_items()))
        if response.status_code >= 400:
            raise HTTPError(request.full_url, response.status_code, "rejected", {}, None)
        return io.BytesIO(response.content)

    monkeypatch.delenv("TERMINAL_AGENT_HOOK_TOKEN", raising=False)
    monkeypatch.setattr(
        hook_reporter.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=post)
    )
    payload = {"session_id": "session-auto", "cwd": project["directory"], "turn_id": "turn-auto"}
    root = Path(project["directory"])
    result = hook_reporter.report(
        root,
        "codex",
        {
            **payload,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "manual prompt",
        },
    )
    assert result.get("turn_key") and result["task_id"] == ""
    hook_reporter.report(root, "codex", {**payload, "hook_event_name": "Stop"})
    history = client.get("/api/agent-hooks/history", headers=AUTH).json()
    assert [row["event"] for row in history] == ["completed", "started"]
    assert "/api/agent-hooks/register" in requests


def test_new_session_revokes_old_registration(automatic):
    first = register(automatic).json()
    second = register(automatic, session_id="session-after-new").json()
    assert second["status"] == "active" and second["token"] != first["token"]
    assert send(automatic, first["token"], "started").status_code == 409


def test_revoke_stops_reporting_and_does_not_silently_reregister(automatic):
    client, *_ = automatic
    active = register(automatic).json()
    assert (
        client.delete(
            "/api/agent-hooks/registrations/" + active["registration_id"],
            headers=AUTH,
        ).status_code
        == 200
    )
    assert register(automatic).json()["status"] == "stale"
    assert send(automatic, active["token"], "started").status_code == 409


def test_confirmed_window_survives_session_reset_in_same_agent_process(automatic):
    client, _, _, _, terminal, *_, identity = automatic
    identity["exclusive"] = False
    pending = register(automatic).json()
    assert (
        client.post(
            f"/api/agent-hooks/registrations/{pending['registration_id']}/confirm",
            json={"terminal_id": terminal["terminal_id"]},
            headers=AUTH,
        ).status_code
        == 200
    )
    active = register(automatic, session_id="new-session").json()
    assert active["status"] == "active" and active["terminal_id"] == terminal["terminal_id"]


def test_manual_override_invalidates_previous_managed_hook_turn(automatic):
    _, store, manager, _, terminal, *_ = automatic
    token = register(automatic).json()["token"]
    task = store.create_task(
        TaskRequest(
            agent="codex",
            terminal_id=terminal["terminal_id"],
            instruction="managed prompt",
        )
    )[0]
    manager.tick()
    manager.tick()
    managed = send(automatic, token, "started", prompt_hash=prompt_digest("managed prompt")).json()
    send(automatic, token, "started", native_turn="manual-next")
    assert manager.hooks.turn(task["task_id"]) is None
    assert send(automatic, token, "completed", managed).status_code == 409


def test_registration_persists_across_service_restart(automatic):
    from terminal_agent.hook_store import HookStore

    _, store, *_ = automatic
    active = register(automatic).json()
    reopened = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        hooks = HookStore(reopened)
        assert hooks.registrations.list()[0]["status"] == "active"
        assert hooks.authenticated(active["token"])
    finally:
        reopened.close()


def test_inspector_verifies_agent_ancestry_and_counts_console_hosts(monkeypatch):
    from types import SimpleNamespace

    from terminal_agent import hook_registration

    consoles = [SimpleNamespace(name=lambda: "OpenConsole.exe")]
    host = SimpleNamespace(
        pid=100,
        name=lambda: "WindowsTerminal.exe",
        create_time=lambda: 1.0,
        children=lambda: consoles,
    )
    agent = SimpleNamespace(
        pid=200,
        name=lambda: "codex.exe",
        create_time=lambda: 2.0,
        parents=lambda: [host],
    )
    reporter = SimpleNamespace(username=lambda: "local-user", parents=lambda: [agent, host])
    monkeypatch.setattr(hook_registration.psutil, "Process", lambda *_: reporter)
    assert hook_registration.inspect_process(201, "codex")["exclusive"] is True
    consoles.append(consoles[0])
    assert hook_registration.inspect_process(201, "codex")["exclusive"] is False
    with pytest.raises(Exception, match="Agent 父进程"):
        hook_registration.inspect_process(201, "claude")
