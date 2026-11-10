import hmac
import logging
import threading
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .config import Settings
from .feishu import EventError, FeishuIngress, Notifier
from .models import Status, TaskRequest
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
    manager = manager or Manager(
        settings, store, WindowsBackend(settings.uia_timeout_seconds, settings.paste_settle_seconds)
    )
    ingress = FeishuIngress(settings.feishu, store)
    notifier = Notifier(settings.feishu, store)
    stop = threading.Event()
    workers = []

    def worker(operation, interval):
        while not stop.is_set():
            try:
                operation()
            except Exception as exc:
                log.error("Background cycle failed (%s)", type(exc).__name__)
            stop.wait(interval)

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
            for operation, interval in ((manager.tick, settings.poll_seconds), (notifier.flush, 1)):
                thread = threading.Thread(target=worker, args=(operation, interval), daemon=True)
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
            notifier.close()
            if owns_store:
                store.close()
            if instance_lock:
                instance_lock.__exit__()

    app = FastAPI(title="Windows Terminal AI Agent", version="0.1.0", lifespan=lifespan)
    app.state.manager, app.state.store = manager, store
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

    @app.get("/api/status", dependencies=protected)
    def status():
        return {
            "last_tick_at": manager.last_tick_at,
            "last_error": manager.last_error,
            "notifications_configured": notifier.configured,
            "notifications": store.notification_stats(),
        }

    @app.get("/api/terminals", dependencies=protected)
    def terminals(include_closed: bool = False):
        return store.list_terminals(include_closed)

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

        return await run_in_threadpool(ingress.handle, bytes(body), request.headers)

    return app
