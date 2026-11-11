import pytest

from terminal_agent.config import Settings
from terminal_agent.models import Screen, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import Clock, FakeWindows


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "tasks.db")
    backend, clock = FakeWindows(), Clock()
    manager = Manager(Settings(timeout_seconds=30, unknown_seconds=10), store, backend, clock=clock)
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
    assert store.get_task(task_id)["status"] == "COMPLETED"
    assert store.get_task(task_id)["reserved"] == 0
    assert "Changed login and tests" in store.get_task(task_id)["result_summary"]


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
    backend.screen = Screen(text="OpenAI Codex\nWork completed\n›")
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


def test_timeout_retains_reservation(setup):
    store, _, clock, manager, terminal_id = setup
    task_id = submit(setup)
    ticks(manager)
    clock.advance(31)
    manager.tick()
    assert store.get_task(task_id)["status"] == "TIMEOUT"
    with pytest.raises(Conflict):
        store.create_task(TaskRequest(agent="codex", terminal_id=terminal_id, instruction="next"))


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

    def fail(*_):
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


def test_history_error_does_not_poison_new_successful_task(setup):
    store, backend, _, manager, _ = setup
    backend.screen = Screen(text="OpenAI Codex\nError: old request failed\n›")
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(
        text="OpenAI Codex\nError: old request failed\n• Working (esc to interrupt)"
    )
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nError: old request failed\nNew task done\n›")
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
    backend.screen = Screen(text="OpenAI Codex\nTask finished\n›")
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


def test_enumeration_failure_does_not_leave_active_task_unmonitored(setup):
    store, backend, _, manager, terminal_id = setup
    task_id = submit(setup)
    ticks(manager)

    def fail():
        raise OSError("EnumWindows unavailable")

    backend.enumerate = fail
    manager.tick()
    assert store.get_terminal(terminal_id)["present"]
    assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"


def test_local_result_excerpt_is_not_in_feishu_notification(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\nPRIVATE_RESULT summary\n›")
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


@pytest.mark.parametrize("command", ["/status", "/diff", "/compact", "/clear", "/model", "/help"])
def test_native_command_acknowledges_input_without_waiting_for_worked_for(setup, command):
    store, backend, _, manager, target = setup
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction=command))
    ticks(manager)
    result = store.get_task(task["task_id"])
    assert result["input_kind"] == "command" and result["status"] == "COMMAND_SENT"
    assert result["sent_at"] and not result["reserved"] and not store.active_tasks()
    assert store.get_terminal(target)["screen_state"] == "unknown"
    ticks(manager, 2)
    assert backend.sent == [command]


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
