import json
import threading
import time
from dataclasses import replace

import pytest

from terminal_agent.config import Settings
from terminal_agent.models import Screen, Status, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import Clock, FakeWindows


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "tasks.db")
    backend, clock = FakeWindows(), Clock()
    manager = Manager(
        Settings(
            timeout_seconds=30,
            unknown_seconds=10,
            completion_stable_samples=2,
            completion_quiet_seconds=0,
        ),
        store,
        backend,
        clock=clock,
    )
    manager.refresh()
    terminal_id = store.list_terminals()[0]["terminal_id"]
    yield store, backend, clock, manager, terminal_id
    store.close()


def submit(setup, agent="codex"):
    store, _, _, _, terminal_id = setup
    return store.create_task(
        TaskRequest(agent=agent, terminal_id=terminal_id, instruction="修复登录\n增加测试")
    )[0]["task_id"]


def ticks(manager, n=2):
    for _ in range(n):
        manager.tick()


def test_bounded_uia_reads_allow_fast_task_to_advance_before_slow_window(setup, monkeypatch):
    store, backend, _, manager, _ = setup
    backend.supports_parallel_capture = True
    backend.windows = [replace(backend.window, hwnd=10 + i) for i in range(5)]
    terminals = manager.refresh()
    for terminal in terminals:
        store.create_task(
            TaskRequest(
                agent="codex",
                terminal_id=terminal["terminal_id"],
                instruction="test sampling",
            )
        )
    first_batch = threading.Barrier(3, timeout=3)
    fast_advanced = threading.Event()
    lock = threading.Lock()
    in_flight = peak = 0
    advanced = []
    slow = terminals[0]["terminal_id"]
    scheduler = threading.get_ident()

    def capture(window):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            if window.hwnd <= 12:
                first_batch.wait()
            if window.hwnd == 10:
                assert fast_advanced.wait(3)
                return Screen(readable=False, capture_timed_out=True)
            return backend.screen
        finally:
            with lock:
                in_flight -= 1

    def advance(task, observations):
        assert threading.get_ident() == scheduler
        terminal_id = task["terminal_id"]
        assert terminal_id in observations
        advanced.append(terminal_id)
        if terminal_id != slow:
            fast_advanced.set()

    monkeypatch.setattr(backend, "capture", capture)
    monkeypatch.setattr(manager, "_advance_safely", advance)
    manager.tick()

    assert peak == 3
    assert advanced[0] != slow
    assert len(advanced) == 5
    snapshot = manager.sampling.snapshot()
    assert snapshot["rounds"]["count"] == 1
    assert snapshot["captures"] == 5
    assert snapshot["timeouts"] == 1
    windows = {item["terminal_id"]: item for item in snapshot["windows"]}
    assert windows[slow]["timeouts"] == 1
    assert snapshot["rounds"]["last_ms"] >= max(item["last_ms"] for item in windows.values())


@pytest.mark.parametrize(("outcome", "status"), [("completed", "COMPLETED"), ("failed", "FAILED")])
def test_deepseek_tracks_new_turn_even_when_busy_state_was_not_sampled(setup, outcome, status):
    store, backend, _, manager, _ = setup

    def show(text):
        text += "DeepSeek Harness > "
        backend.screen = Screen(text=text, cursor_offset=len(text))

    previous = "DeepSeek Harness | completed 000000000001\n"
    show(previous)
    task_id = submit(setup, agent="deepseek")
    ticks(manager, 4)
    assert store.get_task(task_id)["status"] == "SENDING"
    assert len(backend.sent) == 1
    show(previous + f"│ New result\nDeepSeek Harness | {outcome} 000000000002\n")
    ticks(manager)
    task = store.get_task(task_id)
    assert task["status"] == status
    assert task["result_summary"] == "│ New result"
    assert store.task_result_text(task) == {
        "text": "│ New result", "source": "terminal_diff", "truncated": False,
    }


def test_started_task_survives_unknown_output_until_confirmed_completion(setup):
    store, backend, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="temporary unrecognized output")
    manager.tick()
    clock.advance(11)
    manager.tick()
    task = store.get_task(task_id)
    assert task["status"] == "RUNNING" and task["reserved"]
    assert task["completed_at"] is None and task["duration_seconds"] is None
    assert "monitoring continues" in task["summary"]
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    ticks(manager)
    task = store.get_task(task_id)
    assert task["status"] == "COMPLETED"
    assert store.task_result_text(task)["text"] == "Done"
    assert len(backend.sent) == 1


@pytest.mark.parametrize("operation", ["capture", "enumerate"])
def test_transient_sampling_failure_keeps_sent_task_and_resumes(setup, operation):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    original = getattr(backend, operation)

    def fail(*_):
        raise OSError("temporary sampling failure")

    setattr(backend, operation, fail)
    manager.tick()
    assert store.get_task(task_id)["status"] == "SENDING"
    setattr(backend, operation, original)
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "COMPLETED"
    assert len(backend.sent) == 1


def test_restart_restores_baseline_without_resending_or_accepting_old_completion(setup):
    store, backend, clock, manager, _ = setup
    backend.screen = Screen(text="OpenAI Codex\nWorked for 1s\nOld result\n›")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    store.recover()
    assert store.get_task(task_id)["status"] == "RUNNING"
    restarted = Manager(manager.settings, store, backend, clock=clock)
    backend.screen = Screen(text="OpenAI Codex\nWorked for 1s\nOld result\n›")
    ticks(restarted, 3)
    assert store.get_task(task_id)["status"] == "RUNNING"
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nNew result\n›")
    ticks(restarted)
    assert store.get_task(task_id)["status"] == "COMPLETED"
    assert len(backend.sent) == 1


def test_restart_does_not_reset_long_running_reminder_threshold(setup):
    store, backend, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    clock.advance(20)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    store.recover()
    restarted = Manager(manager.settings, store, backend, clock=clock)
    clock.advance(11)
    restarted.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    assert store.get_task(task_id)["tracking_overdue"]
    assert len(backend.sent) == 1


def test_restart_counts_downtime_toward_long_running_reminder(setup):
    store, backend, clock, manager, _ = setup
    manager.wall_clock = clock
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    clock.advance(10)
    manager.tick()
    clock.advance(21)
    store.recover()
    restarted = Manager(manager.settings, store, backend, clock=clock, wall_clock=clock)
    restarted.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    assert store.get_task(task_id)["tracking_overdue"]
    assert len(backend.sent) == 1


def test_unknown_started_task_keeps_tracking_beyond_reminder_without_releasing_reservation(setup):
    store, backend, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="temporary unrecognized output")
    manager.tick()
    clock.advance(11)
    manager.tick()
    clock.advance(20)
    manager.tick()
    task = store.get_task(task_id)
    assert task["status"] == "RUNNING" and task["reserved"]
    assert task["tracking_overdue"]
    assert "monitoring continues" in task["summary"]
    assert len(backend.sent) == 1


def test_restart_can_resume_from_reopened_database(setup):
    store, backend, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    database = store.db.execute("PRAGMA database_list").fetchone()[2]
    reopened = Store(database)
    try:
        reopened.recover()
        restarted = Manager(manager.settings, reopened, backend, clock=clock)
        backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
        ticks(restarted)
        assert reopened.get_task(task_id)["status"] == "COMPLETED"
        assert len(backend.sent) == 1
    finally:
        reopened.close()


def test_rescan_updates_unknown_without_sending_or_releasing_tasks(setup):
    store, backend, _, manager, terminal_id = setup
    task_id = submit(setup)
    manager.rescan(terminal_id)
    assert store.get_terminal(terminal_id)["screen_state"] == "ready"
    assert store.get_task(task_id)["status"] == "RECEIVED"
    assert store.get_task(task_id)["reserved"]
    assert backend.sent == []


def test_rescan_failure_invalidates_old_ready_sample(setup):
    store, backend, _, manager, terminal_id = setup
    manager.tick()

    def fail(_):
        raise RuntimeError("private screen contents")

    backend.capture = fail
    manager.rescan(terminal_id)
    terminal = store.get_terminal(terminal_id)
    assert terminal["screen_state"] == "unknown"
    assert terminal["confidence"] == 0
    assert "private" not in terminal["reason"]


def test_targeted_rescan_rejects_closed_window(setup):
    _, backend, _, manager, terminal_id = setup
    backend.windows = []
    with pytest.raises(Conflict):
        manager.rescan(terminal_id)


def test_manager_bring_to_front_delegates_to_verified_terminal(setup):
    store, backend, _, manager, terminal_id = setup
    calls = []
    backend.bring_to_front = lambda window: calls.append(window)
    manager.bring_to_front(terminal_id)
    assert calls == [backend.window]


@pytest.mark.parametrize("key", ["esc", "ctrl_c"])
def test_manager_send_key_delegates_to_verified_terminal(setup, key):
    store, backend, _, manager, terminal_id = setup
    calls = []
    manager.rescan(terminal_id)
    backend.send_key = lambda window, key: calls.append((window, key))
    manager.send_key(terminal_id, "codex", key)
    assert calls == [(backend.window, key)]


def test_manager_bring_to_front_rejects_closing_terminal(setup):
    store, backend, _, manager, terminal_id = setup
    store.db.execute(
        "INSERT INTO terminal_close_requests(request_id,terminal_id,identity,created_at) "
        "VALUES(?,?,?,?)",
        ("close", terminal_id, "{}", "2026-01-01T00:00:00+00:00"),
    )
    backend.bring_to_front = lambda *_: pytest.fail("closing window must not be changed")
    with pytest.raises(Conflict, match="关闭"):
        manager.bring_to_front(terminal_id)


def test_send_multiline_and_require_observed_work_before_completion(setup):
    store, backend, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    assert backend.sent == ["修复登录\n增加测试"]
    assert store.get_task(task_id)["sent_at"]
    ticks(manager, 3)
    assert store.get_task(task_id)["status"] == "SENDING"
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    backend.screen = Screen(text="OpenAI Codex\nChanged login and tests\n›")
    manager.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    manager.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    assert store.get_task(task_id)["reserved"]


def test_codex_requires_new_worked_marker_before_completion(setup):
    store, backend, _, manager, _ = setup
    manager.settings = manager.settings.model_copy(update={"completion_stable_samples": 3})
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nChanged login and tests\n›")
    ticks(manager, 4)
    assert store.get_task(task_id)["status"] == "RUNNING"
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nChanged login and tests\n›")
    ticks(manager, 2)
    assert store.get_task(task_id)["status"] == "RUNNING"


def test_codex_completion_requires_quiet_confirmation_after_marker(setup):
    store, backend, clock, manager, _ = setup
    manager.settings = manager.settings.model_copy(
        update={"completion_stable_samples": 3, "completion_quiet_seconds": 6}
    )
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    manager.tick()
    clock.advance(2)
    manager.tick()
    assert store.get_task(task_id)["status"] == "SENDING"
    clock.advance(4)
    manager.tick()
    assert store.get_task(task_id)["status"] == "COMPLETED"


def test_verified_draft_can_receive_new_task_without_becoming_completion(setup):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text="OpenAI Codex\n› old", cursor_offset=18)
    task_id = submit(setup)
    ticks(manager)
    assert backend.sent == ["修复登录\n增加测试"]
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\n› unsent draft", cursor_offset=27)
    ticks(manager, 3)
    assert store.get_task(task_id)["status"] == "RUNNING"


def test_start_shell_wait_for_agent_ready_then_send(setup):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text="PS D:\\work>")
    task_id = submit(setup, agent="claude")
    ticks(manager)
    assert backend.sent == ["claude"]
    assert store.get_task(task_id)["status"] == "STARTING_AGENT"
    backend.screen = Screen(text="Claude Code v2\n❯")
    ticks(manager)
    assert backend.sent == ["claude", "修复登录\n增加测试"]


def test_login_during_start_never_pastes_task(setup):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text="PS D:\\work>")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nSign in to continue")
    manager.tick()
    assert store.get_task(task_id)["status"] == "WAITING_APPROVAL"
    backend.screen = Screen(text="OpenAI Codex\n›")
    ticks(manager, 4)
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"
    assert backend.sent == ["codex --no-alt-screen"]


def test_approval_after_task_can_resume_and_complete(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nDo you want to proceed?\n1. Yes\n2. No")
    manager.tick()
    assert store.get_task(task_id)["status"] == "WAITING_APPROVAL"
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nWork completed\n›")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "text", ["arbitrary output", "Claude Code\n❯", "OpenAI Codex\n• Working (esc to interrupt)"]
)
def test_unknown_wrong_agent_or_busy_never_receives_input(setup, text):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text=text)
    task_id = submit(setup)
    ticks(manager, 4)
    assert backend.sent == []
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"


def test_long_running_task_retains_reservation(setup):
    store, backend, clock, manager, terminal_id = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    clock.advance(31)
    manager.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    assert store.get_task(task_id)["tracking_overdue"]
    with pytest.raises(Conflict):
        store.create_task(TaskRequest(agent="codex", terminal_id=terminal_id, instruction="next"))


def timeout_running_task(setup):
    # Simulate a historical timeout record; new sent tasks continue tracking instead.
    store, backend, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    clock.advance(31)
    store.transition(task_id, Status.TIMEOUT, "task time limit reached; agent may still be running")
    manager.tick()
    assert store.get_task(task_id)["status"] == "TIMEOUT"
    return task_id


def test_timeout_releases_only_after_stable_idle_without_claiming_success(setup):
    store, backend, _, manager, terminal_id = setup
    task_id = timeout_running_task(setup)
    timed_out = store.get_task(task_id)
    ticks(manager, 3)
    assert store.get_task(task_id)["reserved"]
    backend.screen = Screen(text="OpenAI Codex\nTask finished later\n›")
    manager.tick()
    assert store.get_task(task_id)["reserved"]
    manager.tick()
    released = store.get_task(task_id)
    assert not released["reserved"]
    for field in ("status", "completed_at", "duration_seconds", "summary", "result_summary"):
        assert released[field] == timed_out[field]
    assert released["screenshot_status"] != "captured"
    assert backend.sent == ["修复登录\n增加测试"]
    assert any(log["action"] == "reservation_released" for log in store.logs(task_id=task_id))
    assert store.create_task(
        TaskRequest(agent="codex", terminal_id=terminal_id, instruction="next")
    )[1]


def test_existing_timeout_can_release_after_manager_restart(setup):
    store, backend, clock, manager, terminal_id = setup
    task_id = timeout_running_task(setup)
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()  # A single sample in the old process must not carry across restart.
    manager = Manager(manager.settings, store, backend, clock=clock)
    store.recover()
    manager.tick()
    assert store.get_task(task_id)["reserved"]
    manager.tick()
    assert not store.get_task(task_id)["reserved"]
    assert store.get_task(task_id)["status"] == "TIMEOUT"
    assert store.list_terminals()[0]["current_task_id"] is None
    backend.history_screenshot = lambda _: "history image"
    assert manager.history_screenshot(terminal_id, "codex") == "history image"
    assert backend.sent == ["修复登录\n增加测试"]


def test_history_screenshot_allows_reserved_busy_terminal(setup):
    store, backend, _, manager, terminal_id = setup
    submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    assert store.get_terminal(terminal_id)["screen_state"] == "busy"
    captured = []
    backend.history_screenshot = lambda window: captured.append(window) or "history image"
    assert manager.history_screenshot(terminal_id, "codex") == "history image"
    assert captured and captured[0].hwnd == backend.window.hwnd


@pytest.mark.parametrize(
    "screen",
    [
        Screen(text="OpenAI Codex\n• Working (esc to interrupt)"),
        Screen(text="OpenAI Codex\nDo you want to proceed?"),
        Screen(text="unrecognized output"),
        Screen(text="Claude Code\n❯"),
        Screen(text="OpenAI Codex\n› typed input"),
        Screen(text="OpenAI Codex\n›", blocked=True),
        Screen(text="OpenAI Codex\n›", tabs=2),
        Screen(text="OpenAI Codex\n›", panes=2),
        Screen(text="OpenAI Codex\n›", readable=False),
    ],
)
def test_timeout_idle_confirmation_restarts_after_unsafe_sample(setup, screen):
    store, backend, _, manager, _ = setup
    task_id = timeout_running_task(setup)
    ready = Screen(text="OpenAI Codex\nDone\n›")
    backend.screen = ready
    manager.tick()
    backend.screen = screen
    ticks(manager, 3)
    assert store.get_task(task_id)["reserved"]
    backend.screen = ready
    manager.tick()
    assert store.get_task(task_id)["reserved"]
    manager.tick()
    assert not store.get_task(task_id)["reserved"]


@pytest.mark.parametrize("operation", ["capture", "enumerate"])
def test_timeout_idle_confirmation_restarts_after_sampling_failure(setup, operation):
    store, backend, _, manager, _ = setup
    task_id = timeout_running_task(setup)
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()
    original = getattr(backend, operation)

    def fail(*_):
        raise OSError("sampling unavailable")

    setattr(backend, operation, fail)
    manager.tick()
    setattr(backend, operation, original)
    manager.tick()
    assert store.get_task(task_id)["reserved"]
    manager.tick()
    assert not store.get_task(task_id)["reserved"]


def test_timeout_requires_stable_output_and_configured_confirmation_count(setup):
    store, backend, _, manager, _ = setup
    task_id = timeout_running_task(setup)
    manager.settings.stable_samples = 3
    backend.screen = Screen(text="OpenAI Codex\nFirst output\n›")
    ticks(manager, 2)
    backend.screen = Screen(text="OpenAI Codex\nChanged output\n›")
    ticks(manager, 2)
    assert store.get_task(task_id)["reserved"]
    manager.tick()
    assert not store.get_task(task_id)["reserved"]


@pytest.mark.parametrize("change", ["hidden", "identity", "confidence"])
def test_timeout_never_releases_an_unverified_window(setup, change):
    from dataclasses import replace

    store, backend, _, manager, _ = setup
    task_id = timeout_running_task(setup)
    backend.screen = Screen(text="OpenAI Codex\nDone\n›")
    manager.tick()
    if change == "hidden":
        backend.windows = [replace(backend.window, visible=False)]
    elif change == "identity":
        backend.windows = [replace(backend.window, window_token=999)]
    else:
        manager.settings.minimum_confidence = 0.99
    ticks(manager, 3)
    assert store.get_task(task_id)["reserved"]


def test_unsent_timeout_keeps_reservation_for_manual_inspection(setup):
    store, _, clock, manager, _ = setup
    task_id = submit(setup)
    manager.tick()
    clock.advance(31)
    manager.tick()
    ticks(manager, 4)
    task = store.get_task(task_id)
    assert task["status"] == "TIMEOUT" and not task["sent_at"] and task["reserved"]


@pytest.mark.parametrize("status", ["FAILED", "CANCELLED", "NEEDS_MANUAL_CHECK"])
def test_other_stopped_tasks_keep_their_manual_release_requirement(setup, status):
    from terminal_agent.models import Status

    store, _, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    store.transition(task_id, Status(status), "manual inspection required")
    ticks(manager, 4)
    assert store.get_task(task_id)["reserved"]


def test_missing_window_and_send_error_do_not_retry(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    backend.fail_send = True
    ticks(manager, 5)
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"
    assert not backend.sent
    assert store.get_task(task_id)["reserved"]


def test_input_failure_explains_stage_without_retry_or_releasing_window(setup):
    from terminal_agent.windows import InputError

    store, backend, _, manager, _ = setup
    task_id = submit(setup)

    def fail(*_, **kwargs):
        raise InputError("native input failed at clipboard snapshot (com_error, HRESULT=-1)")

    backend.send = fail
    ticks(manager, 3)
    task = store.get_task(task_id)
    assert task["status"] == "NEEDS_MANUAL_CHECK"
    assert "clipboard snapshot" in task["summary"]
    assert task["reserved"]
    assert not backend.sent


def test_disappearance_fails_task(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.windows = []
    manager.tick()
    assert store.get_task(task_id)["status"] == "FAILED"


def test_active_task_advances_before_unrelated_windows_are_sampled(setup):
    from terminal_agent.models import RawWindow

    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    passive = [
        RawWindow(20 + i, 200 + i, "WindowsTerminal.exe", 1.0, f"idle-{i}") for i in range(3)
    ]
    backend.windows = passive + [backend.window]
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    captured = []

    def capture(window):
        captured.append((window.hwnd, store.get_task(task_id)["status"]))
        return backend.screen

    backend.capture = capture
    manager.tick()
    assert captured[0][0] == 10
    assert len(captured) == 2, "only one passive window may delay the next active sample"
    assert captured[1][1] == "RUNNING", "publish active status before reading a passive window"


def test_passive_windows_rotate_without_starving_active_task(setup):
    from terminal_agent.models import RawWindow

    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    passive = [
        RawWindow(20 + i, 200 + i, "WindowsTerminal.exe", 1.0, f"idle-{i}") for i in range(3)
    ]
    backend.windows = passive + [backend.window]
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    captured = []

    def capture(window):
        captured.append(window.hwnd)
        return backend.screen

    backend.capture = capture
    ticks(manager, 3)
    assert captured.count(10) == 3
    assert sorted(w for w in captured if w != 10) == [20, 21, 22]
    assert store.get_task(task_id)["status"] == "RUNNING"


def test_passive_rotation_survives_windows_changing_z_order(setup):
    from terminal_agent.models import RawWindow

    _, backend, _, manager, _ = setup
    submit(setup)
    ticks(manager)
    passive = [
        RawWindow(20 + i, 200 + i, "WindowsTerminal.exe", 1.0, f"idle-{i}") for i in range(2)
    ]
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    captured = []

    def capture(window):
        captured.append(window.hwnd)
        return backend.screen

    backend.capture = capture
    backend.windows = passive + [backend.window]
    manager.tick()
    backend.windows = list(reversed(passive)) + [backend.window]
    manager.tick()
    assert sorted(w for w in captured if w != 10) == [20, 21]


def test_unchanged_prompt_becomes_manual_check_not_success(setup):
    store, _, clock, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    clock.advance(11)
    manager.tick()
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"


def test_new_error_before_ready_prompt_is_failure_and_keeps_reservation(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nError: API request failed\n›")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "FAILED"
    assert store.get_task(task_id)["reserved"]


@pytest.mark.parametrize("progress", ["", "• Ran pytest\n168 passed\n"])
def test_recovered_tool_error_does_not_fail_successful_task(setup, progress):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(
        text="OpenAI Codex\nError: Access denied: preview.png\n"
        + progress
        + "Worked for 2s\n已完成四项优化，168 项测试通过。\n›"
    )
    manager.tick()
    assert store.get_task(task_id)["status"] == "RUNNING"
    manager.tick()
    task = store.get_task(task_id)
    assert task["status"] == "COMPLETED"
    assert not task["reserved"]
    assert "168 项测试通过" in task["result_summary"]


def test_history_error_does_not_poison_new_successful_task(setup):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text="OpenAI Codex\nError: old request failed\n›")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(
        text="OpenAI Codex\nError: old request failed\n• Working (esc to interrupt)"
    )
    manager.tick()
    backend.screen = Screen(
        text="OpenAI Codex\nError: old request failed\nWorked for 2s\nNew task done\n›"
    )
    ticks(manager)
    assert store.get_task(task_id)["status"] == "COMPLETED"


def test_approval_can_return_directly_to_ready_after_observed_work(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nDo you want to proceed?\n1. Yes\n2. No")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nTask finished\n›")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "COMPLETED"


def test_agent_exit_back_to_shell_is_failure(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="PS D:\\work>")
    manager.tick()
    assert store.get_task(task_id)["status"] == "FAILED"
    assert store.get_task(task_id)["reserved"]


def test_persistent_enumeration_failure_before_execution_requires_manual_check(setup):
    store, backend, clock, manager, terminal_id = setup
    task_id = submit(setup)
    ticks(manager)

    def fail():
        raise OSError("EnumWindows unavailable")

    backend.enumerate = fail
    manager.tick()
    assert store.get_terminal(terminal_id)["present"]
    assert store.get_task(task_id)["status"] == "SENDING"
    clock.advance(11)
    manager.tick()
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"


def test_local_result_excerpt_is_not_in_feishu_notification(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nPRIVATE_RESULT summary\n›")
    ticks(manager)
    assert "PRIVATE_RESULT" in store.get_task(task_id)["result_summary"]
    assert all("PRIVATE_RESULT" not in row["payload"] for row in store.pending_notifications(1e12))


@pytest.mark.parametrize("modern", [False, True])
def test_worked_for_finishes_fast_codex_task_even_when_running_sample_was_missed(setup, modern):
    store, backend, _, manager, _ = setup

    def screen(output):
        if not modern:
            return Screen(text=f"OpenAI Codex\n{output}\n›")
        prompt = "› Ask Codex to do anything"
        text = (
            f"{output}\n\n{prompt}\nGPT-6.1-Sol high · D:\\work\\example"
            "\n← for agents · ? for shortcuts"
        )
        return Screen(text=text, cursor_offset=text.index(prompt) + 2)

    backend.screen = screen("Previous answer")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = screen("Worked for 2s • 01:01\n修复完成，测试通过")
    manager.tick()
    assert store.get_task(task_id)["status"] == "SENDING"
    manager.tick()
    task = store.get_task(task_id)
    assert task["status"] == "COMPLETED"
    assert not task["reserved"]
    assert "Worked for" in task["summary"]
    assert "修复完成" in task["result_summary"]
    assert task["time_basis"] == "sent_at"
    assert all("修复完成" not in row["payload"] for row in store.pending_notifications(1e12))


def test_codex_completes_after_collapsed_historical_tool_code_block(setup):
    store, backend, clock, manager, _ = setup
    history = (
        '• Called browser\n    ```json\n    {"ok": true}\n'
        "    +2 lines (ctrl+t to view transcript)\n"
        "• Previous answer\n  Worked for 8m 28s • 13:58\n"
    )

    def screen(output):
        prompt = "› Ask Codex to do anything"
        text = f"{history}{output}\n\n{prompt}\nGPT-6.1-Sol high · D:\\work\\example"
        return Screen(text=text, cursor_offset=text.index(prompt) + 2)

    backend.screen = screen("")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = screen("• Working (esc to interrupt)")
    manager.tick()
    backend.screen = screen("• 默认超时是 30 分钟\n  Worked for 1m 8s • 14:00")
    ticks(manager)
    clock.advance(11)
    manager.tick()
    assert store.get_task(task_id)["status"] == "COMPLETED"
    assert not store.get_task(task_id)["reserved"]


def test_old_worked_for_does_not_finish_a_new_task(setup):
    store, backend, clock, manager, _ = setup
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s • 01:01\nOld answer\n›")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s • 01:01\nOld answer\nNew text\n›")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "SENDING"
    clock.advance(11)
    manager.tick()
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"
    assert store.get_task(task_id)["reserved"]


def test_worked_for_does_not_override_new_error(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nError: API failed\nWorked for 2s • 01:01\n›")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "FAILED"
    assert store.get_task(task_id)["reserved"]


@pytest.mark.parametrize(
    "screen",
    [
        Screen(text="OpenAI Codex\nWorked for 2s • 01:01\n◦ Working (esc to interrupt)"),
        Screen(text="OpenAI Codex\nWorked for 2s • 01:01\nDo you want to proceed?"),
        Screen(text="OpenAI Codex\nWorked for 2s • 01:01\n› typed input"),
    ],
)
def test_worked_for_requires_a_ready_terminal(setup, screen):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = screen
    ticks(manager)
    assert store.get_task(task_id)["status"] != "COMPLETED"
    assert store.get_task(task_id)["reserved"]


def test_codex_worked_for_marker_does_not_apply_to_claude(setup):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text="Claude Code\n❯")
    task_id = submit(setup, agent="claude")
    ticks(manager)
    backend.screen = Screen(text="Claude Code\nWorked for 2s\nDone\n❯")
    ticks(manager)
    assert store.get_task(task_id)["status"] == "SENDING"


@pytest.mark.parametrize("agent", ["codex", "claude"])
@pytest.mark.parametrize(
    "command", ["/status", "/diff", "/compact", "/clear", "/new", "/model", "/help"]
)
def test_native_command_waits_for_stable_response_then_notifies_completion(setup, command, agent):
    store, backend, _, manager, target = setup
    banner, prompt = ("OpenAI Codex", "›") if agent == "codex" else ("Claude Code", "❯")
    backend.screen = Screen(text=f"{banner}\nPrevious conversation\n{prompt}")
    task, _ = store.create_task(TaskRequest(agent=agent, terminal_id=target, instruction=command))
    ticks(manager)
    result = store.get_task(task["task_id"])
    assert result["input_kind"] == "command" and result["status"] == "SENDING"
    assert result["sent_at"] and result["reserved"] and store.active_tasks()
    assert store.get_terminal(target)["screen_state"] == "unknown"
    ticks(manager, 3)
    assert store.get_task(task["task_id"])["status"] == "SENDING"
    with pytest.raises(Conflict):
        store.create_task(TaskRequest(agent=agent, terminal_id=target, instruction="next"))
    response = "" if command in {"/clear", "/new"} else "Command response\n"
    backend.screen = Screen(text=f"{banner}\n{response}{prompt}")
    manager.tick()
    assert store.get_task(task["task_id"])["status"] != "COMPLETED"
    manager.tick()
    result = store.get_task(task["task_id"])
    assert result["status"] == "COMPLETED" and not result["reserved"]
    assert result["screenshot_status"] == "captured" and backend.screenshots
    assert result["completion_source"] == "keyword"
    assert [h["status"] for h in store.history(task["task_id"])] == [
        "RECEIVED",
        "LOCATING",
        "READY",
        "SENDING",
        "COMPLETED",
    ]
    statuses = [
        json.loads(row["payload"])["status"] for row in store.pending_notifications(time.time())
    ]
    assert statuses.count("COMPLETED") == 1 and "COMMAND_SENT" not in statuses
    ticks(manager, 3)
    assert backend.sent == [command] and len(backend.screenshots) == 1


def test_native_command_completion_waits_for_quiet_and_resets_on_interruption(setup):
    store, backend, clock, manager, target = setup
    manager.settings = manager.settings.model_copy(update={"completion_quiet_seconds": 6})
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/compact")
    )
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nCompacted conversation\n›")
    ticks(manager, 2)
    clock.advance(5)
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "SENDING"
    backend.screen = Screen(readable=False)
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nCompacted conversation\n›")
    clock.advance(1)
    manager.tick()
    assert store.get_task(task["task_id"])["status"] != "COMPLETED"
    clock.advance(6)
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize("command", ["/compact", "/clear"])
def test_native_command_echo_and_footer_redraw_are_not_completion_evidence(setup, command):
    store, backend, _, manager, target = setup
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction=command))
    ticks(manager)
    backend.screen = Screen(text=f"OpenAI Codex v1\n› {command}\n\n›")
    ticks(manager, 4)
    assert store.get_task(task["task_id"])["status"] == "SENDING"


def test_native_command_context_counter_redraw_is_not_completion_evidence(setup):
    from .test_detector import modern_codex_screen

    store, backend, _, manager, target = setup
    baseline = modern_codex_screen("Previous conversation")
    backend.screen = baseline
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/compact")
    )
    ticks(manager)
    backend.screen = Screen(
        text=baseline.text.replace("·", "· 95% context left ·", 1),
        cursor_offset=baseline.cursor_offset,
    )
    ticks(manager, 3)
    assert store.get_task(task["task_id"])["status"] == "SENDING"


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_native_compact_can_complete_after_busy_even_with_unchanged_final_output(setup, agent):
    store, backend, _, manager, target = setup
    banner, prompt = ("OpenAI Codex", "›") if agent == "codex" else ("Claude Code", "❯")
    baseline = Screen(text=f"{banner}\n{prompt}")
    backend.screen = baseline
    task, _ = store.create_task(
        TaskRequest(agent=agent, terminal_id=target, instruction="/compact")
    )
    ticks(manager)
    backend.screen = Screen(text=f"{banner}\nWorking (esc to interrupt)")
    ticks(manager)
    assert store.get_task(task["task_id"])["status"] == "RUNNING"
    backend.screen = baseline
    ticks(manager)
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_native_compact_progress_with_old_prompt_does_not_complete(setup, agent):
    store, backend, clock, manager, target = setup
    banner, prompt = ("OpenAI Codex", "›") if agent == "codex" else ("Claude Code", "❯")
    backend.screen = Screen(text=f"{banner}\n{prompt}")
    task, _ = store.create_task(
        TaskRequest(agent=agent, terminal_id=target, instruction="/compact")
    )
    ticks(manager)
    backend.screen = Screen(text=f"{banner}\n◦ Compacting conversation…\n{prompt}")
    ticks(manager, 3)
    clock.advance(8)
    ticks(manager)
    assert store.get_task(task["task_id"])["status"] == "RUNNING"
    assert not backend.screenshots
    backend.screen = Screen(text=f"{banner}\nContext compacted\n{prompt}")
    ticks(manager)
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


def test_native_model_menu_waits_for_user_even_with_old_prompt_visible(setup):
    store, backend, clock, manager, target = setup
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/model")
    )
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\nSelect model\nEnter to select · Esc to cancel\n›")
    ticks(manager, 3)
    assert store.get_task(task["task_id"])["status"] == "WAITING_APPROVAL"
    clock.advance(12)
    ticks(manager)
    assert store.get_task(task["task_id"])["reserved"]
    backend.screen = Screen(text="OpenAI Codex\nModel selected\n›")
    ticks(manager)
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "screen,expected",
    [
        (Screen(text="OpenAI Codex\nerror: command failed\n›"), "FAILED"),
        (Screen(text="OpenAI Codex\nDo you want to proceed?"), "WAITING_APPROVAL"),
        (Screen(text="PS D:\\work>"), "FAILED"),
        (Screen(text="OpenAI Codex\nresponse\n› draft"), "SENDING"),
        (Screen(text="OpenAI Codex\nresponse\n›", blocked=True), "SENDING"),
    ],
)
def test_native_commands_do_not_complete_in_unsafe_or_failed_states(setup, screen, expected):
    store, backend, _, manager, target = setup
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/compact")
    )
    ticks(manager)
    backend.screen = screen
    ticks(manager, 3)
    result = store.get_task(task["task_id"])
    assert result["status"] == expected and result["reserved"] and not backend.screenshots


def test_native_command_without_response_requires_inspection_without_resending(setup):
    store, backend, clock, manager, target = setup
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/clear")
    )
    ticks(manager)
    clock.advance(31)
    ticks(manager)
    result = store.get_task(task["task_id"])
    assert result["status"] == "NEEDS_MANUAL_CHECK" and result["reserved"]
    assert backend.sent == ["/clear"] and not backend.screenshots


def test_native_review_keeps_normal_execution_tracking(setup):
    store, backend, _, manager, target = setup
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/review")
    )
    ticks(manager)
    result = store.get_task(task["task_id"])
    assert result["input_kind"] == "task" and result["status"] == "SENDING"
    assert result["reserved"] and backend.sent == ["/review"]


@pytest.mark.parametrize(
    "command", ["/made-up", "/review current changes", "Please explain /clear"]
)
def test_unlisted_commands_and_prose_keep_normal_tracking(setup, command):
    store, _, _, manager, target = setup
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction=command))
    ticks(manager)
    assert store.get_task(task["task_id"])["status"] == "SENDING"
    assert store.get_task(task["task_id"])["input_kind"] == "task"


def test_native_command_input_failure_keeps_reservation_and_never_retries(setup):
    store, backend, _, manager, target = setup
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/clear")
    )
    backend.fail_send = True
    ticks(manager, 4)
    assert store.get_task(task["task_id"])["status"] == "NEEDS_MANUAL_CHECK"
    assert store.get_task(task["task_id"])["reserved"] and not backend.sent
