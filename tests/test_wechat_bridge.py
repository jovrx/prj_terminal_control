import base64
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from terminal_agent.channel_models import IncomingMessage
from terminal_agent.channel_settings import ChannelSettings
from terminal_agent.channel_transports import WechatTransport

from .helpers import TEST_PNG
from .test_channels import channels as _channel_fixture

ROUTE = {"user_id": "wxid_user", "chat_id": "wxid_user", "private": True}


@pytest.fixture
def fake_sdk(tmp_path, monkeypatch):
    shutil.copyfile(Path(__file__).with_name("fake_wcferry.py"), tmp_path / "wcferry.py")
    (tmp_path / "mode").write_text("ok")
    (tmp_path / "messages").write_text("[]")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "wcferry", raising=False)
    yield tmp_path
    sys.modules.pop("wcferry", None)


@pytest.fixture
def bridge(fake_sdk):
    transport = WechatTransport(ChannelSettings(app_id="wxid_bot"))
    yield transport
    transport.close()


@pytest.fixture(name="channels")
def message_channels(tmp_path):
    yield from _channel_fixture.__wrapped__(tmp_path)


@pytest.mark.parametrize("operation", ["connect_exit", "send_hard_exit"])
def test_sdk_hard_exit_does_not_exit_host_process(fake_sdk, operation):
    (fake_sdk / "mode").write_text(operation)
    script = """
from terminal_agent.channel_settings import ChannelSettings
from terminal_agent.channel_transports import WechatTransport

if __name__ == '__main__':
    bridge = WechatTransport(ChannelSettings())
    try:
        bridge.connect()
        bridge.send({'chat_id': 'wxid_user'}, 'result')
    except RuntimeError:
        pass
    else:
        raise AssertionError('SDK exit must report a failed operation')
    finally:
        bridge.close()
    print('host survived')
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(fake_sdk), str(Path(__file__).parents[1] / "src")])
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert b"host survived" in result.stdout


@pytest.mark.parametrize("mode", ["wrong_account", "logged_out", "receive_disabled"])
def test_failed_connect_cleans_up_and_cannot_send(fake_sdk, bridge, mode):
    (fake_sdk / "mode").write_text(mode)
    with pytest.raises(RuntimeError):
        bridge.connect()
    with pytest.raises(RuntimeError):
        bridge.send(ROUTE, "must not send")
    calls = [json.loads(line) for line in (fake_sdk / "calls").read_text().splitlines()]
    assert calls == [{"cleanup": True}]


def test_bridge_receives_filters_and_sends_text_and_image(fake_sdk, bridge):
    (fake_sdk / "messages").write_text(
        json.dumps(
            [
                {"id": "own", "content": "ignore", "own": True},
                {"id": "image", "content": "ignore", "text": False},
                {"id": "old", "content": "ignore", "age": 400},
                {"id": "private", "content": "终端"},
                {"id": "group", "content": "状态", "room": "room@chatroom"},
            ]
        )
    )
    bridge.connect()
    assert [bridge.receive() for _ in range(3)] == [None, None, None]
    assert bridge.receive() == IncomingMessage("private", "wxid_user", "wxid_user", "终端")
    assert bridge.receive() == IncomingMessage(
        "group",
        "wxid_user",
        "room@chatroom",
        "状态",
        False,
    )
    assert bridge.receive() is None
    bridge.send(ROUTE, "执行结果")
    bridge.send(ROUTE, "", TEST_PNG)
    bridge.close()
    calls = [json.loads(line) for line in (fake_sdk / "calls").read_text().splitlines()]
    assert calls[0] == {"text": "执行结果", "recipient": "wxid_user"}
    assert base64.b64decode(calls[1]["image"]) == TEST_PNG
    assert calls[1]["recipient"] == "wxid_user"
    assert not Path(calls[1]["filename"]).exists()
    assert calls[2] == {"cleanup": True}


def test_sdk_send_exit_retries_without_stopping_other_channel_delivery(fake_sdk, channels):
    service, store, _ = channels
    service.update(
        "wechat", {"enabled": True, "app_id": "wxid_bot", "allowed_users": ["wxid_user"]}
    )
    service.update("qq", {"allowed_users": ["10001"]})
    transport = service.transports["wechat"]
    transport.connect()
    (fake_sdk / "mode").write_text("send_exit")
    delivered = []

    class Sender:
        def send(self, route, text, image=None):
            delivered.append(text)

    service.transports["qq"] = Sender()
    with store.transaction():
        service.db.enqueue("wechat", service.generations["wechat"], ROUTE, "wechat result")
        service.db.enqueue(
            "qq",
            service.generations["qq"],
            {"user_id": "10001", "chat_id": "10001", "private": True},
            "qq result",
        )
    now = time.time()
    service.flush(now=now)
    assert delivered == ["qq result"]
    pending = store._rows("SELECT * FROM channel_outbox WHERE channel='wechat'")[0]
    assert pending["attempts"] == 1 and pending["delivered"] is None
    assert service.status()["wechat"]["reply_failed"]
    (fake_sdk / "mode").write_text("ok")
    transport.connect()
    service.flush(now=now + 60)
    assert store._rows("SELECT delivered FROM channel_outbox WHERE channel='wechat'")[0][
        "delivered"
    ]
    assert not service.status()["wechat"]["reply_failed"]


def test_sdk_cleanup_exit_does_not_escape_close(fake_sdk, bridge):
    bridge.connect()
    (fake_sdk / "mode").write_text("cleanup_exit")
    bridge.close()
    bridge.close()
    with pytest.raises(RuntimeError):
        bridge.send(ROUTE, "must not send")


def test_image_tempfile_is_removed_even_when_sdk_exits(fake_sdk, bridge):
    bridge.connect()
    (fake_sdk / "mode").write_text("send_hard_exit")
    with pytest.raises(RuntimeError):
        bridge.send(ROUTE, "", TEST_PNG)
    calls = [json.loads(line) for line in (fake_sdk / "calls").read_text().splitlines()]
    assert not Path(calls[0]["filename"]).exists()


def test_unresponsive_sdk_times_out_and_worker_is_reaped(fake_sdk, bridge):
    bridge.connect()
    pid = bridge.process.pid
    bridge.timeout = 0.05
    (fake_sdk / "mode").write_text("send_hang")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="超时"):
        bridge.send(ROUTE, "result")
    assert time.monotonic() - started < 6
    assert pid not in [child.pid for child in multiprocessing.active_children()]
    with pytest.raises(RuntimeError):
        bridge.receive()


def test_missing_optional_sdk_reports_import_error_and_disables_send(fake_sdk, bridge):
    (fake_sdk / "wcferry.py").write_text("raise ImportError('optional SDK missing')")
    with pytest.raises(ImportError):
        bridge.connect()
    with pytest.raises(RuntimeError):
        bridge.send(ROUTE, "must not send")
