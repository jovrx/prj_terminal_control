"""Incoming images use real ingress, bot queues and task storage, with mocked HTTP."""

import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from terminal_agent.config import FeishuSettings, Settings
from terminal_agent.feishu import EventError, FeishuBusy
from terminal_agent.feishu_runtime import FeishuFleet
from terminal_agent.models import Agent, Observation, RawWindow, ScreenState, TaskRequest
from terminal_agent.storage import Store

from .test_feishu import event, signed
from .test_feishu_fixed_terminal import choose

_png = io.BytesIO()
Image.new("RGB", (2, 2), "cyan").save(_png, format="PNG")
TEST_PNG = _png.getvalue()


@pytest.fixture
def image_bot(tmp_path):
    settings = Settings(
        database_path=str(tmp_path / "images.db"),
        feishu=FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="secret"),
    )
    store = Store(settings.database_path)
    target = store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Codex")])[0]
    store.observation(
        target["terminal_id"], Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
    )
    project = store.create_project("Project", str(tmp_path), str(tmp_path))
    store.assign_project(target["terminal_id"], project["project_id"])
    store.bind_feishu("cli_test", "ou_owner", "oc_private")
    store.set_feishu_project("cli_test", project["project_id"], expected=None)
    fleet = FeishuFleet(
        settings,
        store,
        SimpleNamespace(settings=settings),
        lambda *args: SimpleNamespace(close=lambda: None, tick=lambda: None, status=lambda: {}),
    )
    runtime = fleet.get("default")
    requests, replies = [], []

    def server(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, content=TEST_PNG, headers={"content-type": "image/png"})
        replies.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.notifier.token, runtime.notifier.token_expiry = "test-token", float("inf")
        runtime.notifier.wait = lambda _: False
        try:
            yield runtime, store, target["terminal_id"], requests, replies
        finally:
            fleet.close()
            store.close()


def image_event(target, *, message_id="om_image", event_id="image-event"):
    payload = event(target)
    payload["header"]["event_id"] = event_id
    payload["event"]["sender"]["sender_id"]["open_id"] = "ou_owner"
    payload["event"]["message"].update(
        message_id=message_id,
        chat_id="oc_private",
        chat_type="p2p",
        message_type="image",
        content=json.dumps({"image_key": "img_v3_test"}),
    )
    return payload


@pytest.mark.parametrize("agent", [Agent.CODEX, Agent.CLAUDE])
@pytest.mark.parametrize("transport", ["websocket", "webhook"])
def test_image_downloads_in_worker_and_submits_once_to_selected_agent(image_bot, agent, transport):
    runtime, store, target, requests, _ = image_bot
    store.observation(target, Observation(agent, ScreenState.READY, 0.99, "ready"))
    payload = image_event(target)
    if transport == "webhook":
        runtime.settings.event_transport = "webhook"
        runtime.settings.verification_token = "verify-secret"
        runtime.settings.encrypt_key = "encryption-secret"
        runtime.ingress.clock = lambda: 1000

        def receive(value):
            return runtime.ingress.handle(*signed(value))
    else:
        receive = runtime.ingress.handle_websocket
    assert receive(payload)["handled"]
    assert runtime.replies.qsize() == 1 and not requests and not store.list_tasks()
    assert receive(payload)["duplicate"]
    runtime.flush()
    task = store.list_tasks()[0]
    assert task["terminal_id"] == target and task["agent"] == agent
    assert task["feishu_managed"] and task["input_kind"] == "task"
    assert (
        store.feishu_task("image-event", "om_image", event_namespace="cli_test") == task["task_id"]
    )
    assert store.feishu_task_route(task["task_id"])["chat_id"] == "oc_private"
    saved = list(Path(runtime.manager.settings.database_path).parent.rglob("*.png"))
    assert len(saved) == 1 and saved[0].read_bytes() == TEST_PNG
    assert saved[0].resolve().as_posix() in task["instruction"]
    assert ("view_image" if agent == Agent.CODEX else "Read") in task["instruction"]
    downloads = [request for request in requests if request.method == "GET"]
    assert len(downloads) == 1
    assert downloads[0].url.path.endswith("/messages/om_image/resources/img_v3_test")
    assert downloads[0].url.params["type"] == "image"
    assert downloads[0].headers["authorization"] == "Bearer test-token"
    payload["header"]["event_id"] = "redelivered-image"
    assert receive(payload)["duplicate"]
    assert len(store.list_tasks()) == 1 and runtime.replies.empty()


def test_multiple_terminals_require_selection_and_then_use_card_selection(image_bot):
    runtime, store, target, requests, replies = image_bot
    rows = store.sync_windows(
        [
            RawWindow(10, 20, "WindowsTerminal.exe", 1, "Codex"),
            RawWindow(11, 21, "WindowsTerminal.exe", 2, "Claude"),
        ]
    )
    other = rows[1]["terminal_id"]
    store.observation(other, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "ready"))
    store.assign_project(other, store.get_terminal(target)["project_id"])
    runtime.ingress.handle_websocket(image_event(target))
    runtime.flush()
    assert not store.list_tasks() and not [r for r in requests if r.method == "GET"]
    assert "选择" in json.dumps(replies, ensure_ascii=False)
    listing = runtime.cards._listing(runtime.settings, "ou_owner", "oc_private")
    choose(runtime.cards, runtime.settings, listing, other)
    runtime.ingress.handle_websocket(image_event(other, message_id="om_selected"))
    runtime.flush()
    assert store.list_tasks()[0]["terminal_id"] == other


@pytest.mark.parametrize("change", ["revoke", "project", "busy", "agent", "hidden", "closed"])
def test_queued_image_rechecks_authorization_and_target_before_download(image_bot, change):
    runtime, store, target, requests, _ = image_bot
    assert runtime.ingress.handle_websocket(image_event(target))["handled"]
    if change == "revoke":
        store.revoke_feishu_bindings("cli_test")
    elif change == "project":
        store.clear_feishu_project("cli_test", expected=store.feishu_project("cli_test"))
    elif change == "busy":
        store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="other task"))
    elif change == "agent":
        store.observation(target, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "ready"))
    elif change == "hidden":
        store.db.execute("UPDATE terminals SET visible=0 WHERE terminal_id=?", (target,))
    else:
        store.sync_windows([])
    before = store.list_tasks()
    runtime.flush()
    assert store.list_tasks() == before
    assert not [r for r in requests if r.method == "GET"]


@pytest.mark.parametrize(
    "fault", ["permission", "timeout", "invalid", "oversized", "revoked", "busy", "project"]
)
def test_download_failure_or_revocation_during_download_never_submits(image_bot, fault):
    runtime, store, target, _, replies = image_bot

    def server(request):
        if request.method != "GET":
            replies.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 0})
        if fault == "permission":
            return httpx.Response(403, json={"code": 99991672})
        if fault == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        if fault == "revoked":
            store.revoke_feishu_bindings("cli_test")
        if fault == "busy":
            store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="other"))
        if fault == "project":
            store.assign_project(target, None)
        return httpx.Response(
            200,
            content=b"not an image" if fault == "invalid" else TEST_PNG,
            headers={"content-length": "10000001"} if fault == "oversized" else {},
        )

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.ingress.handle_websocket(image_event(target))
        runtime.flush()
    assert all(task["instruction"] == "other" for task in store.list_tasks())
    assert not list(Path(runtime.manager.settings.database_path).parent.rglob("*.png"))
    assert replies or fault == "revoked"


def test_unbound_and_group_images_do_not_download(image_bot):
    runtime, store, target, requests, _ = image_bot
    payload = image_event(target)
    payload["event"]["message"]["chat_type"] = "group"
    runtime.ingress.handle_websocket(payload)
    store.revoke_feishu_bindings("cli_test")
    payload["event"]["message"]["chat_type"] = "p2p"
    runtime.ingress.handle_websocket(payload)
    runtime.flush()
    runtime.flush()
    assert not store.list_tasks() and not [r for r in requests if r.method == "GET"]


def test_full_queue_does_not_lose_image_admission(image_bot):
    runtime, store, target, _, _ = image_bot
    for index in range(100):
        runtime.enqueue_reply(runtime.settings, f"om_queued{index}", "pending")
    payload = image_event(target)
    with pytest.raises(FeishuBusy):
        runtime.ingress.handle_websocket(payload)
    runtime.clear_replies()
    assert runtime.ingress.handle_websocket(payload)["handled"]
    runtime.flush()
    assert len(store.list_tasks()) == 1


def test_selecting_another_terminal_while_image_downloads_does_not_reroute_it(image_bot):
    runtime, store, target, _, replies = image_bot
    rows = store.sync_windows(
        [
            RawWindow(10, 20, "WindowsTerminal.exe", 1, "Codex"),
            RawWindow(11, 21, "WindowsTerminal.exe", 2, "Claude"),
        ]
    )
    other = rows[1]["terminal_id"]
    store.assign_project(other, store.get_terminal(target)["project_id"])
    store.observation(other, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "ready"))
    listing = runtime.cards._listing(runtime.settings, "ou_owner", "oc_private")
    workspace = choose(runtime.cards, runtime.settings, listing, target)["card"]["data"]
    assert "直接发送图片" in json.dumps(workspace, ensure_ascii=False)
    runtime.ingress.handle_websocket(image_event(target))

    def server(request):
        if request.method == "GET":
            choose(runtime.cards, runtime.settings, listing, other)
            return httpx.Response(200, content=TEST_PNG)
        replies.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.flush()
    assert not store.list_tasks()
    assert "已变化" in json.dumps(replies, ensure_ascii=False)


@pytest.mark.parametrize("status", [200, 401])
def test_expired_download_token_refreshes_without_duplicate_task(image_bot, status):
    runtime, store, target, _, _ = image_bot
    downloads = []

    def server(request):
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "fresh", "expire": 7200}
            )
        if request.method == "GET":
            downloads.append(request.headers["authorization"])
            if len(downloads) == 1:
                return httpx.Response(status, json={"code": 99991663})
            return httpx.Response(200, content=TEST_PNG)
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.ingress.handle_websocket(image_event(target))
        runtime.flush()
    assert len(store.list_tasks()) == 1
    assert downloads == ["Bearer test-token", "Bearer fresh"]


def test_streamed_image_size_limit_does_not_trust_missing_content_length(image_bot):
    runtime, store, target, _, _ = image_bot

    class LargeImage(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(11):
                yield b"x" * 1_000_000

    def server(request):
        if request.method == "GET":
            return httpx.Response(200, stream=LargeImage())
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        runtime.notifier.client = client
        runtime.ingress.handle_websocket(image_event(target))
        runtime.flush()
    assert not store.list_tasks()


@pytest.mark.parametrize("image_key", [None, "", "../secret", "img_bad\nkey", 123])
def test_malformed_image_keys_are_rejected_without_download(image_bot, image_key):
    runtime, store, target, requests, _ = image_bot
    payload = copy.deepcopy(image_event(target))
    payload["event"]["message"]["content"] = json.dumps({"image_key": image_key})
    with pytest.raises(EventError):
        runtime.ingress.handle_websocket(payload)
    assert not requests and not store.list_tasks()
