"""Local Feishu configuration: write-only credentials and Windows user-bound storage."""

import json
import re
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .command_catalog import editable_catalogs
from .config import FeishuBotSettings, FeishuSettings, QuickTask, Settings, ShortcutCatalogs

SECRET_KEYS = {"app_secret", "verification_token", "encrypt_key", "webhook_url", "webhook_secret"}
ENTROPY = b"terminal-agent-feishu-settings-v1"


class FeishuPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=80)
    enabled: bool | None = None
    app_id: str | None = Field(default=None, max_length=200)
    event_transport: Literal["webhook", "websocket"] | None = None
    app_secret: str | None = Field(default=None, max_length=2048, repr=False)
    verification_token: str | None = Field(default=None, max_length=2048, repr=False)
    encrypt_key: str | None = Field(default=None, max_length=2048, repr=False)
    allowed_users: list[str] | None = Field(default=None, max_length=200)
    allowed_chats: list[str] | None = Field(default=None, max_length=200)
    project_group_admins: list[str] | None = Field(default=None, max_length=200)
    event_callback_url: str | None = Field(default=None, max_length=2048)
    receive_id: str | None = Field(default=None, max_length=200)
    receive_id_type: str | None = Field(default=None, max_length=20)
    webhook_url: str | None = Field(default=None, max_length=2048, repr=False)
    webhook_secret: str | None = Field(default=None, max_length=2048, repr=False)
    quick_tasks: list[QuickTask] | None = Field(default=None, max_length=6)
    shortcut_catalogs: ShortcutCatalogs | None = None

    @field_validator("allowed_users", "allowed_chats", "project_group_admins")
    @classmethod
    def valid_ids(cls, values, info):
        if values is None:
            return values
        prefix = "oc_" if info.field_name == "allowed_chats" else "ou_"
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
            or not re.fullmatch(r"/feishu/(?:bots/[A-Za-z0-9_-]{1,80}/)?events", url.path)
        ):
            raise ValueError("回调地址应为 https://你的域名/feishu/events")
        return value


class FeishuSharedPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quick_tasks: list[QuickTask] | None = Field(default=None, max_length=6)
    shortcut_catalogs: ShortcutCatalogs | None = None


class FeishuBotPatch(FeishuPatch):
    """Per-bot endpoints cannot silently create independent shortcut catalogs."""

    @field_validator("quick_tasks", "shortcut_catalogs")
    @classmethod
    def shared_only(cls, value):
        raise ValueError("请在共用快捷命令中修改")


def encrypt_settings(values):
    import win32crypt

    raw = json.dumps(values, ensure_ascii=False).encode("utf-8")
    return win32crypt.CryptProtectData(raw, "TermLooper Feishu", ENTROPY, None, None, 1)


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
        values = decrypt_settings(blob)
        if "version" not in values:
            settings.feishu = FeishuSettings.model_validate(values)
        elif values.get("version") == 2:
            default = FeishuSettings.model_validate(values["default"] | values["shared"])
            bots = [
                FeishuBotSettings.model_validate(bot | values["shared"]) for bot in values["bots"]
            ]
            validated = Settings.model_validate(
                settings.model_dump() | {"feishu": default, "feishu_bots": bots}
            )
            settings.feishu, settings.feishu_bots = validated.feishu, validated.feishu_bots
        else:
            raise RuntimeError("不支持此飞书配置版本")
    for bot in settings.feishu_bots:
        bot.quick_tasks = settings.feishu.quick_tasks
        bot.shortcut_catalogs = settings.feishu.shortcut_catalogs


def fleet_values(settings):
    shared = {key: getattr(settings.feishu, key) for key in ("quick_tasks", "shortcut_catalogs")}
    return {
        "version": 2,
        "default": settings.feishu.model_dump(exclude=set(shared)),
        "bots": [bot.model_dump(exclude=set(shared)) for bot in settings.feishu_bots],
        "shared": {key: settings.feishu.model_dump()[key] for key in shared},
    }


def persist_fleet(settings, store, *, revoke_app_ids=()):
    try:
        blob = encrypt_settings(fleet_values(settings))
    except Exception:
        raise HTTPException(503, "无法使用当前 Windows 用户加密配置，原配置未修改") from None
    store.save_feishu_settings(blob, revoke_app_ids=revoke_app_ids)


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
        settings.enabled and settings.app_id and credentials_ready and settings.allowed_users
    )
    return data
