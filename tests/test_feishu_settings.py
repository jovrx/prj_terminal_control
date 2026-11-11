import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.models import TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows
from .test_feishu import event, signed

AUTH = {"Authorization": "Bearer settings-test-token"}
VALUES = {
    "app_id": "cli_test",
    "app_secret": "private-new-app-secret",
    "verification_token": "verify-secret",
    "encrypt_key": "encryption-secret",
    "allowed_users": ["ou_allowed"],
    "allowed_chats": ["oc_allowed"],
    "event_callback_url": "https://agent.example.com/feishu/events",
}


@pytest.fixture
def configured_app(tmp_path):
    settings = Settings(database_path=str(tmp_path / "feishu.db"), api_token="settings-test-token")
    store = Store(settings.database_path)
    manager = Manager(settings, store, FakeWindows())
    manager.refresh()
    with TestClient(create_app(settings, store=store, manager=manager, background=False)) as client:
        yield client, store, manager
    store.close()


def save(client, values=None):
    return client.patch(
        "/api/settings/feishu", headers=AUTH, json=VALUES if values is None else values
    )


def test_authenticated_save_hides_secrets_and_persists_encrypted_for_restart(configured_app):
    client, store, manager = configured_app
    assert client.patch("/api/settings/feishu", json=VALUES).status_code == 401
    result = save(client)
    assert result.status_code == 200
    data = result.json()["feishu"]
    assert data["events_configured"] is True
    assert data["allowed_users"] == ["ou_allowed"]
    assert data["event_callback_url"] == VALUES["event_callback_url"]
    assert data["app_secret_configured"] is True
    for key in ("app_secret", "verification_token", "encrypt_key"):
        assert VALUES[key] not in result.text
        assert VALUES[key] not in client.get("/api/settings", headers=AUTH).text
        assert VALUES[key] not in client.get("/api/logs", headers=AUTH).text
        store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert VALUES[key].encode() not in Path(manager.settings.database_path).read_bytes()
    settings = Settings(
        database_path=manager.settings.database_path, api_token="settings-test-token"
    )
    with TestClient(create_app(settings, background=False)) as restarted:
        data = restarted.get("/api/settings", headers=AUTH).json()["feishu"]
        assert data["app_secret_configured"] is True
        assert data["allowed_chats"] == ["oc_allowed"]
        body, headers = signed(
            event(store.list_terminals()[0]["terminal_id"]), timestamp=str(int(time.time()))
        )
        response = restarted.post("/feishu/events", content=body, headers=headers)
        assert response.status_code == 200


def test_quick_tasks_validate_save_and_restore(configured_app):
    client, store, manager = configured_app
    quick = [{"label": "检查修改", "instruction": "检查当前 Git 修改并汇报问题。"}]
    assert save(client, {"quick_tasks": quick}).status_code == 200
    assert client.get("/api/settings", headers=AUTH).json()["feishu"]["quick_tasks"] == quick
    assert save(client, {"quick_tasks": quick * 7}).status_code == 422
    assert save(client, {"quick_tasks": [{"label": "", "instruction": "test"}]}).status_code == 422
    settings = Settings(
        database_path=manager.settings.database_path, api_token="settings-test-token"
    )
    with TestClient(create_app(settings, background=False)) as restarted:
        assert restarted.get("/api/settings", headers=AUTH).json()["feishu"]["quick_tasks"] == quick


def test_saved_config_immediately_accepts_authorized_tasks_and_blocks_wrong_sender(configured_app):
    client, store, manager = configured_app
    assert save(client).status_code == 200
    payload = event(store.list_terminals()[0]["terminal_id"])
    body, headers = signed(payload, timestamp=str(int(time.time())))
    response = client.post("/feishu/events", content=body, headers=headers)
    assert response.status_code == 200
    task = store.get_task(response.json()["task_id"])
    assert task["instruction"] == "修复登录\n增加测试"
    assert task["agent"] == "codex"
    assert not manager.backend.sent
    payload["event"]["sender"]["sender_id"]["open_id"] = "ou_intruder"
    body, headers = signed(payload, timestamp=str(int(time.time())))
    assert client.post("/feishu/events", content=body, headers=headers).status_code == 403
    manager.tick()
    manager.tick()
    assert manager.backend.sent == ["修复登录\n增加测试"]


def test_omitted_secret_is_retained_and_explicit_empty_secret_clears(configured_app):
    client, _, manager = configured_app
    assert save(client).status_code == 200
    assert save(client, {"allowed_chats": []}).json()["feishu"]["encrypt_key_configured"]
    response = save(client, {"encrypt_key": ""})
    assert response.status_code == 200
    assert not response.json()["feishu"]["events_configured"]
    assert not response.json()["feishu"]["encrypt_key_configured"]
    settings = Settings(
        database_path=manager.settings.database_path, api_token="settings-test-token"
    )
    with TestClient(create_app(settings, background=False)) as restarted:
        assert not restarted.get("/api/settings", headers=AUTH).json()["feishu"][
            "encrypt_key_configured"
        ]


def test_empty_allowlist_saved_from_ui_rejects_tasks(configured_app):
    client, store, _ = configured_app
    assert save(client, VALUES | {"allowed_users": []}).status_code == 200
    body, headers = signed(
        event(store.list_terminals()[0]["terminal_id"]), timestamp=str(int(time.time()))
    )
    assert client.post("/feishu/events", content=body, headers=headers).status_code == 403
    assert not store.list_tasks()


def test_encryption_failure_preserves_working_config(configured_app, monkeypatch):
    import win32crypt

    client, store, _ = configured_app
    assert save(client).status_code == 200
    previous = store.get_feishu_settings()

    def fail(*args):
        raise RuntimeError("private-secret must not be exposed")

    monkeypatch.setattr(win32crypt, "CryptProtectData", fail)
    response = save(client, {"encrypt_key": "new-secret"})
    assert response.status_code == 503
    assert "private-secret" not in response.text
    assert store.get_feishu_settings() == previous
    body, headers = signed(
        event(store.list_terminals()[0]["terminal_id"]), timestamp=str(int(time.time()))
    )
    assert client.post("/feishu/events", content=body, headers=headers).status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"webhook_url": "http://private-secret.invalid"},
        {"event_callback_url": "http://agent.example.com/feishu/events"},
        {"allowed_users": [" "]},
        {"app_secret": ["private-secret"]},
        {"unexpected": "private-secret"},
    ],
)
def test_invalid_config_never_leaks_input_or_changes_saved_values(configured_app, change):
    client, _, _ = configured_app
    assert save(client).status_code == 200
    response = save(client, change)
    assert response.status_code == 422
    assert "private-secret" not in response.text
    assert client.get("/api/settings", headers=AUTH).json()["feishu"]["events_configured"]


def test_active_tasks_block_config_replacement(configured_app):
    client, store, _ = configured_app
    store.create_task(
        TaskRequest(
            agent="codex", terminal_id=store.list_terminals()[0]["terminal_id"], instruction="work"
        )
    )
    assert save(client).status_code == 409


def test_new_credentials_reset_notification_token_without_sending(configured_app):
    client, _, _ = configured_app
    notifier = client.app.state.notifier
    notifier.token, notifier.token_expiry = "old-app-token", 1e12
    assert save(client).status_code == 200
    assert notifier.token == ""
    assert notifier.settings.app_secret == "private-new-app-secret"
