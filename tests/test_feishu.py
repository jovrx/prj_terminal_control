import base64
import hashlib
import json

import httpx
import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from terminal_agent.config import FeishuSettings
from terminal_agent.feishu import EventError, FeishuIngress, Notifier, parse_command
from terminal_agent.models import RawWindow, TaskRequest
from terminal_agent.storage import Store


@pytest.fixture
def context(tmp_path):
    store = Store(tmp_path / "test.db")
    terminal_id = store.sync_windows([RawWindow(10, 100, "WindowsTerminal.exe", 1, "")])[0][
        "terminal_id"
    ]
    settings = FeishuSettings(
        app_id="cli_test",
        verification_token="verify-secret",
        encrypt_key="encryption-secret",
        allowed_users=["ou_allowed"],
        allowed_chats=["oc_allowed"],
    )
    yield store, terminal_id, settings
    store.close()


def event(terminal_id):
    return {
        "schema": "2.0",
        "header": {
            "event_id": "evt1",
            "event_type": "im.message.receive_v1",
            "token": "verify-secret",
            "app_id": "cli_test",
            "create_time": "1000000",
        },
        "event": {
            "sender": {"sender_id": {"open_id": "ou_allowed"}, "sender_type": "user"},
            "message": {
                "message_id": "om1",
                "message_type": "text",
                "chat_id": "oc_allowed",
                "chat_type": "group",
                "content": json.dumps(
                    {"text": f"任务：修复登录\n增加测试\nAgent：codex\nTerminal：{terminal_id}"}
                ),
            },
        },
    }


def signed(payload, *, timestamp="1000", key="encryption-secret"):
    body = json.dumps(payload, ensure_ascii=False).encode()
    signature = hashlib.sha256(timestamp.encode() + b"nonce" + key.encode() + body).hexdigest()
    return body, {
        "x-lark-request-timestamp": timestamp,
        "x-lark-request-nonce": "nonce",
        "x-lark-signature": signature,
    }


def test_parse_chinese_multiline_and_json():
    parsed = parse_command("任务：修复\n中文第二行\nAgent：claude\nTerminal：terminal-1")
    assert parsed.instruction == "修复\n中文第二行"
    assert parsed.agent == "claude"
    assert (
        parse_command('{"agent":"codex","terminal_id":"t","instruction":"work"}').agent == "codex"
    )


@pytest.mark.parametrize(
    "text",
    ["do anything", "任务：x\nAgent：codex", "任务：x\nAgent：codex\nAgent：claude\nTerminal：t"],
)
def test_reject_ambiguous_commands(text):
    with pytest.raises((ValueError, EventError)):
        parse_command(text)


def test_verified_event_deduplicates_message_even_with_new_event_id(context):
    store, terminal_id, settings = context
    ingress = FeishuIngress(settings, store, clock=lambda: 1000)
    payload = event(terminal_id)
    first = ingress.handle(*signed(payload))
    payload["header"]["event_id"] = "evt2"
    second = ingress.handle(*signed(payload))
    assert first["task_id"] == second["task_id"]
    assert second["duplicate"]
    assert len(store.list_tasks()) == 1


@pytest.mark.parametrize("change", ["signature", "stale", "token", "user", "chat", "app"])
def test_reject_forgery_replay_and_unauthorized_sender(context, change):
    store, terminal_id, settings = context
    payload = event(terminal_id)
    if change == "token":
        payload["header"]["token"] = "wrong"
    if change == "user":
        payload["event"]["sender"]["sender_id"]["open_id"] = "intruder"
    if change == "chat":
        payload["event"]["message"]["chat_id"] = "other"
    if change == "app":
        payload["header"]["app_id"] = "other"
    body, headers = signed(payload, timestamp="1" if change == "stale" else "1000")
    if change == "signature":
        headers["x-lark-signature"] = "forged"
    with pytest.raises(EventError):
        FeishuIngress(settings, store, clock=lambda: 1000).handle(body, headers)
    assert not store.list_tasks()


def test_empty_allowlist_denies_tasks(context):
    store, terminal_id, settings = context
    settings.allowed_users = []
    with pytest.raises(EventError):
        FeishuIngress(settings, store, clock=lambda: 1000).handle(*signed(event(terminal_id)))


def test_encrypted_url_verification(context):
    store, _, settings = context
    payload = json.dumps(
        {"type": "url_verification", "token": "verify-secret", "challenge": "challenge-123"}
    ).encode()
    padder = padding.PKCS7(128).padder()
    padded = padder.update(payload) + padder.finalize()
    key = hashlib.sha256(b"encryption-secret").digest()
    iv = bytes(range(16))
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    encrypted = iv + encryptor.update(padded) + encryptor.finalize()
    body, headers = signed({"encrypt": base64.b64encode(encrypted).decode()})
    response = FeishuIngress(settings, store, clock=lambda: 1000).handle(body, headers)
    assert response == {"challenge": "challenge-123"}


def test_notification_retry_and_no_instruction_or_output_leak(context):
    store, terminal_id, _ = context
    store.create_task(
        TaskRequest(agent="codex", terminal_id=terminal_id, instruction="SUPER_SECRET instruction")
    )
    settings = FeishuSettings(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test")
    bodies = []

    def server(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(200, json={"code": 999, "msg": "temporary failure"})
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        notifier = Notifier(settings, store, client=client, clock=lambda: 1000)
        notifier.flush()
        assert store.notification_stats()["pending"] == 1
        assert not store.pending_notifications(1000)
        notifier.clock = lambda: 2000
        notifier.flush()
    assert store.notification_stats()["pending"] == 0
    assert "SUPER_SECRET" not in json.dumps(bodies)
    assert "RECEIVED" in bodies[-1]["content"]["text"]


def test_application_notification_fetches_token_and_sends_to_configured_target(context):
    store, terminal_id, _ = context
    store.create_task(TaskRequest(agent="codex", terminal_id=terminal_id, instruction="work"))
    settings = FeishuSettings(app_id="app", app_secret="secret", receive_id="oc_target")
    delivered = []

    def server(request):
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "token", "expire": 7200}
            )
        assert request.headers["authorization"] == "Bearer token"
        assert request.url.params["receive_id_type"] == "chat_id"
        delivered.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_out"}})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        Notifier(settings, store, client=client).flush()
    assert delivered[0]["receive_id"] == "oc_target"
    assert store.notification_stats()["pending"] == 0


@pytest.mark.parametrize("malformed", ["unicode_signature", "unicode_token", "event_shape"])
def test_malformed_verified_events_return_controlled_error(context, malformed):
    store, terminal_id, settings = context
    payload = event(terminal_id)
    if malformed == "unicode_token":
        payload["header"]["token"] = "伪造token"
    if malformed == "event_shape":
        payload["event"] = []
    body, headers = signed(payload)
    if malformed == "unicode_signature":
        headers["x-lark-signature"] = "伪造签名"
    with pytest.raises(EventError):
        FeishuIngress(settings, store, clock=lambda: 1000).handle(body, headers)
    assert not store.list_tasks()
