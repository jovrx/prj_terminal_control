from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

FLEET_GROUP_SOURCE = "fleet_project_group"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class Agent(StrEnum):
    CODEX = "codex"
    CLAUDE = "claude"
    DEEPSEEK = "deepseek"
    SHELL = "shell"
    UNKNOWN = "unknown"


class Status(StrEnum):
    RECEIVED = "RECEIVED"
    QUEUED = "QUEUED"
    LOCATING = "LOCATING"
    STARTING_AGENT = "STARTING_AGENT"
    READY = "READY"
    SENDING = "SENDING"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    WAITING_RECOVERY = "WAITING_RECOVERY"
    RECOVERING = "RECOVERING"
    COMPLETED = "COMPLETED"
    COMMAND_SENT = "COMMAND_SENT"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    NEEDS_MANUAL_CHECK = "NEEDS_MANUAL_CHECK"
    CANCELLED = "CANCELLED"


STOPPED = {
    Status.COMMAND_SENT,
    Status.COMPLETED,
    Status.FAILED,
    Status.TIMEOUT,
    Status.NEEDS_MANUAL_CHECK,
    Status.CANCELLED,
}
TRANSITIONS = {
    Status.RECEIVED: {Status.QUEUED, Status.LOCATING},
    Status.QUEUED: {Status.LOCATING},
    Status.LOCATING: {Status.STARTING_AGENT, Status.READY},
    Status.STARTING_AGENT: {Status.READY, Status.WAITING_APPROVAL},
    Status.READY: {Status.SENDING},
    Status.SENDING: {
        Status.WAITING_RECOVERY,
        Status.RUNNING,
        Status.WAITING_APPROVAL,
        Status.COMPLETED,
        Status.COMMAND_SENT,
    },
    Status.RUNNING: {Status.COMPLETED, Status.WAITING_APPROVAL, Status.WAITING_RECOVERY},
    Status.WAITING_APPROVAL: {Status.RUNNING, Status.COMPLETED, Status.WAITING_RECOVERY},
    Status.WAITING_RECOVERY: {Status.RECOVERING, Status.RUNNING},
    Status.RECOVERING: {Status.RUNNING, Status.WAITING_RECOVERY},
}


class ScreenState(StrEnum):
    READY = "ready"
    BUSY = "busy"
    APPROVAL = "approval"
    ERROR = "error"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RawWindow:
    hwnd: int
    pid: int
    process_name: str
    process_created: float
    title: str
    visible: bool = True
    window_token: int = 0


@dataclass(frozen=True)
class Screen:
    text: str = ""
    title: str = ""
    readable: bool = True
    tabs: int = 1
    panes: int = 1
    focused: bool = False
    blocked: bool = False
    cursor_offset: int | None = None
    capture_error: str = ""
    capture_timed_out: bool = False


@dataclass(frozen=True)
class Observation:
    agent: Agent
    state: ScreenState
    confidence: float
    reason: str
    text: str = ""


class TaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    agent: Agent
    terminal_id: str = Field(min_length=1, max_length=80)
    instruction: str = Field(min_length=1, max_length=1000)
    pool_id: str | None = Field(default=None, min_length=1, max_length=80)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)

    @field_validator("agent")
    @classmethod
    def supported_agent(cls, value):
        if value not in (Agent.CODEX, Agent.CLAUDE, Agent.DEEPSEEK):
            raise ValueError("agent must be codex, claude or deepseek")
        return value

    @field_validator("instruction")
    @classmethod
    def safe_text(cls, value):
        if not value.strip() or any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError("instruction is empty or contains terminal control characters")
        return value
