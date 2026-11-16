import json
import time
from types import SimpleNamespace

import httpx
import pytest

from terminal_agent.channel_connections import DING_TOPIC, ChannelConnection
from terminal_agent.channel_settings import ChannelSettings
from terminal_agent.channel_transports import DingTalkTransport, WecomTransport

from .helpers import TEST_PNG
from .test_channels import channels as _channel_fixture


@pytest.fixture(name="channels")
def message_channels(tmp_path):
    yield from _channel_fixture.__wrapped__(tmp_path)


@pytest.mark.parametrize("private", [True, False])
def test_dingtalk_sends_to_original_user_or_group_and_uploads_images(private):
    requests = []

    def api(request):
        requests.append(request)
        if request.url.path.endswith("/accessToken"):
            return httpx.Response(200, json={"accessToken": "platform-token", "expireIn": 7200})
        if request.url.path.endswith("/upload"):
            return httpx.Response(200, json={"errcode": 0, "media_id": "image-media"})
        return httpx.Response(200, json={"processQueryKey": "request"})

    with httpx.Client(transport=httpx.MockTransport(api)) as client:
        transport = DingTalkTransport(ChannelSettings(app_id="app", app_secret="secret"), client)
        route = {"user_id": "employee", "chat_id": "conversation", "private": private}
        transport.send(route, "执行结果")
        transport.send(route, "", TEST_PNG)
    sent = [r for r in requests if "/robot/" in r.url.path]
    body = json.loads(sent[0].content)
    assert body["userIds" if private else "openConversationId"] == (
        ["employee"] if private else "conversation"
    )
    assert body["msgKey"] == "sampleText"
    assert json.loads(body["msgParam"]) == {"content": "执行结果"}
    assert sent[0].headers["x-acs-dingtalk-access-token"] == "platform-token"
    assert json.loads(json.loads(sent[1].content)["msgParam"]) == {"photoURL": "image-media"}
    assert len([r for r in requests if r.url.path.endswith("/accessToken")]) == 1


def test_wecom_uploads_and_delivers_text_and_image_with_cached_token():
    requests = []

    def api(request):
        requests.append(request)
        if request.url.path.endswith("/gettoken"):
            return httpx.Response(
                200, json={"errcode": 0, "access_token": "platform-token", "expires_in": 7200}
            )
        if request.url.path.endswith("/upload"):
            return httpx.Response(200, json={"errcode": 0, "media_id": "wecom-image"})
        return httpx.Response(200, json={"errcode": 0})

    with httpx.Client(transport=httpx.MockTransport(api)) as client:
        transport = WecomTransport(
            ChannelSettings(app_id="corp", app_secret="secret", agent_id="1001"), client
        )
        transport.send({"user_id": "employee"}, "执行结果")
        transport.send({"user_id": "employee"}, "", TEST_PNG)
    sent = [json.loads(r.content) for r in requests if r.url.path.endswith("/send")]
    assert sent[0] == {
        "touser": "employee",
        "agentid": "1001",
        "msgtype": "text",
        "text": {"content": "执行结果"},
    }
    assert sent[1]["image"] == {"media_id": "wecom-image"}
    assert "text" not in sent[1]
    assert len([r for r in requests if r.url.path.endswith("/gettoken")]) == 1


def test_dingtalk_stream_receives_and_acknowledges_platform_frames(channels, monkeypatch):
    import websockets.sync.client

    from terminal_agent import channel_connections

    service, store, _ = channels
    service.update(
        "dingtalk",
        {"enabled": True, "app_id": "app", "app_secret": "secret", "allowed_users": ["employee"]},
    )
    connection = ChannelConnection(
        service, "dingtalk", service.configs["dingtalk"], service.generations["dingtalk"]
    )
    frames = [
        {
            "type": "SYSTEM",
            "headers": {"messageId": "ping", "topic": "ping"},
            "data": '{"opaque":"value"}',
        },
        {
            "type": "CALLBACK",
            "headers": {"messageId": "event", "topic": DING_TOPIC},
            "data": json.dumps(
                {
                    "msgtype": "text",
                    "msgId": "incoming",
                    "senderStaffId": "employee",
                    "conversationType": "1",
                    "text": {"content": "终端"},
                }
            ),
        },
        {"type": "SYSTEM", "headers": {"messageId": "stop", "topic": "disconnect"}, "data": "{}"},
    ]
    acknowledgements = []

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def recv(self, timeout):
            return json.dumps(frames.pop(0))

        def send(self, payload):
            acknowledgements.append(json.loads(payload))

    monkeypatch.setattr(websockets.sync.client, "connect", lambda *a, **kw: Socket())
    monkeypatch.setattr(
        channel_connections,
        "make_client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={"endpoint": "wss://stream.dingtalk.com/connect", "ticket": "credential"},
                )
            )
        ),
    )
    connection.dingtalk()
    assert acknowledgements[0]["headers"]["messageId"] == "ping"
    assert json.loads(acknowledgements[0]["data"]) == {"opaque": "value"}
    assert acknowledgements[1]["headers"]["messageId"] == "event"
    assert (
        "Codex"
        in store._rows("SELECT text FROM channel_outbox WHERE channel='dingtalk'")[0]["text"]
    )


def test_wechat_bridge_receive_filters_own_messages_and_preserves_private_route(channels):
    service, store, _ = channels
    service.update("wechat", {"enabled": True, "allowed_users": ["wxid_user"]})
    connection = ChannelConnection(
        service, "wechat", service.configs["wechat"], service.generations["wechat"]
    )
    queue = [True, False]

    class Bridge:
        def connect(self):
            pass

        def close(self):
            pass

        @property
        def wcf(self):
            return self

        def get_msg(self, block):
            own = queue.pop(0)
            if not queue:
                connection.stop.set()
            return SimpleNamespace(
                id="self" if own else "other",
                ts=time.time(),
                sender="wxid_user",
                roomid="",
                content="终端",
                from_self=lambda: own,
                is_text=lambda: True,
                from_group=lambda: False,
            )

    service.transports["wechat"] = Bridge()
    connection.transport = service.transports["wechat"]
    connection.wechat()
    rows = store._rows("SELECT route,text FROM channel_outbox WHERE channel='wechat'")
    assert len(rows) == 1
    assert json.loads(rows[0]["route"]) == {
        "user_id": "wxid_user",
        "chat_id": "wxid_user",
        "private": True,
    }
    assert "Codex" in rows[0]["text"]
