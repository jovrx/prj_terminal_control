"""Read the project's declarative multi-version development roadmap."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .acceptance import REPORT, task_verdict
from .models import STOPPED, Status, TaskRequest, now_iso
from .storage import Conflict, NotFound

MAX_STEPS = 100
MAX_TITLE_LENGTH = 120
MAX_INSTRUCTION_LENGTH = 850

_STATUS_RE = re.compile(r"^\s*状态\s*[:：]\s*(?P<value>.+?)\s*$", re.IGNORECASE)
_TRAILING_STATUS_RE = re.compile(
    r"\s*[\[（(](?P<value>待开发|开发中|进行中|已完成|完成|已跳过|跳过|pending|planned|"
    r"in[ -]?progress|completed|done|skipped|cancelled)[\]）)]\s*$",
    re.IGNORECASE,
)
_SECTION_RE = re.compile(r"^##\s+(?!#)(?P<title>.+?)\s*$", re.MULTILINE)

_COMPLETED = {"已完成", "完成", "completed", "done"}
_SKIPPED = {"已跳过", "跳过", "skipped", "cancelled", "canceled"}
_IN_PROGRESS = {"开发中", "进行中", "in progress", "in-progress"}
_PENDING = {"待开发", "pending", "planned", "未开始"}


class RoadmapError(ValueError):
    """The roadmap is missing or cannot be converted to executable steps."""


def _canonical_status(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value.strip().lower())
    if normalized in _COMPLETED:
        return "COMPLETED"
    if normalized in _SKIPPED:
        return "SKIPPED"
    if normalized in _IN_PROGRESS:
        return "IN_PROGRESS"
    if normalized in _PENDING:
        return "PENDING"
    return "PENDING"


def _title_and_status(raw_title: str) -> tuple[str, str]:
    title = raw_title.strip()
    status = "PENDING"
    match = _TRAILING_STATUS_RE.search(title)
    if match:
        status = _canonical_status(match.group("value"))
        title = title[: match.start()].strip()
    return title, status


def _body_and_status(body: str) -> tuple[str, str]:
    lines = body.splitlines()
    status = "PENDING"
    content: list[str] = []
    for line in lines:
        match = _STATUS_RE.match(line)
        if match:
            status = _canonical_status(match.group("value"))
            continue
        content.append(line.rstrip())
    while content and not content[0].strip():
        content.pop(0)
    while content and not content[-1].strip():
        content.pop()
    return "\n".join(content), status


def parse_roadmap(path: str | Path) -> list[dict[str, str]]:
    """Parse ``##`` version sections into autonomous-development steps.

    Only text is read. Markdown is never interpreted as a command. Completed and
    explicitly skipped sections are omitted so the same roadmap can be reused.
    """

    roadmap = Path(path)
    if not roadmap.is_file():
        raise RoadmapError(f"未找到路线图文件：{roadmap}")
    try:
        text = roadmap.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise RoadmapError("ROADMAP.md 必须使用 UTF-8 编码") from exc
    if not text.strip():
        raise RoadmapError("ROADMAP.md 为空")

    matches = list(_SECTION_RE.finditer(text))
    if not matches:
        raise RoadmapError("ROADMAP.md 中没有找到二级标题版本（例如：## V1.1 功能名称）")
    if len(matches) > MAX_STEPS:
        raise RoadmapError(f"ROADMAP.md 最多支持 {MAX_STEPS} 个版本")

    steps: list[dict[str, str]] = []
    for index, match in enumerate(matches, start=1):
        title, title_status = _title_and_status(match.group("title"))
        body_end = matches[index].start() if index < len(matches) else len(text)
        body, body_status = _body_and_status(text[match.end() : body_end])
        status = body_status if body_status != "PENDING" else title_status
        if not title:
            raise RoadmapError(f"第 {index} 个版本缺少标题")
        if status in {"COMPLETED", "SKIPPED"}:
            continue
        if not body:
            raise RoadmapError(f"版本“{title}”没有开发内容")
        if len(title) > MAX_TITLE_LENGTH:
            raise RoadmapError(
                f"版本“{title[:MAX_TITLE_LENGTH]}…”标题超过 {MAX_TITLE_LENGTH} 个字符"
            )
        if len(body) > MAX_INSTRUCTION_LENGTH:
            raise RoadmapError(
                f"版本“{title}”内容超过 {MAX_INSTRUCTION_LENGTH} 个字符，请压缩 ROADMAP.md 后重试"
            )
        steps.append({"title": title, "instruction": body, "status": status})

    if not steps:
        raise RoadmapError("ROADMAP.md 中没有待开发版本（可能全部已完成或已跳过）")
    return steps


def read_roadmap(project_directory: str | Path) -> dict:
    """Return a frontend-friendly snapshot of the project's ROADMAP.md."""

    path = Path(project_directory) / "ROADMAP.md"
    result = {
        "path": str(path),
        "exists": path.is_file(),
        "updated_at": None,
        "steps": [],
    }
    if not path.is_file():
        return result
    result["updated_at"] = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
    result["steps"] = parse_roadmap(path)
    return result


def planning_instruction(version_count: int) -> str:
    return (
        f"请分析当前项目，规划接下来的 {version_count} 个可独立交付版本，"
        "只做规划，不要实现功能。"
        "将完整结果保存到项目根目录 ROADMAP.md（UTF-8 Markdown）。"
        "每个版本使用二级标题（##），并包含“状态：待开发”、开发内容、验收标准和测试要求；"
        "按依赖关系排序，结合当前代码真实情况，不要编造已有功能。"
        "如果已有 ROADMAP.md，请在其基础上完善；保存后汇报版本标题列表。"
        + REPORT
    )


def initialize_automation(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS roadmap_plans (
            plan_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
            terminal_id TEXT NOT NULL REFERENCES terminals(terminal_id) ON DELETE CASCADE,
            agent TEXT NOT NULL,
            task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id) ON DELETE CASCADE,
            version_count INTEGER NOT NULL,
            timeout_seconds INTEGER,
            status TEXT NOT NULL,
            run_id TEXT REFERENCES autonomous_runs(run_id) ON DELETE SET NULL,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS roadmap_plans_project
            ON roadmap_plans(project_id, updated_at);
    """)


class RoadmapAutomation:
    """Turn a completed roadmap-planning task into a sequential autonomous run."""

    def __init__(self, store, autonomous):
        self.store = store
        self.autonomous = autonomous
        with store.lock:
            initialize_automation(store)

    def _plan(self, plan_id):
        rows = self.store._rows("SELECT * FROM roadmap_plans WHERE plan_id=?", (plan_id,))
        if not rows:
            raise NotFound("路线图规划不存在")
        return rows[0]

    def detail(self, plan_id):
        plan = self._plan(plan_id)
        plan["task"] = self.store.get_task(plan["task_id"])
        if plan["run_id"]:
            plan["run"] = self.autonomous.detail(plan["run_id"])
        else:
            plan["run"] = None
        return plan

    def create(self, project_id, terminal_id, agent, version_count=10, timeout_seconds=None):
        project = self.store.get_project(project_id)
        terminal = self.store.get_terminal(terminal_id)
        if terminal["project_id"] != project_id:
            raise Conflict("终端不属于指定项目")
        if agent not in {"codex", "claude", "deepseek"}:
            raise ValueError("agent must be codex, claude or deepseek")
        plan_id = "roadmap-" + uuid.uuid4().hex[:12]
        now = now_iso()
        with self.store.transaction():
            task, _ = self.store.create_task(
                TaskRequest(
                    agent=agent,
                    terminal_id=terminal_id,
                    instruction=planning_instruction(version_count),
                    timeout_seconds=timeout_seconds,
                ),
                source="roadmap",
            )
            self.store.db.execute(
                "INSERT INTO roadmap_plans("
                "plan_id,project_id,terminal_id,agent,task_id,version_count,"
                "timeout_seconds,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    plan_id,
                    project["project_id"],
                    terminal_id,
                    agent,
                    task["task_id"],
                    version_count,
                    timeout_seconds,
                    "PLANNING",
                    now,
                    now,
                ),
            )
        return self.detail(plan_id)

    def _set_plan(self, plan_id, status, *, run_id=None, last_error=None):
        fields = {"status": status, "updated_at": now_iso()}
        if run_id is not None:
            fields["run_id"] = run_id
        if last_error is not None:
            fields["last_error"] = last_error
        assignments = ",".join(f"{key}=?" for key in fields)
        self.store.db.execute(
            f"UPDATE roadmap_plans SET {assignments} WHERE plan_id=?",
            (*fields.values(), plan_id),
        )

    def _start_from_completed_task(self, plan, task):
        terminal = self.store.get_terminal(plan["terminal_id"])
        if not self.store.task_target_matches(task, terminal):
            raise Conflict("规划期间终端绑定或项目目录已变化。")
        project = self.store.get_project(plan["project_id"])
        roadmap = read_roadmap(project["directory"])
        # A restart must not leave a successfully created run attached to a PLANNING row.
        with self.store.transaction():
            terminal = self.store.get_terminal(plan["terminal_id"])
            if not self.store.task_target_matches(task, terminal):
                raise Conflict("规划期间终端绑定或项目目录已变化。")
            run = self.autonomous.create(
                plan["project_id"], plan["terminal_id"], plan["agent"], roadmap["steps"],
                plan["timeout_seconds"],
            )
            self._set_plan(plan["plan_id"], "RUNNING", run_id=run["run_id"], last_error="")

    def reconcile(self):
        for plan in self.store._rows(
            "SELECT * FROM roadmap_plans WHERE status='PLANNING' OR "
            "(run_id IS NOT NULL AND status NOT IN ('COMPLETED','CANCELLED')) "
            "ORDER BY created_at"
        ):
            if plan["status"] == "PLANNING":
                task = self.store.get_task(plan["task_id"])
                if task["status"] not in STOPPED:
                    continue
                if task["status"] == Status.COMPLETED:
                    try:
                        if task_verdict(self.store, task) != "PASS":
                            raise RoadmapError("规划结果未确认通过，未启动版本。")
                        self._start_from_completed_task(plan, task)
                    except (Conflict, NotFound, OSError, RoadmapError, ValueError) as exc:
                        with self.store.transaction():
                            self._set_plan(
                                plan["plan_id"],
                                "FAILED",
                                last_error=f"无法根据 ROADMAP.md 自动启动：{exc}",
                            )
                    continue
                status = "WAITING_MANUAL" if task["status"] in {
                    Status.NEEDS_MANUAL_CHECK,
                } else "FAILED"
                with self.store.transaction():
                    self._set_plan(
                        plan["plan_id"],
                        status,
                        last_error=task["error"] or task["summary"] or "路线图规划任务失败",
                    )
                continue

            run = self.autonomous.detail(plan["run_id"])
            mapped = {
                "RUNNING": "RUNNING",
                "PAUSED": "PAUSED",
                "COMPLETED": "COMPLETED",
                "WAITING_MANUAL": "WAITING_MANUAL",
                "FAILED": "FAILED",
                "CANCELLED": "CANCELLED",
            }.get(run["status"])
            if mapped and (mapped != plan["status"] or run["last_error"] != plan["last_error"]):
                with self.store.transaction():
                    self._set_plan(
                        plan["plan_id"], mapped, last_error=run["last_error"] or ""
                    )
