import json

import httpx
import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import FeishuSettings, Settings
from terminal_agent.feishu import EventError, FeishuIngress, Notifier
from terminal_agent.feishu_chat import FeishuChat
from terminal_agent.models import Agent, Observation, RawWindow, ScreenState
from terminal_agent.storage import Store

from .test_feishu import event


def test_private_pairing_then_select_and_submit(tmp_path):
    store = Store(tmp_path / "chat.db")
    terminal = store.sync_windows([RawWindow(123, 4, "WindowsTerminal.exe", 1, "Project")])[0]
    target = terminal["terminal_id"]
    store.observation(target, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"))
    settings = FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="test")
    replies = []
    chat = FeishuChat(store, lambda _, mid, text: replies.append((mid, text)), lambda: 0.9)
    ingress = FeishuIngress(settings, store, chat=chat)
    payload = event(target)
    msg = payload["event"]["message"]
    msg["chat_type"] = "p2p"

    def send(number, text, *, conversation="oc_allowed"):
        payload["header"]["event_id"] = f"event-{number}"
        msg.update(
            message_id=f"om_{number}", chat_id=conversation, content=json.dumps({"text": text})
        )
        return ingress.handle_websocket(payload)

    try:
        assert send(1, "终端")["pairing_required"]
        assert "尚未绑定" in replies[-1][1]
        code = chat.issue_code(settings)
        msg["chat_type"] = "group"
        with pytest.raises(EventError):
            send(2, f"绑定 {code}")
        msg["chat_type"] = "p2p"
        send(3, f"绑定 {code}")
        assert "绑定成功" in replies[-1][1]
        send(10, f"绑定 {code}")
        assert "无效或已过期" in replies[-1][1]
        assert send(4, "终端", conversation="oc_other")["pairing_required"]
        send(5, "终端")
        assert "Project" in replies[-1][1] and "Codex" in replies[-1][1]
        send(6, "选择 1")
        assert "已选中" in replies[-1][1]
        result = send(7, "任务：检查测试")
        assert store.get_task(result["task_id"])["terminal_id"] == target
        assert store.get_task(result["task_id"])["instruction"] == "检查测试"
        assert send(7, "任务：检查测试")["duplicate"]
        assert len(store.list_tasks()) == 1
        send(8, "状态")
        assert result["task_id"] in replies[-1][1]
        chat.revoke(settings)
        assert send(9, "终端")["pairing_required"]
    finally:
        store.close()


def test_invalid_pairing_explains_failure_without_granting_access(tmp_path):
    store = Store(tmp_path / "invalid-pair.db")
    replies = []
    settings = FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="test")
    now = [100.0]
    chat = FeishuChat(
        store, lambda _, mid, text: replies.append((mid, text)), lambda: 0.9, clock=lambda: now[0]
    )

    def send(number, text, kind="p2p"):
        return chat.handle(
            settings, "ou_user", "oc_private", kind, f"event-{number}", f"om_{number}", text
        )

    try:
        code = chat.issue_code(settings)
        assert send(0, "任务：不得执行")["pairing_required"]
        assert not store.list_tasks()
        for number, text in enumerate(["绑定 XXXXX", "绑定", "绑定 000000000000"], 1):
            assert send(number, text)["handled"]
            assert "重新生成" in replies[-1][1]
            assert not store.feishu_bound(settings.app_id, "ou_user", "oc_private")
        with pytest.raises(EventError):
            send(4, f"绑定 {code}", "group")
        now[0] = 701
        assert send(5, f"绑定 {code}")["handled"]
        assert "过期" in replies[-1][1]
        assert not store.feishu_bound(settings.app_id, "ou_user", "oc_private")
        code = chat.issue_code(settings)
        assert send(6, f"绑定 {code}")["handled"]
        assert "绑定成功" in replies[-1][1]
        assert store.feishu_bound(settings.app_id, "ou_user", "oc_private")
        assert not store.list_tasks()
    finally:
        store.close()


def test_pairing_command_requires_local_api_auth_and_is_not_cached(tmp_path):
    settings = Settings(
        database_path=str(tmp_path / "pair.db"),
        api_token="local-test-token",
        feishu=FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="test"),
    )
    with TestClient(create_app(settings, background=False)) as client:
        path = "/api/settings/feishu/pairing"
        assert client.post(path).status_code == 401
        response = client.post(path, headers={"Authorization": "Bearer local-test-token"})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["command"].startswith("绑定 ")


def test_bot_replies_to_original_message_without_configured_notification_target(tmp_path):
    requests = []

    def fake_feishu(request):
        requests.append(request)
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "fixture", "expire": 3600}
            )
        return httpx.Response(200, json={"code": 0})

    store = Store(tmp_path / "reply.db")
    try:
        with httpx.Client(transport=httpx.MockTransport(fake_feishu)) as client:
            notifier = Notifier(
                FeishuSettings(app_id="cli_test", app_secret="test"), store, client=client
            )
            notifier.reply("om_test", "绑定成功")
        assert requests[1].url.path.endswith("/im/v1/messages/om_test/reply")
        assert requests[1].headers["Authorization"] == "Bearer fixture"
        assert json.loads(json.loads(requests[1].content)["content"]) == {"text": "绑定成功"}
    finally:
        store.close()
