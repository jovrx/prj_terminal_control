import json
import subprocess
import sys
import threading
import time

import pytest

from terminal_agent.config import FeishuSettings
from terminal_agent.feishu import EventError, FeishuIngress
from terminal_agent.feishu_settings import public_feishu
from terminal_agent.feishu_ws import FeishuWebsocket
from terminal_agent.feishu_ws_worker import PipeDispatcher
from terminal_agent.models import RawWindow
from terminal_agent.storage import Store

from .test_feishu import event, signed


@pytest.fixture
def feishu_context(tmp_path):
    store = Store(tmp_path / "ws.db")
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
    try:
        yield store, terminal_id, settings
    finally:
        store.close()


def test_ws_ready_without_webhook_secrets():
    settings = FeishuSettings(
        event_transport="websocket",
        app_id="cli_test",
        app_secret="secret",
        allowed_users=["ou_allowed"],
    )
    assert public_feishu(settings)["events_configured"]
    assert "secret" not in public_feishu(settings).values()


def test_authenticated_ws_event_uses_shared_authorization_and_deduplication(feishu_context):
    store, terminal_id, settings = feishu_context
    ws = settings.model_copy(update={"event_transport": "websocket", "app_secret": "secret"})
    ingress = FeishuIngress(ws, store, clock=lambda: 1000)
    payload = event(terminal_id)
    with pytest.raises(EventError, match="HTTP"):
        ingress.handle(*signed(payload))
    del payload["header"]["token"]
    first = ingress.handle_websocket(payload)
    assert ingress.handle_websocket(payload) == {"task_id": first["task_id"], "duplicate": True}
    payload["event"]["sender"]["sender_id"]["open_id"] = "intruder"
    with pytest.raises(EventError, match="sender"):
        ingress.handle_websocket(payload)
    payload["header"]["app_id"] = "another"
    with pytest.raises(EventError, match="another app"):
        ingress.handle_websocket(payload)
    assert len(store.list_tasks()) == 1


def test_sdk_pipe_waits_for_persistence_acknowledgement(monkeypatch, capsys):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("retry\nok\n"))
    with pytest.raises(RuntimeError):
        PipeDispatcher()._do_without_validation(b'{"schema":"2.0"}')
    PipeDispatcher()._do_without_validation(b'{"schema":"2.0"}')
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"event": {"schema": "2.0"}},
        {"event": {"schema": "2.0"}},
    ]


def test_sdk_pipe_returns_callback_response(monkeypatch, capsys):
    import io

    reply = {"toast": {"type": "success", "content": "selected"}}
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"ok": True, "response": reply}) + "\n")
    )
    assert PipeDispatcher()._do_without_validation(b'{"schema":"2.0"}') == reply
    capsys.readouterr()


def test_parent_sends_card_response_to_sdk(feishu_context):
    import io
    from types import SimpleNamespace

    _, _, settings = feishu_context
    reply = {"toast": {"type": "success", "content": "selected"}}
    ingress = SimpleNamespace(
        settings=settings, handle_websocket=lambda _: {"handled": True, "callback_response": reply}
    )
    supervisor = FeishuWebsocket(ingress, threading.RLock())
    worker = SimpleNamespace(stdin=io.StringIO())
    supervisor.process = worker
    assert supervisor._dispatch(worker, settings, {"event": {}})
    assert json.loads(worker.stdin.getvalue())["response"] == reply


def test_sdk_card_frame_is_acknowledged_with_response():
    import asyncio
    import base64
    from types import SimpleNamespace

    from terminal_agent.feishu_ws_worker import handle_data_frame

    class Headers(list):
        def add(self):
            item = SimpleNamespace(key="", value="")
            self.append(item)
            return item

    headers = Headers([
        SimpleNamespace(key="sum", value="1"),
        SimpleNamespace(key="type", value="card"),
    ])
    frame = SimpleNamespace(headers=headers, payload=b'{"schema":"2.0"}')
    frame.SerializeToString = lambda: frame.payload
    callback = {"toast": {"type": "success", "content": "updated"}}
    written = []

    async def write(value):
        written.append(json.loads(value))

    def marshal(value):
        if hasattr(value, "code"):
            return json.dumps({"code": value.code, "data": getattr(value, "data", b"").decode()})
        return json.dumps(value)

    sdk = SimpleNamespace(
        _get_by_key=lambda hs, key: next(h.value for h in hs if h.key == key),
        HEADER_SUM="sum",
        HEADER_BIZ_RT="biz_rt",
        HEADER_TYPE="type",
        MessageType=SimpleNamespace(CARD=SimpleNamespace(value="card")),
        Response=lambda **kw: SimpleNamespace(**kw),
        JSON=SimpleNamespace(marshal=marshal),
    )
    ready = threading.Event()
    loop_stayed_responsive = []

    def handle_event(_):
        loop_stayed_responsive.append(ready.wait(timeout=1))
        return callback

    client = SimpleNamespace(
        _event_handler=SimpleNamespace(_do_without_validation=handle_event),
        _write_message=write,
    )

    async def dispatch():
        task = asyncio.create_task(handle_data_frame(sdk, client, frame, asyncio.Lock()))
        await asyncio.sleep(0)
        ready.set()
        await task

    asyncio.run(dispatch())
    assert loop_stayed_responsive == [True]
    assert written[0]["code"] == 200
    assert json.loads(base64.b64decode(written[0]["data"])) == callback


@pytest.mark.parametrize("waiting_for_pipe", [True, False])
def test_slow_card_gets_one_prompt_response_and_pipe_stays_ordered(monkeypatch, waiting_for_pipe):
    import asyncio
    import base64
    from types import SimpleNamespace

    from terminal_agent import feishu_ws_worker

    monkeypatch.setattr(feishu_ws_worker, "CARD_RESPONSE_TIMEOUT", 0.10, raising=False)
    replies = []
    handled = []
    entered = threading.Event()
    release = threading.Event()
    response_sent = asyncio.Event()

    class Headers(dict):
        def add(self):
            return SimpleNamespace()

    def frame(label, kind):
        result = SimpleNamespace(headers=Headers(sum="1", type=kind), payload=label.encode())
        result.SerializeToString = lambda: result.payload
        return result

    def marshal(value):
        if hasattr(value, "code"):
            value = {"code": value.code, "data": getattr(value, "data", b"").decode()}
        return json.dumps(value)

    sdk = SimpleNamespace(
        _get_by_key=lambda headers, key: headers[key],
        HEADER_SUM="sum",
        HEADER_BIZ_RT="biz_rt",
        HEADER_TYPE="type",
        MessageType=SimpleNamespace(CARD=SimpleNamespace(value="card")),
        Response=lambda **kw: SimpleNamespace(**kw),
        JSON=SimpleNamespace(marshal=marshal),
    )

    def handle(payload):
        handled.append(payload)
        if payload == (b"event" if waiting_for_pipe else b"slow-card"):
            entered.set()
            assert release.wait(5)
        return {"toast": {"type": "success", "content": payload.decode()}}

    async def write(value):
        reply = json.loads(value)
        assert reply["code"] == 200
        toast = json.loads(base64.b64decode(reply["data"]))["toast"]
        replies.append(toast)
        if toast["type"] == "warning":
            response_sent.set()

    client = SimpleNamespace(
        _event_handler=SimpleNamespace(_do_without_validation=handle),
        _write_message=write,
    )

    async def dispatch():
        pipe_lock = asyncio.Lock()

        def start(label, kind):
            return asyncio.create_task(
                feishu_ws_worker.handle_data_frame(sdk, client, frame(label, kind), pipe_lock)
            )

        event = start("event", "event") if waiting_for_pipe else None
        card = None
        try:
            if event is not None:
                assert await asyncio.to_thread(entered.wait, 2)
            card = start("slow-card", "card")
            if not waiting_for_pipe:
                assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.wait_for(response_sent.wait(), timeout=1)
            assert not release.is_set()
        finally:
            release.set()
            for task in (event, card):
                if task is not None:
                    await task
        await start("next-card", "card")

    asyncio.run(dispatch())
    if waiting_for_pipe:
        assert handled == [b"event", b"next-card"]
        assert replies[0]["type"] == "warning"
        assert "未受理" in replies[0]["content"]
        assert [reply["content"] for reply in replies[1:]] == ["event", "next-card"]
    else:
        assert handled == [b"slow-card", b"next-card"]
        assert replies[0]["type"] == "warning"
        assert "先查看" in replies[0]["content"]
        assert [reply["content"] for reply in replies[1:]] == ["next-card"]


def test_supervisor_receives_from_child_and_stops_on_mode_change(feishu_context, monkeypatch):
    store, terminal_id, settings = feishu_context
    ingress = FeishuIngress(
        settings.model_copy(update={"event_transport": "websocket", "app_secret": "fixture"}),
        store,
    )
    payload = event(terminal_id)
    program = (
        "import json,sys; json.loads(sys.stdin.readline());"
        "print(json.dumps({'state':'connected'}),flush=True);"
        f"print(json.dumps({{'event':{payload!r}}}),flush=True);"
        "assert sys.stdin.readline().strip() == 'ok';"
        "sys.stdin.read()"
    )
    popen = subprocess.Popen
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda args, **kw: popen(
            [sys.executable, "-c", program],
            **kw,
        ),
    )
    supervisor = FeishuWebsocket(ingress, threading.RLock())
    try:
        supervisor.tick()
        worker = supervisor.process
        deadline = time.monotonic() + 10
        while not supervisor.status()["last_event"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert supervisor.status() == {"state": "connected", "last_event": "accepted"}
        assert len(store.list_tasks()) == 1
        ingress.settings = settings
        assert not supervisor._dispatch(worker, supervisor.session, {"event": payload})
        supervisor.tick()
        assert worker.poll() is not None
        assert supervisor.status() == {"state": "disabled", "last_event": ""}
    finally:
        supervisor.close()


def test_slow_sdk_import_survives_connection_deadline(feishu_context, monkeypatch):
    from types import SimpleNamespace

    store, _, settings = feishu_context
    ingress = FeishuIngress(
        settings.model_copy(update={"event_transport": "websocket", "app_secret": "fixture"}),
        store,
    )
    supervisor = FeishuWebsocket(ingress, threading.RLock())
    supervisor.session = ingress.settings
    supervisor.state = "initializing"
    supervisor.started = 100
    worker = SimpleNamespace(poll=lambda: None)
    supervisor.process = worker
    supervisor.reader = SimpleNamespace(is_alive=lambda: True)
    stopped = []

    def stop():
        stopped.append(supervisor.state)
        supervisor.process = None

    monkeypatch.setattr(supervisor, "_stop", stop)
    monkeypatch.setattr("terminal_agent.feishu_ws.time.monotonic", lambda: 280)
    supervisor.tick()
    assert not stopped, "SDK imports must have their own startup deadline"
    assert supervisor._dispatch(worker, ingress.settings, {"state": "connecting"})
    assert supervisor.state == "connecting"
    monkeypatch.setattr("terminal_agent.feishu_ws.time.monotonic", lambda: 305)
    supervisor.tick()
    assert not stopped, "connection timeout must start after the SDK is loaded"
    monkeypatch.setattr("terminal_agent.feishu_ws.time.monotonic", lambda: 311)
    supervisor.tick()
    assert stopped == ["connecting"]


def test_stuck_sdk_import_is_restarted(feishu_context, monkeypatch):
    from types import SimpleNamespace

    store, _, settings = feishu_context
    ingress = FeishuIngress(
        settings.model_copy(update={"event_transport": "websocket", "app_secret": "fixture"}),
        store,
    )
    supervisor = FeishuWebsocket(ingress, threading.RLock())
    supervisor.session = ingress.settings
    supervisor.state = "initializing"
    supervisor.started = 100
    supervisor.process = SimpleNamespace(poll=lambda: None)
    supervisor.reader = SimpleNamespace(is_alive=lambda: True)
    stopped = []

    def stop():
        stopped.append(True)
        supervisor.process = None

    monkeypatch.setattr(supervisor, "_stop", stop)
    monkeypatch.setattr("terminal_agent.feishu_ws.time.monotonic", lambda: 401)
    supervisor.tick()
    assert stopped
    assert supervisor.state == "disconnected"
