"""Public console assets and authenticated, non-secret operator settings."""

from datetime import datetime

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError

from .agent_discovery import discover_agents
from .config import Settings
from .detector import DRAFT_REASON, Detector
from .feishu_settings import public_feishu
from .models import STOPPED, Status
from .storage import Conflict

EDITABLE_KEYS = {
    "poll_seconds",
    "stable_samples",
    "uia_timeout_seconds",
    "timeout_seconds",
    "startup_seconds",
    "unknown_seconds",
    "auto_recovery",
    "recovery_min_minutes",
    "recovery_max_minutes",
    "recovery_max_wait_hours",
    "codex_command",
    "claude_command",
    "deepseek_command",
    "detector_rules",
}


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    poll_seconds: float | None = None
    stable_samples: int | None = None
    uia_timeout_seconds: float | None = None
    timeout_seconds: int | None = None
    startup_seconds: int | None = None
    unknown_seconds: int | None = None
    auto_recovery: bool | None = None
    recovery_min_minutes: int | None = None
    recovery_max_minutes: int | None = None
    recovery_max_wait_hours: int | None = None
    codex_command: str | None = None
    claude_command: str | None = None
    deepseek_command: str | None = None
    detector_rules: dict[str, str] | None = None


def apply_overrides(settings, overrides):
    safe = {key: value for key, value in overrides.items() if key in EDITABLE_KEYS}
    candidate = Settings.model_validate(settings.model_dump() | safe)
    for key in EDITABLE_KEYS:
        setattr(settings, key, getattr(candidate, key))


def tray_counts(store, minimum_confidence):
    """Mirror the console overview without selecting task prompts, results or screenshots."""
    inactive = STOPPED | {Status.WAITING_APPROVAL, Status.WAITING_RECOVERY}
    attention = {Status.WAITING_APPROVAL, Status.NEEDS_MANUAL_CHECK, Status.FAILED, Status.TIMEOUT}
    with store.lock:
        terminals = store.list_terminals()
        tasks = store._rows("SELECT status FROM tasks WHERE reserved=1")
    now = datetime.now().astimezone()

    def available(t):
        try:
            age = (now - datetime.fromisoformat(t["updated_at"])).total_seconds()
        except (TypeError, ValueError):
            return False
        return bool(
            t["visible"]
            and not t["current_task_id"]
            and t["agent"] != "unknown"
            and t["confidence"] >= minimum_confidence
            and (t["screen_state"] == "ready" or t["reason"] == DRAFT_REASON)
            and -5 <= age < 45
        )

    return {
        "terminals": len(terminals),
        "available": sum(available(t) for t in terminals),
        "running": sum(t["status"] not in inactive for t in tasks),
        "attention": sum(t["status"] in attention for t in tasks),
    }


def public_settings(settings):
    feishu = settings.feishu
    return {
        "agents": discover_agents(settings),
        "editable": {key: getattr(settings, key) for key in sorted(EDITABLE_KEYS)},
        "service": {
            key: getattr(settings, key)
            for key in (
                "host",
                "port",
                "poll_seconds",
                "stable_samples",
                "minimum_confidence",
                "uia_timeout_seconds",
            )
        },
        "feishu": public_feishu(feishu),
        "feishu_bots": [public_feishu(feishu) | {"bot_id": "default"}]
        + [public_feishu(bot) for bot in settings.feishu_bots],
    }


def update_settings(settings, manager, store, patch):
    with manager.lock:
        if store.active_tasks():
            raise Conflict("活动任务尚未结束，请等待完成或取消跟踪后再修改运行设置")
        try:
            candidate = Settings.model_validate(
                settings.model_dump() | patch.model_dump(exclude_unset=True)
            )
        except ValidationError as exc:
            # Pydantic's default str(exc) can include the whole settings dict and secrets.
            errors = exc.errors(include_input=False, include_context=False, include_url=False)
            raise HTTPException(422, errors) from exc
        detector = Detector(candidate.detector_rules)
        values = {key: getattr(candidate, key) for key in EDITABLE_KEYS}
        store.save_runtime_settings(store.get_runtime_settings() | values)
        apply_overrides(settings, values)
        manager.settings = settings
        manager.detector = detector
        if hasattr(manager.backend, "uia_timeout"):
            manager.backend.uia_timeout = candidate.uia_timeout_seconds
        return public_settings(settings)
