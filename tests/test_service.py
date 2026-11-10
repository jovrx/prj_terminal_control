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
    assert backend.sent == ["codex"]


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


def test_disappearance_fails_task(setup):
    store, backend, _, manager, _ = setup
    task_id = submit(setup)
    ticks(manager)
    backend.windows = []
    manager.tick()
    assert store.get_task(task_id)["status"] == "FAILED"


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
