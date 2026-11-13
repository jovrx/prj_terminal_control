import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows


@pytest.fixture
def client(tmp_path):
    settings = Settings(database_path=str(tmp_path / "api.db"), api_token="local-test-token")
    store = Store(settings.database_path)
    backend = FakeWindows()
    manager = Manager(settings, store, backend)
    manager.refresh()
    app = create_app(settings, store=store, manager=manager, background=False)
    with TestClient(app) as session:
        yield session, store, manager
    store.close()


AUTH = {"Authorization": "Bearer local-test-token"}


def test_refresh_reads_current_terminal_state_without_advancing_tasks(client):
    session, store, manager = client
    result = session.post("/api/terminals/refresh", headers=AUTH)
    assert result.status_code == 200
    assert result.json()[0]["screen_state"] == "ready"
    assert store.list_terminals()[0]["agent"] == "codex"
    assert manager.backend.sent == []


def test_management_data_and_input_require_bearer(client):
    session, _, _ = client
    assert session.get("/health").status_code == 200
    assert session.get("/api/terminals").status_code == 401
    assert session.get("/api/tasks").status_code == 401
    assert session.post("/api/tasks", json={}).status_code == 401


def test_submit_inspect_cancel_and_explicit_release(client):
    session, store, manager = client
    terminal_id = session.get("/api/terminals", headers=AUTH).json()[0]["terminal_id"]
    body = {"agent": "codex", "terminal_id": terminal_id, "instruction": "修复\n测试"}
    response = session.post("/api/tasks", json=body, headers=AUTH)
    assert response.status_code == 201
    task_id = response.json()["task_id"]
    assert session.post("/api/tasks", json=body, headers=AUTH).status_code == 409
    assert (
        session.get(f"/api/tasks/{task_id}/history", headers=AUTH).json()[0]["status"] == "RECEIVED"
    )
    assert (
        session.post(
            f"/api/tasks/{task_id}/release",
            json={"confirmed_idle": True, "reason": "checked"},
            headers=AUTH,
        ).status_code
        == 409
    )
    assert session.post(f"/api/tasks/{task_id}/cancel", headers=AUTH).status_code == 200
    assert (
        session.post(
            f"/api/tasks/{task_id}/release",
            json={"confirmed_idle": False, "reason": "checked"},
            headers=AUTH,
        ).status_code
        == 422
    )
    assert (
        session.post(
            f"/api/tasks/{task_id}/release",
            json={"confirmed_idle": True, "reason": "checked terminal"},
            headers=AUTH,
        ).status_code
        == 200
    )
    manager.tick()
    assert session.post("/api/tasks", json=body, headers=AUTH).status_code == 201
    assert session.get("/api/logs", params={"task_id": task_id}, headers=AUTH).json()


def test_invalid_task_and_missing_task(client):
    session, _, _ = client
    assert (
        session.post(
            "/api/tasks", headers=AUTH, json={"agent": "shell", "instruction": "run"}
        ).status_code
        == 422
    )
    assert session.get("/api/tasks/missing", headers=AUTH).status_code == 404
    assert session.post("/feishu/events", content=b"{}").status_code == 503


def test_task_pool_endpoints_require_auth_and_support_crud_and_consumption(client):
    session, store, _ = client
    session.post("/api/terminals/refresh", headers=AUTH)
    assert session.get("/api/task-pool").status_code == 401
    assert session.post("/api/task-pool", json={}).status_code == 401
    response = session.post(
        "/api/task-pool",
        headers=AUTH,
        json={"title": "模板", "instruction": "原始正文"},
    )
    assert response.status_code == 201
    pool = response.json()
    assert pool["project_name"] == "未分组"
    assert (
        session.patch(
            f"/api/task-pool/{pool['pool_id']}",
            headers=AUTH,
            json={"title": "新模板"},
        ).json()["title"]
        == "新模板"
    )
    terminal_id = store.list_terminals()[0]["terminal_id"]
    task = session.post(
        "/api/tasks",
        headers=AUTH,
        json={
            "task_id": "api-pool-retry",
            "agent": "codex",
            "terminal_id": terminal_id,
            "instruction": "用户修改后的正文",
            "pool_id": pool["pool_id"],
        },
    )
    assert task.status_code == 201
    assert task.json()["source"] == "task_pool"
    assert task.json()["pool_title"] == "新模板"
    assert session.get("/api/task-pool", headers=AUTH).json() == []
    retry = session.post(
        "/api/tasks",
        headers=AUTH,
        json={
            "task_id": "api-pool-retry",
            "agent": "codex",
            "terminal_id": terminal_id,
            "instruction": "用户修改后的正文",
            "pool_id": pool["pool_id"],
        },
    )
    assert retry.status_code == 201
    assert retry.json()["task_id"] == task.json()["task_id"]


def test_task_pool_endpoint_validation_and_missing_records(client):
    session, _, _ = client
    assert (
        session.post(
            "/api/task-pool", headers=AUTH, json={"title": "x" * 121, "instruction": "body"}
        ).status_code
        == 422
    )
    assert (
        session.post(
            "/api/task-pool", headers=AUTH, json={"title": "title", "instruction": "x" * 1001}
        ).status_code
        == 422
    )
    assert (
        session.post(
            "/api/task-pool", headers=AUTH, json={"title": "title", "instruction": ""}
        ).status_code
        == 422
    )
    assert (
        session.patch("/api/task-pool/missing", headers=AUTH, json={"title": "updated"}).status_code
        == 404
    )
    assert session.delete("/api/task-pool/missing", headers=AUTH).status_code == 404


def test_startup_recovery_keeps_reservation_and_never_sends(client):
    session, store, manager = client
    terminal_id = store.list_terminals()[0]["terminal_id"]
    response = session.post(
        "/api/tasks",
        headers=AUTH,
        json={"agent": "codex", "terminal_id": terminal_id, "instruction": "work"},
    )
    task_id = response.json()["task_id"]
    restarted = create_app(manager.settings, store=store, manager=manager, background=False)
    with TestClient(restarted):
        manager.tick()
        assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"
        assert manager.backend.sent == []
