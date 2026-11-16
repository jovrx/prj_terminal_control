"""Configuration for message channels; credentials are write-only and DPAPI protected."""

import json
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

ChannelId = Literal["dingtalk", "qq", "wechat", "wecom"]
CHANNEL_NAMES = {"dingtalk": "钉钉", "qq": "QQ", "wechat": "个人微信", "wecom": "企业微信"}
SECRET_KEYS = {"app_secret", "access_token", "verification_token", "encrypt_key"}
ENTROPY = b"terminal-agent-message-channels-v1"


class ChannelSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    enabled: bool = False
    app_id: str = Field(default="", max_length=200)
    app_secret: str = Field(default="", max_length=2048, repr=False)
    agent_id: str = Field(default="", max_length=80)
    access_token: str = Field(default="", max_length=2048, repr=False)
    verification_token: str = Field(default="", max_length=2048, repr=False)
    encrypt_key: str = Field(default="", max_length=200, repr=False)
    bridge_url: str = Field(default="http://127.0.0.1:3000", max_length=2048)
    bridge_port: int = Field(default=10086, ge=1024, le=65534)
    allowed_users: list[str] = Field(default_factory=list, max_length=200)
    allowed_chats: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("bridge_url")
    @classmethod
    def local_bridge(cls, value):
        url = urlsplit(value)
        if (
            url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in {"", "/"}
        ):
            raise ValueError("桥接地址必须是本机 HTTP 地址，不含路径、凭证或查询参数")
        if url.port is None:
            raise ValueError("桥接地址必须指定端口")
        return value.rstrip("/")

    @field_validator("allowed_users", "allowed_chats")
    @classmethod
    def identifiers(cls, values):
        if any(not v.strip() or len(v) > 200 or any(ord(c) < 32 for c in v) for v in values):
            raise ValueError("授权 ID 不能为空、超过 200 字或包含控制字符")
        return list(dict.fromkeys(v.strip() for v in values))

    def ready(self, channel):
        if channel == "dingtalk":
            return bool(self.app_id and self.app_secret)
        if channel == "qq":
            return bool(self.access_token)
        if channel == "wecom":
            return bool(
                self.app_id
                and self.agent_id
                and self.app_secret
                and self.verification_token
                and len(self.encrypt_key) == 43
            )
        return True

    def public(self, channel):
        return self.model_dump(exclude=SECRET_KEYS) | {
            **{f"{key}_configured": bool(getattr(self, key)) for key in SECRET_KEYS},
            "configured": self.ready(channel),
        }


def encrypt(values):
    import win32crypt

    return win32crypt.CryptProtectData(
        json.dumps(values, ensure_ascii=False).encode(),
        "Terminal Agent Channels",
        ENTROPY,
        None,
        None,
        1,
    )


def decrypt(blob):
    import win32crypt

    try:
        return json.loads(win32crypt.CryptUnprotectData(blob, ENTROPY, None, None, 1)[1])
    except Exception:
        raise RuntimeError("无法解密渠道配置，请使用保存时的 Windows 用户启动") from None
