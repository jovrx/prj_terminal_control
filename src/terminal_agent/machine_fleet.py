"""Gateway routing and the outbound connection for Windows execution nodes."""

import hmac
import logging
import time
import uuid
from asyncio import timeout
from base64 import b64decode, b64encode
from io import BytesIO
from typing import Literal

from fastapi import WebSocket, WebSocketDisconnect
from PIL import Image
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_serializer,
    field_validator,
)
from starlette.concurrency import run_in_threadpool
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .command_catalog import input_kind
from .feishu_chat import FeishuChat
from .fleet_autonomous import FleetAutonomous, RoadmapStep
from .models import STOPPED, Agent, Status, TaskRequest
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
CONTROLS_HEADER = "x-termlooper-task-controls"
ROADMAP_HEADER = "x-termlooper-fleet-roadmap"


class FleetMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Project(FleetMessage):
    project_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=100)


class Terminal(FleetMessage):
    terminal_id: str = Field(min_length=1, max_length=80)
    project_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=160)
    agent: Agent
    ready: bool


class TaskUpdate(FleetMessage):
    task_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: Status | Literal["REJECTED"]
    result: str = Field(default="", max_length=2500)
    screenshot: bytes | None = Field(default=None, max_length=MAX_SCREENSHOT)
    roadmap: list[RoadmapStep] | None = Field(default=None, min_length=1, max_length=MAX_STEPS)

    @field_validator("screenshot", mode="before")
    @classmethod
    def decode_screenshot(cls, value):
        return b64decode(value, validate=True) if isinstance(value, str) else value

    @field_serializer("screenshot", when_used="json-unless-none")
    def encode_screenshot(self, png):
        return b64encode(png).decode("ascii")


class Snapshot(FleetMessage):
    name: str = Field(min_length=1, max_length=100)
    projects: list[Project] = Field(max_length=500)
    terminals: list[Terminal] = Field(max_length=1000)
    tasks: list[TaskUpdate] = Field(max_length=BATCH_SIZE)


class Dispatch(FleetMessage):
    task_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    project_id: str = Field(min_length=1, max_length=80)
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Agent
    instruction: str = Field(min_length=1, max_length=1000)
    expires: float
    stop_tracking: bool = False
    roadmap_mode: Literal["", "read", "plan"] = ""


class DispatchBatch(FleetMessage):
    tasks: list[Dispatch] = Field(max_length=BATCH_SIZE)


class FleetTaskCreate(FleetMessage):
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

    def snapshot(self, updates):
        with self.store.lock:
            projects = [
                Project(project_id=p["project_id"], name=p["name"])
                for p in self.store.list_projects()
                if p["machine_id"] == self.store.machine_id
            ][:500]
            project_ids = {p.project_id for p in projects}
            terminals = [
                Terminal(
                    terminal_id=t["terminal_id"],
                    project_id=t["project_id"],
                    name=(t["display_name"] or t["title"] or t["terminal_id"])[:160],
                    agent=t["agent"],
                    ready=not self.chat.submit_block_reason(t, t["agent"]),
                )
                for t in self.store.list_terminals()
                if t["visible"] and t["project_id"] in project_ids
            ][:1000]
        return Snapshot(
            name=self.store.machine_name, projects=projects, terminals=terminals, tasks=updates,
        )

    def execute(self, job, *, include_screenshot=False):
        try:
            if job.roadmap_mode == "read":
                if job.stop_tracking:
                    return TaskUpdate(task_id=job.task_id, status=Status.CANCELLED)
                return self._read_roadmap(job)
            report = self._execute(job, include_screenshot and not job.roadmap_mode)
            if job.roadmap_mode == "plan" and report.status == Status.COMPLETED:
                return self._read_roadmap(job)
            return report
        except (Conflict, NotFound, ValidationError) as exc:
            result = "任务内容无效。" if isinstance(exc, ValidationError) else str(exc)
            return TaskUpdate(task_id=job.task_id, status="REJECTED", result=result[:2500])

    def _read_roadmap(self, job):
        if job.roadmap_mode == "read" and job.expires <= time.time():
            raise Conflict("读取路线图的请求已超过派发时限。")
        project = self.store.get_project(job.project_id)
        terminal = self.store.get_terminal(job.terminal_id)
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
        with self.manager.lock, self.store.transaction():
            try:
                task = self.store.get_task(job.task_id)
            except NotFound:
                if job.stop_tracking:
                    return TaskUpdate(task_id=job.task_id, status=Status.CANCELLED)
                if job.expires <= time.time():
                    raise Conflict("任务已超过派发时限，请刷新终端后重新提交。") from None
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
                task, _ = self.store.create_task(request, source="fleet")
            if (task["terminal_id"], task["agent"], task["instruction"], task["source"]) != (
                request.terminal_id, request.agent, request.instruction, "fleet",
            ):
                raise Conflict("任务 ID 已被其他任务使用。")
            if job.stop_tracking and task["status"] not in STOPPED:
                task = self.manager.cancel(job.task_id)
            status = task["status"]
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
            if not png:
                result += "\n结果截图暂不可用，请在执行机器上查看。"
        if len(result) > 2500:
            result = "…\n" + result[-2498:]
        return TaskUpdate(task_id=job.task_id, status=status, result=result, screenshot=png)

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
        updates = []
        while not stop.is_set():
            try:
                with connect(
                    config.gateway_url + SOCKET_PATH,
                    additional_headers={
                        "Authorization": f"Bearer {config.node_token}",
                        "X-TermLooper-Node": self.store.machine_id,
                        CONTROLS_HEADER: "1",
                        ROADMAP_HEADER: "1",
                    },
                    open_timeout=5, close_timeout=2, max_size=MAX_FRAME,
                ) as socket:
                    controls = socket.response.headers.get(CONTROLS_HEADER) == "1"
                    roadmap = socket.response.headers.get(ROADMAP_HEADER) == "1"
                    while not stop.is_set():
                        reports = [
                            report.model_copy(update={
                                "screenshot": report.screenshot if controls else None,
                                "roadmap": report.roadmap if roadmap else None,
                            })
                            for report in updates
                        ]
                        socket.send(self.snapshot(reports).model_dump_json(exclude_defaults=True))
                        batch = DispatchBatch.model_validate_json(socket.recv(timeout=10))
                        updates = self.reports(batch, include_screenshot=controls)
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
        self.snapshots = {}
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
                        "source": "TEXT NOT NULL DEFAULT 'feishu'",
                        "terminal_name": "TEXT NOT NULL DEFAULT ''",
                        "roadmap_mode": "TEXT NOT NULL DEFAULT ''",
                    }),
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

    def exchange(self, machine_id, snapshot, *, task_controls=False, roadmap=False):
        with self.store.transaction():
            if machine_id != self.store.machine_id:
                self.snapshots[machine_id] = (
                    time.monotonic(), snapshot.model_copy(update={"tasks": []}),
                    task_controls, roadmap,
                )
                self.store.register_machine(machine_id, snapshot.name)
            self.update_tasks(machine_id, snapshot.tasks)
            self.expire()
            self.autonomous.reconcile(machine_id)
            rows = self.store._rows(
                "SELECT t.task_id,project_id,terminal_id,agent,instruction,expires,roadmap_mode,"
                "s.task_id IS NOT NULL AS stop_tracking FROM fleet_tasks t "
                "LEFT JOIN fleet_stop_requests s USING(task_id) "
                "WHERE machine_id=? AND finished=0 AND (? OR s.task_id IS NULL) "
                "AND (? OR roadmap_mode='') "
                "ORDER BY stop_tracking DESC,sent DESC,t.rowid LIMIT ?",
                (machine_id, task_controls, roadmap, BATCH_SIZE),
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
            self.store.db.execute(
                "UPDATE fleet_tasks AS t SET finished=1,status='REJECTED',result=? "
                "WHERE source IN ('feishu','fleet_autonomous') AND sent=0 AND finished=0 AND ("
                "NOT EXISTS (SELECT 1 FROM feishu_bindings b WHERE b.app_id=t.app_id "
                "AND b.user_id=t.user_id AND b.chat_id=t.chat_id) "
                "OR EXISTS (SELECT 1 FROM feishu_project_targets p WHERE p.app_id=t.app_id) "
                "OR EXISTS (SELECT 1 FROM feishu_terminal_targets w WHERE w.app_id=t.app_id))",
                ("飞书授权或机器人绑定已变化。",),
            )

    def local_tick(self):
        snapshot = self.node.snapshot([])
        machine_id = self.store.machine_id
        batch = self.exchange(machine_id, snapshot, task_controls=True, roadmap=True)
        self.update_tasks(
            machine_id, [self.node.execute(job, include_screenshot=True) for job in batch.tasks],
        )

    def update_tasks(self, machine_id, reports):
        if not reports:
            return
        with self.store.transaction():
            for report in reports:
                finished = report.status in STOPPED or report.status == "REJECTED"
                changed = self.store.db.execute(
                    "UPDATE fleet_tasks SET status=?,result=?,finished=? "
                    "WHERE task_id=? AND machine_id=? AND sent=1 AND finished=0",
                    (report.status, report.result, finished, report.task_id, machine_id),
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
            headers = [(CONTROLS_HEADER.encode(), b"1")] if task_controls else []
            if roadmap:
                headers.append((ROADMAP_HEADER.encode(), b"1"))
            await websocket.accept(headers=headers)
            while True:
                async with timeout(HEARTBEAT_TIMEOUT):
                    frame = await websocket.receive_text()
                if len(frame) > MAX_FRAME:
                    await websocket.close(code=1009)
                    return
                snapshot = Snapshot.model_validate_json(frame)
                batch = await run_in_threadpool(
                    self.exchange, machine_id, snapshot, task_controls=task_controls,
                    roadmap=roadmap,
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

    def select(self, key, machine_id, project_id, terminal_id, agent):
        name, project, terminal = self.target(machine_id, project_id, terminal_id)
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

    def queue(self, key, message_id, instruction):
        with self.store.transaction():
            existing = self.store._rows(
                "SELECT task_id FROM fleet_tasks WHERE app_id=? AND message_id=?",
                (key[0], message_id),
            )
            if existing:
                return existing[0]["task_id"], False
            selection = self.selection(key)
            if not selection:
                raise Conflict("请先发送「多机项目」并选择终端。")
            task_id = self.enqueue("feishu", key, message_id, instruction, selection)
        return task_id, True

    def queue_web(self, body):
        target = body.model_dump(exclude={"request_id", "instruction"})
        message_id = body.request_id.hex
        with self.store.transaction():
            rows = self.store._rows(
                "SELECT task_id,machine_id,project_id,terminal_id,agent,instruction "
                "FROM fleet_tasks WHERE source='web' AND app_id='' AND message_id=?", (message_id,),
            )
            if rows:
                existing = rows[0]
                task_id = existing.pop("task_id")
                if existing != (target | {"instruction": body.instruction}):
                    raise Conflict("此提交编号已用于不同任务。")
                return self.console_task(task_id)
            task_id = self.enqueue("web", ("", "", ""), message_id, body.instruction, target)
            return self.console_task(task_id)

    def enqueue(self, source, key, message_id, instruction, selection, *, roadmap_mode=""):
        machine_id, project_id = selection["machine_id"], selection["project_id"]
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
            "source,terminal_name,roadmap_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task.task_id, *key, message_id, machine_id, project_id, project.name, name,
                terminal.terminal_id, terminal.agent, task.instruction,
                self.clock() + SEND_TIMEOUT, source, terminal.name, roadmap_mode,
            ),
        )
        return task.task_id

    def console_tasks(self, machine_id, limit, offset):
        where, args = (" WHERE machine_id=?", (machine_id,)) if machine_id else ("", ())
        with self.store.lock:
            tasks = self.store._rows(
                "SELECT task_id,machine_id,machine_name,project_name,terminal_name,agent,"
                "instruction,status,source,expires-? AS created_at FROM fleet_tasks"
                + where + " ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (SEND_TIMEOUT, *args, limit, offset),
            )
            total = self.store.db.execute(
                "SELECT COUNT(*) FROM fleet_tasks" + where, args,
            ).fetchone()[0]
        return {"tasks": tasks, "total": total}

    def console_task(self, task_id):
        task = next(iter(self.store._rows(
            "SELECT t.task_id,machine_id,machine_name,project_id,project_name,terminal_id,"
            "terminal_name,agent,instruction,status,source,expires-? AS created_at,"
            "sent,finished,result,s.task_id IS NOT NULL AS stopping,"
            "i.task_id IS NOT NULL AS has_screenshot FROM fleet_tasks t "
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
            "SELECT task_id,app_id,user_id,chat_id,machine_name,project_name,status,result "
            "FROM fleet_tasks WHERE source='feishu' AND app_id=? "
            "AND status!='PENDING' AND status!=notified "
            "ORDER BY rowid LIMIT 1", (app_id,),
        )
        return rows[0] if rows else None

    def owned_task(self, key, task_id):
        rows = self.store._rows(
            "SELECT t.task_id,t.machine_id,t.machine_name,t.project_name,t.sent,t.finished,"
            "s.task_id IS NOT NULL AS stopping FROM fleet_tasks t "
            "LEFT JOIN fleet_stop_requests s USING(task_id) "
            "WHERE source='feishu' AND app_id=? AND user_id=? AND chat_id=? "
            "AND substr(t.task_id,1,?)=?",
            (*key, len(task_id), task_id),
        )
        if len(rows) != 1:
            raise Conflict("此会话中找不到唯一任务，请检查任务编号。")
        return rows[0]

    def stop_tracking(self, key, task_id):
        with self.store.transaction():
            if (
                not self.store.feishu_bound(*key)
                or self.store.feishu_project(key[0]) or self.store.feishu_terminal(key[0])
            ):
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
            "SELECT i.*,t.user_id,t.chat_id,t.project_name,t.machine_name "
            "FROM fleet_result_images i JOIN fleet_tasks t USING(task_id) "
            "WHERE t.source='feishu' AND t.app_id=? AND t.notified=t.status "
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

    def notice_sent(self, notice):
        with self.store.lock:
            self.store.db.execute(
                "UPDATE fleet_tasks SET notified=? WHERE task_id=?",
                (notice["status"], notice["task_id"]),
            )
