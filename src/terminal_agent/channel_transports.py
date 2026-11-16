"""Platform wire formats. HTTP clients never inherit proxy credentials from the environment."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import tempfile
import threading
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .channel_models import IncomingMessage


def checked(response):
    response.raise_for_status()
    data = response.json()
    if data.get("errcode", data.get("code", data.get("retcode", 0))) not in (0, "0"):
        raise RuntimeError("渠道拒绝消息，请检查凭证、权限及接收目标")
    return data


def normalize_onebot(payload, account=""):
    if payload.get("post_type") != "message" or payload.get("message_type") not in {
        "private",
        "group",
    }:
        return None
    if account and str(payload.get("self_id")) != account:
        return None
    if "time" in payload and abs(time.time() - float(payload["time"])) > 300:
        return None
    user = str(payload.get("user_id", ""))
    if not user or user == str(payload.get("self_id")):
        return None
    segments = payload.get("message", [])
    if not isinstance(segments, list):
        return None  # Configure OneBot's message format as array, never evaluate CQ strings.
    text = "".join(s.get("data", {}).get("text", "") for s in segments if s.get("type") == "text")
    if not text.strip() or "message_id" not in payload:
        return None
    private = payload["message_type"] == "private"
    return IncomingMessage(
        str(payload["message_id"]),
        user,
        user if private else str(payload.get("group_id", "")),
        text,
        private,
    )


def normalize_dingtalk(payload):
    if payload.get("msgtype") != "text" or not payload.get("msgId"):
        return None
    user = payload.get("senderStaffId") or payload.get("senderId", "")
    private = str(payload.get("conversationType")) == "1"
    return IncomingMessage(
        payload["msgId"],
        user,
        user if private else payload.get("conversationId", ""),
        payload.get("text", {}).get("content", "").strip(),
        private,
    )


class OneBotTransport:
    def __init__(self, settings, client):
        self.settings, self.client = settings, client

    def call(self, action, body):
        return checked(
            self.client.post(
                self.settings.bridge_url + "/" + action,
                headers={"Authorization": "Bearer " + self.settings.access_token},
                json=body,
            )
        )

    def send(self, route, text, image=None):
        segments = []
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if image:
            segments.append(
                {"type": "image", "data": {"file": "base64://" + base64.b64encode(image).decode()}}
            )
        private = route["private"]
        self.call(
            "send_private_msg" if private else "send_group_msg",
            {"user_id" if private else "group_id": route["chat_id"], "message": segments},
        )


class DingTalkTransport:
    def __init__(self, settings, client):
        self.settings, self.client = settings, client
        self.token, self.expires = "", 0
        self.lock = threading.Lock()

    def _token(self):
        if time.time() >= self.expires:
            data = checked(
                self.client.post(
                    "https://api.dingtalk.com/v1.0/oauth2/accessToken",
                    json={"appKey": self.settings.app_id, "appSecret": self.settings.app_secret},
                )
            )
            self.token = data["accessToken"]
            self.expires = time.time() + max(1, data["expireIn"] - 60)
        return self.token

    def send(self, route, text, image=None):
        with self.lock:
            token = self._token()
            body = {"robotCode": self.settings.app_id}
            if route["private"]:
                body["userIds"] = [route["user_id"]]
                endpoint = "/v1.0/robot/oToMessages/batchSend"
            else:
                body["openConversationId"] = route["chat_id"]
                endpoint = "/v1.0/robot/groupMessages/send"
            if image:
                media = checked(
                    self.client.post(
                        "https://oapi.dingtalk.com/media/upload",
                        params={"access_token": token, "type": "image"},
                        files={"media": ("terminal.png", image, "image/png")},
                    )
                )
                body.update(
                    msgKey="sampleImageMsg", msgParam=json.dumps({"photoURL": media["media_id"]})
                )
            else:
                body.update(
                    msgKey="sampleText", msgParam=json.dumps({"content": text}, ensure_ascii=False)
                )
            try:
                checked(
                    self.client.post(
                        "https://api.dingtalk.com" + endpoint,
                        headers={"x-acs-dingtalk-access-token": token},
                        json=body,
                    )
                )
            except Exception:
                self.expires = 0
                raise


class WecomCrypto:
    def __init__(self, token, encoding_key, corp_id):
        self.token, self.corp_id = token, corp_id
        self.key = base64.b64decode(encoding_key + "=", validate=True)
        if len(self.key) != 32:
            raise ValueError("无效的 EncodingAESKey")

    def encrypt(self, text):
        raw = text.encode()
        raw = secrets.token_bytes(16) + struct.pack("!I", len(raw)) + raw + self.corp_id.encode()
        pad = 32 - len(raw) % 32
        encryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.key[:16])).encryptor()
        return base64.b64encode(
            encryptor.update(raw + bytes([pad]) * pad) + encryptor.finalize()
        ).decode()

    def decrypt(self, encrypted, signature, timestamp, nonce, *, check_age=True):
        if check_age and abs(time.time() - int(timestamp)) > 300:
            raise ValueError("回调已过期")
        expected = hashlib.sha1(
            "".join(sorted([self.token, timestamp, nonce, encrypted])).encode()
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise ValueError("回调签名无效")
        decryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.key[:16])).decryptor()
        raw = decryptor.update(base64.b64decode(encrypted, validate=True)) + decryptor.finalize()
        pad = raw[-1]
        if not 1 <= pad <= 32 or raw[-pad:] != bytes([pad]) * pad:
            raise ValueError("回调填充无效")
        raw = raw[:-pad]
        if len(raw) < 20:
            raise ValueError("回调长度无效")
        size = struct.unpack("!I", raw[16:20])[0]
        if size > len(raw) - 20 or raw[20 + size :] != self.corp_id.encode():
            raise ValueError("回调接收企业不匹配")
        return raw[20 : 20 + size].decode()


class WecomTransport:
    def __init__(self, settings, client):
        self.settings, self.client = settings, client
        self.token, self.expires = "", 0
        self.lock = threading.Lock()

    def send(self, route, text, image=None):
        with self.lock:
            if time.time() >= self.expires:
                data = checked(
                    self.client.get(
                        "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                        params={
                            "corpid": self.settings.app_id,
                            "corpsecret": self.settings.app_secret,
                        },
                    )
                )
                self.token = data["access_token"]
                self.expires = time.time() + max(1, data["expires_in"] - 60)
            body = {
                "touser": route["user_id"],
                "agentid": self.settings.agent_id,
                "msgtype": "text",
                "text": {"content": text},
            }
            if image:
                media = checked(
                    self.client.post(
                        "https://qyapi.weixin.qq.com/cgi-bin/media/upload",
                        params={"access_token": self.token, "type": "image"},
                        files={"media": ("terminal.png", image, "image/png")},
                    )
                )
                body.update(msgtype="image", image={"media_id": media["media_id"]})
                body.pop("text")
            try:
                result = checked(
                    self.client.post(
                        "https://qyapi.weixin.qq.com/cgi-bin/message/send",
                        params={"access_token": self.token},
                        json=body,
                    )
                )
                if result.get("invaliduser") or result.get("unlicenseduser"):
                    raise RuntimeError("企业微信接收用户无效或不在应用可见范围内")
            except Exception:
                self.expires = 0
                raise


class WechatTransport:
    def __init__(self, settings):
        self.settings, self.wcf = settings, None
        self.lock = threading.RLock()

    def connect(self):
        # Remote mode connects to an already running local bridge; it never injects a DLL.
        from wcferry import Wcf

        with self.lock:
            if self.wcf:
                self.close()
            self.wcf = Wcf(host="127.0.0.1", port=self.settings.bridge_port, block=False)
            if not self.wcf.is_login():
                raise RuntimeError("请先在微信客户端登录")
            if self.settings.app_id and self.wcf.get_self_wxid() != self.settings.app_id:
                raise RuntimeError("微信登录账号与配置的机器人微信 ID 不匹配")
            if not self.wcf.enable_receiving_msg():
                raise RuntimeError("微信桥接未能启用消息接收")

    def send(self, route, text, image=None):
        with self.lock:
            if not self.wcf:
                raise RuntimeError("个人微信桥接未连接")
            if image:
                descriptor, filename = tempfile.mkstemp(suffix=".png", prefix="terminal-agent-")
                try:
                    with os.fdopen(descriptor, "wb") as output:
                        output.write(image)
                    result = self.wcf.send_image(filename, route["chat_id"])
                finally:
                    Path(filename).unlink(missing_ok=True)
            else:
                result = self.wcf.send_text(text, route["chat_id"])
            if result != 0:
                raise RuntimeError("微信桥接发送失败")

    def close(self):
        with self.lock:
            if self.wcf:
                self.wcf.cleanup()
                self.wcf = None


def build_transport(channel, settings, client):
    if channel == "wechat":
        return WechatTransport(settings)
    return {"qq": OneBotTransport, "dingtalk": DingTalkTransport, "wecom": WecomTransport}[channel](
        settings, client
    )


def make_client():
    return httpx.Client(timeout=httpx.Timeout(8, connect=3), trust_env=False)
