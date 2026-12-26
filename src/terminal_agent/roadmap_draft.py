"""Structured, user-reviewed plans. Version keys stay stable when the user reorders rows."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .acceptance import REPORT


class DraftStep(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    key: str = Field(pattern=r"^V[1-9][0-9]{0,3}$")
    title: str = Field(min_length=1, max_length=120, pattern=r"^[^\r\n]+$")
    risk: Literal["低", "中", "高"]
    requires: list[str] = Field(max_length=99)
    scope: str = Field(min_length=1, max_length=850)
    acceptance: str = Field(min_length=1, max_length=850)
    tests: str = Field(min_length=1, max_length=850)


def draft_instruction(plan_id, requirement, count):
    return (
        f"请结合项目现状和已有功能，将以下需求拆成 {count} 个可独立交付的版本。"
        "只做规划，不实现功能，不改动其他文件。需求如下：\n"
        f"{requirement}\n"
        f"仅将规划写入当前工作区根目录 ROADMAP.{plan_id}.md（UTF-8）。"
        "按依赖排序，编号从 V1 开始，前置仅填前面版本的编号（逗号分隔，无依赖填无），"
        "风险只填低、中或高。每版标题不超过 100 字，正文不超过 800 字。"
        "每版严格按以下格式逐行填写，不加其他字段或代码围栏：\n"
        "## V1 标题\n风险：中\n前置：无\n开发内容：具体范围\n"
        "验收标准：可验证结果\n测试要求：测试场景\n"
        "保存后汇报版本标题。" + REPORT
    )


_FIELDS = re.compile(
    r"风险[：:]\s*(低|中|高)\s*\n前置[：:]([^\n]*)\n"
    r"开发内容[：:](.*?)\n验收标准[：:](.*?)\n测试要求[：:](.*)", re.DOTALL,
)


def parse_draft(sections, expected):
    if len(sections) != expected:
        raise ValueError(f"期望 {expected} 个版本，实际读取到 {len(sections)} 个。")
    steps = []
    for number, section in enumerate(sections, 1):
        key, _, title = section["title"].partition(" ")
        match = _FIELDS.fullmatch(section["instruction"])
        if not match or key != f"V{number}":
            raise ValueError(f"第 {number} 版编号或规划字段格式不正确。")
        risk, before, scope, acceptance, tests = match.groups()
        requires = [] if before.strip() == "无" else re.split(r"\s*[,，、]\s*", before.strip())
        try:
            steps.append(DraftStep(
                key=key, title=title, risk=risk, requires=requires, scope=scope,
                acceptance=acceptance, tests=tests,
            ))
        except ValidationError as exc:
            raise ValueError(f"第 {number} 版标题、范围、验收标准或测试要求不完整。") from exc
    execution_steps(steps)
    return [step.model_dump() for step in steps]


def execution_steps(steps):
    # The existing runner gates every subsequent step on all preceding acceptances.
    seen = set()
    result = []
    for step in steps:
        if step.key in seen:
            raise ValueError(f"重复的版本编号：{step.key}。")
        if not set(step.requires) <= seen:
            raise ValueError(f"{step.key} 的前置版本不存在或排在当前版本之后。")
        seen.add(step.key)
        title = f"{step.key} {step.title}"
        body = (
            f"风险：{step.risk}\n前置：{','.join(step.requires) or '无'}\n开发内容：{step.scope}"
            f"\n验收标准：{step.acceptance}\n测试要求：{step.tests}"
        )
        if len(title) > 120 or len(body) > 850:
            raise ValueError(f"{step.key} 标题含编号限 120 字，正文含字段名限 850 字。")
        result.append({"title": title, "instruction": body})
    return result
