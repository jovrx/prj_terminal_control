import subprocess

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
    with pytest.raises(InputError, match="identity"):
        backend.screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))


def test_native_screenshot_timeout_is_bounded_and_does_not_capture_desktop(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: True

    def timeout(*args, **kwargs):
        assert kwargs["timeout"] <= 10
        raise subprocess.TimeoutExpired("screenshot", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(InputError, match="screenshot"):
        backend.screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))
