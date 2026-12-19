"""Burst handling exercises real queues, HTTP requests and isolated bot workers."""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from terminal_agent.config import FeishuBotSettings, FeishuSettings, Settings
from terminal_agent.feishu import Notifier
from terminal_agent.feishu_runtime import FeishuFleet
from terminal_agent.models import Agent, Observation, RawWindow, ScreenState
from terminal_agent.storage import Conflict, Store

from .test_feishu_cards import click


@pytest.fixture
def delivery_fleet(tmp_path):
    settings = Settings(
        feishu=FeishuSettings(app_id="cli_one", app_secret="secret"),
        feishu_bots=[FeishuBotSettings(bot_id="second", app_id="cli_two", app_secret="secret")],
    )
    store = Store(tmp_path / "delivery.db")
    manager = SimpleNamespace(settings=settings)
    fleet = FeishuFleet(
        settings,
        store,
        manager,
        lambda *args: SimpleNamespace(close=lambda: None, status=lambda: {}, tick=lambda: None),
    )
    try:
        yield fleet, store
    finally:
        fleet.close()
        store.close()


def test_full_queue_returns_error_to_card_without_claiming_operation_was_accepted(delivery_fleet):
    fleet, store = delivery_fleet
    runtime = fleet.get("default")
    target = store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Terminal")])[0]
    store.observation(
        target["terminal_id"], Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
    )
    store.bind_feishu("cli_one", "ou_owner", "oc_private")
    workspace = runtime.cards._workspace(
        runtime.settings, "ou_owner", "oc_private", store.get_terminal(target["terminal_id"])
    )
    for index in range(100):
        runtime.enqueue_reply(runtime.settings, f"om_{index}", "queued")
    response = click(runtime.cards, runtime.settings, workspace, "回车")
    assert response["toast"]["type"] == "error"
    assert "未受理" in response["toast"]["content"]
    assert runtime.replies.qsize() == 100
    with pytest.raises(Conflict):
        runtime.enqueue_reply(runtime.settings, "om_overflow", "overflow")


def test_burst_read_requests_are_coalesced_but_terminal_keys_keep_their_order(delivery_fleet):
    fleet, _ = delivery_fleet
    runtime = fleet.get("default")
    for index in range(20):
        runtime.enqueue_reply(
            runtime.settings,
            "om_card",
            {
                "rescan": "same-card",
                "page": 0,
                "request_id": str(index),
            },
        )
    runtime.enqueue_reply(runtime.settings, "om_card", {"terminal_key": "token", "key": "up"})
    runtime.enqueue_reply(runtime.settings, "om_card", {"terminal_key": "token", "key": "enter"})
    assert runtime.replies.qsize() == 3
    queued = [runtime.replies.get_nowait()[2] for _ in range(3)]
    assert [item.get("key") for item in queued] == [None, "up", "enter"]


def test_slow_bot_does_not_delay_later_messages_to_another_bot(delivery_fleet, monkeypatch):
    fleet, _ = delivery_fleet
    slow, fast = fleet.get("default"), fleet.get("second")
    entered, release, delivered = threading.Event(), threading.Event(), threading.Event()
    received = []

    def blocked(message, content):
        entered.set()
        assert release.wait(5)

    def receive(message, content):
        received.append(content)
        delivered.set()

    monkeypatch.setattr(slow.notifier, "reply", blocked)
    monkeypatch.setattr(fast.notifier, "reply", receive)
    for runtime in (slow, fast):
        monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
    slow.enqueue_reply(slow.settings, "om_slow", "slow")
    try:
        fleet.dispatch_notifications()
        assert entered.wait(2)
        fast.enqueue_reply(fast.settings, "om_fast", "fast")
        assert delivered.wait(2)
        assert received == ["fast"]
    finally:
        release.set()


def test_merge_repair_does_not_block_replies_for_same_bot(delivery_fleet, monkeypatch):
    fleet, _ = delivery_fleet
    runtime = fleet.get("default")
    repairing, release, replied = threading.Event(), threading.Event(), threading.Event()

    def repair(settings, payload, notifier, manager, *, active):
        assert active()
        repairing.set()
        assert release.wait(5)

    monkeypatch.setattr(runtime.cards.development, "deliver", repair)
    monkeypatch.setattr(runtime.notifier, "reply", lambda *args: replied.set())
    monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
    runtime.enqueue_reply(runtime.settings, "om_repair", {"repair_merge": True})
    try:
        runtime.start_delivery()
        assert repairing.wait(2)
        runtime.enqueue_reply(runtime.settings, "om_normal", "ordinary reply")
        assert replied.wait(2)
    finally:
        release.set()


@pytest.mark.parametrize("failure", ["rate_limit", "business_rate_limit", "server", "network"])
def test_transient_http_failure_retries_same_message_uuid(failure, caplog):
    requests, waits = [], []

    def server(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            if failure == "network":
                raise httpx.ReadTimeout("PRIVATE_CONTENT", request=request)
            if failure == "rate_limit":
                return httpx.Response(429, headers={"Retry-After": "3", "X-Tt-Logid": "trace-123"})
            if failure == "server":
                return httpx.Response(503)
            return httpx.Response(200, json={"code": 99991400, "msg": "PRIVATE_CONTENT"})
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        notifier = Notifier(FeishuSettings(app_id="app", app_secret="secret"), None, client=client)
        notifier.token, notifier.token_expiry = "token", float("inf")
        notifier.wait = lambda seconds: waits.append(seconds) or False
        notifier.send_card("oc_private", {"title": "PRIVATE_CONTENT"}, uuid="operation-1")
    assert len(requests) == 2
    assert requests[0]["uuid"] == requests[1]["uuid"]
    assert requests[0]["content"] == requests[1]["content"]
    assert any(wait >= (3 if failure == "rate_limit" else 1) for wait in waits)
    assert "PRIVATE_CONTENT" not in caplog.text and "secret" not in caplog.text


def test_permanent_business_error_reports_safe_diagnostics_without_retry(caplog):
    requests, waits = [], []

    def server(request):
        requests.append(request)
        return httpx.Response(
            200,
            headers={"X-Tt-Logid": "trace-456"},
            json={
                "code": 230001,
                "msg": "PRIVATE_CONTENT secret",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        notifier = Notifier(FeishuSettings(app_id="app", app_secret="secret"), None, client=client)
        notifier.token, notifier.token_expiry = "token", float("inf")
        notifier.wait = lambda seconds: waits.append(seconds) or False
        with pytest.raises(RuntimeError):
            notifier.reply("om_origin", "PRIVATE_CONTENT")
    assert len(requests) == 1 and not waits
    assert "230001" in caplog.text and "trace-456" in caplog.text
    assert "PRIVATE_CONTENT" not in caplog.text and "secret" not in caplog.text


def test_retrying_delivery_never_reexecutes_terminal_operation(delivery_fleet, monkeypatch):
    fleet, _ = delivery_fleet
    runtime = fleet.get("default")
    effects, requests = [], []

    def deliver(settings, payload, notifier, manager):
        effects.append(payload["key"])
        notifier.send_card("oc_private", {"done": True}, uuid="key-result")

    def server(request):
        requests.append(request)
        return httpx.Response(503) if len(requests) < 3 else httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.notifier.token, runtime.notifier.token_expiry = "token", float("inf")
        runtime.notifier.wait = lambda seconds: False
        monkeypatch.setattr(runtime.cards, "deliver_terminal_key", deliver)
        monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
        runtime.enqueue_reply(
            runtime.settings, "om_card", {"terminal_key": "token", "key": "enter"}
        )
        runtime.flush()
    assert effects == ["enter"] and len(requests) == 3
    assert not runtime.reply_failed


def test_outage_keeps_notification_snapshot_without_repeating_operation(
    delivery_fleet, monkeypatch
):
    fleet, _ = delivery_fleet
    runtime = fleet.get("default")
    effects, requests, now = [], [], [1000]
    recovered = [False]

    def deliver(settings, payload, notifier, manager):
        effects.append(payload["key"])
        notifier.send_text("oc_private", "key delivered", uuid="key-once")

    def server(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0}) if recovered[0] else httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.notifier.token, runtime.notifier.token_expiry = "token", float("inf")
        runtime.notifier.wait = lambda seconds: False
        runtime.notifier.clock = lambda: now[0]
        monkeypatch.setattr(runtime.cards, "deliver_terminal_key", deliver)
        monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
        runtime.enqueue_reply(
            runtime.settings, "om_card", {"terminal_key": "token", "key": "enter"}
        )
        runtime.flush()
        assert runtime.reply_failed
        assert fleet.status()[0]["pending_replies"] == 1
        recovered[0], now[0] = True, 2000
        runtime.flush()
        assert not runtime.reply_failed
        assert fleet.status()[0]["pending_replies"] == 0
    assert effects == ["enter"]
    assert len(requests) == 4 and len({request["uuid"] for request in requests}) == 1


def test_revoke_discards_deferred_notification_before_network_recovers(delivery_fleet):
    fleet, _ = delivery_fleet
    runtime = fleet.get("default")
    requests = []

    def server(request):
        requests.append(request)
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.notifier.token, runtime.notifier.token_expiry = "token", float("inf")
        runtime.notifier.wait = lambda seconds: False
        runtime.notifier.clock = lambda: 1000
        runtime.enqueue_reply(runtime.settings, "om_card", "private reply")
        runtime.flush()
        assert fleet.status()[0]["pending_replies"] == 1
        fleet.pairing("default", revoke=True)
        runtime.notifier.clock = lambda: 2000
        runtime.flush()
    assert len(requests) == 3
    assert fleet.status()[0]["pending_replies"] == 0


def test_rejected_console_event_can_be_retried_after_queue_drains(delivery_fleet):
    fleet, store = delivery_fleet
    runtime = fleet.get("default")
    store.bind_feishu("cli_one", "ou_owner", "oc_private")
    for index in range(100):
        runtime.enqueue_reply(runtime.settings, f"om_{index}", "queued")
    args = (
        runtime.settings,
        "ou_owner",
        "oc_private",
        "p2p",
        "event-console",
        "om_console",
        "终端",
    )
    with pytest.raises(Conflict):
        runtime.chat.handle(*args)
    runtime.clear_replies()
    assert runtime.chat.handle(*args) == {"handled": True}
    assert runtime.replies.qsize() == 1


def test_optional_auto_detection_does_not_reject_an_already_queued_console(
    delivery_fleet, tmp_path
):
    fleet, store = delivery_fleet
    runtime = fleet.get("default")
    store.bind_feishu("cli_one", "ou_owner", "oc_private")
    store.create_project("Project", str(tmp_path), str(tmp_path).lower())
    store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Terminal")])
    for index in range(99):
        runtime.enqueue_reply(runtime.settings, f"om_{index}", "queued")
    assert runtime.cards.open(runtime.settings, "ou_owner", "oc_private", "om_console") == {
        "handled": True,
    }
    assert runtime.replies.qsize() == 100


def test_expired_token_is_refreshed_before_retrying_same_message():
    messages, tokens = [], []

    def server(request):
        if request.url.path.endswith("tenant_access_token/internal"):
            tokens.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "tenant_access_token": "fresh-token",
                    "expire": 7200,
                },
            )
        messages.append((request.headers["authorization"], json.loads(request.content)))
        if len(messages) == 1:
            return httpx.Response(200, json={"code": 99991663})
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        notifier = Notifier(FeishuSettings(app_id="app", app_secret="secret"), None, client=client)
        notifier.token, notifier.token_expiry = "expired-token", float("inf")
        notifier.wait = lambda seconds: False
        notifier.send_text("oc_private", "result", uuid="stable-id")
    assert len(tokens) == 1
    assert [authorization for authorization, _ in messages] == [
        "Bearer expired-token",
        "Bearer fresh-token",
    ]
    assert messages[0][1]["uuid"] == messages[1][1]["uuid"]


def test_delivery_shutdown_interrupts_rate_limit_wait(delivery_fleet, monkeypatch):
    fleet, _ = delivery_fleet
    runtime = fleet.get("default")
    entered, requests = threading.Event(), []

    def server(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "20"})

    def wait(seconds):
        if seconds >= 10:
            entered.set()
        return runtime.notifier.stop.wait(seconds)

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client.close()
        runtime.notifier.client = client
        runtime.notifier.token, runtime.notifier.token_expiry = "token", float("inf")
        runtime.notifier.wait = wait
        monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
        runtime.enqueue_reply(runtime.settings, "om_origin", "result")
        runtime.start_delivery()
        assert entered.wait(2)
        runtime.close()
        assert not runtime.worker.is_alive()
    assert len(requests) == 1


def test_operation_response_is_sent_after_releasing_database_lock(delivery_fleet, monkeypatch):
    fleet, store = delivery_fleet
    runtime = fleet.get("default")
    unlocked = []

    def deliver(settings, payload, notifier):
        with store.lock:
            notifier.send_card("oc_private", {"done": True}, uuid="operation-result")

    def server(request):
        def probe():
            acquired = store.lock.acquire(blocking=False)
            unlocked.append(acquired)
            if acquired:
                store.lock.release()

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(timeout=2)
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client.close()
        runtime.notifier.client = client
        runtime.notifier.token, runtime.notifier.token_expiry = "token", float("inf")
        monkeypatch.setattr(runtime.cards.projects, "deliver", deliver)
        monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
        runtime.enqueue_reply(runtime.settings, "om_card", {"project_control": "token"})
        runtime.flush()
    assert unlocked == [True]


def test_real_screenshot_callback_coalesces_context_dict_and_clears_after_delivery(
    delivery_fleet, monkeypatch,
):
    fleet, store = delivery_fleet
    runtime = fleet.get("default")
    target = store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Terminal")])[0]
    store.observation(
        target["terminal_id"], Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
    )
    store.bind_feishu("cli_one", "ou_owner", "oc_private")
    workspace = runtime.cards._workspace(
        runtime.settings, "ou_owner", "oc_private", store.get_terminal(target["terminal_id"])
    )
    delivered = []
    monkeypatch.setattr(
        runtime.cards, "deliver_screenshot", lambda *args: delivered.append(args[1])
    )
    monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
    runtime.manager.backend = object()
    for index in range(3):
        result = click(
            runtime.cards, runtime.settings, workspace, "查看截图", event_id=f"shot-{index}"
        )
        assert result["toast"]["type"] == "success"
    assert runtime.replies.qsize() == 1
    runtime.flush()
    assert len(delivered) == 1
    assert not runtime.pending_reads
    click(runtime.cards, runtime.settings, workspace, "查看截图", event_id="shot-again")
    assert runtime.replies.qsize() == 1


def test_terminal_text_uses_worker_and_coalesces_separately_from_screenshots(
    delivery_fleet, monkeypatch,
):
    fleet, store = delivery_fleet
    runtime = fleet.get("default")
    target = store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Terminal")])[0]
    store.observation(
        target["terminal_id"], Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
    )
    store.bind_feishu("cli_one", "ou_owner", "oc_private")
    workspace = runtime.cards._workspace(
        runtime.settings, "ou_owner", "oc_private", store.get_terminal(target["terminal_id"])
    )
    captured, sent, screenshots = [], [], []

    def capture(window):
        from terminal_agent.models import Screen

        captured.append(window)
        return Screen(text="queued text")

    runtime.manager.backend = SimpleNamespace(capture=capture)
    monkeypatch.setattr(runtime.notifier, "send_card", lambda *a, **kw: sent.append(a))
    monkeypatch.setattr(runtime.cards, "deliver_screenshot", lambda *a: screenshots.append(a))
    monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
    for index in range(3):
        response = click(
            runtime.cards, runtime.settings, workspace, "查看当前终端文字", event_id=f"text-{index}"
        )
        assert response["toast"]["type"] == "success"
    click(runtime.cards, runtime.settings, workspace, "查看截图", event_id="shot")
    assert not captured and not sent
    assert runtime.replies.qsize() == 2
    runtime.flush()
    assert len(captured) == 1
    assert sent[-1][0] == "oc_private"
    assert any(
        element.get("tag") == "markdown" and element["content"] == "```text\nqueued text\n```"
        for element in sent[-1][1]["body"]["elements"]
    )
    assert not screenshots
    runtime.flush()
    assert len(screenshots) == 1
    assert not runtime.pending_reads
    click(runtime.cards, runtime.settings, workspace, "查看当前终端文字", event_id="text-again")
    assert runtime.replies.qsize() == 1
