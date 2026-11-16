import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from terminal_agent.channel_runtime import ChannelService, IncomingMessage
from terminal_agent.channel_settings import ChannelSettings
from terminal_agent.channel_transports import WecomCrypto, normalize_onebot
from terminal_agent.config import Settings
from terminal_agent.models import Status
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store
from terminal_agent.windows import InputError

from .helpers import FakeWindows


@pytest.fixture
def channels(tmp_path):
    store = Store(tmp_path / "channels.db")
    manager = Manager(Settings(), store, FakeWindows())
    manager.rescan()
    service = ChannelService(store, manager)
    service.update("qq", {"enabled": True, "access_token": "bridge-secret"})
    yield service, store, manager
    service.close()
    store.close()


def message(text, event="1", user="10001", chat="10001", private=True):
    return IncomingMessage(event, user, chat, text, private)


def bind(service, channel="qq"):
    code = service.issue_pairing(channel)
    service.handle(channel, message("绑定 " + code, "bind"))


def test_authorization_and_duplicate_task_survive_restart(channels):
    service, store, manager = channels
    assert service.handle("qq", message("任务：不得执行"))["ignored"]
    assert not store.list_tasks()
    code = service.issue_pairing("qq")
    assert service.handle("qq", message("绑定 " + code, "group", private=False))["ignored"]
    bind(service)
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    result = service.handle("qq", message("任务：检查测试", "task"))
    assert store.get_task(result["task_id"])["instruction"] == "检查测试"
    service.close()
    restored = ChannelService(store, manager)
    try:
        assert restored.handle("qq", message("任务：检查测试", "task"))["duplicate"]
        assert len(store.list_tasks()) == 1
        assert restored.status()["qq"]["paired_count"] == 1
    finally:
        restored.close()


def test_binding_is_private_single_use_and_channel_scoped(channels):
    service, store, _ = channels
    bind(service)
    service.update("wechat", {"enabled": True})
    assert service.handle("wechat", message("终端", "other"))["ignored"]
    assert service.handle("qq", message("终端", "stranger", user="other"))["ignored"]
    service.revoke("qq")
    assert service.handle("qq", message("终端", "revoked"))["ignored"]
    assert not store.list_tasks()


def test_results_retry_to_original_conversation_and_stop_after_revoke(channels):
    service, store, _ = channels
    bind(service)
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    task_id = service.handle("qq", message("任务：运行测试", "task"))["task_id"]
    store.transition(task_id, Status.CANCELLED, "测试结果")
    delivered = []

    class Sender:
        def send(self, route, text, image=None):
            if not delivered:
                delivered.append("failed")
                raise RuntimeError("secret must not leak")
            delivered.append((route, text))

    service.transports["qq"] = Sender()
    service.collect_results()
    # Skip acknowledgements so this specifically exercises the persistent result queue.
    with store.transaction():
        store.db.execute("DELETE FROM channel_outbox WHERE kind='reply'")
    service.flush(now=time.time() + 60)
    assert service.status()["qq"]["reply_failed"]
    service.flush(now=time.time() + 120)
    assert delivered[-1][0]["chat_id"] == "10001"
    assert task_id in delivered[-1][1] and "CANCELLED" in delivered[-1][1]
    assert "secret must not leak" not in json.dumps(service.status())
    service.revoke("qq")
    service.collect_results()
    service.flush(now=time.time() + 180)
    assert len(delivered) == 2


def test_config_encrypts_secrets_preserves_omitted_and_clears_explicit(channels):
    service, store, manager = channels
    public = service.public()["qq"]
    assert "access_token" not in public
    assert public["access_token_configured"]
    service.update("qq", {"allowed_users": ["10001"]})
    assert service.configs["qq"].access_token == "bridge-secret"
    raw = bytes(store._rows("SELECT encrypted FROM channel_settings")[0]["encrypted"])
    assert b"bridge-secret" not in raw
    service.update("qq", {"enabled": False, "access_token": ""})
    assert not service.public()["qq"]["access_token_configured"]
    service.update("qq", {"enabled": True, "access_token": "new-secret"})
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    service.handle("qq", message("任务：运行测试", "task"))
    with pytest.raises(Conflict):
        service.update("qq", {"enabled": False})


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://127.0.0.1:3000@evil.test",
        "http://127.0.0.1:3000/?token=secret",
    ],
)
def test_bridge_is_local_and_has_no_credentials_in_url(url):
    with pytest.raises(ValueError):
        ChannelSettings(bridge_url=url)


def test_onebot_normalization_drops_self_non_text_and_wrong_account():
    payload = {
        "post_type": "message",
        "message_type": "private",
        "self_id": 9,
        "user_id": 10,
        "message_id": 15,
        "message": [{"type": "text", "data": {"text": "终端"}}],
    }
    event = normalize_onebot(payload, "9")
    assert event.user_id == "10" and event.text == "终端" and event.private
    assert normalize_onebot(payload, "8") is None
    payload["user_id"] = 9
    assert normalize_onebot(payload, "9") is None


def test_wecom_crypto_validates_signature_recipient_and_padding():
    key = base64.b64encode(bytes(range(32))).decode().rstrip("=")
    crypto = WecomCrypto("verify-token", key, "corp-id")
    encrypted = crypto.encrypt("<xml><Content>终端</Content></xml>")
    stamp, nonce = str(int(time.time())), "nonce"
    signature = hashlib.sha1(
        "".join(sorted(["verify-token", stamp, nonce, encrypted])).encode()
    ).hexdigest()
    assert crypto.decrypt(encrypted, signature, stamp, nonce).startswith("<xml>")
    with pytest.raises(ValueError):
        crypto.decrypt(encrypted, "bad", stamp, nonce)
    with pytest.raises(ValueError):
        WecomCrypto("verify-token", key, "wrong-corp").decrypt(encrypted, signature, stamp, nonce)


def test_onebot_http_uses_authenticated_structured_messages(channels):
    from terminal_agent.channel_transports import OneBotTransport

    service, _, _ = channels
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {}})

    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        transport = OneBotTransport(service.configs["qq"], client)
        transport.send({"chat_id": "10001", "user_id": "10001", "private": True}, "[CQ:at,qq=all]")
    body = json.loads(requests[0].content)
    assert requests[0].headers["authorization"] == "Bearer bridge-secret"
    assert body["message"] == [{"type": "text", "data": {"text": "[CQ:at,qq=all]"}}]


def test_onebot_signature_is_required(channels):
    service, _, _ = channels
    raw = b"{}"
    signature = "sha1=" + hmac.new(b"bridge-secret", raw, hashlib.sha1).hexdigest()
    assert service.verify_onebot(raw, signature)
    assert not service.verify_onebot(raw, "")
    assert not service.verify_onebot(b'{"changed":true}', signature)


def test_outer_receipt_failure_rolls_back_task_and_all_nested_changes(channels):
    service, store, _ = channels
    bind(service)
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    with pytest.raises(RuntimeError):
        with store.transaction():
            service.handle("qq", message("任务：不能留下孤立任务", "task"))
            raise RuntimeError("receipt persistence failed")
    assert not store.list_tasks()
    assert not store._rows("SELECT * FROM channel_task_routes")


@pytest.mark.parametrize("channel", ["dingtalk", "qq", "wechat", "wecom"])
def test_each_channel_accepts_tasks_and_routes_completed_results(channels, channel):
    from .helpers import TEST_PNG

    service, store, _ = channels
    service.update(
        channel,
        {
            "enabled": True,
            "app_id": "corp-id",
            "app_secret": "app-secret",
            "agent_id": "1000001",
            "access_token": "bridge-secret",
            "verification_token": "verify",
            "encrypt_key": base64.b64encode(bytes(range(32))).decode().rstrip("="),
        },
    )
    bind(service, channel)
    service.handle(channel, message("终端", "list"))
    service.handle(channel, message("选择 1", "select"))
    task_id = service.handle(channel, message("任务：核对项目", "task"))["task_id"]
    for status in (Status.LOCATING, Status.READY, Status.SENDING, Status.RUNNING):
        store.transition(task_id, status, "test progress")
    store.transition(
        task_id, Status.COMPLETED, "completed", screenshot=TEST_PNG, result_summary="任务执行成功"
    )
    service.collect_results()
    results = store._rows("SELECT * FROM channel_outbox WHERE kind='result' ORDER BY id")
    assert len(results) == 2
    assert results[0]["channel"] == channel
    assert "任务执行成功" in results[0]["text"]
    assert results[1]["image"] == TEST_PNG
    service.collect_results()
    assert len(store._rows("SELECT * FROM channel_outbox WHERE kind='result'")) == 2


def test_confirmed_key_is_consumed_before_uncertain_native_input(channels):
    import re

    service, store, manager = channels
    bind(service)
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    service.handle("qq", message("回车", "enter"))
    row = store._rows("SELECT text FROM channel_outbox ORDER BY id DESC LIMIT 1")[0]
    code = re.search(r"确认 ([A-F0-9]{6})", row["text"])[1]
    attempts = []

    def uncertain(*args, **kwargs):
        attempts.append(True)
        raise InputError("native helper private details")

    manager.backend.send_key = uncertain
    service.handle("qq", message("确认 " + code, "confirm"))
    assert service.handle("qq", message("确认 " + code, "confirm"))["duplicate"]
    service.handle("qq", message("确认 " + code, "second-event"))
    assert len(attempts) == 1
    assert "native helper private details" not in str(
        store._rows("SELECT text FROM channel_outbox")
    )


def test_title_changes_keep_selection_but_reused_windows_do_not(channels):
    service, store, _ = channels
    bind(service)
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    target = store.list_terminals()[0]["terminal_id"]
    store.db.execute(
        "UPDATE terminals SET title=? WHERE terminal_id=?", ("New dynamic title", target)
    )
    assert service.handle("qq", message("截图", "screenshot"))["handled"]
    store.db.execute("UPDATE terminals SET window_token=99 WHERE terminal_id=?", (target,))
    assert service.handle("qq", message("截图", "reused"))["rejected"]


@pytest.mark.parametrize("outcome", ["requested", "rejected", "uncertain"])
def test_close_confirmation_reports_actual_outcome_and_does_not_repeat(channels, outcome):
    import re

    from terminal_agent.windows import CloseUncertain

    service, store, manager = channels
    bind(service)
    service.handle("qq", message("终端", "list"))
    service.handle("qq", message("选择 1", "select"))
    attempts = []

    def close(window):
        attempts.append(window)
        if outcome == "rejected":
            raise InputError("unsafe window")
        if outcome == "uncertain":
            raise CloseUncertain("unknown native result")

    manager.backend.close_terminal = close
    service.handle("qq", message("关闭终端", "close"))
    prompt = store._rows("SELECT text FROM channel_outbox ORDER BY id DESC LIMIT 1")[0]["text"]
    code = re.search(r"确认 ([A-F0-9]{6})", prompt)[1]
    result = service.handle("qq", message("确认 " + code, "confirm"))
    assert result["close_status"] == outcome
    reply = store._rows("SELECT text FROM channel_outbox ORDER BY id DESC LIMIT 1")[0]["text"]
    request = store._rows("SELECT * FROM terminal_close_requests")[0]
    if outcome == "requested":
        assert "已发送关闭请求" in reply
    else:
        assert request["error"] in reply
        assert result["rejected" if outcome == "rejected" else "uncertain"]
    assert service.handle("qq", message("确认 " + code, "confirm"))["duplicate"]
    assert len(attempts) == 1


def test_long_unicode_replies_are_split_without_losing_content(channels):
    service, store, _ = channels
    text = "中文🙂" * 900
    with store.transaction():
        service.db.enqueue(
            "qq", service.generations["qq"], message("").route(), text, dedupe="long"
        )
    rows = store._rows("SELECT text FROM channel_outbox ORDER BY id")
    assert "".join(row["text"] for row in rows) == text
    assert all(len(row["text"].encode()) <= 1800 for row in rows)


def test_disabled_channel_queue_cannot_starve_other_channels(channels):
    service, store, _ = channels
    bind(service)
    service.update("qq", {"enabled": False})
    service.update("wechat", {"enabled": True})
    bind(service, "wechat")
    with store.transaction():
        for index in range(20):
            service.db.enqueue("qq", service.generations["qq"], message("").route(), str(index))
        service.db.enqueue("wechat", service.generations["wechat"], message("").route(), "微信回复")
    received = []

    class Sender:
        def send(self, route, text, image=None):
            received.append(text)

    service.transports["wechat"] = Sender()
    for index in range(4):
        service.flush(now=time.time() + index)
    assert "微信回复" in received
