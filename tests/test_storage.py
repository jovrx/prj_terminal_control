from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from terminal_agent.models import RawWindow, Status, TaskRequest
from terminal_agent.storage import Conflict, Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "test.db")
    yield instance
    instance.close()


def register(store):
    return store.sync_windows([RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "Codex")])[0]


def request(terminal_id, **kwargs):
    return TaskRequest(
        agent="codex", terminal_id=terminal_id, instruction="修复登录\n增加验证", **kwargs
    )


def test_window_identity_survives_title_change_and_restart(store):
    first = register(store)
    changed = store.sync_windows([RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "New")])[0]
    assert first["terminal_id"] == changed["terminal_id"]
    store.sync_windows([])
    reopened = register(store)
    assert reopened["terminal_id"] != first["terminal_id"]


def test_exclusive_reservation_is_atomic(store):
    terminal_id = register(store)["terminal_id"]

    def submit(_):
        try:
            return store.create_task(request(terminal_id))[0]
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))
    assert len([r for r in results if r]) == 1


def test_event_and_message_deduplication(store):
    terminal_id = register(store)["terminal_id"]
    task, new = store.create_task(request(terminal_id), event_id="ev1", message_id="msg1")
    duplicate, new2 = store.create_task(request(terminal_id), event_id="ev2", message_id="msg1")
    assert new and not new2
    assert duplicate["task_id"] == task["task_id"]
    assert len(store.list_tasks()) == 1


def test_history_timing_and_restart_never_resends(store):
    terminal_id = register(store)["terminal_id"]
    task, _ = store.create_task(request(terminal_id))
    task_id = task["task_id"]
    store.transition(task_id, Status.LOCATING, "locate")
    store.transition(task_id, Status.READY, "ready")
    store.transition(task_id, Status.SENDING, "send")
    store.mark_sent(task_id)
    assert datetime.fromisoformat(store.get_task(task_id)["sent_at"]).tzinfo
    store.recover()
    recovered = store.get_task(task_id)
    assert recovered["status"] == "NEEDS_MANUAL_CHECK"
    assert recovered["reserved"] == 1
    assert len(store.history(task_id)) == 5
    with pytest.raises(Conflict):
        store.create_task(request(terminal_id))


def test_completion_releases_window_but_timeout_requires_manual_release(store):
    terminal_id = register(store)["terminal_id"]
    task, _ = store.create_task(request(terminal_id))
    store.transition(task["task_id"], Status.LOCATING, "locate")
    store.transition(task["task_id"], Status.READY, "ready")
    store.transition(task["task_id"], Status.SENDING, "send")
    store.mark_sent(task["task_id"])
    store.transition(task["task_id"], Status.RUNNING, "started")
    completed = store.transition(task["task_id"], Status.COMPLETED, "confirmed")
    assert completed["duration_seconds"] >= 0
    assert not completed["reserved"]
    next_task, _ = store.create_task(request(terminal_id))
    store.transition(next_task["task_id"], Status.TIMEOUT, "timeout")
    with pytest.raises(Conflict):
        store.create_task(request(terminal_id))
    store.release(next_task["task_id"], "operator checked actual terminal")
    assert store.create_task(request(terminal_id))[1]


def test_invalid_transition_is_rejected(store):
    task, _ = store.create_task(request(register(store)["terminal_id"]))
    with pytest.raises(Conflict):
        store.transition(task["task_id"], Status.COMPLETED, "cannot skip execution")


def test_window_lifetime_tag_distinguishes_recycled_handle_in_same_process(store):
    old = store.sync_windows(
        [RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "A", window_token=111)]
    )[0]
    new = store.sync_windows(
        [RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "B", window_token=222)]
    )[0]
    assert old["terminal_id"] != new["terminal_id"]
    assert not store.get_terminal(old["terminal_id"])["present"]


def test_existing_database_adds_long_running_tracking_fields_without_changing_history(tmp_path):
    database = tmp_path / "old.db"
    old = Store(database)
    terminal_id = register(old)["terminal_id"]
    old.bind_feishu("cli_test", "ou_owner", "oc_private")
    task, _ = old.create_task(
        request(terminal_id),
        feishu_origin={"app_id": "cli_test", "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    old.transition(task["task_id"], Status.TIMEOUT, "historical timeout")
    old.db.execute("ALTER TABLE tasks DROP COLUMN tracking_overdue")
    old.db.execute("ALTER TABLE feishu_task_routes DROP COLUMN overdue_notified")
    old.close()
    reopened = Store(database)
    try:
        historical = reopened.get_task(task["task_id"])
        assert historical["status"] == "TIMEOUT" and historical["reserved"]
        assert not historical["tracking_overdue"]
        assert not reopened.feishu_task_route(task["task_id"])["overdue_notified"]
        assert historical["summary"] == "historical timeout"
    finally:
        reopened.close()


def test_recent_reads_skip_unrelated_archived_rows(store):
    target, other = store.sync_windows(
        [
            RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "A"),
            RawWindow(11, 101, "WindowsTerminal.exe", 2.0, "B"),
        ]
    )
    terminal_id = target["terminal_id"]
    with store.transaction():
        store.db.executemany(
            "INSERT INTO tasks(task_id,terminal_id,agent,instruction,status,reserved,"
            "created_at,updated_at) VALUES (?,?,'codex','test','COMPLETED',0,'2026','2026')",
            [("first", terminal_id), ("second", terminal_id)]
            + [(str(i), other["terminal_id"]) for i in range(2000)],
        )
        store.db.execute("INSERT INTO history(task_id,status) SELECT task_id,status FROM tasks")
        store.db.execute(
            "INSERT INTO outbox(task_id,delivered_at) SELECT task_id,'2026' FROM tasks"
        )
        store.db.execute("INSERT INTO outbox(task_id) VALUES ('second')")

        store.db.execute(
            "INSERT INTO terminal_launches(request_id,directory,display_name,marker,status,"
            "terminal_id,created_at) SELECT task_id,'dir','test',task_id,'opened',terminal_id,"
            "created_at FROM tasks"
        )

    # Bound SQLite VM work, not wall time. Even one full scan would exceed this budget.
    store.db.set_progress_handler(lambda: 1, 5000)
    try:
        assert store.get_terminal(terminal_id)["present"]
        assert [t["task_id"] for t in store.list_tasks(limit=2)] == ["1999", "1998"]
        scoped = store.list_tasks(terminal_id=terminal_id, limit=2)
        assert [t["task_id"] for t in scoped] == ["second", "first"]
        assert [h["status"] for h in store.history("first")] == ["COMPLETED"]
        assert [n["task_id"] for n in store.pending_notifications(0)] == ["second"]
        assert store.notification_stats() == {"pending": 1, "retrying": 0}
    finally:
        store.db.set_progress_handler(None, 0)


def test_project_pagination_preserves_insertion_order_for_same_millisecond(store):
    store.db.executemany(
        "INSERT INTO projects(project_id,name,directory,directory_key,created_at,updated_at) "
        "VALUES (?,?,?,?,'2026-01-01T00:00:00.000','2026-01-01T00:00:00.000')",
        [("project-z", "First", "D:/first", "first"), ("project-a", "Second", "D:/next", "next")],
    )
    assert [p["name"] for p in store.list_projects()] == ["First", "Second"]
