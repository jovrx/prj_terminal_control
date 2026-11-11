import sqlite3
import subprocess
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from terminal_agent.config import Settings
from terminal_agent.models import RawWindow, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store
from terminal_agent.windows import InputError, WindowsBackend

from .helpers import FakeWindows


def test_ungrouped_launch_uses_explicit_directory_and_associates_null_project(tmp_path):
    store = Store(tmp_path / "launch.db")
    backend = FakeWindows()
    starts = []
    backend.launch_terminal = lambda directory, marker: starts.append((directory, marker))
    manager = Manager(Settings(), store, backend)
    try:
        launch = manager.create_terminal(None, "ungrouped", directory=str(tmp_path))
        assert launch["project_id"] is None and launch["directory"] == str(tmp_path)
        assert len(starts) == 1
        manager.create_terminal(None, "ungrouped", directory=str(tmp_path))
        assert len(starts) == 1
        backend.windows = [
            RawWindow(11, 22, "WindowsTerminal.exe", 1, starts[0][1], window_token=3)
        ]
        manager.refresh()
        launch = store.get_launch("ungrouped")
        assert launch["status"] == "opened"
        assert store.get_terminal(launch["terminal_id"])["project_id"] is None
    finally:
        store.close()


def test_old_nonnullable_launch_schema_migrates_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    store = Store(path)
    project = store.create_project("old", str(tmp_path), str(tmp_path))
    launch, _ = store.reserve_launch(project["project_id"], "old-launch")
    store.close()
    with sqlite3.connect(path) as db:
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name='terminal_launches'").fetchone()[
            0
        ]
        db.execute("ALTER TABLE terminal_launches RENAME TO saved_launches")
        db.execute(sql.replace("project_id TEXT", "project_id TEXT NOT NULL"))
        db.execute("INSERT INTO terminal_launches SELECT * FROM saved_launches")
        db.execute("DROP TABLE saved_launches")
    reopened = Store(path)
    try:
        assert reopened.get_launch("old-launch") == launch
        assert reopened.reserve_launch(None, "new-launch", directory=str(tmp_path))[1]
        assert not reopened.db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        reopened.close()


def test_close_request_is_durable_idempotent_and_blocks_tasks_until_window_gone(tmp_path):
    path = tmp_path / "close.db"
    store = Store(path)
    backend = FakeWindows()
    manager = Manager(Settings(), store, backend)
    manager.refresh()
    target = store.list_terminals()[0]
    identity = asdict(backend.window)
    closed = []

    def close(window):
        closed.append(window)
        with pytest.raises(Conflict, match="关闭"):
            store.create_task(
                TaskRequest(agent="codex", terminal_id=target["terminal_id"], instruction="no")
            )

    backend.close_terminal = close
    backend.window_gone = lambda _: False
    try:
        result = manager.close_terminal(target["terminal_id"], "close-once", identity)
        assert result["status"] == "requested" and len(closed) == 1
        assert manager.close_terminal(target["terminal_id"], "close-once", identity) == result
        store.close()
        store = Store(path)
        manager = Manager(Settings(), store, backend)
        manager.close_terminal(target["terminal_id"], "close-once", identity)
        assert len(closed) == 1
        with pytest.raises(Conflict, match="关闭"):
            store.create_task(
                TaskRequest(agent="codex", terminal_id=target["terminal_id"], instruction="no")
            )
        backend.window_gone = lambda _: True
        manager.refresh()
        assert store.get_close_request("close-once")["status"] == "closed"
    finally:
        store.close()


def test_reserved_or_replaced_window_never_closes(tmp_path):
    store = Store(tmp_path / "blocked.db")
    backend = FakeWindows()
    backend.close_terminal = lambda _: pytest.fail("must not close")
    manager = Manager(Settings(), store, backend)
    manager.refresh()
    target = store.list_terminals()[0]
    try:
        with pytest.raises(Conflict):
            manager.close_terminal(
                target["terminal_id"], "changed", asdict(replace(backend.window, pid=999))
            )
        store.create_task(
            TaskRequest(agent="codex", terminal_id=target["terminal_id"], instruction="busy")
        )
        with pytest.raises(Conflict, match="任务"):
            manager.close_terminal(target["terminal_id"], "busy", asdict(backend.window))
    finally:
        store.close()


def test_native_close_uses_isolated_helper_and_rejects_reused_identity(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: True
    calls = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kw: (
            calls.append((args, kw))
            or SimpleNamespace(stdout=b'{"attempting":true}\n{"requested":true}\n')
        ),
    )
    window = RawWindow(1, 2, "WindowsTerminal.exe", 1, "target", window_token=3)
    backend.close_terminal(window)
    assert "terminal_agent.close_probe" in calls[0][0] and calls[0][1]["timeout"] <= 10
    backend.validate = lambda _: False
    with pytest.raises(InputError):
        backend.close_terminal(window)
    assert len(calls) == 1


def test_native_close_timeout_is_uncertain_and_never_retries(monkeypatch):
    from terminal_agent.windows import CloseUncertain

    backend = WindowsBackend()
    backend.validate = lambda _: True
    calls = []

    def timeout(args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired("close", 10)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(CloseUncertain):
        backend.close_terminal(RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3))
    assert len(calls) == 1


def test_close_probe_validates_same_single_pane_before_posting(monkeypatch):
    import win32gui

    from terminal_agent.close_probe import request_close

    calls = []
    viewport = SimpleNamespace(
        validate=lambda: calls.append("validate"), wrapper=SimpleNamespace(descendants=lambda: [])
    )
    monkeypatch.setattr("terminal_agent.close_probe.UiaViewport", lambda window: viewport)
    monkeypatch.setattr(win32gui, "PostMessage", lambda *args: calls.append(args))
    window = RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3)
    request_close(window, lambda: calls.append("ready"))
    assert calls[:2] == ["validate", "ready"] and calls[2][0] == 1
    monkeypatch.setattr(
        "terminal_agent.close_probe.UiaViewport",
        lambda _: (_ for _ in ()).throw(InputError("multiple panes")),
    )
    with pytest.raises(InputError):
        request_close(window, lambda: pytest.fail("not ready"))
    assert len(calls) == 3


def test_cancelled_native_close_can_be_recovered_only_after_settled_ready_screen(tmp_path):
    from terminal_agent.models import Screen

    store = Store(tmp_path / "recovery.db")
    backend = FakeWindows()
    backend.close_terminal = lambda _: None
    backend.window_gone = lambda _: False
    manager = Manager(Settings(), store, backend)
    manager.refresh()
    target = store.list_terminals()[0]["terminal_id"]
    identity = asdict(backend.window)
    try:
        manager.close_terminal(target, "cancelled", identity)
        with pytest.raises(Conflict):
            manager.recover_close(target, "cancelled", identity)
        store.db.execute(
            "UPDATE terminal_close_requests SET created_at='2000-01-01T00:00:00+00:00'"
        )
        backend.screen = Screen(text="OpenAI Codex v1\n›", blocked=True)
        with pytest.raises(Conflict):
            manager.recover_close(target, "cancelled", identity)
        backend.screen = Screen(text="OpenAI Codex v1\n›")
        manager.recover_close(target, "cancelled", identity)
        assert store.get_close_request("cancelled")["status"] == "cancelled"
        assert store.create_task(
            TaskRequest(agent="codex", terminal_id=target, instruction="safe")
        )[1]
    finally:
        store.close()


def test_expired_native_close_helper_never_posts(monkeypatch):
    import win32gui

    from terminal_agent.close_probe import request_close

    monkeypatch.setattr(
        "terminal_agent.close_probe.UiaViewport",
        lambda _: SimpleNamespace(
            validate=lambda: None, wrapper=SimpleNamespace(descendants=lambda: [])
        ),
    )
    monkeypatch.setattr(
        win32gui, "PostMessage", lambda *a: pytest.fail("expired helper must not close")
    )
    with pytest.raises(InputError):
        request_close(
            RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3), lambda: None, deadline=0
        )


def test_close_probe_rejects_dialog_exposed_as_pane_before_posting(monkeypatch):
    import win32gui

    from terminal_agent.close_probe import request_close

    dialog = SimpleNamespace(
        is_visible=lambda: True,
        element_info=SimpleNamespace(control_type="Pane", class_name="ContentDialog"),
    )
    viewport = SimpleNamespace(
        validate=lambda: None, wrapper=SimpleNamespace(descendants=lambda: [dialog])
    )
    monkeypatch.setattr("terminal_agent.close_probe.UiaViewport", lambda _: viewport)
    monkeypatch.setattr(
        win32gui, "PostMessage", lambda *a: pytest.fail("must not close with dialog")
    )
    with pytest.raises(InputError):
        request_close(RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3), lambda: None)
