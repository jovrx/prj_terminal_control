from pathlib import Path

import pytest

from terminal_agent.models import Status, TaskRequest
from terminal_agent.storage import Store

from .test_api import AUTH
from .test_api import client as client


def create(session, directory, name="项目 A"):
    return session.post(
        "/api/projects", headers=AUTH, json={"name": name, "directory": str(directory)}
    )


def test_project_crud_canonical_directory_and_restart(client, tmp_path):
    session, store, _ = client
    folder = tmp_path / "中文 project"
    folder.mkdir()
    response = create(session, folder)
    assert response.status_code == 201
    project = response.json()
    assert Path(project["directory"]) == folder.resolve()
    assert session.get("/api/projects", headers=AUTH).json() == [project]
    assert create(session, str(folder) + "/.", "另一个名字").status_code == 409
    reopened = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        assert reopened.list_projects() == [project]
    finally:
        reopened.close()


def test_project_sort_order_is_persisted_and_stable(client, tmp_path):
    session, store, _ = client
    first = create(session, tmp_path).json()
    folder = tmp_path / "second"
    folder.mkdir()
    result = session.post(
        "/api/projects",
        headers=AUTH,
        json={"name": "second", "directory": str(folder), "sort_order": -10},
    )
    assert result.status_code == 201
    second = result.json()
    assert [p["project_id"] for p in store.list_projects()] == [
        second["project_id"],
        first["project_id"],
    ]
    route = f"/api/projects/{first['project_id']}"
    assert session.patch(route, headers=AUTH, json={"sort_order": -20}).status_code == 200
    reopened = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        assert [p["sort_order"] for p in reopened.list_projects()] == [-20, -10]
    finally:
        reopened.close()
    for invalid in [None, True, 1.5, "1", 2147483648]:
        assert session.patch(route, headers=AUTH, json={"sort_order": invalid}).status_code == 422


def test_project_edit_assign_and_delete_guard(client, tmp_path):
    session, store, _ = client
    response = create(session, tmp_path)
    assert response.status_code == 201
    project_id = response.json()["project_id"]
    terminal_id = store.list_terminals()[0]["terminal_id"]
    route = f"/api/projects/{project_id}"
    assignment = f"/api/terminals/{terminal_id}/project"
    response = session.patch(assignment, headers=AUTH, json={"project_id": project_id})
    assert response.status_code == 200
    assert response.json()["project_id"] == project_id
    assert session.delete(route, headers=AUTH).status_code == 409
    other = tmp_path / "other"
    other.mkdir()
    assert (
        session.patch(
            route, headers=AUTH, json={"name": "新名称", "directory": str(other)}
        ).status_code
        == 200
    )
    assert store.get_terminal(terminal_id)["project_id"] == project_id
    assert session.patch(assignment, headers=AUTH, json={"project_id": None}).status_code == 200
    assert session.delete(route, headers=AUTH).status_code == 200
    assert session.get("/api/projects", headers=AUTH).json() == []


def test_project_reserved_closed_terminal_blocks_delete(client, tmp_path):
    session, store, _ = client
    response = create(session, tmp_path)
    assert response.status_code == 201
    project_id = response.json()["project_id"]
    terminal = store.list_terminals()[0]
    session.patch(
        f"/api/terminals/{terminal['terminal_id']}/project",
        headers=AUTH,
        json={"project_id": project_id},
    )
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=terminal["terminal_id"], instruction="检查")
    )
    store.sync_windows([])
    store.transition(task["task_id"], Status.CANCELLED, "test")
    assert session.delete(f"/api/projects/{project_id}", headers=AUTH).status_code == 409
    store.release(task["task_id"], "checked")
    assert session.delete(f"/api/projects/{project_id}", headers=AUTH).status_code == 200
    assert store.get_terminal(terminal["terminal_id"])["project_id"] is None
    assert store.get_task(task["task_id"])["status"] == "CANCELLED"


@pytest.mark.parametrize("directory", ["relative/path", "", "C:\\bad\npath"])
def test_invalid_directory_rejected(client, directory):
    session, _, _ = client
    assert create(session, directory).status_code == 422


def test_missing_and_file_directory_rejected(client, tmp_path):
    session, _, _ = client
    assert create(session, tmp_path / "missing").status_code == 422
    file = tmp_path / "file"
    file.write_text("test")
    assert create(session, file).status_code == 422


def test_project_auth_and_missing_references(client, tmp_path):
    session, store, _ = client
    assert session.get("/api/projects").status_code == 401
    assert session.post("/api/projects", json={"directory": str(tmp_path)}).status_code == 401
    assert (
        session.patch("/api/projects/missing", headers=AUTH, json={"name": "new"}).status_code
        == 404
    )
    assert session.delete("/api/projects/missing", headers=AUTH).status_code == 404
    terminal_id = store.list_terminals()[0]["terminal_id"]
    assert (
        session.patch(
            f"/api/terminals/{terminal_id}/project", headers=AUTH, json={"project_id": "missing"}
        ).status_code
        == 404
    )


def test_project_directory_case_alias_rejected_on_windows(client, tmp_path):
    session, _, _ = client
    assert create(session, tmp_path).status_code == 201
    assert create(session, str(tmp_path).upper()).status_code == 409


def test_extended_length_directory_alias_rejected_on_windows(client, tmp_path):
    session, _, _ = client
    assert create(session, tmp_path).status_code == 201
    assert create(session, "\\\\?\\" + str(tmp_path)).status_code == 409


def test_legacy_database_migrates_without_losing_tasks(client, tmp_path):
    session, store, _ = client
    terminal = store.list_terminals()[0]
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=terminal["terminal_id"], instruction="保留历史")
    )
    store.db.execute("DROP TABLE terminal_launches")
    store.db.execute("ALTER TABLE terminals DROP COLUMN project_id")
    store.db.execute("ALTER TABLE terminals DROP COLUMN display_name")
    store.db.execute("DROP TABLE projects")
    reopened = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        assert reopened.get_task(task["task_id"])["instruction"] == "保留历史"
        assert reopened.get_task(task["task_id"])["reserved"] == 1
        assert reopened.get_terminal(terminal["terminal_id"])["project_id"] is None
        assert reopened.list_projects() == []
    finally:
        reopened.close()
