import json

import httpx
import pytest

from terminal_agent.config import FeishuSettings, Settings
from terminal_agent.feishu import Notifier
from terminal_agent.feishu_cards import FeishuCards
from terminal_agent.feishu_chat import FeishuChat
from terminal_agent.models import RawWindow, Screen, TaskRequest
from terminal_agent.recovery import record_notice
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import Clock, FakeWindows


class Fleet(FakeWindows):
    def __init__(self):
        super().__init__()
        self.windows = [
            RawWindow(n, n * 10, "WindowsTerminal.exe", 1, f"Agent {n}") for n in (10, 20, 30)
        ]
        self.screens = {w.hwnd: Screen(text="OpenAI Codex v1\n›") for w in self.windows}
        self.deliveries = []

    def capture(self, window):
        return self.screens[window.hwnd]

    def send(self, window, text, guard, **kwargs):
        super().send(window, text, guard, **kwargs)
        self.deliveries.append((window.hwnd, text))


@pytest.fixture
def fleet(tmp_path):
    store = Store(tmp_path / "recovery.db")
    backend, clock = Fleet(), Clock()
    settings = Settings(timeout_seconds=60, completion_stable_samples=2, completion_quiet_seconds=0)
    manager = Manager(settings, store, backend, clock=clock, wall_clock=clock)
    manager.refresh()
    tasks = [
        store.create_task(
            TaskRequest(agent="codex", terminal_id=t["terminal_id"], instruction="完成当前任务")
        )[0]["task_id"]
        for t in store.list_terminals()
    ]
    manager.tick()
    manager.tick()
    yield store, backend, clock, manager, tasks
    store.close()


def interrupt(fleet):
    store, backend, clock, manager, tasks = fleet
    for window in backend.windows:
        backend.screens[window.hwnd] = Screen(
            text="OpenAI Codex v1\nYou've hit your usage limit. Try again later.\n›"
        )
    manager.tick()
    assert [store.get_task(t)["status"] for t in tasks] == ["WAITING_RECOVERY"] * 3
    clock.advance(5)
    manager.tick()


def test_shared_quota_round_robin_and_backoff(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    for interval, hwnd in [(600, 10), (900, 20), (1200, 30), (1800, 10), (1800, 20)]:
        due = store.get_task(tasks[0])["recovery_next_at"]
        clock.value = due - 1
        manager.tick()
        before = len(backend.sent)
        clock.advance(1)
        manager.tick()
        assert len(backend.sent) == before + 1
        assert backend.deliveries[-1][0] == hwnd
        assert all(store.get_task(t)["status"] != "TIMEOUT" for t in tasks)
        backend.screens[hwnd] = Screen(
            text=backend.screens[hwnd].text[:-1] + "API Error: 429 Too Many Requests\n›"
        )
        manager.tick()
        assert all(store.get_task(t)["status"] == "WAITING_RECOVERY" for t in tasks)
        next_due = store.get_task(tasks[0])["recovery_next_at"]
        expected = {600: 900, 900: 1200, 1200: 1800, 1800: 1800}[interval]
        assert next_due - clock() == expected
        clock.advance(5)
        manager.tick()


def test_busy_is_not_recovered_and_success_releases_other_terminals_one_at_a_time(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    backend.screens[10] = Screen(text="OpenAI Codex v1\n• Working (esc to interrupt)")
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "RECOVERING"
    assert len(backend.sent) == 4
    backend.screens[10] = Screen(
        text="OpenAI Codex v1\n• Ran pytest\nTests passed\nWorked for 2s\n›"
    )
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "RUNNING"
    assert len(backend.sent) == 4
    clock.advance(10)
    manager.tick()
    assert backend.deliveries[-1][0] == 20
    assert len(backend.sent) == 5
    backend.screens[20] = Screen(
        text=backend.screens[20].text[:-1] + "API Error: 429 rate limit\n›"
    )
    manager.tick()
    assert store.get_task(tasks[1])["status"] == "WAITING_RECOVERY"
    assert store.get_task(tasks[2])["recovery_next_at"] == 1210


def test_restart_preserves_waiting_queue_and_skips_drafts(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    store.recover()
    assert store.get_task(tasks[0])["status"] == "WAITING_RECOVERY"
    manager = Manager(manager.settings, store, backend, clock=clock, wall_clock=clock)
    backend.screens[10] = Screen(text="OpenAI Codex v1\n› user draft", cursor_offset=34)
    clock.value = 600
    manager.tick()
    clock.advance(5)
    manager.tick()
    assert backend.deliveries[-1][0] == 20
    assert store.get_task(tasks[0])["status"] == "WAITING_RECOVERY"
    store.recover()
    assert store.get_task(tasks[1])["status"] == "NEEDS_MANUAL_CHECK"
    assert len(backend.sent) == 4


@pytest.mark.parametrize(
    "error",
    [
        "API Error: 401 Unauthorized",
        "API Error: 429 insufficient_quota: billing balance exhausted",
        "pytest failed: test_rate_limit: request timed out",
    ],
)
def test_permanent_errors_and_tool_output_are_not_auto_recovered(fleet, error):
    store, backend, _, manager, tasks = fleet
    backend.screens[10] = Screen(text=f"OpenAI Codex v1\n{error}\n›")
    manager.tick()
    assert store.get_task(tasks[0])["status"] != "WAITING_RECOVERY"
    assert len(backend.sent) == 3


@pytest.mark.parametrize("error", ["Error: connection timed out", "API Error: 429 rate limit"])
def test_final_response_after_recovered_request_error_does_not_enter_recovery(fleet, error):
    store, backend, _, manager, tasks = fleet
    backend.screens[10] = Screen(
        text=f"OpenAI Codex v1\n{error}\nWorked for 2s\n已完成优化，测试通过\n›"
    )
    manager.tick()
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "COMPLETED"
    assert len(backend.sent) == 3
    assert manager.recovery.entry(tasks[0]) is None


def test_cancel_and_wait_limit_prevent_automatic_input(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    manager.cancel(tasks[0])
    clock.value = 86401
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "CANCELLED"
    assert all(store.get_task(t)["status"] == "NEEDS_MANUAL_CHECK" for t in tasks[1:])
    assert len(backend.sent) == 3


def test_recovery_notifications_are_durable_ordered_events(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    backend.screens[10] = Screen(text="OpenAI Codex v1\n• Ran pytest\nWorked for 2s\n›")
    manager.tick()
    payloads = [json.loads(n["payload"]) for n in store.pending_notifications(clock())]
    events = [p for p in payloads if p.get("recovery_event") and p["task_id"] == tasks[0]]
    assert [p["recovery_event"] for p in events] == ["interrupted", "recovered"]
    assert events[0]["occurred_at"] != events[1]["occurred_at"]
    assert "Agent 10" in events[0]["terminal_name"]
    assert all("instruction" not in p for p in events)


def test_private_notifications_retry_snapshots_and_respect_revoked_routes(fleet):
    store, backend, clock, manager, tasks = fleet
    settings = FeishuSettings(app_id="app_one", app_secret="secret")
    store.bind_feishu("app_one", "owner", "private")
    store.db.execute(
        "INSERT INTO feishu_task_routes(task_id,app_id,user_id,chat_id) VALUES(?,?,?,?)",
        (tasks[0], "app_one", "owner", "private"),
    )
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    backend.screens[10] = Screen(text="OpenAI Codex v1\n• Ran pytest\nWorked for 2s\n›")
    manager.tick()
    sent, attempted = [], []
    available = False

    def transport(request):
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "token", "expire": 7200}
            )
        body = json.loads(request.content)
        attempted.append(body)
        if not available:
            return httpx.Response(503)
        sent.append(body)
        return httpx.Response(200, json={"code": 0})

    chat = FeishuChat(store, lambda *_: None, lambda: 0.9)
    cards = FeishuCards(chat, lambda *_: None, clock=clock)
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        notifier = Notifier(settings, store, client=client, clock=clock)
        notifier.wait = lambda seconds: False
        cards.flush_results(settings, notifier)
        failed_attempts = len(attempted)
        assert failed_attempts > 0 and not sent
        cards.flush_results(settings, notifier)
        assert len(attempted) == failed_attempts
        available = True
        clock.advance(3)
        cards.flush_results(settings, notifier)
        cards.flush_results(settings, notifier)
        assert len(sent) == 2
        assert "等待自动恢复" in json.loads(sent[0]["content"])["text"]
        assert "已恢复执行" in json.loads(sent[1]["content"])["text"]
        assert attempted[0]["uuid"] == sent[0]["uuid"]
        assert sent[0]["receive_id"] == sent[1]["receive_id"] == "private"
        assert sent[0]["uuid"] != sent[1]["uuid"]

        # Another interruption must not be sent after the conversation is revoked.
        backend.screens[10] = Screen(
            text=backend.screens[10].text[:-1] + "API Error: 429 rate limit\n›"
        )
        manager.tick()
        store._revoke_feishu_bindings("app_one")
        cards.flush_results(settings, notifier)
        assert len(sent) == 2


@pytest.mark.parametrize("blocked", ["failure", "backoff"])
@pytest.mark.parametrize("other_notification", ["recovery", "result"])
def test_failed_conversation_does_not_block_other_notifications(fleet, blocked, other_notification):
    store, _, clock, manager, tasks = fleet
    settings = FeishuSettings(app_id="app_one", app_secret="secret")
    for task_id, user, chat_id in (
        (tasks[0], "owner", "broken"),
        (tasks[1], "other", "healthy"),
        (tasks[2], "owner", "broken"),
    ):
        store.bind_feishu(settings.app_id, user, chat_id)
        store.db.execute(
            "INSERT INTO feishu_task_routes(task_id,app_id,user_id,chat_id) VALUES(?,?,?,?)",
            (task_id, settings.app_id, user, chat_id),
        )
    record_notice(store, tasks[0], "interrupted", "first interruption", clock())
    record_notice(store, tasks[0], "recovered", "execution resumed", clock())
    manager.cancel(tasks[0])
    manager.cancel(tasks[2])
    if other_notification == "recovery":
        record_notice(store, tasks[1], "interrupted", "other interruption", clock())
    else:
        manager.cancel(tasks[1])
    if blocked == "backoff":
        store.db.execute(
            "UPDATE recovery_notifications SET next_attempt=100 WHERE id="
            "(SELECT MIN(id) FROM recovery_notifications)"
        )

    unavailable = True
    attempted, delivered = [], []

    def transport(request):
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "token", "expire": 7200}
            )
        body = json.loads(request.content)
        attempted.append(body)
        if unavailable and body["receive_id"] == "broken":
            return httpx.Response(400, json={"code": 230001, "msg": "chat unavailable"})
        delivered.append(body)
        return httpx.Response(200, json={"code": 0})

    chat = FeishuChat(store, lambda *_: None, lambda: 0.9)
    cards = FeishuCards(chat, lambda *_: None, clock=clock)
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        notifier = Notifier(settings, store, client=client, clock=clock)
        cards.flush_results(settings, notifier)
        assert [body["receive_id"] for body in delivered] == ["healthy"]
        cards.flush_results(settings, notifier)
        assert [body["receive_id"] for body in delivered] == ["healthy"]
        assert sum(body["receive_id"] == "broken" for body in attempted) == (
            1 if blocked == "failure" else 0
        )
        assert store.feishu_task_route(tasks[0])["last_status"] == ""
        assert store.feishu_task_route(tasks[2])["last_status"] == ""

        unavailable = False
        clock.advance(100)
        for _ in range(5):
            cards.flush_results(settings, notifier)
        recovered = [body for body in delivered if body["receive_id"] == "broken"]
        assert [body["msg_type"] for body in recovered] == [
            "text", "text", "interactive", "interactive",
        ]
        assert "first interruption" in json.loads(recovered[0]["content"])["text"]
        assert "execution resumed" in json.loads(recovered[1]["content"])["text"]
        assert store.feishu_task_route(tasks[0])["last_status"] == "CANCELLED"
        assert store.feishu_task_route(tasks[2])["last_status"] == "CANCELLED"


def test_uncertain_input_stops_without_replaying(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    backend.fail_send = True
    clock.value = 600
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "NEEDS_MANUAL_CHECK"
    assert len(backend.sent) == 3
    manager.tick()
    assert len(backend.sent) == 3


def test_reopened_database_preserves_rotation_and_deadline(fleet, tmp_path):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    backend.screens[10] = Screen(
        text=backend.screens[10].text[:-1] + "API Error: 429 rate limit\n›"
    )
    manager.tick()
    store.close()
    reopened = Store(tmp_path / "recovery.db")
    try:
        reopened.recover()
        manager = Manager(manager.settings, reopened, backend, clock=clock, wall_clock=clock)
        clock.value = 1490
        manager.tick()
        clock.advance(5)
        manager.tick()
        assert len(backend.sent) == 4
        clock.value = 1500
        manager.tick()
        assert backend.deliveries[-1][0] == 20
        assert reopened.get_task(tasks[1])["status"] == "RECOVERING"
    finally:
        reopened.close()


def test_new_quota_failure_stops_releasing_other_waiters(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    backend.screens[10] = Screen(text="OpenAI Codex v1\n• Ran pytest\nWorked for 2s\n›")
    manager.tick()
    backend.screens[10] = Screen(
        text=backend.screens[10].text[:-1] + "API Error: 429 rate limit\n›"
    )
    clock.advance(1)
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "WAITING_RECOVERY"
    clock.value = 610
    manager.tick()
    assert len(backend.sent) == 4
    assert store.get_task(tasks[1])["recovery_next_at"] == 1201


def test_disabled_recovery_leaves_request_failure_to_existing_handling(fleet):
    store, backend, clock, manager, tasks = fleet
    manager.settings.auto_recovery = False
    backend.screens[10] = Screen(text="OpenAI Codex v1\nAPI Error: 429 Too Many Requests\n›")
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "SENDING"
    clock.advance(61)
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "NEEDS_MANUAL_CHECK"
    assert len(backend.sent) == 3


@pytest.mark.parametrize(
    "message",
    [
        "You've hit your limit · resets later",
        "API Error: 429 Too Many Requests",
        "API Error: 503 Service unavailable",
        "API Error: Request timed out.",
        "Unable to connect to API (ECONNREFUSED)",
        "stream disconnected before completion: error sending request for url",
    ],
)
def test_cli_request_errors_enter_recovery_but_historical_errors_do_not(fleet, message):
    store, backend, _, manager, tasks = fleet
    backend.screens[10] = Screen(text=f"OpenAI Codex v1\n{message}\n›")
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "WAITING_RECOVERY"
    assert not manager.recovery.temporary_error(message, message)
    assert not manager.recovery.temporary_error("", f"```text\n{message}\n```\n›")
    assert not manager.recovery.temporary_error("", f"{message}\n• Ran pytest\n›")


def test_global_notifications_keep_interruption_ahead_of_recovery_after_delivery_failure(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    backend.screens[10] = Screen(text="OpenAI Codex v1\n• Ran pytest\nWorked for 2s\n›")
    manager.tick()
    # Keep just this task's recovery events in the global notification queue.
    store.db.execute(
        "DELETE FROM outbox WHERE task_id!=? OR json_extract(payload,'$.recovery_event') IS NULL",
        (tasks[0],),
    )
    settings = FeishuSettings(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test")
    attempts = []
    available = False

    def transport(request):
        text = json.loads(request.content)["content"]["text"]
        attempts.append(text)
        return httpx.Response(200, json={"code": 0}) if available else httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        notifier = Notifier(settings, store, client=client, clock=clock)
        notifier.wait = lambda seconds: False
        notifier.flush()
        failed_attempts = len(attempts)
        assert failed_attempts > 0
        notifier.flush()
        assert len(attempts) == failed_attempts
        available = True
        clock.advance(3)
        notifier.flush()
        assert len(attempts) == failed_attempts + 2
        assert "等待自动恢复" in attempts[failed_attempts]
        assert "已恢复执行" in attempts[failed_attempts + 1]


def test_claude_plain_reply_confirms_recovery_without_tool_calls(tmp_path):
    store = Store(tmp_path / "claude.db")
    backend, clock = FakeWindows("Claude Code\n❯"), Clock()
    manager = Manager(Settings(), store, backend, clock=clock, wall_clock=clock)
    try:
        manager.refresh()
        terminal = store.list_terminals()[0]
        task = store.create_task(
            TaskRequest(agent="claude", terminal_id=terminal["terminal_id"], instruction="检查进度")
        )[0]
        manager.tick()
        manager.tick()
        backend.screen = Screen(text="Claude Code\nAPI Error: 429 Too Many Requests\n❯")
        manager.tick()
        clock.advance(5)
        manager.tick()
        clock.value = 600
        manager.tick()
        backend.screen = Screen(text="Claude Code\nWorking (esc to interrupt)")
        manager.tick()
        assert store.get_task(task["task_id"])["status"] == "RECOVERING"
        backend.screen = Screen(text="Claude Code\n● 已核对，原任务已经完成。\n❯")
        manager.tick()
        assert store.get_task(task["task_id"])["status"] == "RUNNING"
    finally:
        store.close()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("■ Codex ran out of room in the model’s context window. private-data", "上下文"),
        ("API Error: 400 context_length_exceeded private-data", "上下文"),
        ("Context left until auto-compact: 0%", "正常"),
        ("API Error: 429 insufficient_quota private-data", "额度"),
        ("API Error: 401 Unauthorized private-data", "鉴权"),
        ("错误：上下文长度超出限制 private-data", "上下文"),
    ],
)
def test_new_manual_blockers_do_not_retry_or_leak(fleet, error, reason):
    store, backend, _, manager, tasks = fleet
    backend.screens[10] = Screen(text=f"OpenAI Codex v1\n{error}\n›")
    manager.tick()
    task = store.get_task(tasks[0])
    if reason == "正常":
        assert task["status"] not in {"NEEDS_MANUAL_CHECK", "WAITING_RECOVERY"}
        return
    assert task["status"] == "NEEDS_MANUAL_CHECK"
    assert reason in task["error"] and "private-data" not in task["error"]
    assert not manager.recovery.entry(tasks[0])


def test_context_exhaustion_during_backoff_cancels_input(fleet):
    store, backend, clock, manager, tasks = fleet
    interrupt(fleet)
    backend.screens[10] = Screen(text="OpenAI Codex v1\nContext window exceeded\n›")
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "NEEDS_MANUAL_CHECK"
    clock.advance(600)
    manager.tick()
    assert sum(hwnd == 10 for hwnd, _ in backend.deliveries) == 1


def test_recovery_attempt_budget_stops_repeated_temporary_error(fleet):
    store, backend, clock, manager, tasks = fleet
    manager.settings.recovery_max_attempts = 1
    interrupt(fleet)
    clock.value = 600
    manager.tick()
    assert store.get_task(tasks[0])["status"] == "RECOVERING"
    backend.screens[10] = Screen(text="OpenAI Codex v1\nAPI Error: 503 overloaded\n›")
    manager.tick()
    task = store.get_task(tasks[0])
    assert task["status"] == "NEEDS_MANUAL_CHECK" and "次数" in task["error"]
    assert task["recovery_attempts"] == 1
