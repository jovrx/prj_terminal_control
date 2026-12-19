import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.models import RawWindow, Screen, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Store
from terminal_agent.windows import InputError, WindowsBackend

from .helpers import TEST_PNG, FakeWindows


@pytest.fixture
def screenshot_app(tmp_path):
    settings = Settings(
        database_path=str(tmp_path / "results.db"),
        api_token="screenshot-test-token",
        completion_quiet_seconds=0,
    )
    store = Store(settings.database_path)
    backend = FakeWindows()
    manager = Manager(settings, store, backend)
    manager.refresh()
    with TestClient(create_app(settings, store=store, manager=manager, background=False)) as client:
        yield client, manager, store, backend, settings
    store.close()


AUTH = {"Authorization": "Bearer screenshot-test-token"}


def test_database_usage_backup_restore_and_reviewed_screenshot_cleanup(screenshot_app, tmp_path):
    client, manager, store, backend, _ = screenshot_app
    old = finish(manager, store, backend)
    backend.screen = Screen(text="OpenAI Codex v1\n›")
    recent = finish(manager, store, backend)
    assert old["screenshot_status"] == recent["screenshot_status"] == "captured"
    with store.transaction():
        store.db.execute(
            "UPDATE tasks SET screenshot_at=? WHERE task_id=?",
            ((datetime.now(UTC) - timedelta(days=45)).isoformat(), old["task_id"]),
        )

    base = "/api/settings/storage"
    screenshots = f"{base}/screenshots"
    assert client.get(base).status_code == 401
    assert client.post(f"{base}/backup").status_code == 401
    assert client.post(screenshots, json={}).status_code == 401
    assert client.get(screenshots, headers=AUTH, params={"retention_days": 0}).status_code == 422
    too_recent = {"cutoff": datetime.now(UTC).isoformat()}
    assert client.post(screenshots, headers=AUTH, json=too_recent).status_code == 409
    usage = client.get(base, headers=AUTH).json()
    assert usage["task_count"] == 2
    assert usage["instruction_bytes"] == 2 * len("修复测试".encode())
    assert usage["result_text_bytes"] > 0
    assert usage["screenshot_bytes"] == 2 * len(TEST_PNG)
    assert usage["wal_bytes"] > 0

    preview = client.get(screenshots, headers=AUTH, params={"retention_days": 30}).json()
    assert preview["count"] == 1
    assert preview["bytes"] == len(TEST_PNG)
    assert store.task_screenshot(old["task_id"]) == TEST_PNG
    backup = client.post(f"{base}/backup", headers=AUTH)
    assert backup.status_code == 200, backup.text
    assert "attachment" in backup.headers["content-disposition"]
    assert "no-store" in backup.headers["cache-control"]
    snapshot = tmp_path / "restored.db"
    snapshot.write_bytes(backup.content)

    cleanup = client.post(screenshots, headers=AUTH, json={"cutoff": preview["cutoff"]})
    assert cleanup.json() == {"count": 1, "bytes": len(TEST_PNG)}
    assert client.post(screenshots, headers=AUTH, json={"cutoff": preview["cutoff"]}).json() == {
        "count": 0,
        "bytes": 0,
    }
    task_url = f"/api/tasks/{old['task_id']}"
    assert client.get(f"{task_url}/screenshot", headers=AUTH).status_code == 404
    detail = client.get(task_url, headers=AUTH).json()
    assert detail["screenshot_status"] == "pruned"
    assert detail["status"] == "COMPLETED"
    assert detail["result_text"]["text"]
    assert detail["result_summary"]
    assert store.task_screenshot(recent["task_id"]) == TEST_PNG

    restored = Store(snapshot)
    try:
        saved = restored.get_task(old["task_id"])
        assert saved["screenshot_status"] == "captured"
        assert restored.task_result_text(saved) == detail["result_text"]
        assert restored.task_screenshot(old["task_id"]) == TEST_PNG
    finally:
        restored.close()


def finish(manager, store, backend):
    task = store.create_task(
        TaskRequest(
            agent="codex",
            terminal_id=store.list_terminals()[0]["terminal_id"],
            instruction="修复测试",
        )
    )[0]
    manager.tick()
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\n修复完成\nWorked for 2s • 01:01\n›")
    manager.tick()
    manager.tick()
    manager.tick()
    return store.get_task(task["task_id"])


def test_completion_captures_only_target_before_releasing_and_authenticated_image_is_persisted(
    screenshot_app,
):
    client, manager, store, backend, settings = screenshot_app
    capture = backend.screenshot

    def before_release(window):
        task = store.list_tasks()[0]
        assert task["reserved"] == 1
        assert task["status"] == "SENDING"
        assert window == backend.window
        return capture(window)

    backend.screenshot = before_release
    task = finish(manager, store, backend)
    assert task["status"] == "COMPLETED"
    assert task["screenshot_status"] == "captured"
    assert task["screenshot_at"]
    assert not task["reserved"]
    assert len(backend.screenshots) == 1
    path = f"/api/tasks/{task['task_id']}/screenshot"
    assert client.get(path).status_code == 401
    image = client.get(path, headers=AUTH)
    assert image.status_code == 200
    assert image.content == TEST_PNG
    assert image.headers["content-type"] == "image/png"
    assert "no-store" in image.headers["cache-control"]
    assert "png" not in client.get(f"/api/tasks/{task['task_id']}", headers=AUTH).json()
    with TestClient(create_app(settings, background=False)) as restarted:
        assert restarted.get(path, headers=AUTH).content == TEST_PNG
    assert all("screenshot" not in row["payload"] for row in store.pending_notifications(1e12))


def test_screenshot_failure_does_not_change_success_or_allow_text_leak(screenshot_app):
    client, manager, store, backend, _ = screenshot_app
    backend.fail_screenshot = True
    task = finish(manager, store, backend)
    assert task["status"] == "COMPLETED"
    assert task["screenshot_status"] == "failed"
    assert task["screenshot_error"]
    assert not task["reserved"]
    assert client.get(f"/api/tasks/{task['task_id']}/screenshot", headers=AUTH).status_code == 404


def test_transient_result_capture_failure_retries_before_completion_is_published(screenshot_app):
    client, manager, store, backend, _ = screenshot_app
    capture = backend.screenshot
    attempts = []

    def flaky(window):
        task = store.list_tasks()[0]
        assert task["reserved"] == 1 and task["status"] != "COMPLETED"
        attempts.append(window)
        if len(attempts) < 3:
            raise InputError("window renderer returned a blank image")
        return capture(window)

    backend.screenshot = flaky
    task = finish(manager, store, backend)
    assert task["status"] == "COMPLETED" and task["screenshot_status"] == "captured"
    assert attempts == [backend.window] * 3
    assert client.get(f"/api/tasks/{task['task_id']}/screenshot", headers=AUTH).content == TEST_PNG


def test_result_capture_gives_up_after_three_failures_and_releases_terminal(screenshot_app):
    _, manager, store, backend, _ = screenshot_app
    attempts = []

    def unavailable(window):
        attempts.append(window)
        raise InputError("window renderer rejected screenshot")

    backend.screenshot = unavailable
    task = finish(manager, store, backend)
    assert task["status"] == "COMPLETED" and task["screenshot_status"] == "failed"
    assert not task["reserved"]
    assert attempts == [backend.window] * 3


def test_result_capture_persists_native_probe_reason(screenshot_app, monkeypatch, caplog):
    _, manager, store, backend, _ = screenshot_app
    native = WindowsBackend()
    monkeypatch.setattr(native, "validate", lambda _: True)

    def minimized(args, **kwargs):
        raise subprocess.CalledProcessError(3, args, stderr=b"private process output")

    monkeypatch.setattr(subprocess, "run", minimized)
    backend.screenshot = native.screenshot
    task = finish(manager, store, backend)
    assert task["status"] == "COMPLETED" and task["screenshot_status"] == "failed"
    assert task["screenshot_error"] == "WINDOW_NOT_VISIBLE"
    assert f"Task {task['task_id']} screenshot failed" in caplog.text
    assert "3 attempt(s) (WINDOW_NOT_VISIBLE)" in caplog.text
    assert "private process output" not in caplog.text


def test_result_capture_does_not_repeat_a_timed_out_probe(screenshot_app):
    _, manager, store, backend, _ = screenshot_app
    attempts = []

    def timeout(window):
        attempts.append(window)
        raise InputError("window screenshot failed") from subprocess.TimeoutExpired("capture", 10)

    backend.screenshot = timeout
    task = finish(manager, store, backend)
    assert task["status"] == "COMPLETED" and task["screenshot_status"] == "failed"
    assert not task["reserved"]
    assert attempts == [backend.window]


def test_historical_task_without_image_returns_404(screenshot_app):
    client, _, store, _, _ = screenshot_app
    task = store.create_task(
        TaskRequest(
            agent="codex",
            terminal_id=store.list_terminals()[0]["terminal_id"],
            instruction="pending",
        )
    )[0]
    assert client.get(f"/api/tasks/{task['task_id']}/screenshot", headers=AUTH).status_code == 404
    assert client.get("/api/tasks/missing/screenshot", headers=AUTH).status_code == 404


def test_native_screenshot_rejects_recycled_target_before_starting_capture(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: False
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected capture")
    )
    with pytest.raises(InputError, match="目标窗口已变化"):
        backend.screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))


def test_native_screenshot_timeout_is_bounded_and_does_not_capture_desktop(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: True

    def timeout(*args, **kwargs):
        assert kwargs["timeout"] <= 10
        raise subprocess.TimeoutExpired("screenshot", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(InputError, match="窗口截图超时"):
        backend.screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))


@pytest.mark.parametrize(
    ("returncode", "message"),
    [
        (3, "目标窗口已最小化或隐藏，请恢复窗口后重新截图。"),
        (1, "截图进程执行失败，请重新打开终端控制台后重试。"),
    ],
)
def test_native_screenshot_reports_safe_probe_failure(monkeypatch, returncode, message):
    backend = WindowsBackend()
    monkeypatch.setattr(backend, "validate", lambda _: True)

    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(returncode, args, stderr=b"private process output")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(InputError) as exc_info:
        backend.screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))
    assert str(exc_info.value) == message
