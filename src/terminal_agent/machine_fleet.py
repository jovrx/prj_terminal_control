"""Gateway routing and the outbound connection for Windows execution nodes."""

import hmac
import logging
import time
import uuid
from asyncio import timeout
from base64 import b64decode, b64encode
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from typing import Literal

from fastapi import WebSocket, WebSocketDisconnect
from PIL import Image
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
)
from starlette.concurrency import run_in_threadpool
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from . import placement, roles
from .acceptance import verdict
from .command_catalog import input_kind
from .feishu_chat import FeishuChat
from .feishu_groups import ProjectGroups, permits
from .fleet_autonomous import FleetAutonomous, RoadmapStep
from .models import FLEET_GROUP_SOURCE, STOPPED, Agent, Status, TaskRequest
from .project_suggestions import confirm, detect
from .roadmap import MAX_STEPS, RoadmapError, read_roadmap
from .storage import Conflict, NotFound

log = logging.getLogger(__name__)
SOCKET_PATH = "/fleet/v1/node"
POLL_SECONDS = 2
HEARTBEAT_TIMEOUT = 15
SEND_TIMEOUT = 45
BATCH_SIZE = 16
MAX_FRAME = 2_000_000
MAX_SCREENSHOT = 1_200_000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TERMINAL_HEADER = "x-termlooper-terminal-controls"
CONTROLS_HEADER = "x-termlooper-task-controls"
ROADMAP_HEADER = "x-termlooper-fleet-roadmap"
TARGET_HEADER = "x-termlooper-target-stamp"
ACCEPTANCE_HEADER = "x-termlooper-acceptance"
PROJECT_GROUPS_HEADER = "x-termlooper-project-groups"
PROJECT_ACTIVITY_HEADER = "x-termlooper-project-activity"
PROJECT_ASSIGNMENT_HEADER = "x-termlooper-project-assignment"
GROUP_RESULTS_HEADER = "x-termlooper-group-results"
TASK_HISTORY_HEADER = "x-termlooper-task-history"
TASK_TIMING_HEADER = "x-termlooper-task-timing"
TASK_HISTORY_LIMIT = 100
CONTROL_TIMEOUT = 45


class FleetMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskTiming(FleetMessage):
    started_at: float | None = Field(default=None, allow_inf_nan=False)
    completed_at: float | None = Field(default=None, allow_inf_nan=False)


def task_timing(task):
    return {
        name: datetime.fromisoformat(value).timestamp()
        for name in ("started_at", "completed_at")
        if (value := task[name]) is not None
    }


class Project(FleetMessage):
    project_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=100)
    created_at: int | None = None
    last_used_at: int | None = None


class Terminal(FleetMessage):
    target_stamp: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    terminal_id: str = Field(min_length=1, max_length=80)
    project_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=160)
    agent: Agent
    ready: bool
    # None denotes an older peer without terminal management support.
    block_reason: str | None = Field(default=None, max_length=300)
    reservation: str | None = Field(default=None, max_length=128)


class TaskUpdate(TaskTiming):
    task_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: Status | Literal["REJECTED"]
    result: str = Field(default="", max_length=2500)
    screenshot: bytes | None = Field(default=None, max_length=MAX_SCREENSHOT)
    roadmap: list[RoadmapStep] | None = Field(default=None, min_length=1, max_length=MAX_STEPS)
    tracking_overdue: bool = False

    @field_validator("screenshot", mode="before")
    @classmethod
    def decode_screenshot(cls, value):
        return b64decode(value, validate=True) if isinstance(value, str) else value

    @field_serializer("screenshot", when_used="json-unless-none")
    def encode_screenshot(self, png):
        return b64encode(png).decode("ascii")


class ProjectCandidate(FleetMessage):
    terminal_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=160)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProjectAssignmentRequest(FleetMessage):
    request_id: uuid.UUID
    project_id: str = Field(min_length=1, max_length=80)
    expires: float
    candidate: ProjectCandidate | None = None


class ProjectAssignmentResult(FleetMessage):
    request_id: uuid.UUID
    candidates: list[ProjectCandidate] = Field(default_factory=list, max_length=1000)
    error: str = Field(default="", max_length=250)


class TerminalControl(FleetMessage):
    request_id: uuid.UUID
    project_id: str = Field(min_length=1, max_length=80)
    terminal_id: str = Field(min_length=1, max_length=80)
    expires: float
    # A rescan never changes a reservation. Release must name the exact fleet task.
    release_task_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    actor: str = Field(min_length=1, max_length=700)
    group_scoped: bool = False


class ControlResult(FleetMessage):
    request_id: uuid.UUID
    error: str = Field(default="", max_length=250)


class Snapshot(FleetMessage):
    load: placement.Load | None = None
    terminal_control: ControlResult | None = None
    name: str = Field(min_length=1, max_length=100)
    projects: list[Project] = Field(max_length=500)
    terminals: list[Terminal] = Field(max_length=1000)
    tasks: list[TaskUpdate] = Field(max_length=BATCH_SIZE)
    project_assignment: ProjectAssignmentResult | None = None
    has_ungrouped_terminals: bool = False


class NodeTaskRecord(TaskTiming):
    task_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    project_name: str = Field(max_length=100)
    terminal_id: str = Field(min_length=1, max_length=80)
    terminal_name: str = Field(max_length=160)
    instruction: str = Field(max_length=1000)
    agent: Agent
    status: Status
    created_at: float = Field(allow_inf_nan=False)
    result: str = Field(max_length=500)


class NodeTaskHistory(FleetMessage):
    task_history: list[NodeTaskRecord] = Field(max_length=TASK_HISTORY_LIMIT)


NODE_MESSAGE = TypeAdapter(Snapshot | NodeTaskHistory)


class Dispatch(FleetMessage):
    target_stamp: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    task_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    project_id: str = Field(min_length=1, max_length=80)
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Agent
    instruction: str = Field(min_length=1, max_length=1000)
    expires: float
    stop_tracking: bool = False
    roadmap_mode: Literal["", "read", "plan"] = ""
    group_scoped: bool = False
    autonomous: bool = False


class DispatchBatch(FleetMessage):
    terminal_control: TerminalControl | None = None
    tasks: list[Dispatch] = Field(max_length=BATCH_SIZE)
    project_assignment: ProjectAssignmentRequest | None = None


class FleetTaskCreate(FleetMessage):
    role: roles.RoleRef | None = None
    target_stamp: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    request_id: uuid.UUID
    machine_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    project_id: str = Field(min_length=1, max_length=80)
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Agent
    instruction: str = Field(min_length=1, max_length=1000)


class ExecutionNode:
    def __init__(self, manager):
        self.manager, self.store = manager, manager.store
        self.chat = FeishuChat(self.store, None, lambda: manager.settings.minimum_confidence)

    def task_history(self, *, include_timing=True):
        return NodeTaskHistory(task_history=[
            NodeTaskRecord(
                task_id=task["task_id"],
                project_name=task["project_name"][:100],
                terminal_id=task["terminal_id"],
                terminal_name=task["terminal_name"][:160],
                instruction=task["instruction"],
                agent=task["agent"],
                status=task["status"],
                created_at=datetime.fromisoformat(task["created_at"]).timestamp(),
                result=(task["result_summary"] or task["error"] or task["summary"])[-500:],
                **(task_timing(task) if include_timing else {}),
            )
            for task in self.store.list_tasks(limit=TASK_HISTORY_LIMIT, local_only=True)
        ])

    def snapshot(
        self, updates, *, project_activity=True, project_assignment=False, terminal_controls=True,
        target_stamps=True, scheduling=False,
    ):
        with self.store.lock:
            if project_activity:
                projects = [Project(**p) for p in self.store.fleet_projects_by_activity()]
            else:
                projects = [
                    Project(project_id=p["project_id"], name=p["name"])
                    for p in self.store.list_projects()
                    if p["machine_id"] == self.store.machine_id
                ][:500]
            project_ids = {p.project_id for p in projects}
            present = self.store.list_terminals()
            stamps = self.store.automation_targets() if target_stamps else {}
            terminals = [
                Terminal(
                    terminal_id=t["terminal_id"],
                    target_stamp=stamps.get(t["terminal_id"]),
                    project_id=t["project_id"],
                    name=(t["display_name"] or t["title"] or t["terminal_id"])[:160],
                    agent=t["agent"],
                    ready=not (reason := self.chat.submit_block_reason(t, t["agent"])),
                    block_reason=reason if terminal_controls else None,
                    reservation=t["current_task_id"] if terminal_controls else None,
                )
                for t in present
                if t["visible"] and t["project_id"] in project_ids
            ][:1000]
        return Snapshot(
            load=placement.sample(self.store, projects) if scheduling else None,
            name=self.store.machine_name, projects=projects, terminals=terminals, tasks=updates,
            has_ungrouped_terminals=(
                project_assignment and any(t["visible"] and not t["project_id"] for t in present)
            ),
        )

    def terminal_control(self, request, *, guard):
        result = ControlResult(request_id=request.request_id)
        try:
            with self.manager.lock:
                with self.store.lock:
                    if time.time() >= request.expires or not guard():
                        raise Conflict("请求已过期或授权已变化，请重新打开终端。")
                    terminal = self.store.get_terminal(request.terminal_id)
                    if (
                        not terminal["present"] or not terminal["visible"]
                        or terminal["project_id"] != request.project_id
                        or self.store.get_project(request.project_id)["machine_id"]
                        != self.store.machine_id
                    ):
                        raise Conflict("项目或终端已变化，请重新选择。")
                    if task_id := request.release_task_id:
                        task = self.store.get_task(task_id)
                        source = FLEET_GROUP_SOURCE if request.group_scoped else "fleet"
                        if (
                            task["source"] != source or not task["reserved"]
                            or task["terminal_id"] != request.terminal_id
                            or task["task_project_id"] != request.project_id
                        ):
                            raise Conflict("占用任务已变化，请刷新后重新确认。")
                        self.manager.force_release(
                            task_id, request.terminal_id,
                            f"Feishu fleet force release; {request.actor}; tracking stopped; "
                            "terminal not interrupted",
                        )
                        return result
                self.manager.rescan(request.terminal_id)
        except Conflict as exc:
            result.error = str(exc)[:250]
        except NotFound:
            result.error = "项目、终端或任务已变化，请重新选择。"
        except Exception as exc:
            log.warning("Terminal control failed (%s)", type(exc).__name__)
            result.error = "无法确认操作结果，请刷新终端状态。"
        return result

    def project_assignment(self, request, *, guard=None):
        def valid():
            return time.time() < request.expires and (guard is None or guard())

        result = ProjectAssignmentResult(request_id=request.request_id)
        try:
            if not valid():
                raise Conflict("请求已过期，请重新检测。")
            self.store.get_project(request.project_id)
            if candidate := request.candidate:
                confirm(
                    self.manager, candidate.terminal_id, request.project_id,
                    fingerprint=candidate.fingerprint, guard=valid,
                )
            else:
                suggestions = detect(self.manager, project_id=request.project_id, guard=valid)
                result.candidates = [
                    ProjectCandidate(
                        terminal_id=item["terminal_id"], fingerprint=item["fingerprint"],
                        name=(item["terminal_name"] or item["terminal_id"])[:160],
                    )
                    for item in suggestions["suggestions"][:1000]
                ]
        except Conflict as exc:
            result.error = str(exc)[:250]
        except NotFound:
            result.error = "项目或终端已变化，请重新检测。"
        except Exception as exc:
            log.warning("Fleet project assignment failed (%s)", type(exc).__name__)
            result.error = "目标机器暂时无法处理项目归属，请稍后重试。"
        return result

    def execute(self, job, *, include_screenshot=False):
        try:
            if job.roadmap_mode == "read":
                if job.stop_tracking:
                    return TaskUpdate(task_id=job.task_id, status=Status.CANCELLED)
                return self._read_roadmap(job)
            report = self._execute(job, include_screenshot and not job.roadmap_mode)
            if job.roadmap_mode == "plan" and report.status == Status.COMPLETED:
                if verdict(report.result) != "PASS":
                    raise Conflict("规划结果未确认通过，未启动版本。")
                return self._read_roadmap(job)
            return report
        except (Conflict, NotFound, ValidationError) as exc:
            result = "任务内容无效。" if isinstance(exc, ValidationError) else str(exc)
            return TaskUpdate(task_id=job.task_id, status="REJECTED", result=result[:2500])

    def _check_target(self, job):
        if job.target_stamp and not (job.autonomous or job.roadmap_mode):
            if job.project_id in placement.busy_projects(self.store):
                raise Conflict("目标项目已有任务或计划，已阻止推荐派发。")
        if job.autonomous or job.roadmap_mode or job.target_stamp:
            stamp = self.store.automation_targets(job.terminal_id).get(job.terminal_id)
            if not stamp or stamp != job.target_stamp:
                raise Conflict("无法确认项目目录或工作区，已阻止自动开发。")

    def _read_roadmap(self, job):
        if job.roadmap_mode == "read" and job.expires <= time.time():
            raise Conflict("读取路线图的请求已超过派发时限。")
        with self.store.lock:
            self._check_target(job)
            project = self.store.get_project(job.project_id)
            terminal = self.store.get_terminal(job.terminal_id)
        if job.roadmap_mode == "plan" and not self.store.task_target_matches(
            self.store.get_task(job.task_id), terminal,
        ):
            raise Conflict("规划期间终端绑定或项目目录已变化。")
        if (
            not terminal["visible"] or terminal["project_id"] != job.project_id
            or project["machine_id"] != self.store.machine_id
            or terminal["agent"] != job.agent
        ):
            raise Conflict("目标终端与所选项目已变化，请重新选择。")
        try:
            steps = read_roadmap(project["directory"])["steps"]
            if not steps:
                raise RoadmapError("项目根目录中未找到 ROADMAP.md。")
        except OSError:
            raise Conflict("执行节点无法读取项目中的 ROADMAP.md。") from None
        except RoadmapError as exc:
            raise Conflict(str(exc)) from exc
        return TaskUpdate(
            task_id=job.task_id, status=Status.COMPLETED,
            roadmap=[RoadmapStep(title=s["title"], instruction=s["instruction"]) for s in steps],
        )

    def _execute(self, job, include_screenshot):
        request = task_request(job.task_id, job.terminal_id, job.agent, job.instruction)
        source = FLEET_GROUP_SOURCE if job.group_scoped else "fleet"
        with self.manager.lock, self.store.transaction():
            try:
                task = self.store.get_task(job.task_id)
            except NotFound:
                if job.stop_tracking:
                    return TaskUpdate(task_id=job.task_id, status=Status.CANCELLED)
                if job.expires <= time.time():
                    raise Conflict("任务已超过派发时限，请刷新终端后重新提交。") from None
                self._check_target(job)
                project = self.store.get_project(job.project_id)
                terminal = next(
                    (t for t in self.store.list_terminals() if t["terminal_id"] == job.terminal_id),
                    None,
                )
                if (
                    not terminal or terminal["project_id"] != job.project_id
                    or project["machine_id"] != self.store.machine_id
                ):
                    raise Conflict("目标终端与所选项目已变化，请重新选择。") from None
                if blocked := self.chat.submit_block_reason(terminal, job.agent):
                    raise Conflict(blocked) from None
                if job.autonomous:
                    task = self.manager.acceptance.dispatch(request, source)
                else:
                    task, _ = self.store.create_task(request, source=source)
            if job.autonomous and self.store._rows(
                "SELECT 1 FROM version_evidence WHERE task_id=? AND minimum_level>=2",
                (job.task_id,),
            ):
                request.instruction = self.manager.acceptance.with_commit_notice(
                    request.instruction,
                )
            if (task["terminal_id"], task["agent"], task["instruction"], task["source"]) != (
                request.terminal_id, request.agent, request.instruction, source,
            ):
                raise Conflict("任务 ID 已被其他任务使用。")
            if job.stop_tracking and task["status"] not in STOPPED:
                task = self.manager.cancel(job.task_id)
            status = task["status"]
            check = None
            if job.autonomous and status == Status.COMPLETED:
                if job.stop_tracking:
                    self.manager.acceptance.cancel(job.task_id)
                    return TaskUpdate(task_id=job.task_id, status=Status.CANCELLED)
                check, evidence = self.manager.acceptance.evaluate(task)
                if check in {"PENDING", "RUNNING", "CANCELLING"}:
                    return TaskUpdate(task_id=job.task_id, status=Status.RUNNING)
            text = self.store.task_result_text(task) if status in STOPPED else None
        result = ""
        if status in STOPPED:
            result = text["text"] if text else task["error"] or task["summary"]
        if status == Status.CANCELLED:
            result = "已停止跟踪。已启动的 Agent 会继续运行。"
        png = None
        if include_screenshot and status == Status.COMPLETED:
            if task["screenshot_status"] == "captured":
                png = self.result_screenshot(job.task_id)
            if not png and not job.group_scoped:
                result += "\n结果截图暂不可用，请在执行机器上查看。"
        if check:
            result += f"\n本机验收：{evidence.strip()}\nTERMLOOPER: {check}"
        if len(result) > 2500:
            result = "…\n" + result[-2498:]
        return TaskUpdate(
            task_id=job.task_id, status=status, result=result, screenshot=png,
            tracking_overdue=job.group_scoped and bool(task["tracking_overdue"]),
            **task_timing(task),
        )

    def result_screenshot(self, task_id):
        try:
            png = self.store.task_screenshot(task_id)
            if not png.startswith(PNG_SIGNATURE):
                return None
            if len(png) <= MAX_SCREENSHOT:
                return png
            with Image.open(BytesIO(png), formats=["PNG"]) as image:
                image.thumbnail((1600, 1200))
                with BytesIO() as output:
                    image.convert("RGB").quantize(colors=128).save(output, format="PNG")
                    return output.getvalue() if output.tell() <= MAX_SCREENSHOT else None
        except (OSError, ValueError, NotFound, Image.DecompressionBombError):
            return None

    def run(self, config, stop):
        with ThreadPoolExecutor(max_workers=1) as control_worker:
            self._run(config, stop, control_worker)

    def _run(self, config, stop, control_worker):
        updates = []
        pending = None
        while not stop.is_set():
            try:
                with connect(
                    config.gateway_url + SOCKET_PATH,
                    additional_headers={
                        "Authorization": f"Bearer {config.node_token}",
                        "X-TermLooper-Node": self.store.machine_id,
                        CONTROLS_HEADER: "1",
                        TERMINAL_HEADER: "1",
                        ROADMAP_HEADER: "1",
                        ACCEPTANCE_HEADER: "1",
                        TARGET_HEADER: "1",
                        placement.HEADER: "1",
                        PROJECT_GROUPS_HEADER: "1",
                        PROJECT_ACTIVITY_HEADER: "1",
                        PROJECT_ASSIGNMENT_HEADER: "1",
                        GROUP_RESULTS_HEADER: "1",
                        TASK_HISTORY_HEADER: "1",
                        TASK_TIMING_HEADER: "1",
                    },
                    open_timeout=5, close_timeout=2, max_size=MAX_FRAME,
                ) as socket:
                    terminal_controls = socket.response.headers.get(TERMINAL_HEADER) == "1"
                    controls = socket.response.headers.get(CONTROLS_HEADER) == "1"
                    roadmap = socket.response.headers.get(ROADMAP_HEADER) == "1"
                    activity = socket.response.headers.get(PROJECT_ACTIVITY_HEADER) == "1"
                    group_results = socket.response.headers.get(GROUP_RESULTS_HEADER) == "1"
                    history_enabled = socket.response.headers.get(TASK_HISTORY_HEADER) == "1"
                    timing_enabled = socket.response.headers.get(TASK_TIMING_HEADER) == "1"
                    last_history = None
                    assignment_enabled = (
                        socket.response.headers.get(PROJECT_ASSIGNMENT_HEADER) == "1"
                    )
                    while not stop.is_set():
                        reports = [
                            report.model_copy(update={
                                "screenshot": report.screenshot if controls else None,
                                "roadmap": report.roadmap if roadmap else None,
                                "tracking_overdue": group_results and report.tracking_overdue,
                                "started_at": report.started_at if timing_enabled else None,
                                "completed_at": report.completed_at if timing_enabled else None,
                            })
                            for report in updates
                        ]
                        control_result = (
                            pending.result()
                            if pending is not None and pending.done()
                            else None
                        )
                        snapshot = self.snapshot(
                            reports, project_activity=activity,
                            scheduling=socket.response.headers.get(placement.HEADER) == "1",
                            target_stamps=socket.response.headers.get(TARGET_HEADER) == "1",
                            project_assignment=assignment_enabled,
                            terminal_controls=terminal_controls,
                        )
                        if terminal_controls and isinstance(control_result, ControlResult):
                            snapshot.terminal_control = control_result
                        if assignment_enabled and isinstance(
                            control_result, ProjectAssignmentResult,
                        ):
                            snapshot.project_assignment = control_result
                        socket.send(snapshot.model_dump_json(exclude_defaults=True))
                        batch = DispatchBatch.model_validate_json(socket.recv(timeout=10))
                        if control_result is not None:
                            pending = None
                        if terminal_controls and batch.terminal_control:
                            pending = control_worker.submit(
                                self.terminal_control, batch.terminal_control,
                                guard=lambda: not stop.is_set(),
                            )
                        elif assignment_enabled and batch.project_assignment:
                            pending = control_worker.submit(
                                self.project_assignment, batch.project_assignment,
                                guard=lambda: not stop.is_set(),
                            )
                        updates = self.reports(batch, include_screenshot=controls)
                        if history_enabled:
                            history = self.task_history(include_timing=timing_enabled)
                            if history != last_history:
                                socket.send(history.model_dump_json(exclude_none=True))
                                if socket.recv(timeout=10) != "ok":
                                    raise WebSocketException("Invalid task history acknowledgement")
                                last_history = history
                        stop.wait(POLL_SECONDS)
            except (OSError, WebSocketException, ValidationError) as exc:
                log.warning("Fleet connection interrupted (%s)", type(exc).__name__)
                stop.wait(POLL_SECONDS)

    def reports(self, batch, *, include_screenshot):
        updates = []
        for job in batch.tasks:
            report = self.execute(job, include_screenshot=include_screenshot)
            updates.append(report)
            if report.screenshot or report.roadmap:
                # Keep one large result per frame. The gateway reissues remaining tasks.
                break
        return updates


def task_request(task_id, terminal_id, agent, instruction):
    request = TaskRequest(
        task_id=task_id, terminal_id=terminal_id, agent=agent, instruction=instruction,
    )
    if input_kind(request.agent, instruction) != "task":
        raise Conflict("多机任务仅支持任务正文。")
    return request


class FleetGateway:
    def __init__(self, store, node, credentials, *, clock=time.time):
        self.store, self.node, self.credentials, self.clock = store, node, credentials, clock
        self.groups = ProjectGroups(store)
        self.snapshots = {}
        self.pending_controls = {}
        self.connections = set()
        with store.lock:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS fleet_feishu_selection (
                    app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                    machine_id TEXT NOT NULL, project_id TEXT NOT NULL, terminal_id TEXT NOT NULL,
                    agent TEXT NOT NULL, PRIMARY KEY(app_id,user_id,chat_id)
                );
                CREATE TABLE IF NOT EXISTS fleet_tasks (
                    task_id TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                    message_id TEXT NOT NULL, machine_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    project_name TEXT NOT NULL, machine_name TEXT NOT NULL,
                    terminal_id TEXT NOT NULL, agent TEXT NOT NULL, instruction TEXT NOT NULL,
                    expires REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING', result TEXT NOT NULL DEFAULT '',
                    finished INTEGER NOT NULL DEFAULT 0, notified TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'feishu', terminal_name TEXT NOT NULL DEFAULT '',
                    UNIQUE(app_id,message_id)
                );
                CREATE INDEX IF NOT EXISTS fleet_tasks_machine ON fleet_tasks(machine_id,finished);
                CREATE TABLE IF NOT EXISTS fleet_node_tasks (
                    machine_id TEXT NOT NULL REFERENCES machines,
                    task_id TEXT NOT NULL, project_name TEXT NOT NULL, terminal_id TEXT NOT NULL,
                    terminal_name TEXT NOT NULL, instruction TEXT NOT NULL, agent TEXT NOT NULL,
                    status TEXT NOT NULL, created_at REAL NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(machine_id,task_id)
                );
                CREATE TABLE IF NOT EXISTS fleet_stop_requests (
                    task_id TEXT PRIMARY KEY REFERENCES fleet_tasks ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS fleet_result_images (
                    task_id TEXT PRIMARY KEY REFERENCES fleet_tasks ON DELETE CASCADE,
                    png BLOB NOT NULL, image_key TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                    delivered INTEGER NOT NULL DEFAULT 0, captured_at REAL NOT NULL DEFAULT 0
                );
            """)
            with store.transaction():
                # Current gateways may already have task history and undelivered images.
                for table, columns in (
                    ("fleet_tasks", {
                        "web_stamp": "TEXT",
                        "web_role": "TEXT",
                        "source": "TEXT NOT NULL DEFAULT 'feishu'",
                        "terminal_name": "TEXT NOT NULL DEFAULT ''",
                        "roadmap_mode": "TEXT NOT NULL DEFAULT ''",
                        "group_scoped": "INTEGER NOT NULL DEFAULT 0",
                        "tracking_overdue": "INTEGER NOT NULL DEFAULT 0",
                        "notice_revision": "INTEGER NOT NULL DEFAULT 0",
                        "notice_attempts": "INTEGER NOT NULL DEFAULT 0",
                        "notice_after": "REAL NOT NULL DEFAULT 0",
                        "notice_failed": "INTEGER NOT NULL DEFAULT 0",
                        "overdue_notified": "INTEGER NOT NULL DEFAULT 0",
                        "started_at": "REAL",
                        "completed_at": "REAL",
                    }),
                    ("fleet_node_tasks", {"started_at": "REAL", "completed_at": "REAL"}),
                    ("fleet_result_images", {
                        "delivered": "INTEGER NOT NULL DEFAULT 0",
                        "captured_at": "REAL NOT NULL DEFAULT 0",
                    }),
                ):
                    existing = {row[1] for row in store.db.execute(f"PRAGMA table_info({table})")}
                    for column, definition in columns.items():
                        if column not in existing:
                            store.db.execute(
                                f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                            )
                store.db.execute(
                    "UPDATE fleet_result_images SET delivered=1 WHERE "
                    "delivered=0 AND image_key!='' "
                    "AND task_id IN (SELECT task_id FROM fleet_tasks WHERE group_scoped=1 "
                    "AND finished=1 AND notified=status)"
                )
                store.db.execute(
                    "UPDATE fleet_result_images SET captured_at=? WHERE captured_at=0",
                    (self.clock(),),
                )
        self.autonomous = FleetAutonomous(self)

    def online(self, machine_id):
        if machine_id == self.store.machine_id:
            return True
        with self.store.lock:
            last = self.snapshots.get(machine_id)
            return bool(last and time.monotonic() - last[0] <= HEARTBEAT_TIMEOUT)

    def project_groups_supported(self, machine_id):
        with self.store.lock:
            snapshot = self.snapshots.get(machine_id)
            return machine_id == self.store.machine_id or bool(snapshot and snapshot[4])

    def project_assignment_supported(self, machine_id):
        with self.store.lock:
            snapshot = self.snapshots.get(machine_id)
            return machine_id == self.store.machine_id or bool(snapshot and snapshot[5])

    def has_ungrouped_terminals(self, machine_id):
        if machine_id == self.store.machine_id:
            return any(t["visible"] and not t["project_id"] for t in self.store.list_terminals())
        with self.store.lock:
            snapshot = self.snapshots.get(machine_id)
            return bool(snapshot and snapshot[1].has_ungrouped_terminals)

    def request_project_assignment(self, machine_id, project_id, *, guard, candidate=None):
        local = machine_id == self.store.machine_id
        lifetime = 120 if local else CONTROL_TIMEOUT
        request = ProjectAssignmentRequest(
            request_id=uuid.uuid4(), project_id=project_id, candidate=candidate,
            expires=time.time() + lifetime,
        )
        if local:
            return self.node.project_assignment(request, guard=guard)
        return self._remote_control(machine_id, request, guard)

    def request_terminal_control(self, key, target, release_task_id, *, guard):
        machine_id = target["machine_id"]
        request = TerminalControl(
            request_id=uuid.uuid4(), project_id=target["project_id"],
            terminal_id=target["terminal_id"], release_task_id=release_task_id,
            expires=time.time() + CONTROL_TIMEOUT,
            actor=f"app={key[0]}; user={key[1]}; chat={key[2]}",
            group_scoped=bool(target.get("group_route_id")),
        )
        if machine_id == self.store.machine_id:
            return self.node.terminal_control(request, guard=guard)
        return self._remote_control(machine_id, request, guard)

    def _remote_control(self, machine_id, request, guard):
        result = Future()
        with self.store.lock:
            self.target(machine_id, request.project_id)
            if (
                isinstance(request, ProjectAssignmentRequest)
                and not self.project_assignment_supported(machine_id)
            ):
                raise Conflict("请先更新目标机器的执行节点。")
            if machine_id in self.pending_controls:
                raise Conflict("目标机器正在处理其他操作，请稍后重试。")
            self.pending_controls[machine_id] = request, guard, result
        try:
            return result.result(timeout=CONTROL_TIMEOUT)
        except TimeoutError:
            raise Conflict("目标机器未及时返回操作结果，请先刷新状态。") from None
        finally:
            with self.store.lock:
                self.pending_controls.pop(machine_id, None)

    def inventory(self):
        local = self.node.snapshot([])
        with self.store.lock:
            snapshots = {machine: info[1] for machine, info in self.snapshots.items()}
        return snapshots | {self.store.machine_id: local}

    def machines(self):
        known = {self.store.machine_id, *self.credentials}
        return [
            row | {"status": "online" if self.online(row["machine_id"]) else "offline"}
            for row in self.store.list_machines() if row["machine_id"] in known
        ]

    def console_inventory(self):
        with self.store.lock:
            inventory = self.inventory()
            machines = {m["machine_id"]: m for m in self.machines()}
            occupied = {
                (task["machine_id"], task["terminal_id"]) for task in self.store._rows(
                    "SELECT machine_id,terminal_id FROM fleet_tasks WHERE finished=0"
                )
            }
            result = []
            remote_ids = sorted(set(self.credentials) - {self.store.machine_id})
            for machine_id in (self.store.machine_id, *remote_ids):
                is_local = machine_id == self.store.machine_id
                machine = machines.get(machine_id)
                snapshot = inventory.get(machine_id)
                online = bool(machine and machine["status"] == "online")
                result.append({
                    "machine_id": machine_id,
                    "name": machine["name"] if machine else machine_id,
                    "online": online,
                    "local": is_local,
                    "last_seen": machine["last_seen"] if machine else None,
                    "can_stop": online and (is_local or self.snapshots[machine_id][2]),
                    "projects": snapshot.projects if snapshot else [],
                    "terminals": [
                        terminal.model_copy(update={
                            "ready": online and terminal.ready
                            and (machine_id, terminal.terminal_id) not in occupied,
                        })
                        for terminal in snapshot.terminals
                    ] if snapshot else [],
                })
            return result

    def exchange(
        self, machine_id, snapshot, *, task_controls=False, roadmap=False, project_groups=False,
        project_assignment=False, acceptance=False, terminal_controls=False,
    ):
        with self.store.transaction():
            if machine_id != self.store.machine_id:
                self.snapshots[machine_id] = (
                    time.monotonic(),
                    snapshot.model_copy(update={
                        "tasks": [], "project_assignment": None, "terminal_control": None,
                    }),
                    task_controls, roadmap, project_groups, project_assignment, acceptance,
                )
                self.store.register_machine(machine_id, snapshot.name)
            self.update_tasks(machine_id, snapshot.tasks)
            self.expire()
            self.autonomous.reconcile(machine_id)
            if pending := self.pending_controls.get(machine_id):
                request, guard, result = pending
                terminal = isinstance(request, TerminalControl)
                supported = terminal_controls if terminal else project_assignment
                report = snapshot.terminal_control if terminal else snapshot.project_assignment
                if not supported and not result.done():
                    result.set_exception(Conflict("目标节点未启用此操作，请更新节点后重试。"))
                elif report and report.request_id == request.request_id and result.running():
                    result.set_result(report)
                elif result.running():
                    # Node operations may hold the manager lock. Keep heartbeats flowing.
                    return DispatchBatch(tasks=[])
                elif not result.done():
                    if guard() and time.time() < request.expires:
                        result.set_running_or_notify_cancel()
                        if terminal:
                            return DispatchBatch(tasks=[], terminal_control=request)
                        return DispatchBatch(tasks=[], project_assignment=request)
                    result.set_exception(Conflict("授权已变化或请求已过期，请重新打开。"))
            rows = self.store._rows(
                "SELECT t.task_id,project_id,terminal_id,agent,instruction,expires,roadmap_mode,"
                "group_scoped,(source='fleet_autonomous' AND roadmap_mode='') AS autonomous,"
                "COALESCE(t.web_stamp,(SELECT r.target_stamp FROM fleet_autonomous_steps a "
                "JOIN fleet_autonomous_runs r USING(run_id) WHERE a.task_id=t.task_id)) "
                "AS target_stamp,s.task_id IS NOT NULL AS stop_tracking FROM fleet_tasks t "
                "LEFT JOIN fleet_stop_requests s USING(task_id) "
                "WHERE machine_id=? AND finished=0 AND (? OR s.task_id IS NULL) "
                "AND (? OR roadmap_mode='') "
                "AND (? OR source!='fleet_autonomous') "
                "AND (? OR group_scoped=0) AND (? OR t.web_stamp IS NULL) "
                "ORDER BY stop_tracking DESC,sent DESC,t.rowid LIMIT ?",
                (machine_id, task_controls, roadmap, acceptance, project_groups,
                 snapshot.load is not None, BATCH_SIZE),
            )
            self.store.db.executemany(
                "UPDATE fleet_tasks SET sent=1 WHERE task_id=?", [(r["task_id"],) for r in rows],
            )
        return DispatchBatch(tasks=[Dispatch.model_validate(row) for row in rows])

    def expire(self):
        with self.store.lock:
            self.store.db.execute(
                "UPDATE fleet_tasks SET finished=1,status='REJECTED',result=? "
                "WHERE sent=0 AND finished=0 AND expires<=?",
                ("目标节点未及时接收任务，请刷新后重新提交。", self.clock()),
            )
            unsent = self.store._rows(
                "SELECT task_id,app_id,user_id,chat_id,machine_id,project_id,group_scoped "
                "FROM fleet_tasks "
                "WHERE source IN ('feishu','fleet_autonomous') AND sent=0 AND finished=0",
            )
            self.store.db.executemany(
                "UPDATE fleet_tasks SET finished=1,status='REJECTED',result=? WHERE task_id=?",
                [
                    ("飞书授权或机器人绑定已变化。", task["task_id"])
                    for task in unsent
                    if not self.feishu_authorized(
                        (task["app_id"], task["user_id"], task["chat_id"]), task,
                    )
                ],
            )

    def local_tick(self):
        snapshot = self.node.snapshot([], scheduling=True)
        machine_id = self.store.machine_id
        batch = self.exchange(
            machine_id, snapshot, task_controls=True, roadmap=True, project_groups=True,
            acceptance=True,
        )
        self.update_tasks(
            machine_id, [self.node.execute(job, include_screenshot=True) for job in batch.tasks],
        )

    def update_tasks(self, machine_id, reports):
        if not reports:
            return
        with self.store.transaction():
            for report in reports:
                finished = report.status in STOPPED or report.status == "REJECTED"
                self.store.db.execute(
                    "UPDATE fleet_tasks SET notice_revision=notice_revision+1,notified='',"
                    "notice_attempts=0,notice_after=0,notice_failed=0 "
                    "WHERE task_id=? AND machine_id=? AND sent=1 AND finished=0 AND status!=?",
                    (report.task_id, machine_id, report.status),
                )
                changed = self.store.db.execute(
                    "UPDATE fleet_tasks SET status=?,result=?,finished=?,tracking_overdue=?,"
                    "started_at=COALESCE(?,started_at),completed_at=COALESCE(?,completed_at) "
                    "WHERE task_id=? AND machine_id=? AND sent=1 AND finished=0",
                    (report.status, report.result, finished, report.tracking_overdue,
                     report.started_at, report.completed_at,
                     report.task_id, machine_id),
                ).rowcount
                if not changed or not finished:
                    continue
                self.autonomous.accept_roadmap(report)
                self.store.db.execute(
                    "DELETE FROM fleet_stop_requests WHERE task_id=?", (report.task_id,),
                )
                if (
                    report.status == Status.COMPLETED and report.screenshot
                    and report.screenshot.startswith(PNG_SIGNATURE)
                ):
                    self.store.db.execute(
                        "INSERT INTO fleet_result_images(task_id,png,captured_at) VALUES(?,?,?)",
                        (report.task_id, report.screenshot, self.clock()),
                    )

    async def websocket(self, websocket: WebSocket):
        machine_id = websocket.headers.get("x-termlooper-node", "")
        token = self.credentials.get(machine_id)
        if not token or not hmac.compare_digest(
            websocket.headers.get("authorization", "").encode(), f"Bearer {token}".encode()
        ):
            await websocket.close(code=1008)
            return
        if machine_id in self.connections:
            await websocket.close(code=1008)
            return
        self.connections.add(machine_id)
        try:
            task_controls = websocket.headers.get(CONTROLS_HEADER) == "1"
            roadmap = websocket.headers.get(ROADMAP_HEADER) == "1" and task_controls
            acceptance = (
                task_controls and websocket.headers.get(ACCEPTANCE_HEADER) == "1"
                and websocket.headers.get(TARGET_HEADER) == "1"
            )
            project_groups = websocket.headers.get(PROJECT_GROUPS_HEADER) == "1" and task_controls
            project_assignment = (
                websocket.headers.get(PROJECT_ASSIGNMENT_HEADER) == "1" and project_groups
            )
            headers = [(CONTROLS_HEADER.encode(), b"1")] if task_controls else []
            terminal_controls = websocket.headers.get(TERMINAL_HEADER) == "1" and task_controls
            if terminal_controls:
                headers.append((TERMINAL_HEADER.encode(), b"1"))
            if acceptance and websocket.headers.get(placement.HEADER) == "1":
                headers.append((placement.HEADER.encode(), b"1"))
            if acceptance:
                headers.append((ACCEPTANCE_HEADER.encode(), b"1"))
                headers.append((TARGET_HEADER.encode(), b"1"))
            if roadmap:
                headers.append((ROADMAP_HEADER.encode(), b"1"))
            if websocket.headers.get(PROJECT_ACTIVITY_HEADER) == "1":
                headers.append((PROJECT_ACTIVITY_HEADER.encode(), b"1"))
            if project_assignment:
                headers.append((PROJECT_ASSIGNMENT_HEADER.encode(), b"1"))
            if websocket.headers.get(GROUP_RESULTS_HEADER) == "1" and project_groups:
                headers.append((GROUP_RESULTS_HEADER.encode(), b"1"))
            task_history = (
                machine_id != self.store.machine_id
                and websocket.headers.get(TASK_HISTORY_HEADER) == "1"
            )
            if task_history:
                headers.append((TASK_HISTORY_HEADER.encode(), b"1"))
            if websocket.headers.get(TASK_TIMING_HEADER) == "1":
                headers.append((TASK_TIMING_HEADER.encode(), b"1"))
            await websocket.accept(headers=headers)
            while True:
                async with timeout(HEARTBEAT_TIMEOUT):
                    frame = await websocket.receive_text()
                if len(frame) > MAX_FRAME:
                    await websocket.close(code=1009)
                    return
                snapshot = (
                    NODE_MESSAGE.validate_json(frame) if task_history
                    else Snapshot.model_validate_json(frame)
                )
                if isinstance(snapshot, NodeTaskHistory):
                    await run_in_threadpool(
                        self.save_task_history, machine_id, snapshot.task_history,
                    )
                    await websocket.send_text("ok")
                    continue
                batch = await run_in_threadpool(
                    self.exchange, machine_id, snapshot, task_controls=task_controls,
                    roadmap=roadmap, project_groups=project_groups,
                    project_assignment=project_assignment, acceptance=acceptance,
                    terminal_controls=terminal_controls,
                )
                await websocket.send_text(batch.model_dump_json(exclude_defaults=True))
        except WebSocketDisconnect:
            pass
        except (TimeoutError, ValidationError, KeyError):
            await websocket.close(code=1008)
        finally:
            self.connections.discard(machine_id)
            with self.store.lock:
                if previous := self.snapshots.get(machine_id):
                    self.snapshots[machine_id] = (float("-inf"), *previous[1:])

    def selection(self, key):
        return next(iter(self.store._rows(
            "SELECT machine_id,project_id,terminal_id,agent FROM fleet_feishu_selection "
            "WHERE app_id=? AND user_id=? AND chat_id=?", key,
        )), None)

    def feishu_authorized(self, key, target=None, *, delivery=False):
        app_id, user_id, chat_id = key
        if route := self.groups.get(app_id, chat_id):
            return permits(route, user_id, target)
        if target and target.get("group_scoped"):
            return False
        return self.store.feishu_bound(*key) and (
            delivery
            or not (self.store.feishu_project(app_id) or self.store.feishu_terminal(app_id))
        )

    def target(self, machine_id, project_id, terminal_id=None, *, require_ready=True):
        with self.store.lock:
            if not self.online(machine_id):
                raise Conflict("目标机器离线，请稍后刷新多机项目。")
            inventory = (
                self.node.snapshot([]) if machine_id == self.store.machine_id
                else self.snapshots[machine_id][1]
            )
        project = next((p for p in inventory.projects if p.project_id == project_id), None)
        if not project:
            raise Conflict("目标项目已变化，请重新选择。")
        terminals = [t for t in inventory.terminals if t.project_id == project_id]
        if terminal_id is None:
            return inventory.name, project, terminals
        terminal = next((t for t in terminals if t.terminal_id == terminal_id), None)
        if not terminal or (require_ready and not terminal.ready):
            raise Conflict("目标终端当前不可接收任务，请刷新多机项目。")
        return inventory.name, project, terminal

    def select(self, key, machine_id, project_id, terminal_id, agent, *, require_ready=True):
        name, project, terminal = self.target(
            machine_id, project_id, terminal_id, require_ready=require_ready,
        )
        if terminal.agent != agent:
            raise Conflict("目标终端的 Agent 已变化，请重新选择。")
        with self.store.lock:
            self.store.db.execute(
                "INSERT INTO fleet_feishu_selection VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(app_id,user_id,chat_id) DO UPDATE SET "
                "machine_id=excluded.machine_id,project_id=excluded.project_id,"
                "terminal_id=excluded.terminal_id,agent=excluded.agent",
                (*key, machine_id, project_id, terminal_id, agent),
            )
        return name, project.name, terminal.name

    def queue(self, key, message_id, instruction, *, target=None):
        with self.store.transaction():
            existing = self.store._rows(
                "SELECT task_id FROM fleet_tasks WHERE app_id=? AND message_id=?",
                (key[0], message_id),
            )
            if existing:
                return existing[0]["task_id"], False
            selection = target or self.selection(key)
            if not selection:
                raise Conflict("请先发送「多机项目」并选择终端。")
            task_id = self.enqueue("feishu", key, message_id, instruction, selection)
        return task_id, True

    def queue_web(self, body):
        target = body.model_dump(exclude={"request_id", "instruction", "role"})
        message_id = body.request_id.hex
        role_key = f"{body.role.role_id}:{body.role.revision}" if body.role else None
        with self.store.transaction():
            instruction = roles.prefix(self.store, body.role) + body.instruction
            if body.role and (len(instruction) > 1000 or not body.instruction.strip()
                              or input_kind(body.agent, body.instruction) != "task"):
                raise Conflict("仅支持任务正文，含角色说明最多 1000 字符。")
            rows = self.store._rows(
                "SELECT task_id,machine_id,project_id,terminal_id,agent,instruction,"
                "web_stamp AS target_stamp,web_role "
                "FROM fleet_tasks WHERE source='web' AND app_id='' AND message_id=?", (message_id,),
            )
            if rows:
                existing = rows[0]
                task_id = existing.pop("task_id")
                if existing != (target | {"instruction": instruction, "web_role": role_key}):
                    raise Conflict("此提交编号已用于不同任务。")
                return self.console_task(task_id)
            if body.target_stamp:
                if body.agent in {Agent.UNKNOWN, Agent.SHELL}:
                    raise Conflict("推荐派发仅支持 Agent 终端。")
                choices = placement.recommend(self, placement.Preferences(
                    projects=[placement.CandidateProject(machine_id=body.machine_id,
                                                        project_id=body.project_id)],
                    agent=body.agent,
                ))
                if not any(c["terminal_id"] == body.terminal_id
                           and c["target_stamp"] == body.target_stamp for c in choices):
                    raise Conflict("推荐目标已变化或被占用，请重新匹配。")
            task_id = self.enqueue("web", ("", "", ""), message_id, instruction, target)
            if body.target_stamp or role_key:
                self.store.db.execute(
                    "UPDATE fleet_tasks SET web_stamp=?,web_role=? WHERE task_id=?",
                    (body.target_stamp, role_key, task_id),
                )
            return self.console_task(task_id)

    def enqueue(self, source, key, message_id, instruction, selection, *, roadmap_mode=""):
        if source != "web" and not self.feishu_authorized(key, selection):
            raise Conflict("飞书授权或项目群绑定已变化。")
        machine_id, project_id = selection["machine_id"], selection["project_id"]
        group_scoped = source != "web" and self.groups.get(key[0], key[2]) is not None
        if group_scoped and not self.project_groups_supported(machine_id):
            raise Conflict("请更新目标机器的执行节点，再从项目群提交任务。")
        name, project, terminal = self.target(machine_id, project_id, selection["terminal_id"])
        if terminal.agent != selection["agent"]:
            raise Conflict("目标终端的 Agent 已变化，请重新选择。")
        task = task_request(uuid.uuid4().hex, terminal.terminal_id, terminal.agent, instruction)
        active = self.store._rows(
            "SELECT 1 FROM fleet_tasks WHERE machine_id=? AND terminal_id=? AND finished=0",
            (machine_id, terminal.terminal_id),
        )
        if active:
            raise Conflict("此终端已有多机任务，请等待任务结束。")
        self.store.db.execute(
            "INSERT INTO fleet_tasks (task_id,app_id,user_id,chat_id,message_id,machine_id,"
            "project_id,project_name,machine_name,terminal_id,agent,instruction,expires,"
            "source,terminal_name,roadmap_mode,group_scoped) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task.task_id, *key, message_id, machine_id, project_id, project.name, name,
                terminal.terminal_id, terminal.agent, task.instruction,
                self.clock() + SEND_TIMEOUT, source, terminal.name, roadmap_mode, group_scoped,
            ),
        )
        return task.task_id

    def console_tasks(self, machine_id, limit, offset, *, status=None, time_range=None):
        conditions, args = [], [SEND_TIMEOUT]
        for column, value in (("machine_id", machine_id), ("status", status)):
            if value:
                conditions.append(f"{column}=?")
                args.append(value)
        order = "created_at"
        if time_range is not None:
            start, end = time_range
            stopped = sorted((*STOPPED, "REJECTED"))
            placeholders = ",".join("?" for _ in stopped)
            conditions.extend((
                "COALESCE(started_at,created_at) < ?",
                "CASE WHEN started_at IS NULL THEN created_at "
                "WHEN completed_at IS NOT NULL THEN MAX(started_at,completed_at) "
                f"WHEN status NOT IN ({placeholders}) THEN MAX(started_at,?) "
                "ELSE started_at END >= ?",
            ))
            args.extend((end, *stopped, self.clock(), start))
            order = "COALESCE(started_at,created_at)"
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        records = """
            WITH records AS (
                SELECT task_id,machine_id,machine_name,project_name,terminal_name,agent,
                       instruction,status,source,expires-? AS created_at,started_at,completed_at
                FROM fleet_tasks
                UNION ALL
                SELECT t.task_id,t.machine_id,m.name,t.project_name,t.terminal_name,t.agent,
                       t.instruction,t.status,'node',t.created_at,t.started_at,t.completed_at
                FROM fleet_node_tasks t JOIN machines m USING(machine_id)
            )
        """
        with self.store.lock:
            tasks = self.store._rows(
                records + "SELECT * FROM records" + where
                + f" ORDER BY {order} DESC,machine_id,task_id,source LIMIT ? OFFSET ?",
                (*args, limit, offset),
            )
            total = self.store.db.execute(
                records + "SELECT COUNT(*) FROM records" + where, args,
            ).fetchone()[0]
        return {"tasks": tasks, "total": total}

    def save_task_history(self, machine_id, records):
        with self.store.transaction():
            if not self.store._rows("SELECT 1 FROM machines WHERE machine_id=?", (machine_id,)):
                raise KeyError(machine_id)
            self.store.db.execute("DELETE FROM fleet_node_tasks WHERE machine_id=?", (machine_id,))
            self.store.db.executemany(
                "INSERT INTO fleet_node_tasks(machine_id,task_id,project_name,terminal_id,"
                "terminal_name,instruction,agent,status,created_at,result,started_at,completed_at) "
                "VALUES "
                "(:machine_id,:task_id,:project_name,:terminal_id,:terminal_name,:instruction,"
                ":agent,:status,:created_at,:result,:started_at,:completed_at) "
                "ON CONFLICT(machine_id,task_id) DO NOTHING",
                [record.model_dump() | {"machine_id": machine_id} for record in records],
            )

    def console_node_task(self, machine_id, task_id):
        rows = self.store._rows(
            "SELECT t.*,m.name AS machine_name,'node' AS source "
            "FROM fleet_node_tasks t JOIN machines m USING(machine_id) "
            "WHERE t.machine_id=? AND t.task_id=?",
            (machine_id, task_id),
        )
        if not rows:
            raise NotFound("节点任务不存在。")
        return rows[0] | {
            "sent": 1, "finished": rows[0]["status"] in STOPPED, "stopping": 0, "has_screenshot": 0,
        }

    def console_task(self, task_id):
        task = next(iter(self.store._rows(
            "SELECT t.task_id,machine_id,machine_name,project_id,project_name,terminal_id,"
            "terminal_name,agent,instruction,status,source,expires-? AS created_at,"
            "started_at,completed_at,"
            "sent,finished,result,tracking_overdue,notice_revision,s.task_id "
            "IS NOT NULL AS stopping,"
            "i.task_id IS NOT NULL AS has_screenshot,COALESCE(i.image_key,'') AS image_key "
            "FROM fleet_tasks t "
            "LEFT JOIN fleet_stop_requests s USING(task_id) "
            "LEFT JOIN fleet_result_images i USING(task_id) WHERE t.task_id=?",
            (SEND_TIMEOUT, task_id),
        )), None)
        if not task:
            raise NotFound("多机任务不存在。")
        return task

    def console_screenshot(self, task_id):
        rows = self.store._rows("SELECT png FROM fleet_result_images WHERE task_id=?", (task_id,))
        if not rows:
            raise NotFound("任务结果截图不可用。")
        return rows[0]["png"]

    def pending_notice(self, app_id):
        rows = self.store._rows(
            "SELECT task_id,app_id,user_id,chat_id,machine_id,project_id,"
            "machine_name,project_name,status,result,group_scoped,notice_revision,notice_attempts,"
            "(group_scoped=1 AND tracking_overdue=1 AND status IN ('SENDING','RUNNING')) "
            "AS overdue "
            "FROM fleet_tasks WHERE source='feishu' AND app_id=? "
            "AND notice_after<=? AND notice_failed=0 "
            "AND ((status!=notified AND ((group_scoped=0 AND status!='PENDING') "
            "OR (group_scoped=1 AND (finished=1 OR status='WAITING_APPROVAL')))) "
            "OR (overdue AND overdue_notified=0)) "
            "ORDER BY rowid LIMIT 1", (app_id, self.clock()),
        )
        return rows[0] if rows else None

    def owned_task(self, key, task_id):
        rows = self.store._rows(
            "SELECT t.task_id,t.machine_id,t.project_id,t.machine_name,t.project_name,"
            "t.terminal_id,t.group_scoped,t.sent,t.finished,"
            "s.task_id IS NOT NULL AS stopping FROM fleet_tasks t "
            "LEFT JOIN fleet_stop_requests s USING(task_id) "
            "WHERE source='feishu' AND app_id=? AND user_id=? AND chat_id=? "
            "AND substr(t.task_id,1,?)=?",
            (*key, len(task_id), task_id),
        )
        if len(rows) != 1 or not self.feishu_authorized(key, rows[0]):
            raise Conflict("此会话中找不到唯一任务，请检查任务编号。")
        return rows[0]

    def stop_tracking(self, key, task_id):
        with self.store.transaction():
            if not self.feishu_authorized(key):
                raise Conflict("飞书授权或机器人绑定已变化。")
            return self.request_stop(self.owned_task(key, task_id))

    def stop_web(self, task_id):
        with self.store.transaction():
            message = self.request_stop(self.console_task(task_id))
            return {"message": message, "task": self.console_task(task_id)}

    def request_stop(self, task, *, defer_until_online=False):
        if task["finished"]:
            return "此任务的跟踪已结束。"
        if task["stopping"]:
            return "已请求停止跟踪，正在等待执行节点确认。"
        if not task["sent"]:
            self.store.db.execute(
                "UPDATE fleet_tasks SET finished=1,status=?,result=? WHERE task_id=?",
                (Status.CANCELLED, "排队中的任务已撤回。", task["task_id"]),
            )
            return "排队中的任务已撤回。"
        machine_id = task["machine_id"]
        if machine_id != self.store.machine_id and not defer_until_online:
            if not self.online(machine_id):
                raise Conflict("目标节点离线，请在节点上线后重试。")
            if not self.snapshots[machine_id][2]:
                raise Conflict("目标节点需要更新后才能远程停止跟踪。")
        self.store.db.execute("INSERT INTO fleet_stop_requests VALUES(?)", (task["task_id"],))
        return "已请求停止跟踪，正在等待执行节点确认。"

    def pending_image(self, app_id):
        return next(iter(self.store._rows(
            "SELECT i.*,t.user_id,t.chat_id,t.machine_id,t.project_id,"
            "t.project_name,t.machine_name,t.group_scoped "
            "FROM fleet_result_images i JOIN fleet_tasks t USING(task_id) "
            "WHERE t.source='feishu' AND t.group_scoped=0 AND t.app_id=? AND t.notified=t.status "
            "AND i.delivered=0 AND i.next_attempt<=? ORDER BY t.rowid LIMIT 1",
            (app_id, self.clock()),
        )), None)

    def image_uploaded(self, task_id, image_key):
        with self.store.lock:
            self.store.db.execute(
                "UPDATE fleet_result_images SET image_key=? WHERE task_id=?", (image_key, task_id),
            )

    def retry_image(self, image):
        with self.store.lock:
            self.store.db.execute(
                "UPDATE fleet_result_images SET attempts=attempts+1,next_attempt=? WHERE task_id=?",
                (self.clock() + min(300, 2 ** min(image["attempts"] + 1, 8)), image["task_id"]),
            )

    def finish_image(self, task_id):
        with self.store.lock:
            self.store.db.execute(
                "UPDATE fleet_result_images SET delivered=1 WHERE task_id=?", (task_id,),
            )

    def notice_error(self, notice, *, permanent=False, retry_after=0):
        attempts = notice["notice_attempts"] + 1
        delay = max(retry_after, min(300, 2 ** min(attempts, 9)))
        with self.store.lock:
            self.store.db.execute(
                "UPDATE fleet_tasks SET notice_attempts=?,notice_after=?,notice_failed=? "
                "WHERE task_id=? AND notice_revision=?",
                (attempts, self.clock() + delay, permanent or attempts >= 8,
                 notice["task_id"], notice["notice_revision"]),
            )

    def notice_sent(self, notice):
        with self.store.lock:
            if notice["overdue"]:
                self.store.db.execute(
                    "UPDATE fleet_tasks SET overdue_notified=1 WHERE "
                    "task_id=? AND notice_revision=?",
                    (notice["task_id"], notice["notice_revision"]),
                )
            else:
                self.store.db.execute(
                    "UPDATE fleet_tasks SET notified=? WHERE task_id=? AND notice_revision=?",
                    (notice["status"], notice["task_id"], notice["notice_revision"]),
                )
