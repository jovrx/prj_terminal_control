import hmac
import logging
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from starlette.background import BackgroundTask

from . import delivery, desktop, integration_batch, placement, roles, team, workbench
from .appearance import Appearance, public_appearance
from .channel_api import channel_router
from .channel_runtime import ChannelService
from .config import Settings
from .console import SettingsPatch, apply_overrides, public_settings, tray_counts, update_settings
from .development_cleanup import cleanup
from .development_history import project_merges
from .diagnostics import runtime_summary
from .feishu import EventError
from .feishu_groups import ChatId, ProjectGroupInput
from .feishu_runtime import FeishuFleet
from .feishu_settings import FeishuBotPatch, FeishuPatch, FeishuSharedPatch, restore_feishu
from .feishu_ws import FeishuWebsocket
from .hook_registration import ConfirmRegistration, RegistrationRequest
from .hook_store import HookEvent
from .machine_fleet import SOCKET_PATH, ExecutionNode, FleetGateway, FleetTaskCreate
from .models import Status
from .projects import (
    ProjectPatch,
    ProjectRequest,
    TerminalLaunchRequest,
    TerminalProjectRequest,
    normalize_directory,
)
from .roadmap import RoadmapError, read_roadmap
from .roadmap_draft import DraftStep
from .scheduler import run_worker
from .service import Manager
from .storage import Conflict, NotFound, Store
from .storage_maintenance import backup, prune_screenshots, run_retention, screenshot_preview, usage
from .text_normalizer import present_result_text
from .windows import WindowsBackend

log = logging.getLogger(__name__)


class CleanupItem(BaseModel):
    branch: str = Field(min_length=1)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class CleanupRequest(BaseModel):
    items: list[CleanupItem] = Field(min_length=1)


class ReleaseRequest(BaseModel):
    confirmed_idle: Literal[True]
    reason: str = Field(min_length=1, max_length=500)


class ScreenshotPruneRequest(BaseModel):
    cutoff: AwareDatetime


class TaskPoolCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    instruction: str = Field(min_length=1, max_length=1000)
    project_id: str | None = Field(default=None, min_length=1, max_length=80)


class TaskPoolPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    instruction: str | None = Field(default=None, min_length=1, max_length=1000)
    project_id: str | None = Field(default=None, max_length=80)


class AutonomousStepCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    instruction: str = Field(min_length=1, max_length=850)


class DispatchWindow(BaseModel):
    scheduled_at: AwareDatetime | None = None
    max_run_minutes: int | None = Field(default=None, ge=1, le=10080)

    def window(self):
        return {
            "scheduled_at": self.scheduled_at.timestamp() if self.scheduled_at else None,
            "max_run_minutes": self.max_run_minutes,
        }


class AutonomousRunCreate(DispatchWindow):
    role: roles.RoleRef | None = None
    dependency_gate: Literal["pass", "commit", "included"] = "pass"
    depends_on: list[str] = Field(default_factory=list, max_length=20)
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Literal["codex", "claude", "deepseek"]
    steps: list[AutonomousStepCreate] = Field(min_length=1, max_length=100)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)


class RoadmapPlanCreate(BaseModel):
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Literal["codex", "claude", "deepseek"]
    version_count: int = Field(default=10, ge=1, le=100)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)


class RoadmapDraftCreate(RoadmapPlanCreate):
    requirement: str = Field(min_length=1, max_length=500)


class RoadmapDraftConfirm(DispatchWindow):
    steps: list[DraftStep] = Field(min_length=1, max_length=100)
    depends_on: list[str] = Field(default_factory=list, max_length=20)


class RoadmapRunCreate(DispatchWindow):
    terminal_id: str = Field(min_length=1, max_length=80)
    agent: Literal["codex", "claude", "deepseek"]
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)


class MachineRegistration(BaseModel):
    machine_id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(min_length=1, max_length=100)
    endpoint: str = Field(default="", max_length=2048)
    role: Literal["gateway", "node"] = "node"


def create_app(settings: Settings, *, store=None, manager=None, background=True):
    owns_store = store is None
    store = store or Store(
        settings.database_path,
        machine_id=settings.machine_id,
        machine_name=settings.machine_name,
    )
    apply_overrides(settings, store.get_runtime_settings())
    restore_feishu(settings, store)
    store.scope_legacy_feishu_events(settings.feishu.app_id)
    manager = manager or Manager(
        settings, store, WindowsBackend(settings.uia_timeout_seconds, settings.paste_settle_seconds)
    )
    node = ExecutionNode(manager)
    gateway = (
        FleetGateway(store, node, settings.fleet.node_tokens)
        if settings.fleet.role == "gateway" else None
    )
    if settings.fleet.role != "standalone":
        store.register_machine(store.machine_id, store.machine_name, role=settings.fleet.role)
    project_gateway = gateway or FleetGateway(store, node, {})
    fleet = FeishuFleet(
        settings, store, manager, FeishuWebsocket, gateway=gateway, project_gateway=project_gateway,
    )
    notifier = fleet.get("default").notifier
    channels = ChannelService(store, manager)

    def flush_notifications():
        fleet.dispatch_notifications()

    stop = threading.Event()
    workers = []

    @asynccontextmanager
    async def lifespan(_app):
        from pathlib import Path

        from .instance import InstanceLock

        instance_lock = (
            InstanceLock(Path(settings.database_path).absolute()) if background else None
        )
        if instance_lock:
            instance_lock.__enter__()
        store.recover()
        manager.acceptance.shutdown.clear()
        manager.acceptance.recover()
        if background:
            operations = [
                (manager.tick, lambda: settings.poll_seconds),
                (manager.acceptance.tick, lambda: 0.5),
                (manager.refresh_terminal_names, lambda: settings.poll_seconds),
                (flush_notifications, lambda: 1),
                (fleet.tick, lambda: 0.5),
                (channels.tick, lambda: 1),
            ]
            if settings.screenshot_retention_days is not None:
                operations.append((lambda: run_retention(store, settings), lambda: 86400))
            operations.append((project_gateway.local_tick, lambda: 2))
            for operation, interval in operations:
                thread = threading.Thread(
                    target=run_worker, args=(operation, interval, stop), daemon=True
                )
                thread.start()
                workers.append(thread)
            if settings.fleet.role == "node":
                thread = threading.Thread(target=node.run, args=(settings.fleet, stop), daemon=True)
                thread.start()
                workers.append(thread)
        try:
            yield
        finally:
            stop.set()
            manager.acceptance.shutdown.set()
            # Wait without closing SQLite or HTTP resources underneath an in-flight operation.
            import asyncio

            for thread in workers:
                await asyncio.to_thread(thread.join)
            await asyncio.to_thread(fleet.close)
            await asyncio.to_thread(channels.close)
            if owns_store:
                store.close()
            if instance_lock:
                instance_lock.__exit__()

    app = FastAPI(title="TermLooper", version="0.6.4", lifespan=lifespan)
    app.state.manager, app.state.store = manager, store
    app.state.notifier = notifier
    app.state.feishu_fleet = fleet
    app.state.channels = channels
    app.state.machine_gateway = gateway
    if gateway:
        app.add_api_websocket_route(SOCKET_PATH, gateway.websocket)
    bearer = HTTPBearer(auto_error=False)

    def authorize(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        if not settings.api_token:
            raise HTTPException(503, "Set TERMINAL_AGENT_API_TOKEN to enable management API")
        if not credentials or not hmac.compare_digest(
            credentials.credentials.encode(), settings.api_token.encode()
        ):
            raise HTTPException(
                401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.exception_handler(Conflict)
    async def conflict(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(NotFound)
    async def missing(_request, exc):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(EventError)
    async def invalid_event(_request, exc):
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    @app.get("/health")
    def health():
        return {"status": "ok"}

    protected = [Depends(authorize)]
    backup_lock = threading.Lock()
    app.include_router(team.router(manager, protected))
    app.include_router(roles.router(store, protected))
    app.include_router(integration_batch.router(manager, protected))
    app.include_router(channel_router(channels, protected))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, exc):
        # Secret fields and unknown inputs must never be echoed in validation errors.
        errors = [{key: entry[key] for key in ("type", "loc", "msg")} for entry in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.get("/api/settings", dependencies=protected)
    def get_settings():
        return public_settings(settings) | {
            "appearance": public_appearance(store), "desktop": desktop.status(),
        }

    @app.patch("/api/settings/desktop", dependencies=protected)
    def desktop_options(options: desktop.DesktopOptions):
        return desktop.configure(options)

    @app.get("/api/appearance")
    def get_appearance():
        return JSONResponse(public_appearance(store), headers={"Cache-Control": "no-store"})

    @app.patch("/api/appearance", dependencies=protected)
    def patch_appearance(body: Appearance):
        with manager.lock:
            store.save_runtime_settings(
                store.get_runtime_settings() | {"appearance": body.model_dump()}
            )
        return body.model_dump()

    @app.patch("/api/settings", dependencies=protected)
    def patch_settings(body: SettingsPatch):
        return update_settings(settings, manager, store, body)

    @app.get("/api/settings/sampling", dependencies=protected)
    def sampling():
        return manager.sampling.snapshot()

    @app.get("/api/settings/storage", dependencies=protected)
    def storage_usage():
        return usage(store.path)

    @app.get("/api/settings/storage/screenshots", dependencies=protected)
    def preview_screenshots(retention_days: Annotated[int, Query(ge=1, le=3650)]):
        return screenshot_preview(store.path, retention_days)

    @app.post("/api/settings/storage/screenshots", dependencies=protected)
    def cleanup_screenshots(body: ScreenshotPruneRequest):
        return prune_screenshots(store, body.cutoff)

    @app.post("/api/settings/storage/backup", dependencies=protected)
    def storage_backup():
        if not backup_lock.acquire(blocking=False):
            raise Conflict("数据库备份正在生成，请稍后重试。")
        directory = None
        try:
            directory = TemporaryDirectory(prefix="termlooper-backup-")
            destination = Path(directory.name) / "backup.db"
            backup(store.path, destination)
            filename = f"termlooper-{datetime.now(UTC):%Y%m%d-%H%M%S}-utc.db"
            return FileResponse(
                destination,
                filename=filename,
                media_type="application/vnd.sqlite3",
                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
                background=BackgroundTask(directory.cleanup),
            )
        except (OSError, sqlite3.Error) as exc:
            if directory is not None:
                directory.cleanup()
            log.warning("SQLite backup failed: %s", type(exc).__name__)
            raise HTTPException(500, "无法生成或校验数据库备份。") from exc
        finally:
            backup_lock.release()

    @app.patch("/api/settings/feishu", dependencies=protected)
    def patch_feishu(body: FeishuPatch):
        fleet.change(bot_id="default", patch=body)
        return public_settings(settings)

    @app.post("/api/settings/feishu/bots", status_code=201, dependencies=protected)
    def create_feishu_bot(body: FeishuBotPatch):
        fleet.change(patch=body, create=True)
        return public_settings(settings)

    @app.patch("/api/settings/feishu/bots/{bot_id}", dependencies=protected)
    def patch_feishu_bot(bot_id: str, body: FeishuBotPatch):
        fleet.change(bot_id=bot_id, patch=body)
        return public_settings(settings)

    @app.delete("/api/settings/feishu/bots/{bot_id}", dependencies=protected)
    def delete_feishu_bot(bot_id: str):
        fleet.change(bot_id=bot_id, delete=True)
        return public_settings(settings)

    @app.get("/api/settings/feishu/bots/{bot_id}/project-groups", dependencies=protected)
    def list_feishu_project_groups(bot_id: str):
        return fleet.project_groups(bot_id)

    @app.put(
        "/api/settings/feishu/bots/{bot_id}/project-groups/{chat_id}", dependencies=protected,
    )
    def set_feishu_project_group(bot_id: str, chat_id: ChatId, body: ProjectGroupInput):
        fleet.set_project_group(bot_id, chat_id, body)
        return {"chat_id": chat_id}

    @app.delete(
        "/api/settings/feishu/bots/{bot_id}/project-groups/{chat_id}", dependencies=protected,
    )
    def remove_feishu_project_group(bot_id: str, chat_id: ChatId):
        fleet.remove_project_group(bot_id, chat_id)
        return {"removed": True}

    @app.patch("/api/settings/feishu/shared", dependencies=protected)
    def patch_feishu_shared(body: FeishuSharedPatch):
        fleet.change(patch=body, shared=True)
        return public_settings(settings)

    @app.post("/api/settings/feishu/bots/{bot_id}/pairing", dependencies=protected)
    def issue_bot_pairing(bot_id: str):
        code = fleet.pairing(bot_id)
        return JSONResponse({"command": f"绑定 {code}"}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/settings/feishu/bots/{bot_id}/pairing", dependencies=protected)
    def revoke_bot_pairing(bot_id: str):
        fleet.pairing(bot_id, revoke=True)
        return public_settings(settings)

    @app.post("/api/settings/feishu/pairing", dependencies=protected)
    def issue_feishu_pairing():
        return issue_bot_pairing("default")

    @app.delete("/api/settings/feishu/pairing", dependencies=protected)
    def revoke_feishu_pairing():
        fleet.pairing("default", revoke=True)
        return {"revoked": True}

    @app.get("/api/diagnostics/runtime", dependencies=protected)
    def runtime_diagnostics():
        return runtime_summary(manager, project_gateway)

    @app.get("/api/status", dependencies=protected)
    def status(tray: bool = False):
        connections = fleet.status()
        result = {
            "appearance": public_appearance(store),
            "machine": store.get_machine(store.machine_id),
            "machines": machines(),
            "fleet_gateway": gateway is not None,
            "last_tick_at": manager.last_tick_at,
            "last_error": manager.last_error,
            "notifications_configured": notifier.configured,
            "notifications": store.notification_stats(),
            "feishu_connection": {
                key: connections[0][key]
                for key in (
                    "state",
                    "last_event",
                    "paired_count",
                    "reply_failed",
                    "route",
                    "network_failure",
                )
                if key in connections[0]
            },
            "feishu_connections": connections,
            "channels": channels.status(),
        }
        if tray:
            result["tray"] = tray_counts(store, manager.settings.minimum_confidence)
        return result

    @app.get("/api/terminals", dependencies=protected)
    def terminals(include_closed: bool = False):
        return store.list_terminals(include_closed)

    @app.get("/api/workbench", dependencies=protected)
    def workbench_summary():
        return workbench.snapshot(store, gateway)

    @app.get("/api/projects", dependencies=protected)
    def projects():
        return store.list_projects()

    @app.get("/api/machines", dependencies=protected)
    def machines():
        return gateway.machines() if gateway else store.list_machines()

    if gateway:
        @app.get("/api/fleet/machines", dependencies=protected)
        def fleet_machines():
            return gateway.console_inventory()

        @app.get("/api/fleet/tasks", dependencies=protected)
        def fleet_tasks(
            machine_id: Annotated[str | None, Query(max_length=80)] = None,
            limit: Annotated[int, Query(ge=1, le=100)] = 30,
            offset: Annotated[int, Query(ge=0)] = 0,
            status: Status | Literal["PENDING", "REJECTED"] | None = None,
            from_time: Annotated[float | None, Query(ge=0, le=253402300799)] = None,
            to_time: Annotated[float | None, Query(ge=0, le=253402300799)] = None,
        ):
            time_range = None
            if from_time is not None or to_time is not None:
                if from_time is None or to_time is None or from_time >= to_time:
                    raise HTTPException(422, "请选择有效的任务时间范围。")
                time_range = (from_time, to_time)
            return gateway.console_tasks(
                machine_id, limit, offset, status=status, time_range=time_range,
            )

        @app.post("/api/fleet/recommendations", dependencies=protected)
        def recommend_placement(body: placement.Preferences):
            return placement.recommend(gateway, body)

        @app.post("/api/fleet/tasks", status_code=201, dependencies=protected)
        def create_fleet_task(body: FleetTaskCreate):
            return gateway.queue_web(body)

        @app.get("/api/fleet/tasks/{task_id}", dependencies=protected)
        def fleet_task(task_id: str):
            return gateway.console_task(task_id)

        @app.get("/api/fleet/nodes/{machine_id}/tasks/{task_id}", dependencies=protected)
        def fleet_node_task(machine_id: str, task_id: str):
            return gateway.console_node_task(machine_id, task_id)

        @app.post("/api/fleet/tasks/{task_id}/stop-tracking", dependencies=protected)
        def stop_fleet_task(task_id: str):
            return gateway.stop_web(task_id)

        @app.get("/api/fleet/tasks/{task_id}/screenshot", dependencies=protected)
        def fleet_screenshot(task_id: str):
            return Response(
                gateway.console_screenshot(task_id),
                media_type="image/png",
                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
            )

    @app.post("/api/machines", status_code=201, dependencies=protected)
    def register_machine(body: MachineRegistration):
        return store.register_machine(
            body.machine_id, body.name, endpoint=body.endpoint, role=body.role
        )

    @app.post("/api/machines/{machine_id}/heartbeat", dependencies=protected)
    def machine_heartbeat(machine_id: str):
        return store.touch_machine(machine_id)

    @app.get("/api/projects/{project_id}/roadmap", dependencies=protected)
    def project_roadmap(project_id: str):
        project = store.get_project(project_id)
        try:
            return read_roadmap(project["directory"])
        except RoadmapError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/projects/{project_id}/roadmap/plan", status_code=201, dependencies=protected)
    def plan_project_roadmap(project_id: str, body: RoadmapPlanCreate):
        try:
            with manager.lock:
                return manager.roadmap.create(
                    project_id,
                    body.terminal_id,
                    body.agent,
                    body.version_count,
                    body.timeout_seconds,
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/projects/{project_id}/roadmap/draft", dependencies=protected)
    def pending_roadmap_draft(project_id: str):
        with store.lock:
            store.get_project(project_id)
            return manager.roadmap.pending_draft(project_id)

    @app.post("/api/projects/{project_id}/roadmap/draft", status_code=201, dependencies=protected)
    def draft_project_roadmap(project_id: str, body: RoadmapDraftCreate):
        try:
            with manager.lock:
                return manager.roadmap.create(project_id, **body.model_dump())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/roadmap-plans/{plan_id}/confirm", status_code=201, dependencies=protected)
    def confirm_roadmap_draft(plan_id: str, body: RoadmapDraftConfirm):
        try:
            with manager.lock:
                return manager.roadmap.confirm(
                    plan_id, body.steps, depends_on=body.depends_on, **body.window(),
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/roadmap-plans/{plan_id}/discard", dependencies=protected)
    def discard_roadmap_draft(plan_id: str):
        with manager.lock:
            return manager.roadmap.discard(plan_id)

    @app.get("/api/roadmap-plans/{plan_id}", dependencies=protected)
    def roadmap_plan(plan_id: str):
        return manager.roadmap.detail(plan_id)

    @app.post(
        "/api/projects/{project_id}/autonomous-runs/from-roadmap",
        status_code=201,
        dependencies=protected,
    )
    def create_autonomous_run_from_roadmap(project_id: str, body: RoadmapRunCreate):
        project = store.get_project(project_id)
        try:
            roadmap = read_roadmap(project["directory"])
        except RoadmapError as exc:
            raise HTTPException(422, str(exc)) from exc
        try:
            with manager.lock:
                return manager.autonomous.create(
                    project_id,
                    body.terminal_id,
                    body.agent,
                    roadmap["steps"],
                    body.timeout_seconds,
                    **body.window(),
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/projects/{project_id}/autonomous-runs", dependencies=protected)
    def autonomous_runs(project_id: str):
        store.get_project(project_id)
        return manager.autonomous.list(project_id)

    @app.post("/api/projects/{project_id}/autonomous-runs", status_code=201, dependencies=protected)
    def create_autonomous_run(project_id: str, body: AutonomousRunCreate):
        try:
            with manager.lock, store.transaction():
                prefix = roles.prefix(store, body.role)
                steps = []
                for step in body.steps:
                    if not step.instruction.strip():
                        raise ValueError("版本需求不能为空。")
                    steps.append({"title": step.title, "instruction": prefix + step.instruction})
                return manager.autonomous.create(
                    project_id,
                    body.terminal_id,
                    body.agent,
                    steps,
                    body.timeout_seconds,
                    depends_on=body.depends_on,
                    dependency_gate=body.dependency_gate,
                    **body.window(),
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/autonomous-runs/{run_id}", dependencies=protected)
    def autonomous_run(run_id: str):
        return manager.autonomous.detail(run_id)

    @app.get("/api/autonomous-runs/{run_id}/delivery", dependencies=protected)
    def delivery_report(run_id: str):
        return delivery.report(manager, run_id)

    @app.get("/api/autonomous-runs/{run_id}/delivery/{task_id}/diff", dependencies=protected)
    def delivery_diff(run_id: str, task_id: str):
        return delivery.patch(store, run_id, task_id)

    @app.post("/api/autonomous-runs/{run_id}/pause", dependencies=protected)
    def pause_autonomous_run(run_id: str):
        with manager.lock:
            return manager.autonomous.pause(run_id)

    @app.post("/api/autonomous-runs/{run_id}/resume", dependencies=protected)
    def resume_autonomous_run(run_id: str):
        with manager.lock:
            return manager.autonomous.resume(run_id)

    @app.post("/api/autonomous-runs/{run_id}/cancel", dependencies=protected)
    def cancel_autonomous_run(run_id: str):
        with manager.lock:
            return manager.autonomous.cancel(run_id)

    @app.get("/api/projects/{project_id}/development/merges", dependencies=protected)
    def development_merges(project_id: str):
        store.get_project(project_id)
        return project_merges(store, project_id)

    @app.get("/api/projects/{project_id}/development/merges/{entry_id}", dependencies=protected)
    def development_merge(project_id: str, entry_id: str):
        entry = project_merges(store, project_id, entry_id)
        if entry is None:
            raise NotFound("合并申请或操作不存在")
        return entry

    @app.get("/api/projects/{project_id}/development/cleanup", dependencies=protected)
    def development_cleanup_preview(project_id: str):
        with manager.launch_lock:
            project = store.get_project(project_id)
            manager.refresh()
            return cleanup(manager.development, project)

    @app.post("/api/projects/{project_id}/development/cleanup", dependencies=protected)
    def development_cleanup_apply(project_id: str, body: CleanupRequest):
        with manager.launch_lock:
            project = store.get_project(project_id)
            manager.refresh()
            return cleanup(
                manager.development, project, {item.branch: item.revision for item in body.items}
            )

    @app.post("/api/terminals/project-suggestions", dependencies=protected)
    def detect_project_suggestions():
        from .project_suggestions import detect

        return detect(manager)

    @app.post("/api/terminals/{terminal_id}/project-suggestion", dependencies=protected)
    def confirm_project_suggestion(terminal_id: str, body: TerminalProjectRequest):
        from .project_suggestions import confirm

        if not body.project_id:
            raise HTTPException(422, "请选择建议的项目")
        return confirm(manager, terminal_id, body.project_id)

    @app.get("/api/agents", dependencies=protected)
    def installed_agents():
        from .agent_discovery import discover_agents

        return discover_agents(settings)

    @app.get("/api/agent-hooks/history", dependencies=protected)
    def hook_history(
        terminal_id: str | None = None,
        project_id: str | None = None,
        exclude_resumed: bool = False,
        before: Annotated[int | None, Query(ge=1)] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ):
        return manager.hooks.history(
            terminal_id=terminal_id,
            project_id=project_id,
            before=before,
            limit=limit,
            exclude_resumed=exclude_resumed,
        )

    @app.post("/api/projects/{project_id}/hooks", dependencies=protected)
    def install_project_hooks(project_id: str):
        from .project_hooks import install_hooks

        with manager.lock:
            return install_hooks(store.get_project(project_id), settings)

    @app.get("/api/projects/{project_id}/status", dependencies=protected)
    def project_status(project_id: str):
        return manager.hooks.project_status(project_id)

    def hook_authorize(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        if not credentials or not manager.hooks.authenticated(credentials.credentials):
            raise HTTPException(401, "Project Hook session required")
        return credentials.credentials

    @app.post("/api/agent-hooks/register")
    async def register_hook(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 8192:
                raise HTTPException(413, "Hook registration payload too large")
        try:
            registration = RegistrationRequest.model_validate_json(body)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        from starlette.concurrency import run_in_threadpool

        def register():
            if not credentials or not manager.hooks.registrations.authorized(
                registration.project_id, credentials.credentials
            ):
                raise HTTPException(401, "Project Hook registration credential required")
            return manager.hooks.registrations.register(registration)

        return await run_in_threadpool(register)

    @app.get("/api/agent-hooks/registrations", dependencies=protected)
    def hook_registrations():
        return manager.hooks.registrations.list()

    @app.post("/api/agent-hooks/registrations/{registration_id}/confirm", dependencies=protected)
    def confirm_hook_registration(registration_id: str, body: ConfirmRegistration):
        return manager.hooks.registrations.confirm(registration_id, body.terminal_id)

    @app.delete("/api/agent-hooks/registrations/{registration_id}", dependencies=protected)
    def revoke_hook_registration(registration_id: str):
        return manager.hooks.registrations.revoke(registration_id)

    @app.post("/api/agent-hooks/events")
    async def agent_hook_event(request: Request, token: Annotated[str, Depends(hook_authorize)]):
        # Never acquire manager.lock: a synchronous CLI Hook may run during dispatch/UIA capture.
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 16384:
                raise HTTPException(413, "Project Hook payload too large")
        try:
            event = HookEvent.model_validate_json(body)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(manager.hooks.receive, token, event)

    def project_directory(value, *, require_exists=True):
        try:
            return normalize_directory(value, require_exists=require_exists)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/projects", status_code=201, dependencies=protected)
    def create_project(body: ProjectRequest):
        machine_id = body.machine_id or settings.machine_id
        store.get_machine(machine_id)
        directory, key = project_directory(
            body.directory, require_exists=machine_id == settings.machine_id
        )
        return store.create_project(
            body.name or Path(directory).name or directory,
            directory,
            key,
            body.sort_order,
            machine_id,
        )

    @app.patch("/api/projects/{project_id}", dependencies=protected)
    def update_project(project_id: str, body: ProjectPatch):
        changes = body.model_dump(exclude_unset=True)
        if "directory" in changes:
            machine_id = changes.get("machine_id") or store.get_project(project_id)["machine_id"]
            changes["directory"], changes["directory_key"] = project_directory(
                body.directory, require_exists=machine_id == settings.machine_id
            )
        if "machine_id" in changes:
            store.get_machine(changes["machine_id"])
        if changes.get("name") == "":
            raise HTTPException(422, "项目名称不能为空")
        with manager.lock:
            return store.update_project(project_id, changes)

    @app.delete("/api/projects/{project_id}", dependencies=protected)
    def delete_project(project_id: str):
        with manager.lock:
            return store.delete_project(project_id)

    @app.patch("/api/terminals/{terminal_id}/project", dependencies=protected)
    def assign_terminal(terminal_id: str, body: TerminalProjectRequest):
        with manager.lock:
            return store.assign_project(terminal_id, body.project_id)

    @app.post("/api/projects/{project_id}/terminals", status_code=202, dependencies=protected)
    def create_terminal(project_id: str, body: TerminalLaunchRequest):
        try:
            return manager.create_terminal(
                project_id, body.request_id, body.display_name, agent=body.agent
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/terminal-launches", dependencies=protected)
    def terminal_launches():
        return store.list_launches()

    @app.get("/api/terminal-launches/{request_id}", dependencies=protected)
    def terminal_launch(request_id: str):
        return store.get_launch(request_id)

    @app.post("/api/terminals/refresh", dependencies=protected)
    def refresh():
        return manager.rescan()

    @app.get("/api/tasks", dependencies=protected)
    def tasks(
        status: Status | None = None,
        terminal_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ):
        return store.list_tasks(status=status, terminal_id=terminal_id, limit=limit)

    @app.get("/api/task-pool", dependencies=protected)
    def task_pool(terminal_id: str | None = None):
        return store.list_task_pool(terminal_id=terminal_id)

    @app.post("/api/task-pool", status_code=201, dependencies=protected)
    def create_task_pool(body: TaskPoolCreate):
        try:
            with manager.lock:
                return store.create_task_pool(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.patch("/api/task-pool/{pool_id}", dependencies=protected)
    def update_task_pool(pool_id: str, body: TaskPoolPatch):
        try:
            with manager.lock:
                changes = body.model_dump(exclude_unset=True)
                return store.update_task_pool(pool_id, changes)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/task-pool/{pool_id}", dependencies=protected)
    def delete_task_pool(pool_id: str):
        with manager.lock:
            return store.delete_task_pool(pool_id)

    @app.post("/api/tasks", status_code=201, dependencies=protected)
    def create_task(task: roles.WebTask):
        try:
            return roles.submit(store, task)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/tasks/{task_id}", dependencies=protected)
    def task(task_id: str, response: Response):
        detail = store.get_task(task_id)
        response.headers["Cache-Control"] = "private, no-store"
        saved = store.task_result_text(detail)
        detail["result_text"] = saved
        if saved is not None:
            display = present_result_text(saved["text"], truncated=saved["truncated"])
            detail["result_display"] = {
                "language": display.language,
                "formatted": display.text if display.text != saved["text"] else None,
                "preview": display.preview,
            }
        return detail

    @app.get("/api/tasks/{task_id}/history", dependencies=protected)
    def history(task_id: str):
        return store.history(task_id)

    @app.get("/api/tasks/{task_id}/screenshot", dependencies=protected)
    def screenshot(task_id: str):
        return Response(
            store.task_screenshot(task_id),
            media_type="image/png",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/api/tasks/{task_id}/cancel", dependencies=protected)
    def cancel(task_id: str):
        return manager.cancel(task_id)

    @app.post("/api/tasks/{task_id}/release", dependencies=protected)
    def release(task_id: str, body: ReleaseRequest):
        return manager.release(task_id, body.reason)

    @app.get("/api/logs", dependencies=protected)
    def logs(
        task_id: str | None = None,
        terminal_id: str | None = None,
        since: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ):
        return store.logs(task_id=task_id, terminal_id=terminal_id, since=since, limit=limit)

    @app.post("/feishu/events")
    @app.post("/feishu/bots/{bot_id}/events")
    async def events(request: Request, bot_id: str = "default"):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 262144:
                raise EventError("event body too large", 413)
        # SQLite work runs off the event loop. No UIA, focus, or network work in this handler.
        from starlette.concurrency import run_in_threadpool

        def handle_event():
            with fleet.lock:
                result = fleet.get(bot_id).ingress.handle(bytes(body), request.headers)
                return result.get("callback_response", result)

        return await run_in_threadpool(handle_event)

    web_root = Path(__file__).parent / "web"

    @app.get("/", include_in_schema=False)
    def console_page():
        if not (web_root / "index.html").is_file():
            raise HTTPException(
                503, "控制台尚未构建，请在 frontend 目录运行 npm install 和 npm run build"
            )
        return FileResponse(web_root / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.svg", include_in_schema=False)
    def favicon():
        return FileResponse(web_root / "favicon.svg")

    app.mount("/assets", StaticFiles(directory=web_root / "assets", check_dir=False), name="assets")
    return app
