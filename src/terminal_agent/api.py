import hmac
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Settings
from .console import SettingsPatch, apply_overrides, public_settings, update_settings
from .feishu import EventError, FeishuIngress, Notifier
from .feishu_cards import FeishuCards
from .feishu_chat import FeishuChat
from .feishu_settings import FeishuPatch, restore_feishu, update_feishu
from .feishu_ws import FeishuWebsocket
from .models import Status, TaskRequest
from .projects import (
    ProjectPatch,
    ProjectRequest,
    TerminalLaunchRequest,
    TerminalProjectRequest,
    normalize_directory,
)
from .scheduler import run_worker
from .service import Manager
from .storage import Conflict, NotFound, Store
from .windows import WindowsBackend

log = logging.getLogger(__name__)


class ReleaseRequest(BaseModel):
    confirmed_idle: Literal[True]
    reason: str = Field(min_length=1, max_length=500)


def create_app(settings: Settings, *, store=None, manager=None, background=True):
    owns_store = store is None
    store = store or Store(settings.database_path)
    apply_overrides(settings, store.get_runtime_settings())
    restore_feishu(settings, store)
    manager = manager or Manager(
        settings, store, WindowsBackend(settings.uia_timeout_seconds, settings.paste_settle_seconds)
    )
    notifier = Notifier(settings.feishu, store)
    replies = Queue(maxsize=100)
    reply_failed = False

    def enqueue_reply(feishu, message_id, text):
        nonlocal reply_failed
        try:
            replies.put_nowait((feishu, message_id, text))
        except Full:
            reply_failed = True

    chat = FeishuChat(store, enqueue_reply, lambda: settings.minimum_confidence)
    cards = FeishuCards(chat, enqueue_reply)
    chat.cards = cards
    ingress = FeishuIngress(settings.feishu, store, chat=chat)
    feishu_lock = threading.RLock()
    feishu_ws = FeishuWebsocket(ingress, feishu_lock)
    notification_lock = threading.RLock()

    def flush_notifications():
        nonlocal reply_failed
        with notification_lock:
            try:
                config, message_id, text = replies.get_nowait()
            except Empty:
                pass
            else:
                if config is notifier.settings:
                    try:
                        if isinstance(text, dict) and "force_release" in text:
                            cards.deliver_force_release(config, text, notifier, manager)
                        elif isinstance(text, dict) and "terminal_control" in text:
                            cards.terminal_controls.deliver(config, text, notifier, manager)
                        elif isinstance(text, dict) and "history_screenshot" in text:
                            cards.deliver_history_screenshot(config, text, notifier, manager)
                        elif isinstance(text, dict) and "screenshot" in text:
                            cards.deliver_screenshot(config, text, notifier, manager.backend)
                        elif isinstance(text, dict) and "chat_id" in text:
                            notifier.send_card(text["chat_id"], text["card"], uuid=text["uuid"])
                        else:
                            notifier.reply(message_id, text)
                        reply_failed = False
                    except Exception:
                        reply_failed = True
                        log.warning("Feishu conversation reply failed")
            notifier.flush(limit=1)
            delivered = cards.flush_results(settings.feishu, notifier)
            if delivered is not None:
                reply_failed = not delivered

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
        if background:
            for operation, interval in (
                (manager.tick, lambda: settings.poll_seconds),
                (flush_notifications, lambda: 1),
                (feishu_ws.tick, lambda: 0.5),
            ):
                thread = threading.Thread(
                    target=run_worker, args=(operation, interval, stop), daemon=True
                )
                thread.start()
                workers.append(thread)
        try:
            yield
        finally:
            stop.set()
            # Wait without closing SQLite or HTTP resources underneath an in-flight operation.
            import asyncio

            for thread in workers:
                await asyncio.to_thread(thread.join)
            await asyncio.to_thread(feishu_ws.close)
            notifier.close()
            if owns_store:
                store.close()
            if instance_lock:
                instance_lock.__exit__()

    app = FastAPI(title="Windows Terminal AI Agent", version="0.1.0", lifespan=lifespan)
    app.state.manager, app.state.store = manager, store
    app.state.notifier = notifier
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

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, exc):
        # Secret fields and unknown inputs must never be echoed in validation errors.
        errors = [{key: entry[key] for key in ("type", "loc", "msg")} for entry in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.get("/api/settings", dependencies=protected)
    def get_settings():
        return public_settings(settings)

    @app.patch("/api/settings", dependencies=protected)
    def patch_settings(body: SettingsPatch):
        return update_settings(settings, manager, store, body)

    @app.patch("/api/settings/feishu", dependencies=protected)
    def patch_feishu(body: FeishuPatch):
        with notification_lock, feishu_lock:
            update_feishu(settings, store, ingress, notifier, body)
            return public_settings(settings)

    @app.post("/api/settings/feishu/pairing", dependencies=protected)
    def issue_feishu_pairing():
        with feishu_lock:
            code = chat.issue_code(settings.feishu)
        return JSONResponse({"command": f"绑定 {code}"}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/settings/feishu/pairing", dependencies=protected)
    def revoke_feishu_pairing():
        with notification_lock, feishu_lock:
            chat.revoke(settings.feishu)
            while not replies.empty():
                replies.get_nowait()
        return {"revoked": True}

    @app.get("/api/status", dependencies=protected)
    def status():
        return {
            "last_tick_at": manager.last_tick_at,
            "last_error": manager.last_error,
            "notifications_configured": notifier.configured,
            "notifications": store.notification_stats(),
            "feishu_connection": {
                **feishu_ws.status(),
                "paired_count": store.feishu_binding_count(settings.feishu.app_id),
                "reply_failed": reply_failed,
            },
        }

    @app.get("/api/terminals", dependencies=protected)
    def terminals(include_closed: bool = False):
        return store.list_terminals(include_closed)

    @app.get("/api/projects", dependencies=protected)
    def projects():
        return store.list_projects()

    def project_directory(value):
        try:
            return normalize_directory(value)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/projects", status_code=201, dependencies=protected)
    def create_project(body: ProjectRequest):
        directory, key = project_directory(body.directory)
        return store.create_project(body.name or Path(directory).name or directory, directory, key)

    @app.patch("/api/projects/{project_id}", dependencies=protected)
    def update_project(project_id: str, body: ProjectPatch):
        changes = body.model_dump(exclude_unset=True)
        if "directory" in changes:
            changes["directory"], changes["directory_key"] = project_directory(body.directory)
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
        return manager.refresh()

    @app.get("/api/tasks", dependencies=protected)
    def tasks(
        status: Status | None = None,
        terminal_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ):
        return store.list_tasks(status=status, terminal_id=terminal_id, limit=limit)

    @app.post("/api/tasks", status_code=201, dependencies=protected)
    def create_task(task: TaskRequest):
        return store.create_task(task)[0]

    @app.get("/api/tasks/{task_id}", dependencies=protected)
    def task(task_id: str):
        return store.get_task(task_id)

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
    async def events(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 262144:
                raise EventError("event body too large", 413)
        # SQLite work runs off the event loop. No UIA, focus, or network work in this handler.
        from starlette.concurrency import run_in_threadpool

        def handle_event():
            with feishu_lock:
                return ingress.handle(bytes(body), request.headers)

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
