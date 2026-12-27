import json
import time
import uuid
from datetime import datetime

import pytest

from terminal_agent.config import Settings
from terminal_agent.hook_reporter import prompt_digest
from terminal_agent.models import RawWindow, Screen, TaskRequest
from terminal_agent.project_hooks import install_hooks
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import Clock, FakeWindows
from .test_api import AUTH
from .test_api import client as client


@pytest.fixture
def hooked(tmp_path):
    store = Store(tmp_path / "hooks.db")
    backend, clock = FakeWindows(), Clock()
    settings = Settings(completion_stable_samples=2, completion_quiet_seconds=0, unknown_seconds=30)
    manager = Manager(settings, store, backend, clock=clock)
    manager.refresh()
    directory = tmp_path / "项目 'quoted'; $folder"
    directory.mkdir()
    project = store.create_project("project", str(directory), str(directory))
    install_hooks(project, settings)
    terminal = store.list_terminals()[0]
    store.assign_project(terminal["terminal_id"], project["project_id"])
    path = manager.hooks.bind(project, "codex", terminal_id=terminal["terminal_id"])
    token = path.read_text(encoding="utf8")
    task = store.create_task(
        TaskRequest(
            agent="codex", terminal_id=terminal["terminal_id"], instruction="修复登录\n增加测试"
        )
    )[0]
    manager.tick()
    manager.tick()
    yield store, backend, clock, manager, project, task, token
    store.close()


def event(hooked, name, context=None, **changes):
    _, _, _, manager, project, _, token = hooked
    payload = {
        "project_id": project["project_id"],
        "agent": "codex",
        "session_id": "native-1",
        "event": name,
        "event_id": uuid.uuid4().hex,
        "occurred_at": time.time(),
        "cwd": project["directory"],
        "native_turn": "turn-1",
        "prompt_hash": prompt_digest("修复登录\n增加测试") if name == "started" else "",
        **(context or {}),
        **changes,
    }
    from terminal_agent.hook_store import HookEvent

    return manager.hooks.receive(token, HookEvent(**payload))


def test_recovery_binds_new_prompt_and_rejects_old_turn_callbacks(hooked):
    from terminal_agent.recovery import CONTINUE_PROMPT

    store, backend, clock, manager, _, task, _ = hooked
    manager.recovery.wall_clock = clock
    old_context = event(hooked, "started")
    event(hooked, "failed", old_context)
    backend.screen = Screen(text="OpenAI Codex\nAPI Error: 429 Too Many Requests\n›")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "WAITING_RECOVERY"
    clock.advance(5)
    manager.tick()
    clock.value = 600
    manager.tick()
    assert backend.sent[-1] == CONTINUE_PROMPT
    with pytest.raises(Conflict):
        event(hooked, "completed", old_context)
    new_context = event(
        hooked, "started", native_turn="turn-2", prompt_hash=prompt_digest(CONTINUE_PROMPT)
    )
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RECOVERING"
    event(hooked, "resumed", new_context, native_turn="turn-2")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RUNNING"


def test_recovery_failure_callback_can_precede_the_error_prompt(hooked):
    from terminal_agent.recovery import CONTINUE_PROMPT

    store, backend, clock, manager, _, task, _ = hooked
    manager.recovery.wall_clock = clock
    old_context = event(hooked, "started")
    event(hooked, "failed", old_context)
    backend.screen = Screen(text="OpenAI Codex\nAPI Error: 429 Too Many Requests\n›")
    manager.tick()
    clock.advance(5)
    manager.tick()
    clock.value = 600
    manager.tick()
    new_context = event(
        hooked, "started", native_turn="turn-2", prompt_hash=prompt_digest(CONTINUE_PROMPT)
    )
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    event(hooked, "failed", new_context, native_turn="turn-2")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RECOVERING"
    clock.advance(2)
    backend.screen = Screen(text="OpenAI Codex\nAPI Error: 429 rate limit exceeded\n›")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "WAITING_RECOVERY"
    assert store.get_task(task["task_id"])["recovery_next_at"] == 1502


def test_hook_completes_without_keyword_and_preserves_results_and_notifications(hooked):
    store, backend, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    event(hooked, "completed", context)
    backend.screen = Screen(text="OpenAI Codex\n任务处理结束\n›")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RUNNING"
    manager.tick()
    final = store.get_task(task["task_id"])
    assert final["status"] == "COMPLETED" and final["completion_source"] == "hook"
    assert final["screenshot_status"] == "captured"
    assert final["reserved"] == 0
    assert "任务处理结束" in final["result_summary"]
    assert (
        json.loads(store.pending_notifications(time.time())[-1]["payload"])["status"] == "COMPLETED"
    )


def test_hook_history_is_scoped_paginated_deduplicated_and_private(hooked):
    from fastapi.testclient import TestClient

    from terminal_agent.api import create_app

    store, _, _, manager, project, task, token = hooked
    timestamp = time.time()
    context = event(hooked, "started", event_id="history-start", occurred_at=timestamp)
    event(hooked, "started", event_id="history-start", occurred_at=timestamp)
    event(hooked, "waiting_approval", context, event_id="history-wait")
    route = "/api/agent-hooks/history"
    manager.settings.api_token = "history-test"
    app = create_app(manager.settings, store=store, manager=manager, background=False)
    with TestClient(app) as session:
        auth = {"Authorization": "Bearer history-test"}
        assert session.get(route).status_code == 401
        assert session.get(route, headers={"Authorization": f"Bearer {token}"}).status_code == 401
        rows = session.get(
            route,
            headers=auth,
            params={
                "project_id": project["project_id"],
                "terminal_id": task["terminal_id"],
                "limit": 1,
            },
        ).json()
        assert len(rows) == 1 and rows[0]["event"] == "waiting_approval"
        assert rows[0]["task_id"] == task["task_id"]
        assert rows[0]["terminal_id"] == task["terminal_id"]
        assert not {"token_hash", "turn_key", "prompt_hash", "response"} & rows[0].keys()
        older = session.get(route, headers=auth, params={"before": rows[0]["id"]}).json()
        assert [r["event"] for r in older] == ["started"]
        assert session.get(route, headers=auth, params={"terminal_id": "other"}).json() == []
        assert session.get(route, headers=auth, params={"project_id": "other"}).json() == []
        assert session.get(route, headers=auth, params={"limit": 0}).status_code == 422
    from terminal_agent.hook_store import HookStore

    reopened = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        assert len(HookStore(reopened).history(terminal_id=task["terminal_id"])) == 2
    finally:
        reopened.close()


def test_hook_history_excludes_resumed_before_pagination(hooked):
    from fastapi.testclient import TestClient

    from terminal_agent.api import create_app

    store, _, _, manager, project, task, _ = hooked
    context = event(hooked, "started")
    event(hooked, "resumed", context)
    event(hooked, "resumed", context)
    event(hooked, "completed", context)
    manager.settings.api_token = "history-test"
    app = create_app(manager.settings, store=store, manager=manager, background=False)
    with TestClient(app) as session:
        params = {
            "project_id": project["project_id"], "terminal_id": task["terminal_id"],
            "exclude_resumed": True, "limit": 1,
        }
        auth = {"Authorization": "Bearer history-test"}
        rows = session.get("/api/agent-hooks/history", headers=auth, params=params).json()
        assert [row["event"] for row in rows] == ["completed"]
        params["before"] = rows[-1]["id"]
        older = session.get("/api/agent-hooks/history", headers=auth, params=params).json()
        assert [row["event"] for row in older] == ["started"]
        all_rows = session.get("/api/agent-hooks/history", headers=auth).json()
        assert [row["event"] for row in all_rows].count("resumed") == 2


def test_native_command_accepts_correlated_stop_and_notifies_completion(hooked):
    store, backend, _, manager, _, old_task, _ = hooked
    store.force_release(old_task["task_id"], old_task["terminal_id"], "test fixture")
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=old_task["terminal_id"], instruction="/compact")
    )
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "SENDING"
    context = event(hooked, "started", prompt_hash=prompt_digest("/compact"))
    event(hooked, "completed", context)
    manager.tick()
    assert store.get_task(task["task_id"])["status"] != "COMPLETED"
    manager.tick()
    final = store.get_task(task["task_id"])
    assert final["status"] == "COMPLETED" and final["completion_source"] == "hook"
    assert final["screenshot_status"] == "captured" and not final["reserved"]


@pytest.mark.parametrize(
    "last_event,expected", [("completed", "WAITING_APPROVAL"), ("failed", "FAILED")]
)
def test_native_hook_menu_does_not_complete_or_hide_failure(hooked, last_event, expected):
    store, backend, _, manager, _, old_task, _ = hooked
    store.force_release(old_task["task_id"], old_task["terminal_id"], "test fixture")
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=old_task["terminal_id"], instruction="/model")
    )
    manager.tick()
    manager.tick()
    context = event(hooked, "started", prompt_hash=prompt_digest("/model"))
    event(hooked, last_event, context)
    backend.screen = Screen(text="OpenAI Codex\nEnter to select · Esc to cancel\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == expected
    assert not backend.screenshots


def test_native_command_response_can_complete_when_hook_only_reports_started(hooked):
    store, backend, _, manager, _, old_task, _ = hooked
    store.force_release(old_task["task_id"], old_task["terminal_id"], "test fixture")
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=old_task["terminal_id"], instruction="/status")
    )
    manager.tick()
    manager.tick()
    event(hooked, "started", prompt_hash=prompt_digest("/status"))
    backend.screen = Screen(text="OpenAI Codex\nSession status: ready\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


def test_clear_can_complete_and_next_task_can_bind_the_new_native_session(hooked):
    store, backend, _, manager, _, original, _ = hooked
    context = event(hooked, "started")
    event(hooked, "completed", context)
    backend.screen = Screen(text="OpenAI Codex\nPrevious result\n›")
    manager.tick()
    manager.tick()
    clear, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=original["terminal_id"], instruction="/clear")
    )
    manager.tick()
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(clear["task_id"])["status"] == "COMPLETED"
    next_task, _ = store.create_task(
        TaskRequest(
            agent="codex", terminal_id=original["terminal_id"], instruction=original["instruction"]
        )
    )
    manager.tick()
    manager.tick()
    with pytest.raises(Conflict):
        event(hooked, "completed", context)
    new_context = event(hooked, "started", session_id="after-clear", native_turn="new-turn")
    event(hooked, "completed", new_context, session_id="after-clear", native_turn="new-turn")
    manager.tick()
    manager.tick()
    final = store.get_task(next_task["task_id"])
    assert final["status"] == "COMPLETED" and final["completion_source"] == "hook"


def test_hook_waiting_is_authoritative_and_cannot_be_completed_by_old_keywords(hooked):
    store, backend, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    event(hooked, "waiting_approval", context)
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\n›")
    for _ in range(4):
        manager.tick()
    assert store.get_task(task["task_id"])["status"] == "WAITING_APPROVAL"
    event(hooked, "resumed", context)
    event(hooked, "completed", context)
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "screen",
    [
        Screen(text="OpenAI Codex\nWorking (esc to interrupt)"),
        Screen(readable=False),
        Screen(text="PS D:\\work>"),
        Screen(text="OpenAI Codex\nDo you want to proceed?"),
    ],
)
def test_stop_is_only_candidate_and_never_overrides_unsafe_window(hooked, screen):
    store, backend, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    event(hooked, "completed", context)
    backend.screen = screen
    for _ in range(3):
        manager.tick()
    assert store.get_task(task["task_id"])["status"] != "COMPLETED"
    assert store.get_task(task["task_id"])["reserved"]


@pytest.mark.parametrize("completion", ["", "Worked for 2s\n"])
def test_hook_keeps_running_after_tool_error_and_accepts_recovered_result(hooked, completion):
    store, backend, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    backend.screen = Screen(
        text="OpenAI Codex\nError: Access denied: preview.png\n• Working (esc to interrupt)"
    )
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RUNNING"
    event(hooked, "completed", context)
    backend.screen = Screen(
        text="OpenAI Codex\nError: Access denied: preview.png\n"
        "• Ran pytest\n168 passed\n" + completion + "已完成四项优化。\n›"
    )
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RUNNING"
    manager.tick()
    result = store.get_task(task["task_id"])
    assert result["status"] == "COMPLETED"
    assert not result["reserved"]


def test_stop_cannot_hide_new_error_before_ready_prompt(hooked):
    store, backend, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    event(hooked, "completed", context)
    backend.screen = Screen(text="OpenAI Codex\nerror: request failed\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "FAILED"


@pytest.mark.parametrize(
    "changes",
    [
        {"project_id": "other"},
        {"agent": "claude"},
        {"session_id": "other-session"},
        {"cwd": "D:/not-the-project"},
        {"occurred_at": time.time() - 300},
        {"turn_key": "wrong"},
        {"native_turn": "old-turn"},
        {"task_id": "other-task"},
    ],
)
def test_wrong_or_stale_context_is_rejected(hooked, changes):
    context = event(hooked, "started")
    with pytest.raises(Conflict):
        event(hooked, "completed", context, **changes)


def test_duplicate_event_is_idempotent_and_payload_changes_rejected(hooked):
    event_id = uuid.uuid4().hex
    timestamp = time.time()
    context = event(hooked, "started", event_id=event_id, occurred_at=timestamp)
    assert event(hooked, "started", event_id=event_id, occurred_at=timestamp) == context
    with pytest.raises(Conflict):
        event(hooked, "failed", context, event_id=event_id, occurred_at=timestamp)


def test_previous_turn_cannot_finish_next_task(hooked):
    store, backend, _, manager, _, task, _ = hooked
    old = event(hooked, "started")
    event(hooked, "completed", old)
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()
    manager.tick()
    second = store.create_task(
        TaskRequest(
            agent="codex", terminal_id=task["terminal_id"], instruction="修复登录\n增加测试"
        )
    )[0]
    manager.tick()
    manager.tick()
    with pytest.raises(Conflict):
        event(hooked, "completed", old)
    assert store.get_task(second["task_id"])["status"] == "SENDING"


def test_delayed_start_from_previous_dispatch_cannot_bind_identical_new_task(hooked):
    store, backend, _, manager, _, task, _ = hooked
    old = event(hooked, "started")
    old_time = datetime.fromisoformat(store.get_task(task["task_id"])["sent_at"]).timestamp()
    event(hooked, "completed", old)
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()
    manager.tick()
    store.create_task(
        TaskRequest(
            agent="codex", terminal_id=task["terminal_id"], instruction="修复登录\n增加测试"
        )
    )
    manager.tick()
    manager.tick()
    with pytest.raises(Conflict):
        event(hooked, "started", native_turn="old-late-turn", occurred_at=old_time)


def test_stale_hook_falls_back_after_grace_period(hooked):
    store, backend, _, manager, _, task, _ = hooked
    event(hooked, "started")
    store.db.execute("UPDATE agent_hook_turns SET received_at=?", (time.time() - 60,))
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["completion_source"] == "keyword"


def test_missing_uia_still_reports_fresh_hook_running(hooked):
    store, backend, _, manager, _, task, _ = hooked
    event(hooked, "started")
    backend.capture = lambda _: (_ for _ in ()).throw(RuntimeError("UIA failed"))
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "RUNNING"


def test_same_project_two_windows_with_identical_prompts_are_isolated(hooked):
    store, backend, _, manager, project, task, _ = hooked
    context = event(hooked, "started")
    backend.windows.append(RawWindow(12, 102, "WindowsTerminal.exe", 3, "Codex", window_token=6))
    manager.refresh()
    second_terminal = store.list_terminals()[1]
    store.assign_project(second_terminal["terminal_id"], project["project_id"])
    other = manager.hooks.bind(project, "codex", terminal_id=second_terminal["terminal_id"])
    second = store.create_task(
        TaskRequest(
            agent="codex",
            terminal_id=second_terminal["terminal_id"],
            instruction=task["instruction"],
        )
    )[0]
    manager.tick()
    manager.tick()
    from terminal_agent.hook_store import HookEvent

    with pytest.raises(Conflict):
        manager.hooks.receive(
            other.read_text(encoding="utf8"),
            HookEvent(
                project_id=project["project_id"],
                agent="codex",
                session_id="native-1",
                event="completed",
                event_id=uuid.uuid4().hex,
                occurred_at=time.time(),
                cwd=project["directory"],
                native_turn="turn-1",
                **context,
            ),
        )
    event(hooked, "completed", context)
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"
    assert store.get_task(second["task_id"])["status"] != "COMPLETED"


def test_native_reporter_powershell_roundtrip_and_turn_isolation(hooked, monkeypatch):
    import os
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from terminal_agent.hook_store import HookEvent

    store, backend, _, manager, project, task, token = hooked
    results = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                result = manager.hooks.receive(self.headers["Authorization"][7:], HookEvent(**body))
                results.append(body["event"])
                self.send_response(200)
                data = json.dumps(result).encode()
            except Conflict as exc:
                results.append("rejected: " + str(exc))
                self.send_response(409)
                data = b"{}"
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        settings = manager.settings.model_copy(update={"port": server.server_port})
        install_hooks(project, settings)
        from pathlib import Path

        ps = Path(project["directory"]) / ".terminal-agent/hooks/agent-event.ps1"
        env = dict(os.environ, TERMINAL_AGENT_HOOK_TOKEN=token)

        def send(name, turn="round-trip"):
            payload = {
                "hook_event_name": name,
                "cwd": project["directory"],
                "session_id": "powershell-session",
                "turn_id": turn,
                "prompt": task["instruction"],
            }
            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ps),
                    "-Agent",
                    "codex",
                ],
                input=json.dumps(payload, ensure_ascii=False).encode("utf8"),
                capture_output=True,
                timeout=12,
                env=env,
            )
            assert result.returncode == 0 and not result.stdout

        # Native synchronous Hook callbacks must not wait on Manager.lock.
        with manager.lock:
            send("UserPromptSubmit")
        assert results == ["started"]
        send("Stop", "old-round")
        assert results == ["started"]
        send("Stop")
        assert results == ["started", "completed"]
        backend.screen = Screen(text="OpenAI Codex\nDone\n›")
        manager.tick()
        manager.tick()
        assert store.get_task(task["task_id"])["completion_source"] == "hook"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize(
    "kind,expected", [("failed", "FAILED"), ("interrupted", "NEEDS_MANUAL_CHECK")]
)
def test_explicit_failure_and_interruption_are_not_success(hooked, kind, expected):
    store, backend, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    event(hooked, kind, context)
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\n›")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == expected


def test_missing_hook_uses_existing_keyword_detection(hooked):
    store, backend, _, manager, _, task, _ = hooked
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"
    assert store.get_task(task["task_id"])["completion_source"] == "keyword"


def test_reassigning_or_changing_directory_invalidates_old_hook(hooked):
    store, _, _, _, project, task, _ = hooked
    context = event(hooked, "started")
    store.assign_project(task["terminal_id"], None)
    with pytest.raises(Conflict):
        event(hooked, "completed", context)
    store.assign_project(task["terminal_id"], project["project_id"])
    store.update_project(project["project_id"], {"directory": "D:/elsewhere", "directory_key": "x"})
    with pytest.raises(Conflict):
        event(hooked, "completed", context)


def test_project_install_and_status_are_protected_and_local(client, tmp_path):
    session, store, _ = client
    p = store.create_project("one", str(tmp_path), str(tmp_path))
    url = f"/api/projects/{p['project_id']}"
    assert session.post(url + "/hooks").status_code == 401
    assert not (tmp_path / ".terminal-agent").exists()
    assert session.post(url + "/hooks", headers=AUTH).json()["enabled"]
    assert session.get(url + "/status").status_code == 401
    status = session.get(url + "/status", headers=AUTH).json()
    assert status["terminals"] == [] and not any(status["counts"].values())
    terminal = store.list_terminals()[0]
    store.assign_project(terminal["terminal_id"], p["project_id"])
    status = session.get(url + "/status", headers=AUTH).json()
    assert len(status["terminals"]) == 1 and status["project_id"] == p["project_id"]
    assert session.post("/api/agent-hooks/events", json={}).status_code == 401


def test_hook_callback_bounds_payload_and_uses_own_session_auth(client, tmp_path):
    session, store, manager = client
    p = store.create_project("api-hooks", str(tmp_path), str(tmp_path))
    install_hooks(p, manager.settings)
    terminal = store.list_terminals()[0]
    store.assign_project(terminal["terminal_id"], p["project_id"])
    credential = manager.hooks.bind(p, "codex", terminal_id=terminal["terminal_id"])
    token = credential.read_text(encoding="utf8")
    body = {
        "project_id": p["project_id"],
        "agent": "codex",
        "session_id": "api-session",
        "event": "started",
        "event_id": uuid.uuid4().hex,
        "occurred_at": time.time(),
        "cwd": p["directory"],
        "prompt_hash": prompt_digest("API task"),
    }
    task = store.create_task(
        TaskRequest(agent="codex", terminal_id=terminal["terminal_id"], instruction="API task")
    )[0]
    manager.tick()
    manager.tick()
    headers = {"Authorization": "Bearer " + token}
    body["occurred_at"] = time.time()
    assert session.post("/api/agent-hooks/events", json=body, headers=AUTH).status_code == 401
    result = session.post("/api/agent-hooks/events", json=body, headers=headers)
    assert result.status_code == 200 and result.json()["task_id"] == task["task_id"]
    huge = session.post("/api/agent-hooks/events", content=b" " * 20000, headers=headers)
    assert huge.status_code == 413


@pytest.mark.parametrize("status", ["CANCELLED", "TIMEOUT", "NEEDS_MANUAL_CHECK"])
def test_stopped_task_cannot_be_recompleted_by_hook(hooked, status):
    store, _, _, manager, _, task, _ = hooked
    context = event(hooked, "started")
    from terminal_agent.models import Status

    store.transition(task["task_id"], Status(status), "stopped by test")
    with pytest.raises(Conflict):
        event(hooked, "completed", context)
    assert store.get_task(task["task_id"])["status"] == status


def test_manual_check_reservation_is_not_counted_as_ready(hooked):
    store, _, _, manager, project, task, _ = hooked
    from terminal_agent.models import Status

    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, "unknown outcome")
    counts = manager.hooks.project_status(project["project_id"])["counts"]
    assert counts["unknown"] == 1 and counts["ready"] == 0


def test_no_turn_reporter_requires_current_final_transcript_evidence(hooked, monkeypatch):
    import io
    from pathlib import Path
    from types import SimpleNamespace

    from terminal_agent import hook_reporter
    from terminal_agent.hook_store import HookEvent

    store, backend, _, manager, project, task, token = hooked
    root = Path(project["directory"])
    transcript = root / "native-session.jsonl"
    transcript.write_text("", encoding="utf8")
    calls = []

    def post(request, **_):
        body = json.loads(request.data)
        response = manager.hooks.receive(token, HookEvent(**body))
        calls.append(body["event"])
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setenv("TERMINAL_AGENT_HOOK_TOKEN", token)
    monkeypatch.setattr(
        hook_reporter.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=post)
    )
    common = {"session_id": "claude-no-turn", "cwd": str(root), "transcript_path": str(transcript)}

    def send(name, **extra):
        return hook_reporter.report(root, "codex", {**common, "hook_event_name": name, **extra})

    def append_turn(user, assistant, stop_reason="end_turn"):
        with transcript.open("a", encoding="utf8") as file:
            for record in [
                {
                    "type": "user",
                    "uuid": user,
                    "message": {"role": "user", "content": task["instruction"]},
                },
                {
                    "type": "assistant",
                    "uuid": assistant,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Done"}],
                        "stop_reason": stop_reason,
                    },
                },
            ]:
                file.write(json.dumps(record) + "\n")

    send("UserPromptSubmit", prompt=task["instruction"])
    append_turn("user-one", "assistant-one")
    send("Stop", last_assistant_message="Done")
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"
    second = store.create_task(
        TaskRequest(agent="codex", terminal_id=task["terminal_id"], instruction=task["instruction"])
    )[0]
    manager.tick()
    manager.tick()
    send("UserPromptSubmit", prompt=task["instruction"])
    before = len(calls)
    assert send("Stop", last_assistant_message="Done") == {}
    assert len(calls) == before
    assert send("SessionEnd") == {}
    append_turn("user-two", "assistant-two", stop_reason="tool_use")
    assert send("Stop", last_assistant_message="Done") == {}
    with transcript.open("a", encoding="utf8") as file:
        file.write(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "assistant-three",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Done"}],
                        "stop_reason": "end_turn",
                    },
                }
            )
            + "\n"
        )
    send("Stop", last_assistant_message="Done")
    manager.tick()
    manager.tick()
    assert store.get_task(second["task_id"])["completion_source"] == "hook"


def test_managed_launch_injects_project_binding_but_snapshot_contains_no_secret(hooked):
    store, backend, _, manager, project, _, _ = hooked
    calls = []
    backend.launch_terminal = lambda directory, marker, command=None: calls.append(command)
    result = manager.create_terminal(project["project_id"], "launch-hooked", agent="codex")
    assert "TERMINAL_AGENT_HOOK_TOKEN" in calls[0]
    assert result["startup_command"] == manager.settings.codex_command
    assert "TERMINAL_AGENT_HOOK_TOKEN" not in result["startup_command"]
    manager.create_terminal(project["project_id"], "launch-hooked", agent="codex")
    assert len(calls) == 1
    backend.windows.append(
        RawWindow(11, 101, "WindowsTerminal.exe", 2, result["marker"], window_token=5)
    )
    manager.refresh()
    assert store.get_launch("launch-hooked")["status"] == "opened"


def test_project_status_reads_latest_tasks_in_bulk(hooked):
    store, backend, _, manager, project, task, _ = hooked
    windows = [RawWindow(i, i, "WindowsTerminal.exe", 1.0, "B") for i in range(201, 210)]
    store.sync_windows([backend.window, *windows])
    for terminal in store.list_terminals():
        if terminal["hwnd"] in range(201, 209):
            store.assign_project(terminal["terminal_id"], project["project_id"])
    store.sync_windows([backend.window, *windows[1:]])
    # Leave one unassigned, one offline, and two historical tasks tied on creation time.
    other = next(t for t in store.list_terminals() if t["hwnd"] == 202)
    store.db.executemany(
        "INSERT INTO tasks(task_id,terminal_id,agent,instruction,status,reserved,created_at,"
        "updated_at) VALUES (?,?,'codex','test',?,0,'2026','2026')",
        [("older", other["terminal_id"], "FAILED"), ("newer", other["terminal_id"], "COMPLETED")],
    )
    statements = []
    store.db.set_trace_callback(statements.append)
    try:
        result = manager.hooks.project_status(project["project_id"])
    finally:
        store.db.set_trace_callback(None)
    by_hwnd = {t["hwnd"]: t for t in result["terminals"]}
    assert 209 not in by_hwnd
    assert by_hwnd[201]["execution_state"] == "offline"
    assert by_hwnd[202]["execution_state"] == "completed"
    assert by_hwnd[202]["current_task_id"] is None
    assert by_hwnd[backend.window.hwnd]["current_task_id"] == task["task_id"]
    assert result["counts"]["running"] == 1
    assert len([sql for sql in statements if " tasks " in sql.lower()]) <= 2
