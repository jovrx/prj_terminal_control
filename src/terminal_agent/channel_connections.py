"""Bounded background receive loops; each instance belongs to one credential generation."""

import json
import queue
import threading
import time
from urllib.parse import quote, urlsplit

from .channel_models import IncomingMessage
from .channel_transports import checked, make_client, normalize_dingtalk

DING_TOPIC = "/v1.0/im/bot/messages/get"


class ChannelConnection:
    def __init__(self, service, channel, settings, generation):
        self.service, self.channel = service, channel
        self.settings, self.generation = settings, generation
        self.transport = service.transports[channel]
        self.stop = threading.Event()
        self.socket = None
        self.thread = threading.Thread(target=self.run, daemon=True, name=f"channel-{channel}")

    def state(self, value):
        with self.service.lock:
            if self.service.generations[self.channel] == self.generation and not self.stop.is_set():
                self.service.states[self.channel]["state"] = value

    def start(self):
        self.thread.start()

    def run(self):
        delay = 1
        while not self.stop.is_set():
            try:
                self.state("connecting")
                if self.channel == "dingtalk":
                    self.dingtalk()
                elif self.channel == "wechat":
                    self.wechat()
                elif self.channel == "qq":
                    self.onebot()
                else:
                    self.state("waiting_callback")
                    return
                delay = 1
            except ImportError:
                self.state("missing_dependency")
                delay = 60
            except (Exception, SystemExit):
                # SDK errors may contain access tokens or message text. Keep them out of logs/UI.
                self.state("disconnected")
            if self.stop.wait(delay):
                return
            delay = min(60, delay * 2)

    def onebot(self):
        transport = self.transport
        while not self.stop.is_set():
            data = transport.call("get_status", {}).get("data", {})
            self.state(
                "connected" if data.get("online") and data.get("good", True) else "disconnected"
            )
            if self.stop.wait(15):
                return

    def wechat(self):
        transport = self.transport
        transport.connect()
        self.state("connected")
        try:
            while not self.stop.is_set():
                try:
                    msg = transport.wcf.get_msg(block=True)
                except queue.Empty:
                    with transport.lock:
                        if not transport.wcf.is_login():
                            raise RuntimeError("微信已退出登录") from None
                    continue
                if msg.from_self() or not msg.is_text() or abs(time.time() - msg.ts) > 300:
                    continue
                private = not msg.from_group()
                event = IncomingMessage(
                    str(msg.id),
                    msg.sender,
                    msg.sender if private else msg.roomid,
                    msg.content,
                    private,
                )
                self.service.handle("wechat", event, generation=self.generation)
        finally:
            transport.close()

    def dingtalk(self):
        from websockets.sync.client import connect

        with make_client() as client:
            data = checked(
                client.post(
                    "https://api.dingtalk.com/v1.0/gateway/connections/open",
                    json={
                        "clientId": self.settings.app_id,
                        "clientSecret": self.settings.app_secret,
                        "subscriptions": [{"type": "CALLBACK", "topic": DING_TOPIC}],
                        "ua": "terminal-agent/0.1",
                        "localIp": "127.0.0.1",
                    },
                )
            )
        url = urlsplit(data["endpoint"])
        if url.scheme != "wss" or not (url.hostname or "").endswith(".dingtalk.com"):
            raise ValueError("钉钉返回了无效的长连接地址")
        address = data["endpoint"] + "?ticket=" + quote(data["ticket"], safe="")
        with connect(address, open_timeout=8, close_timeout=2, max_size=1_000_000) as socket:
            self.socket = socket
            self.state("connected")
            while not self.stop.is_set():
                try:
                    payload = json.loads(socket.recv(timeout=1))
                except TimeoutError:
                    continue
                headers = payload.get("headers", {})
                topic, kind = headers.get("topic"), payload.get("type")
                ack_data = {}
                if kind == "SYSTEM":
                    if topic == "disconnect":
                        return
                    ack_data = json.loads(payload.get("data", "{}"))
                elif kind == "CALLBACK" and topic == DING_TOPIC:
                    event = normalize_dingtalk(json.loads(payload.get("data", "{}")))
                    if event:
                        self.service.handle("dingtalk", event, generation=self.generation)
                socket.send(
                    json.dumps(
                        {
                            "code": 200,
                            "headers": {
                                "messageId": headers.get("messageId"),
                                "contentType": "application/json",
                            },
                            "message": "OK",
                            "data": json.dumps(ack_data),
                        }
                    )
                )

    def close(self):
        self.stop.set()
        if self.socket:
            self.socket.close()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=10)
