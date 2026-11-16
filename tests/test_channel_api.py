import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.channel_transports import WecomCrypto
from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows

AUTH = {"Authorization": "Bearer local-test-token"}


@pytest.fixture(name="api_client")
def channel_api_client(tmp_path):
    settings = Settings(
        database_path=str(tmp_path / "channels-api.db"), api_token="local-test-token"
    )
    store = Store(settings.database_path)
    manager = Manager(settings, store, FakeWindows())
    manager.refresh()
    app = create_app(settings, store=store, manager=manager, background=False)
    try:
        with TestClient(app) as session:
            yield session, store, manager
    finally:
        store.close()


def test_channel_configuration_and_pairing_require_local_auth(api_client):
    session, _, _ = api_client
    assert session.get("/api/channels").status_code == 401
    assert session.patch("/api/channels/qq", json={}).status_code == 401
    assert session.post("/api/channels/qq/pairing").status_code == 401
    data = session.get("/api/channels", headers=AUTH).json()
    assert set(data["settings"]) == {"dingtalk", "qq", "wechat", "wecom"}
    response = session.patch(
        "/api/channels/qq",
        headers=AUTH,
        json={"enabled": True, "access_token": "test-credential-never-return", "app_id": "9"},
    )
    assert response.status_code == 200
    assert "test-credential-never-return" not in response.text
    assert response.json()["settings"]["qq"]["access_token_configured"]
    pairing = session.post("/api/channels/qq/pairing", headers=AUTH)
    assert pairing.status_code == 200
    assert pairing.headers["cache-control"] == "no-store"
    assert pairing.json()["command"].startswith("绑定 ")
    assert (
        session.patch(
            "/api/channels/qq", headers=AUTH, json={"bridge_url": "https://bad.test/secret"}
        ).status_code
        == 422
    )
    assert session.get("/api/channels/nope", headers=AUTH).status_code == 404


def test_signed_onebot_receipt_submits_once_and_rejects_forgery(api_client):
    session, store, manager = api_client
    manager.rescan()
    session.patch(
        "/api/channels/qq",
        headers=AUTH,
        json={
            "enabled": True,
            "access_token": "shared-secret",
            "app_id": "9",
            "allowed_users": ["10"],
        },
    )

    def send(event, text, valid=True):
        body = json.dumps(
            {
                "post_type": "message",
                "message_type": "private",
                "self_id": 9,
                "user_id": 10,
                "message_id": event,
                "message": [{"type": "text", "data": {"text": text}}],
            }
        ).encode()
        signature = "sha1=" + hmac.new(b"shared-secret", body, hashlib.sha1).hexdigest()
        return session.post(
            "/channels/qq/events",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": signature if valid else "bad",
            },
        )

    assert send("a", "终端", False).status_code == 403
    assert send("a", "终端").status_code == 200
    assert send("b", "选择 1").status_code == 200
    response = send("c", "任务：测试消息")
    assert response.status_code == 200
    assert send("c", "任务：测试消息").status_code == 200
    assert len(store.list_tasks()) == 1
    assert store.list_tasks()[0]["instruction"] == "测试消息"
    assert session.post("/channels/qq/events", content=b"x" * 65537).status_code == 413


def test_wecom_callback_challenge_and_encrypted_message(api_client):
    import base64

    session, _, _ = api_client
    key = base64.b64encode(bytes(range(32))).decode().rstrip("=")
    session.patch(
        "/api/channels/wecom",
        headers=AUTH,
        json={
            "enabled": True,
            "app_id": "corp-id",
            "agent_id": "1000001",
            "app_secret": "app-secret",
            "verification_token": "verify",
            "encrypt_key": key,
            "allowed_users": ["employee"],
        },
    )
    crypto = WecomCrypto("verify", key, "corp-id")

    def params(encrypted):
        stamp, nonce = str(int(time.time())), "test"
        return {
            "timestamp": stamp,
            "nonce": nonce,
            "msg_signature": hashlib.sha1(
                "".join(sorted(["verify", stamp, nonce, encrypted])).encode()
            ).hexdigest(),
        }

    echo = crypto.encrypt("challenge")
    response = session.get("/channels/wecom/events", params=params(echo) | {"echostr": echo})
    assert response.status_code == 200 and response.text == "challenge"
    xml = (
        "<xml><ToUserName>corp-id</ToUserName><FromUserName>employee</FromUserName>"
        "<AgentID>1000001</AgentID><MsgType>text</MsgType><MsgId>123</MsgId>"
        "<Content>终端</Content></xml>"
    )
    encrypted = crypto.encrypt(xml)
    body = f"<xml><Encrypt>{encrypted}</Encrypt></xml>"
    assert (
        session.post("/channels/wecom/events", params=params(encrypted), content=body).status_code
        == 200
    )
    assert (
        session.post(
            "/channels/wecom/events",
            params=params(encrypted) | {"msg_signature": "bad"},
            content=body,
        ).status_code
        == 403
    )
