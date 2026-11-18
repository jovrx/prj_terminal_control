"""Long tasks retain monitoring and deliver a reminder before their eventual result."""

import json
from types import SimpleNamespace

import pytest

from terminal_agent.config import FeishuSettings, Settings
from terminal_agent.feishu_cards import FeishuCards
from terminal_agent.feishu_chat import FeishuChat
from terminal_agent.models import Screen, Status, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import Clock, FakeWindows


@pytest.fixture
def tracking(tmp_path):
    store = Store(tmp_path / "tasks.db")
    backend, clock = FakeWindows(), Clock()
    manager = Manager(
        Settings(timeout_seconds=30, completion_stable_samples=2, completion_quiet_seconds=0),
        store, backend, clock=clock, wall_clock=clock,
    )
    manager.refresh()
    target = store.list_terminals()[0]["terminal_id"]
    settings = FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="test")
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    chat = FeishuChat(store, lambda *args: None, lambda: 0.9)
    cards = FeishuCards(chat, lambda *args: None, clock=clock)
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda chat_id, content, **kw: sent.append((content, kw["uuid"])),
        upload_image=lambda _: "img_result",
    )
    context = SimpleNamespace(
        store=store, backend=backend, clock=clock, manager=manager, target=target,
        settings=settings, cards=cards, sent=sent, notifier=notifier,
    )
    try:
        yield context
    finally:
        context.store.close()


def start(context, agent="codex", instruction="Analyze this project"):
    banner, prompt = ("OpenAI Codex", "›") if agent == "codex" else ("Claude Code", "❯")
    context.backend.screen = Screen(text=f"{banner}\n{prompt}")
    task, _ = context.store.create_task(
        TaskRequest(agent=agent, terminal_id=context.target, instruction=instruction),
        feishu_origin={
            "app_id": context.settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private",
        },
    )
    context.manager.tick()
    context.manager.tick()
    return task["task_id"]


def flush(context):
    return context.cards.flush_results(context.settings, context.notifier)


def complete(context, agent="codex"):
    text = "OpenAI Codex\nWorked for 2s\nDone\n›" if agent == "codex" else "Claude Code\nDone\n❯"
    context.backend.screen = Screen(text=text)
    context.manager.tick()
    context.manager.tick()


@pytest.mark.parametrize("agent,instruction", [
    ("codex", "Analyze this project"), ("claude", "Analyze this project"), ("codex", "/compact"),
])
def test_overdue_task_sends_one_reminder_then_delivers_completed_result(
    tracking, agent, instruction,
):
    c = tracking
    task_id = start(c, agent, instruction)
    banner = "OpenAI Codex" if agent == "codex" else "Claude Code"
    c.backend.screen = Screen(text=f"{banner}\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    task = c.store.get_task(task_id)
    assert task["status"] == "RUNNING" and task["reserved"]
    assert task["tracking_overdue"] and task["completed_at"] is None
    with pytest.raises(Conflict):
        c.store.create_task(TaskRequest(agent=agent, terminal_id=c.target, instruction="next"))
    flush(c)
    assert len(c.sent) == 1
    content = json.dumps(c.sent[0][0], ensure_ascii=False)
    assert "执行时间较长，继续跟踪" in content and "完成后" in content
    assert "超时，结果待确认" not in content
    for _ in range(3):
        c.manager.tick()
        flush(c)
    assert len(c.sent) == 1
    # Approval and resume must not cause a second long-running reminder.
    c.backend.screen = Screen(text=f"{banner}\nDo you want to proceed?")
    c.manager.tick()
    flush(c)
    assert c.store.get_task(task_id)["status"] == "WAITING_APPROVAL"
    c.backend.screen = Screen(text=f"{banner}\nWorking (esc to interrupt)")
    c.manager.tick()
    flush(c)
    assert len(c.sent) == 2
    complete(c, agent)
    flush(c)
    flush(c)
    assert len(c.sent) == 3
    assert c.store.get_task(task_id)["status"] == "COMPLETED"
    assert not c.store.get_task(task_id)["reserved"]
    assert "img_result" in json.dumps(c.sent[-1][0])
    assert c.backend.sent == [instruction]


def test_sending_task_without_busy_sample_keeps_waiting_after_deadline(tracking):
    c = tracking
    c.manager.settings.unknown_seconds = 120
    task_id = start(c)
    c.clock.advance(31)
    c.manager.tick()
    assert c.store.get_task(task_id)["status"] == "SENDING"
    flush(c)
    assert len(c.sent) == 1
    complete(c)
    flush(c)
    assert c.store.get_task(task_id)["status"] == "COMPLETED" and len(c.sent) == 2
    assert len(c.backend.sent) == 1


@pytest.mark.parametrize("restart_before_reminder", [False, True])
def test_restart_preserves_overdue_monitoring_and_reminder_deduplication(
    tracking, restart_before_reminder,
):
    c = tracking
    task_id = start(c)
    c.backend.screen = Screen(text="OpenAI Codex\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    if not restart_before_reminder:
        flush(c)
    database = c.store.db.execute("PRAGMA database_list").fetchone()[2]
    c.store.close()
    c.store = Store(database)
    c.store.recover()
    c.cards = FeishuCards(
        FeishuChat(c.store, lambda *args: None, lambda: 0.9), lambda *args: None, clock=c.clock,
    )
    c.manager = Manager(c.manager.settings, c.store, c.backend, clock=c.clock, wall_clock=c.clock)
    c.manager.tick()
    flush(c)
    assert c.store.get_task(task_id)["status"] == "RUNNING"
    assert len(c.sent) == 1
    complete(c)
    flush(c)
    assert c.store.get_task(task_id)["status"] == "COMPLETED" and len(c.sent) == 2
    assert len(c.backend.sent) == 1


def test_completion_at_deadline_sends_result_without_obsolete_reminder(tracking):
    c = tracking
    task_id = start(c)
    c.backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    flush(c)
    assert c.store.get_task(task_id)["status"] == "COMPLETED"
    assert len(c.sent) == 1 and "img_result" in json.dumps(c.sent[0][0])


@pytest.mark.parametrize("ending", ["closed", "failed", "cancelled"])
def test_long_running_task_still_stops_on_real_terminal_or_user_events(tracking, ending):
    c = tracking
    task_id = start(c)
    c.backend.screen = Screen(text="OpenAI Codex\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    if ending == "closed":
        c.backend.windows = []
    elif ending == "failed":
        c.backend.screen = Screen(text="OpenAI Codex\nerror: task failed\n›")
    else:
        c.store.transition(task_id, Status.CANCELLED, "user cancelled tracking")
    c.manager.tick()
    task = c.store.get_task(task_id)
    assert task["status"] == ("CANCELLED" if ending == "cancelled" else "FAILED")
    flush(c)
    assert len(c.sent) == 1
    assert "执行时间较长，继续跟踪" not in json.dumps(c.sent[0][0], ensure_ascii=False)
    assert len(c.backend.sent) == 1



def test_reminder_delivery_retries_with_same_id_then_stops(tracking):
    c = tracking
    task_id = start(c)
    c.backend.screen = Screen(text="OpenAI Codex\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    attempts = []

    def flaky_send(chat_id, content, **kwargs):
        attempts.append(kwargs["uuid"])
        if len(attempts) == 1:
            raise OSError("temporary network failure")
        c.sent.append((content, kwargs["uuid"]))

    c.notifier.send_card = flaky_send
    assert flush(c) is False
    assert not c.store.feishu_task_route(task_id)["overdue_notified"]
    flush(c)
    assert len(attempts) == 1
    c.clock.advance(2)
    assert flush(c) is True
    flush(c)
    assert attempts == [f"result:{task_id}:LONG_RUNNING"] * 2
    assert len(c.sent) == 1
    assert c.store.feishu_task_route(task_id)["overdue_notified"]
    complete(c)
    flush(c)
    assert len(c.sent) == 2 and "img_result" in json.dumps(c.sent[-1][0])


@pytest.mark.parametrize("failed_attempt", [False, True])
def test_completion_supersedes_an_undelivered_reminder(tracking, failed_attempt):
    c = tracking
    task_id = start(c)
    c.backend.screen = Screen(text="OpenAI Codex\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    if failed_attempt:
        original_send = c.notifier.send_card

        def fail_send(*args, **kwargs):
            raise OSError("temporary network failure")

        c.notifier.send_card = fail_send
        assert flush(c) is False
        c.notifier.send_card = original_send
        c.clock.advance(2)
    complete(c)
    flush(c)
    flush(c)
    assert c.store.get_task(task_id)["status"] == "COMPLETED"
    assert len(c.sent) == 1 and "img_result" in json.dumps(c.sent[0][0])
    assert c.sent[0][1] == f"result:{task_id}:COMPLETED"


def test_revoked_authorization_prevents_long_running_reminder(tracking):
    c = tracking
    task_id = start(c)
    c.backend.screen = Screen(text="OpenAI Codex\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    c.store.db.execute("DELETE FROM feishu_bindings")
    flush(c)
    assert not c.sent
    assert c.store.get_task(task_id)["status"] == "RUNNING"
    assert not c.store.feishu_task_route(task_id)["overdue_notified"]


def test_task_specific_wait_time_controls_reminder(tracking):
    c = tracking
    task_id = start(c)
    c.store.db.execute("UPDATE tasks SET timeout_seconds=60 WHERE task_id=?", (task_id,))
    c.backend.screen = Screen(text="OpenAI Codex\nWorking (esc to interrupt)")
    c.manager.tick()
    c.clock.advance(31)
    c.manager.tick()
    flush(c)
    assert not c.sent and not c.store.get_task(task_id)["tracking_overdue"]
    c.clock.advance(30)
    c.manager.tick()
    flush(c)
    assert len(c.sent) == 1 and c.store.get_task(task_id)["tracking_overdue"]
