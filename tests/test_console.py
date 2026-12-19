import json

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import FeishuSettings, Settings
from terminal_agent.models import TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows

AUTH = {"Authorization": "Bearer console-token"}


@pytest.fixture
def console(tmp_path):
    settings = Settings(
        database_path=str(tmp_path / "console.db"),
        api_token="console-token",
        feishu=FeishuSettings(app_secret="private-app-secret", encrypt_key="private-encrypt-key"),
    )
    store = Store(settings.database_path)
    manager = Manager(settings, store, FakeWindows())
    manager.refresh()
    with TestClient(create_app(settings, store=store, manager=manager, background=False)) as client:
        yield client, store, manager
    store.close()


def test_settings_are_authenticated_and_do_not_expose_secrets(console):
    client, _, _ = console
    assert client.get("/api/settings").status_code == 401
    assert client.patch("/api/settings", json={"timeout_seconds": 60}).status_code == 401
    response = client.get("/api/settings", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["editable"]["timeout_seconds"] == 1800
    assert response.json()["feishu"]["app_secret_configured"] is True
    assert "private-app-secret" not in response.text
    assert "private-encrypt-key" not in response.text
    assert "console-token" not in response.text


def test_recovery_settings_validate_limits_and_persist(console):
    client, store, manager = console
    defaults = client.get("/api/settings", headers=AUTH).json()["editable"]
    assert defaults["auto_recovery"]
    assert (defaults["recovery_min_minutes"], defaults["recovery_max_minutes"]) == (10, 30)
    assert (
        client.patch(
            "/api/settings",
            headers=AUTH,
            json={"recovery_min_minutes": 40, "recovery_max_minutes": 20},
        ).status_code
        == 422
    )
    response = client.patch(
        "/api/settings",
        headers=AUTH,
        json={
            "auto_recovery": False,
            "recovery_min_minutes": 12,
            "recovery_max_minutes": 25,
            "recovery_max_wait_hours": 48,
        },
    )
    assert response.status_code == 200
    assert not manager.settings.auto_recovery
    assert store.get_runtime_settings()["recovery_max_minutes"] == 25


def test_save_settings_applies_and_survives_recreation(console):
    client, store, manager = console
    response = client.patch(
        "/api/settings",
        headers=AUTH,
        json={"timeout_seconds": 120, "codex_command": "codex --model test"},
    )
    assert response.status_code == 200
    assert manager.settings.timeout_seconds == 120
    fresh_settings = Settings(
        database_path=manager.settings.database_path, api_token="console-token"
    )
    fresh_manager = Manager(fresh_settings, store, FakeWindows())
    with TestClient(
        create_app(fresh_settings, store=store, manager=fresh_manager, background=False)
    ) as restarted:
        data = restarted.get("/api/settings", headers=AUTH).json()
        assert data["editable"]["timeout_seconds"] == 120
        assert data["editable"]["codex_command"] == "codex --model test"


def test_detection_settings_apply_live_and_survive_restart(console):
    client, store, manager = console
    manager.backend.uia_timeout = 10
    response = client.patch(
        "/api/settings",
        headers=AUTH,
        json={"poll_seconds": 1, "stable_samples": 3, "uia_timeout_seconds": 6},
    )
    assert response.status_code == 200
    assert manager.settings.poll_seconds == 1 and manager.settings.stable_samples == 3
    assert manager.backend.uia_timeout == 6
    fresh = Settings(database_path=manager.settings.database_path, api_token="console-token")
    with TestClient(create_app(fresh, store=store, background=False)) as restarted:
        data = restarted.get("/api/settings", headers=AUTH).json()
        for key, expected in {
            "poll_seconds": 1,
            "stable_samples": 3,
            "uia_timeout_seconds": 6,
        }.items():
            assert data["editable"][key] == data["service"][key] == expected


@pytest.mark.parametrize(
    "body",
    [
        {"timeout_seconds": 0},
        {"poll_seconds": 0},
        {"stable_samples": 1},
        {"uia_timeout_seconds": 31},
        {"codex_command": "codex\nrun"},
        {"api_token": "replace"},
        {"host": "0.0.0.0"},
        {"detector_rules": {"codex_ready": "["}},
    ],
)
def test_invalid_settings_cannot_change_runtime(console, body):
    client, _, manager = console
    assert client.patch("/api/settings", headers=AUTH, json=body).status_code == 422
    assert manager.settings.timeout_seconds == 1800
    assert manager.settings.codex_command == "codex --no-alt-screen"


def test_settings_cannot_change_under_active_task(console):
    client, store, _ = console
    terminal_id = store.list_terminals()[0]["terminal_id"]
    store.create_task(TaskRequest(agent="codex", terminal_id=terminal_id, instruction="test"))
    assert (
        client.patch("/api/settings", headers=AUTH, json={"timeout_seconds": 120}).status_code
        == 409
    )


def test_console_is_public_but_contains_no_token_and_preserves_api_routes(console):
    client, _, _ = console
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert 'id="app"' in response.text
    assert "console-token" not in response.text
    assert client.get("/api/missing").status_code == 404
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/docs").status_code == 200


def test_runtime_override_storage_contains_no_credentials(console):
    client, store, _ = console
    client.patch("/api/settings", headers=AUTH, json={"timeout_seconds": 120})
    stored = json.dumps(store.get_runtime_settings())
    assert "timeout_seconds" in stored
    assert "private" not in stored and "token" not in stored


def test_shared_appearance_is_authenticated_validated_and_survives_runtime_updates(console):
    client, store, manager = console
    assert client.get("/api/appearance").json() == {"theme": "termlooper"}
    assert client.patch("/api/appearance", json={"theme": "blue"}).status_code == 401
    assert (
        client.patch("/api/appearance", headers=AUTH, json={"theme": "invalid"}).status_code == 422
    )
    assert client.patch("/api/appearance", headers=AUTH, json={"theme": "purple"}).json() == {
        "theme": "purple"
    }
    client.patch("/api/settings", headers=AUTH, json={"timeout_seconds": 120})
    assert client.get("/api/status", headers=AUTH).json()["appearance"] == {"theme": "purple"}
    with TestClient(
        create_app(manager.settings, store=store, manager=manager, background=False)
    ) as restarted:
        assert restarted.get("/api/appearance").json() == {"theme": "purple"}
    assert store.get_runtime_settings()["timeout_seconds"] == 120


def test_appearance_can_change_during_active_task_without_changing_runtime_settings(console):
    client, store, _ = console
    terminal = store.list_terminals()[0]
    store.create_task(
        TaskRequest(terminal_id=terminal["terminal_id"], agent="codex", instruction="x")
    )
    assert client.patch("/api/appearance", headers=AUTH, json={"theme": "dark"}).status_code == 200
    assert len(store.active_tasks()) == 1
    assert (
        client.patch("/api/settings", headers=AUTH, json={"timeout_seconds": 120}).status_code
        == 409
    )


def test_tray_summary_is_opt_in_authenticated_and_counts_only_available_windows(console):
    from terminal_agent.models import Agent, Observation, ScreenState, Status

    client, store, manager = console
    assert client.get("/api/status?tray=true").status_code == 401
    assert "tray" not in client.get("/api/status", headers=AUTH).json()

    def counts():
        return client.get("/api/status?tray=true", headers=AUTH).json()["tray"]

    terminal = store.list_terminals()[0]["terminal_id"]
    store.observation(terminal, Observation(Agent.CODEX, ScreenState.READY, 0.95, "ready"))
    assert counts() == dict(terminals=1, available=1, running=0, attention=0)
    manager.settings.minimum_confidence = 0.99
    assert counts()["available"] == 0
    manager.settings.minimum_confidence = 0.9
    store.db.execute("UPDATE terminals SET updated_at='2000-01-01T00:00:00Z'")
    assert counts()["available"] == 0
    store.observation(terminal, Observation(Agent.CODEX, ScreenState.READY, 1, "ready"))
    store.create_task(TaskRequest(agent="codex", terminal_id=terminal, instruction="private"))
    assert counts() == dict(terminals=1, available=0, running=1, attention=0)
    task = store.active_tasks()[0]
    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, "check")
    assert counts() == dict(terminals=1, available=0, running=0, attention=1)
