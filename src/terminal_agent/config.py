import json
import os
import re
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from .command_catalog import CATEGORIES, SOURCE_CATEGORIES
from .detector import DEFAULT_RULES


class QuickTask(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=20)
    instruction: str = Field(min_length=1, max_length=1000)


class Shortcut(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    label: str = Field(min_length=1, max_length=40)
    instruction: str = Field(min_length=1, max_length=1000)


class ShortcutGroups(BaseModel):
    model_config = ConfigDict(extra="forbid")
    native: list[Shortcut] = Field(max_length=12)
    tasks: list[Shortcut] = Field(max_length=12)
    git: list[Shortcut] = Field(max_length=12)
    category_order: list[Literal["favorites", "native", "tasks", "git"]] = Field(
        default_factory=lambda: list(CATEGORIES), min_length=4, max_length=4
    )
    favorites: list[str] | None = Field(default=None, max_length=12)

    @model_validator(mode="after")
    def validate_favorites(self):
        if set(self.category_order) != set(CATEGORIES):
            raise ValueError("命令分类必须各出现一次")
        ids = set()
        for category in SOURCE_CATEGORIES:
            for index, item in enumerate(getattr(self, category)):
                if item.id is None:
                    item.id = f"{category}-{index}"
                if item.id in ids:
                    raise ValueError("快捷命令 ID 不能重复")
                ids.add(item.id)
        if self.favorites is None:
            self.favorites = [
                item.id
                for items, label in (
                    (self.native, "/status 会话状态"),
                    (self.tasks, "运行测试"),
                    (self.git, "git status 查看状态"),
                )
                if (item := next((entry for entry in items if entry.label == label), None))
            ]
        if len(set(self.favorites)) != len(self.favorites) or not set(self.favorites) <= ids:
            raise ValueError("常用命令必须引用不重复的现有快捷项")
        return self


class ShortcutCatalogs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    codex: ShortcutGroups
    claude: ShortcutGroups


def default_quick_tasks():
    return [
        QuickTask(
            label="检查项目", instruction="检查当前项目的代码和运行状态，汇报发现的问题及建议。"
        ),
        QuickTask(label="运行测试", instruction="运行当前项目适用的测试，汇报结果和失败原因。"),
        QuickTask(
            label="启动服务", instruction="按照当前项目文档启动开发服务，并汇报访问地址和运行状态。"
        ),
    ]


class FeishuSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="默认机器人", min_length=1, max_length=80)
    enabled: bool = True
    app_id: str = ""
    event_transport: Literal["webhook", "websocket"] = "webhook"
    event_callback_url: str = ""
    app_secret: str = Field(default="", repr=False)
    verification_token: str = Field(default="", repr=False)
    encrypt_key: str = Field(default="", repr=False)
    webhook_url: str = Field(default="", repr=False)
    webhook_secret: str = Field(default="", repr=False)
    allowed_users: list[str] = Field(default_factory=list)
    allowed_chats: list[str] = Field(default_factory=list)
    project_group_admins: list[str] = Field(default_factory=list, max_length=200)
    receive_id: str = ""
    receive_id_type: str = "chat_id"
    quick_tasks: list[QuickTask] = Field(default_factory=default_quick_tasks, max_length=6)
    shortcut_catalogs: ShortcutCatalogs | None = None
    signature_max_age_seconds: int = Field(default=300, ge=30, le=3600)

    @model_validator(mode="after")
    def valid_notification_target(self):
        if self.webhook_url and not self.webhook_url.startswith(
            "https://open.feishu.cn/open-apis/bot/v2/hook/"
        ):
            raise ValueError("webhook_url must be a Feishu HTTPS bot webhook")
        if self.receive_id_type not in {"chat_id", "open_id", "user_id", "union_id"}:
            raise ValueError("invalid receive_id_type")
        return self


class FeishuBotSettings(FeishuSettings):
    bot_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    name: str = Field(default="新机器人", min_length=1, max_length=80)


class FleetSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["standalone", "gateway", "node"] = "standalone"
    gateway_url: str = ""
    node_token: str = Field(default="", repr=False)
    node_tokens: dict[str, str] = Field(default_factory=dict, repr=False)

    @field_validator("node_tokens")
    @classmethod
    def valid_node_tokens(cls, tokens):
        if any(
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", node_id) or not cls.valid_token(token)
            for node_id, token in tokens.items()
        ) or len(set(tokens.values())) != len(tokens):
            raise ValueError("节点 ID 和令牌必须有效，各节点使用不同令牌")
        return tokens

    @staticmethod
    def valid_token(token):
        return bool(re.fullmatch(r"[a-zA-Z0-9_-]{32,256}", token))

    @model_validator(mode="after")
    def valid_connection(self):
        if self.role == "node":
            url = urlsplit(self.gateway_url)
            loopback = url.hostname in {"127.0.0.1", "::1", "localhost"}
            if (
                not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment or url.path.endswith("/")
                or (url.scheme != "wss" and not (url.scheme == "ws" and loopback))
            ):
                raise ValueError("节点需要 wss 网关地址，回环地址可使用 ws")
            if not self.valid_token(self.node_token):
                raise ValueError("请配置有效的 TERMINAL_AGENT_NODE_TOKEN")
        return self


class ProjectChecks(BaseModel):
    model_config = ConfigDict(extra="forbid")
    directory: Path
    minimum_level: int = Field(default=1, ge=1, le=5, strict=True)
    commands: list[list[str]] = Field(default_factory=list, max_length=20, repr=False)
    test_commands: list[list[str]] = Field(default_factory=list, max_length=20, repr=False)
    functional_commands: list[list[str]] = Field(default_factory=list, max_length=20, repr=False)
    reviewer_terminal_id: str | None = Field(default=None, min_length=1, max_length=80)
    reviewer_agent: Literal["codex", "claude", "deepseek"] | None = None
    timeout_seconds: int = Field(default=300, ge=1, le=3600)

    def checks(self):
        return (
            [(3, cmd) for cmd in self.commands] + [(4, cmd) for cmd in self.test_commands]
            + [(5, cmd) for cmd in self.functional_commands]
        )

    @model_validator(mode="after")
    def validate_checks(self):
        if not self.directory.is_absolute():
            raise ValueError("验收目录必须是绝对路径")
        if any(not argv or any(not part.strip() or "\0" in part for part in argv)
               for _, argv in self.checks()):
            raise ValueError("验收命令必须是非空参数数组")
        if not self.commands and "minimum_level" not in self.model_fields_set:
            raise ValueError("验收命令不能为空，请显式指定最低验收等级")
        if not self.commands and self.minimum_level >= 3:
            raise ValueError("L3 编译或规范检查命令不能为空；仅做 Git 验收请指定 L2")
        if self.minimum_level >= 4 and not self.test_commands:
            raise ValueError("L4 必须配置独立测试命令 test_commands")
        if self.minimum_level < 4 and self.test_commands:
            raise ValueError("使用 test_commands 时最低等级须为 L4 或更高")
        review = (self.functional_commands, self.reviewer_terminal_id, self.reviewer_agent)
        if self.minimum_level == 5 and not all(review):
            raise ValueError("L5 必须配置功能检查命令、审查终端和审查 Agent")
        if self.minimum_level < 5 and any(review):
            raise ValueError("功能检查和独立审查需指定 L5")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    database_path: str = "data/terminal-agent.db"
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    console_url: HttpUrl | None = None
    api_token: str = Field(default="", repr=False)
    machine_id: str = Field(
        default="local", min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$"
    )
    machine_name: str = Field(default="本机", min_length=1, max_length=100)
    fleet: FleetSettings = Field(default_factory=FleetSettings)
    poll_seconds: float = Field(default=2, ge=0.1, le=60)
    timeout_seconds: int = Field(default=1800, ge=1, le=86400)
    startup_seconds: int = Field(default=45, ge=1, le=300)
    unknown_seconds: int = Field(default=30, ge=1, le=600)
    auto_recovery: bool = True
    recovery_min_minutes: int = Field(default=10, ge=1, le=1440)
    recovery_max_minutes: int = Field(default=30, ge=1, le=1440)
    recovery_max_attempts: int = Field(default=10, ge=1, le=100)
    recovery_max_wait_hours: int = Field(default=24, ge=1, le=168)
    stable_samples: int = Field(default=2, ge=2, le=10)
    completion_stable_samples: int = Field(default=3, ge=2, le=10)
    completion_quiet_seconds: float = Field(default=6, ge=0, le=60)
    minimum_confidence: float = Field(default=0.9, ge=0.9, le=1)
    uia_timeout_seconds: float = Field(default=10, ge=1, le=30)
    paste_settle_seconds: float = Field(default=0.5, ge=0.2, le=5)
    codex_command: str = "codex --no-alt-screen"
    claude_command: str = "claude"
    deepseek_command: str = "dsh"
    screenshot_retention_days: int | None = Field(default=None, ge=1, le=3650)
    autonomous_checks: dict[str, ProjectChecks] = Field(default_factory=dict, repr=False)
    autonomous_digest_hour: int | None = Field(default=None, ge=0, le=23)
    autonomous_quiet_hours: tuple[int, int] | None = None
    autonomous_max_repairs: int = Field(default=0, ge=0, le=5)
    development_target_branch: str = ""
    development_check_commands: list[list[str]] = Field(default_factory=list)
    development_check_timeout: int = Field(default=300, ge=1, le=3600)
    detector_rules: dict[str, str] = Field(default_factory=dict)
    feishu: FeishuSettings = Field(default_factory=FeishuSettings)
    feishu_bots: list[FeishuBotSettings] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def valid_commands_and_rules(self):
        if self.fleet.role != "standalone" and self.machine_id == "local":
            raise ValueError("多机模式需要单独配置 machine_id")
        if self.machine_id in self.fleet.node_tokens:
            raise ValueError("网关和节点必须使用不同的 machine_id")
        if self.api_token and self.api_token in (
            self.fleet.node_token, *self.fleet.node_tokens.values(),
        ):
            raise ValueError("节点令牌与管理 API 令牌必须不同")
        if self.autonomous_quiet_hours:
            start, end = self.autonomous_quiet_hours
            if not (0 <= start <= 23 and 0 <= end <= 23 and start != end):
                raise ValueError("自动开发免打扰起止小时须为两个不同的 0–23 整数")
        if self.recovery_max_minutes < self.recovery_min_minutes:
            raise ValueError("自动恢复最大间隔不能小于最小间隔")
        app_ids = [
            bot.app_id.strip() for bot in [self.feishu, *self.feishu_bots] if bot.app_id.strip()
        ]
        if len(app_ids) != len(set(app_ids)):
            raise ValueError("每个飞书机器人的 App ID 必须唯一")
        bot_ids = [bot.bot_id for bot in self.feishu_bots]
        if "default" in bot_ids or len(bot_ids) != len(set(bot_ids)):
            raise ValueError("飞书机器人 ID 重复或保留")
        if self.development_target_branch.startswith("-") or any(
            c.isspace() or ord(c) < 32 for c in self.development_target_branch
        ):
            raise ValueError("development_target_branch 必须是本地分支名")
        for argv in self.development_check_commands:
            if not argv or any(not part or "\0" in part for part in argv):
                raise ValueError("development_check_commands 必须是非空命令参数数组")
        for command in (self.codex_command, self.claude_command, self.deepseek_command):
            if not command.strip() or any(ord(c) < 32 for c in command):
                raise ValueError("CLI command must be a single nonempty line")
        for key, expression in self.detector_rules.items():
            if key not in DEFAULT_RULES:
                raise ValueError(f"unknown detector rule: {key}")
            try:
                re.compile(expression)
            except re.error as exc:
                raise ValueError(f"invalid detector regex: {key}") from exc
        if self.host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("MVP management service must bind to loopback")
        return self


def load_settings(path: str | Path | None = None) -> Settings:
    data = {}
    if path is not None:
        with Path(path).open("rb") as stream:
            data = tomllib.load(stream)
    if token := os.environ.get("TERMINAL_AGENT_API_TOKEN"):
        data["api_token"] = token
    if value := os.environ.get("TERMINAL_AGENT_MACHINE_ID"):
        data["machine_id"] = value
    if value := os.environ.get("TERMINAL_AGENT_MACHINE_NAME"):
        data["machine_name"] = value
    fleet = data.setdefault("fleet", {})
    if value := os.environ.get("TERMINAL_AGENT_NODE_TOKEN"):
        fleet["node_token"] = value
    if value := os.environ.get("TERMINAL_AGENT_NODE_TOKENS"):
        fleet["node_tokens"] = json.loads(value)
    feishu = data.setdefault("feishu", {})
    for key in (
        "app_id",
        "app_secret",
        "verification_token",
        "encrypt_key",
        "webhook_url",
        "webhook_secret",
    ):
        if value := os.environ.get(f"FEISHU_{key.upper()}"):
            feishu[key] = value
    return Settings.model_validate(data)
