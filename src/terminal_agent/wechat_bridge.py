"""Keep WeChatFerry's process exits and RPC failures outside the service process."""

import multiprocessing
import os
import queue
import tempfile
import threading
import time
from pathlib import Path

from .channel_models import IncomingMessage


def receive_message(wcf):
    try:
        msg = wcf.get_msg(block=True)
    except queue.Empty:
        if not wcf.is_login():
            raise RuntimeError("微信已退出登录") from None
        return None
    if msg.from_self() or not msg.is_text() or abs(time.time() - msg.ts) > 300:
        return None
    private = not msg.from_group()
    return IncomingMessage(
        str(msg.id),
        msg.sender,
        msg.sender if private else msg.roomid,
        msg.content,
        private,
    )


def send_message(wcf, route, text, image_path):
    if image_path:
        result = wcf.send_image(image_path, route["chat_id"])
    else:
        result = wcf.send_text(text, route["chat_id"])
    if result != 0:
        raise RuntimeError("微信桥接发送失败")


def run_bridge(peer, port, account):
    wcf = None
    try:
        try:
            from wcferry import Wcf
        except ImportError:
            peer.send(("missing_dependency", None))
            return
        # Remote mode connects to an existing bridge and never injects a DLL.
        wcf = Wcf(host="127.0.0.1", port=port, block=False)
        if not wcf.is_login():
            peer.send(("logged_out", None))
            return
        if account and wcf.get_self_wxid() != account:
            peer.send(("wrong_account", None))
            return
        if not wcf.enable_receiving_msg():
            peer.send(("receive_disabled", None))
            return
        peer.send(("ok", None))
        while True:
            operation, args = peer.recv()
            if operation == "close":
                return
            if operation == "receive":
                value = receive_message(wcf)
            elif operation == "send":
                value = send_message(wcf, *args)
            else:
                raise ValueError("Unsupported bridge operation")
            peer.send(("ok", value))
    except (Exception, SystemExit):
        # SDK exceptions may contain message text. Only return a fixed failure code.
        try:
            peer.send(("error", None))
        except (EOFError, OSError):
            pass
    finally:
        if wcf is not None:
            try:
                wcf.cleanup()
            except (Exception, SystemExit):
                pass
        peer.close()


class WechatTransport:
    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.RLock()
        self.process = self.peer = None
        self.ready = False
        self.timeout = 15

    def connect(self):
        with self.lock:
            self.close()
            context = multiprocessing.get_context("spawn")
            self.peer, child = context.Pipe()
            self.process = context.Process(
                target=run_bridge,
                args=(child, self.settings.bridge_port, self.settings.app_id),
                daemon=True,
                name="wechat-bridge",
            )
            try:
                self.process.start()
                child.close()
                self._read()
                self.ready = True
            except Exception:
                child.close()
                self.close()
                raise

    def _read(self):
        try:
            if not self.peer.poll(self.timeout):
                raise RuntimeError("微信桥接响应超时")
            kind, value = self.peer.recv()
        except (EOFError, OSError):
            raise RuntimeError("微信桥接进程已退出或连接中断") from None
        if kind == "missing_dependency":
            raise ImportError("未安装个人微信桥接依赖")
        if kind != "ok":
            reason = {
                "logged_out": "请先在微信客户端登录",
                "wrong_account": "微信登录账号与配置的机器人微信 ID 不匹配",
                "receive_disabled": "微信桥接未能启用消息接收",
            }.get(kind, "微信桥接操作失败，请检查桥接连接和登录状态")
            raise RuntimeError(reason)
        return value

    def _call(self, operation, *args):
        with self.lock:
            if not self.ready:
                raise RuntimeError("个人微信桥接未连接")
            try:
                self.peer.send((operation, args))
                return self._read()
            except Exception:
                self.close()
                raise

    def receive(self):
        return self._call("receive")

    def send(self, route, text, image=None):
        if not image:
            return self._call("send", route, text, None)
        # The parent owns the file so an SDK os._exit cannot bypass its cleanup.
        descriptor, filename = tempfile.mkstemp(suffix=".png", prefix="terminal-agent-")
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(image)
            return self._call("send", route, text, filename)
        finally:
            Path(filename).unlink(missing_ok=True)

    def close(self):
        with self.lock:
            self.ready = False
            process, peer = self.process, self.peer
            self.process = self.peer = None
            if peer is not None:
                try:
                    peer.send(("close", ()))
                except (EOFError, OSError):
                    pass
                finally:
                    peer.close()
            if process is not None and process.pid is not None:
                process.join(timeout=2)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=2)
                process.close()
