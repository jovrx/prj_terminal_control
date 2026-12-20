"""Project configuration validation; never sends commands to a terminal."""

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def normalize_directory(value: str, *, require_exists=True) -> tuple[str, str]:
    if not value or any(ord(char) < 32 for char in value):
        raise ValueError("请输入有效的项目绝对目录")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("项目目录必须是绝对路径")
    try:
        path = path.resolve(strict=require_exists)
        if require_exists and not path.is_dir():
            raise ValueError("项目路径必须是目录")
    except (OSError, RuntimeError) as exc:
        raise ValueError("项目目录不存在或无法访问") from exc
    directory = str(path)
    key = os.path.normcase(directory)
    # Extended-length Windows paths address the same directory as ordinary paths.
    if key.startswith("\\\\?\\unc\\"):
        key = "\\\\" + key[8:]
    elif key.startswith("\\\\?\\") and len(key) > 5 and key[5] == ":":
        key = key[4:]
    return directory, key


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="", max_length=100)
    directory: str = Field(min_length=1, max_length=4096)
    sort_order: int = Field(default=0, strict=True, ge=-2147483648, le=2147483647)
    machine_id: str | None = Field(default=None, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        if any(ord(char) < 32 for char in value):
            raise ValueError("名称不能包含控制字符")
        return value.strip()


class ProjectPatch(ProjectRequest):
    name: str | None = Field(default=None, max_length=100)
    directory: str | None = Field(default=None, min_length=1, max_length=4096)
    machine_id: str | None = Field(default=None, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")

    @field_validator("name", "directory", mode="before")
    @classmethod
    def not_null(cls, value):
        if value is None:
            raise ValueError("配置项不能为 null")
        return value


class TerminalProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str | None = Field(max_length=80)


class TerminalLaunchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    agent: Literal["codex", "claude", "deepseek"] | None = None

    @field_validator("display_name")
    @classmethod
    def valid_name(cls, value):
        if value is not None and (not value.strip() or any(ord(c) < 32 for c in value)):
            raise ValueError("终端名称不能为空或包含控制字符")
        return value.strip() if value is not None else None
