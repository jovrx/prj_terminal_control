"""Local Feishu configuration: write-only credentials and Windows user-bound storage."""

import json
import re
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .command_catalog import editable_catalogs
from .config import FeishuSettings, QuickTask, ShortcutCatalogs
from .storage import Conflict

SECRET_KEYS = {"app_secret", "verification_token", "encrypt_key", "webhook_url", "webhook_secret"}
ENTROPY = b"terminal-agent-feishu-settings-v1"


class FeishuPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    app_id: str | None = Field(default=None, max_length=200)
    event_transport: Literal["webhook", "websocket"] | None = None
    app_secret: str | None = Field(default=None, max_length=2048, repr=False)
    verification_token: str | None = Field(default=None, max_length=2048, repr=False)
    encrypt_key: str | None = Field(default=None, max_length=2048, repr=False)
    allowed_users: list[str] | None = Field(default=None, max_length=200)
    allowed_chats: list[str] | None = Field(default=None, max_length=200)
    event_callback_url: str | None = Field(default=None, max_length=2048)
    receive_id: str | None = Field(default=None, max_length=200)
    receive_id_type: str | None = Field(default=None, max_length=20)
    webhook_url: str | None = Field(default=None, max_length=2048, repr=False)
    webhook_secret: str | None = Field(default=None, max_length=2048, repr=False)
    quick_tasks: list[QuickTask] | None = Field(default=None, max_length=6)
    shortcut_catalogs: ShortcutCatalogs | None = None

    @field_validator("allowed_users", "allowed_chats")
    @classmethod
    def valid_ids(cls, values, info):
        if values is None:
            return values
        prefix = "ou_" if info.field_name == "allowed_users" else "oc_"
        if any(not re.fullmatch(prefix + r"[A-Za-z0-9_-]{1,197}", v) for v in values):
            raise ValueError(f"请填写有效的 {prefix} 开头的 ID")
        return list(dict.fromkeys(values))

    @field_validator("event_callback_url")
    @classmethod
    def valid_callback(cls, value):
        if not value:
            return value
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path != "/feishu/events"
        ):
            raise ValueError("回调地址应为 https://你的域名/feishu/events")
        return value


def encrypt_settings(values):
    import win32crypt

    raw = json.dumps(values, ensure_ascii=False).encode("utf-8")
    return win32crypt.CryptProtectData(raw, "Terminal Agent Feishu", ENTROPY, None, None, 1)


def decrypt_settings(blob):
    import win32crypt

    try:
        raw = win32crypt.CryptUnprotectData(blob, ENTROPY, None, None, 1)[1]
        return json.loads(raw)
    except Exception:
        raise RuntimeError("无法解密飞书配置，请使用保存配置时的 Windows 用户启动服务") from None


def restore_feishu(settings, store):
    blob = store.get_feishu_settings()
    if blob is not None:
        settings.feishu = FeishuSettings.model_validate(decrypt_settings(blob))


def public_feishu(settings):
    data = settings.model_dump(exclude=SECRET_KEYS)
    data["shortcut_catalogs"] = editable_catalogs(settings)
    data.update({f"{key}_configured": bool(getattr(settings, key)) for key in SECRET_KEYS})
    data["webhook_configured"] = bool(settings.webhook_url)
    data["allowed_user_count"] = len(settings.allowed_users)
    data["allowed_chat_count"] = len(settings.allowed_chats)
    credentials_ready = (
        settings.app_secret
        if settings.event_transport == "websocket"
        else settings.encrypt_key and settings.verification_token
    )
    data["events_configured"] = bool(
        settings.app_id and credentials_ready and settings.allowed_users
    )
    return data


def update_feishu(settings, store, ingress, notifier, patch):
    with store.lock:
        if store.active_tasks():
            raise Conflict("活动任务尚未结束，请等待完成或取消跟踪后再修改飞书配置")
        try:
            candidate = FeishuSettings.model_validate(
                settings.feishu.model_dump()
                | patch.model_dump(exclude_unset=True, exclude_none=True)
            )
        except ValidationError as exc:
            raise HTTPException(
                422, exc.errors(include_input=False, include_context=False, include_url=False)
            ) from None
        try:
            blob = encrypt_settings(candidate.model_dump())
        except Exception:
            raise HTTPException(503, "无法使用当前 Windows 用户加密配置，原配置未修改") from None
        store.save_feishu_settings(blob)
        settings.feishu = ingress.settings = notifier.settings = candidate
        notifier.token, notifier.token_expiry = "", 0
