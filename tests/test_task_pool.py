import sqlite3
import threading

import pytest

from terminal_agent.models import Agent, Observation, ScreenState, Status, TaskRequest
from terminal_agent.storage import Conflict, NotFound, Store

from .helpers import FakeWindows


def make_store(tmp_path):
    store = Store(tmp_path / "pool.db")
    store.sync_windows([FakeWindows().window])
    store.observation(
        store.list_terminals()[0]["terminal_id"],
        Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"),
    )
    return store


def test_pool_tables_and_task_source_columns_migrate_existing_database(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE terminals (terminal_id TEXT PRIMARY KEY, present INTEGER NOT NULL);
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, terminal_id TEXT NOT NULL, agent TEXT NOT NULL,
            instruction TEXT NOT NULL, status TEXT NOT NULL, reserved INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, sent_at TEXT, started_at TEXT,
            completed_at TEXT, duration_seconds REAL, time_basis TEXT, timeout_seconds INTEGER,
            summary TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
            result_summary TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE projects (
            project_id TEXT PRIMARY KEY, name TEXT NOT NULL, directory TEXT NOT NULL,
            directory_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        """
    )
    db.commit()
    db.close()

    store = Store(path)
    task_columns = {row[1] for row in store.db.execute("PRAGMA table_info(tasks)")}
    assert {
        "pool_id",
        "pool_title",
        "pool_project_id",
        "pool_project_name",
        "source",
    } <= task_columns
    assert {
        row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    } >= {
        "task_pool_items",
        "task_pool_history",
    }
    store.close()


def test_pool_crud_orders_project_items_and_filters_by_terminal(tmp_path):
    store = make_store(tmp_path)
    project = store.create_project("Alpha", "C:/alpha", "c:/alpha")
    terminal = store.list_terminals()[0]
    store.assign_project(terminal["terminal_id"], project["project_id"])
    first = store.create_task_pool("first", "one", project["project_id"])
    ungrouped = store.create_task_pool("free", "two")
    second = store.create_task_pool("second", "three", project["project_id"])

    visible = store.list_task_pool(terminal_id=terminal["terminal_id"])
    assert [item["pool_id"] for item in visible] == [
        first["pool_id"],
        second["pool_id"],
        ungrouped["pool_id"],
    ]
    assert all(item["project_name"] == "Alpha" for item in visible[:2])
    assert store.list_task_pool(terminal_id="missing") == []

    store.assign_project(terminal["terminal_id"], None)
    assert [
        item["pool_id"] for item in store.list_task_pool(terminal_id=terminal["terminal_id"])
    ] == [ungrouped["pool_id"]]
    changed = store.update_task_pool(first["pool_id"], {"title": "renamed"})
    assert changed["title"] == "renamed"
    assert store.delete_task_pool(second["pool_id"])["deleted"] is True
    with pytest.raises(NotFound):
        store.update_task_pool(second["pool_id"], {"title": "gone"})
    store.close()


def test_pool_crud_validates_lengths_and_project_reference(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(ValueError):
        store.create_task_pool("x" * 121, "body")
    with pytest.raises(ValueError):
        store.create_task_pool("title", "x" * 1001)
    with pytest.raises(ValueError):
        store.create_task_pool("title", " \n")
    with pytest.raises(NotFound):
        store.create_task_pool("title", "body", "missing")
    store.close()


def test_pool_consumption_snapshots_final_text_and_original_template(tmp_path):
    store = make_store(tmp_path)
    project = store.create_project("Alpha", "C:/alpha", "c:/alpha")
    terminal_id = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal_id, project["project_id"])
    pool = store.create_task_pool("Template title", "original body", project["project_id"])
    request = TaskRequest(
        task_id="browser-retry-1",
        agent="codex",
        terminal_id=terminal_id,
        instruction="edited final body",
    )
    task, created = store.create_task(request, pool_id=pool["pool_id"])
    assert created is True
    assert task["instruction"] == "edited final body"
    assert task["source"] == "task_pool"
    assert task["pool_title"] == "Template title"
    assert task["pool_project_name"] == "Alpha"
    assert store.list_task_pool() == []
    history = store.db.execute("SELECT * FROM task_pool_history").fetchall()
    assert len(history) == 1
    assert history[0]["instruction"] == "original body"
    assert history[0]["project_name"] == "Alpha"

    retry, created = store.create_task(request, pool_id=pool["pool_id"])
    assert created is False
    assert retry["task_id"] == task["task_id"]
    assert store.db.execute("SELECT COUNT(*) FROM task_pool_history").fetchone()[0] == 1
    store.close()


def test_pool_scope_and_creation_failures_leave_item_available(tmp_path):
    store = make_store(tmp_path)
    project = store.create_project("Alpha", "C:/alpha", "c:/alpha")
    terminal_id = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal_id, project["project_id"])
    pool = store.create_task_pool("title", "body", project["project_id"])
    wrong = TaskRequest(agent="codex", terminal_id=terminal_id, instruction="body")
    store.assign_project(terminal_id, None)
    with pytest.raises(Conflict):
        store.create_task(wrong, pool_id=pool["pool_id"])
    assert store.list_task_pool() == [pool]
    with pytest.raises(NotFound):
        store.create_task(wrong, pool_id="missing")
    assert store.list_task_pool() == [pool]
    store.close()


def test_two_threads_consume_one_pool_item_once(tmp_path):
    path = tmp_path / "concurrent.db"
    first = Store(path)
    first.sync_windows([FakeWindows().window])
    terminal_id = first.list_terminals()[0]["terminal_id"]
    first.observation(terminal_id, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"))
    pool = first.create_task_pool("title", "body")
    first.close()
    results = []
    errors = []

    def consume():
        store = Store(path)
        try:
            results.append(
                store.create_task(
                    TaskRequest(agent="codex", terminal_id=terminal_id, instruction="body"),
                    pool_id=pool["pool_id"],
                )
            )
        except Exception as exc:  # one contender is expected to lose the terminal reservation
            errors.append(exc)
        finally:
            store.close()

    threads = [threading.Thread(target=consume) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 1
    assert len(errors) == 1
    check = Store(path)
    assert check.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    assert check.db.execute("SELECT COUNT(*) FROM task_pool_history").fetchone()[0] == 1
    assert check.list_task_pool() == []
    check.close()


def test_pool_creation_rejects_wrong_agent_and_preserves_template(tmp_path):
    store = make_store(tmp_path)
    target = store.list_terminals()[0]["terminal_id"]
    pool = store.create_task_pool("template", "original")
    with pytest.raises(Conflict):
        store.create_task(
            TaskRequest(agent="claude", terminal_id=target, instruction="final"),
            pool_id=pool["pool_id"],
        )
    assert len(store.list_task_pool()) == 1
    assert not store.list_tasks()


def test_pool_reservation_and_duplicate_conflicts_leave_other_item_available(tmp_path):
    store = make_store(tmp_path)
    target = store.list_terminals()[0]["terminal_id"]
    pool = store.create_task_pool("template", "original")
    store.create_task(
        TaskRequest(task_id="existing", agent="codex", terminal_id=target, instruction="busy")
    )
    with pytest.raises(Conflict):
        store.create_task(
            TaskRequest(agent="codex", terminal_id=target, instruction="final"),
            pool_id=pool["pool_id"],
        )
    with pytest.raises(Conflict):
        store.create_task(
            TaskRequest(task_id="existing", agent="codex", terminal_id=target, instruction="final"),
            pool_id=pool["pool_id"],
        )
    assert len(store.list_task_pool()) == 1
    assert store.db.execute("SELECT COUNT(*) FROM task_pool_history").fetchone()[0] == 0


def test_pool_failure_keeps_history_and_project_snapshot_after_rename_delete(tmp_path):
    store = make_store(tmp_path)
    project = store.create_project("original project", "C:/alpha", "c:/alpha")
    target = store.list_terminals()[0]["terminal_id"]
    store.assign_project(target, project["project_id"])
    pool = store.create_task_pool("template", "original body", project["project_id"])
    remaining = store.create_task_pool("remaining", "keep me", project["project_id"])
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="final"),
        pool_id=pool["pool_id"],
    )
    store.transition(task["task_id"], Status.FAILED, "execution failed")
    store.release(task["task_id"], "checked")
    store.update_project(project["project_id"], {"name": "renamed"})
    assert store.get_task(task["task_id"])["pool_project_name"] == "original project"
    store.sync_windows([])
    store.delete_project(project["project_id"])
    assert store.list_task_pool()[0]["pool_id"] == remaining["pool_id"]
    assert store.list_task_pool()[0]["project_id"] is None
    detail = store.get_task(task["task_id"])
    assert detail["pool_project_name"] == "original project"
    assert detail["pool_snapshot"]["instruction"] == "original body"
    assert detail["pool_snapshot"]["project_name"] == "original project"
    assert [entry["status"] for entry in store.history(task["task_id"])] == ["RECEIVED", "FAILED"]


def test_pool_transaction_failure_rolls_back_task_history_and_consumption(tmp_path):
    store = make_store(tmp_path)
    target = store.list_terminals()[0]["terminal_id"]
    pool = store.create_task_pool("template", "body")
    store.db.executescript(
        "CREATE TRIGGER reject_pool_delete BEFORE DELETE ON task_pool_items "
        "BEGIN SELECT RAISE(ABORT, 'injected failure'); END;"
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.create_task(
            TaskRequest(agent="codex", terminal_id=target, instruction="final"),
            pool_id=pool["pool_id"],
        )
    assert len(store.list_task_pool()) == 1
    for table in ("tasks", "history", "task_pool_history", "outbox"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_task_pool_stable_order_when_creation_timestamps_are_equal(tmp_path):
    store = make_store(tmp_path)
    first = store.create_task_pool("first", "body")
    second = store.create_task_pool("second", "body")
    store.db.execute("UPDATE task_pool_items SET created_at='2026-11-13T20:00:00+08:00'")
    store.db.execute(
        "UPDATE task_pool_items SET pool_id='pool-z' WHERE pool_id=?", (first["pool_id"],)
    )
    store.db.execute(
        "UPDATE task_pool_items SET pool_id='pool-a' WHERE pool_id=?", (second["pool_id"],)
    )
    assert [item["title"] for item in store.list_task_pool()] == ["first", "second"]
