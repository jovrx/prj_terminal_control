"""Fleet behavior uses isolated databases, fake terminals and no external requests."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.feishu import EventError
from terminal_agent.feishu_settings import decrypt_settings, encrypt_settings, restore_feishu
from terminal_agent.models import Status, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows
from .test_feishu import event, signed

AUTH = {"Authorization": "Bearer fleet-test"}
BASE = "/api/settings/feishu"


@pytest.fixture
def fleet(tmp_path):
    settings = Settings(database_path=str(tmp_path / "fleet.db"), api_token="fleet-test")
    store = Store(settings.database_path)
    manager = Manager(settings, store, FakeWindows())
    manager.refresh()
    app = create_app(settings, store=store, manager=manager, background=False)
    with TestClient(app) as client:
        yield client, settings, store, manager
    store.close()


def add(client, **values):
    response = client.post(BASE + "/bots", headers=AUTH, json={"name": "第二机器人", **values})
    assert response.status_code == 201, response.text
    return response.json()["feishu_bots"][-1]


def test_default_and_additional_bot_secrets_roundtrip_and_versioned_storage(fleet):
    client, settings, store, _ = fleet
    assert (
        client.patch(
            BASE, headers=AUTH, json={"app_id": "cli_default", "app_secret": "default-secret"}
        ).status_code
        == 200
    )
    bot = add(client, app_id="cli_second", app_secret="second-secret")
    assert bot["bot_id"] != "default" and bot["app_secret_configured"]
    assert "second-secret" not in json.dumps(bot)
    assert client.get("/api/settings", headers=AUTH).json()["feishu_bots"][0]["bot_id"] == "default"
    persisted = decrypt_settings(store.get_feishu_settings())
    assert persisted["version"] == 2
    restored = Settings(database_path=settings.database_path, api_token="fleet-test")
    with TestClient(create_app(restored, background=False)) as restarted:
        assert len(restarted.get("/api/settings", headers=AUTH).json()["feishu_bots"]) == 2
        assert restored.feishu.app_secret == "default-secret"
        assert restored.feishu_bots[0].app_secret == "second-secret"
    path = BASE + "/bots/" + bot["bot_id"]
    assert client.patch(path, headers=AUTH, json={"name": "重命名"}).json()["feishu_bots"][1][
        "app_secret_configured"
    ]
    assert not client.patch(path, headers=AUTH, json={"app_secret": ""}).json()["feishu_bots"][1][
        "app_secret_configured"
    ]


def test_legacy_ciphertext_migrates_on_first_fleet_write(tmp_path):
    store = Store(tmp_path / "legacy.db")
    store.save_feishu_settings(
        encrypt_settings({"app_id": "cli_legacy", "app_secret": "legacy-secret"})
    )
    settings = Settings(api_token="fleet-test")
    try:
        with TestClient(create_app(settings, store=store, background=False)) as client:
            assert (
                client.get("/api/settings", headers=AUTH).json()["feishu_bots"][0]["app_id"]
                == "cli_legacy"
            )
            add(client)
            assert settings.feishu.app_secret == "legacy-secret"
            assert decrypt_settings(store.get_feishu_settings())["version"] == 2
    finally:
        store.close()


def test_duplicate_app_ids_rejected_without_changing_runtime_or_ciphertext(fleet):
    client, settings, store, _ = fleet
    client.patch(BASE, headers=AUTH, json={"app_id": "cli_unique"})
    before, config = store.get_feishu_settings(), settings.feishu
    response = client.post(
        BASE + "/bots", headers=AUTH, json={"name": "duplicate", "app_id": "cli_unique"}
    )
    assert response.status_code == 422
    assert store.get_feishu_settings() == before and settings.feishu is config
    bot = add(client, app_id="cli_other")
    response = client.patch(
        BASE + "/bots/" + bot["bot_id"], headers=AUTH, json={"app_id": "cli_unique"}
    )
    assert response.status_code == 422
    assert settings.feishu_bots[0].app_id == "cli_other"


def test_shared_shortcuts_apply_to_every_bot_and_are_strict(fleet):
    client, settings, _, _ = fleet
    add(client)
    quick = [{"label": "检查", "instruction": "检查当前项目"}]
    result = client.patch(BASE + "/shared", headers=AUTH, json={"quick_tasks": quick})
    assert result.status_code == 200
    assert all(bot["quick_tasks"] == quick for bot in result.json()["feishu_bots"])
    assert settings.feishu_bots[0].quick_tasks == settings.feishu.quick_tasks
    assert (
        client.patch(BASE + "/shared", headers=AUTH, json={"app_id": "cli_bad"}).status_code == 422
    )


def test_active_tasks_guard_connection_configuration_writes(fleet):
    client, _, store, _ = fleet
    bot = add(client)
    store.create_task(
        TaskRequest(
            agent="codex", terminal_id=store.list_terminals()[0]["terminal_id"], instruction="busy"
        )
    )
    path = BASE + "/bots/" + bot["bot_id"]
    for method, url, body in [
        ("post", BASE + "/bots", {"name": "blocked"}),
        ("patch", path, {"enabled": False}),
        ("delete", path, None),
        ("patch", BASE, {"app_id": "blocked", "quick_tasks": []}),
    ]:
        assert client.request(method, url, headers=AUTH, json=body).status_code == 409


@pytest.mark.parametrize("path", [BASE + "/shared", BASE])
def test_shortcuts_save_during_active_task_without_resetting_runtime(fleet, path):
    client, settings, store, _ = fleet
    add(client)
    task, _ = store.create_task(
        TaskRequest(
            agent="codex", terminal_id=store.list_terminals()[0]["terminal_id"], instruction="busy"
        )
    )
    runtimes = client.app.state.feishu_fleet.runtimes
    previous = {key: runtime.settings for key, runtime in runtimes.items()}
    for runtime in runtimes.values():
        runtime.chat.seen["existing-event"] = True
        runtime.enqueue_reply(runtime.settings, "queued-reply", "pending")
    catalogs = client.get("/api/settings", headers=AUTH).json()["feishu"]["shortcut_catalogs"]
    catalogs["codex"]["native"][0]["label"] = "运行中修改"
    catalogs["codex"]["category_order"] = ["git", "favorites", "native", "tasks"]
    catalogs["codex"]["favorites"] = [catalogs["codex"]["native"][0]["id"]]
    response = client.patch(path, headers=AUTH, json={"shortcut_catalogs": catalogs})
    assert response.status_code == 200, response.text
    assert store.get_task(task["task_id"]) == task
    assert all(bot["shortcut_catalogs"] == catalogs for bot in response.json()["feishu_bots"])
    for key, runtime in runtimes.items():
        assert runtime.settings is previous[key]
        assert "existing-event" in runtime.chat.seen
        assert runtime.replies.qsize() == 1
    assert settings.feishu.shortcut_catalogs.model_dump() == catalogs
    restored = Settings()
    restore_feishu(restored, store)
    assert restored.feishu.shortcut_catalogs.model_dump() == catalogs


def test_shared_shortcuts_reject_unknown_favorites_or_duplicate_categories(fleet):
    client, _, _, _ = fleet
    catalogs = client.get("/api/settings", headers=AUTH).json()["feishu"]["shortcut_catalogs"]
    for change in (
        {"favorites": ["missing"]},
        {"category_order": ["favorites", "native", "native", "git"]},
    ):
        changes = {**catalogs, "codex": catalogs["codex"] | change}
        result = client.patch(BASE + "/shared", headers=AUTH, json={"shortcut_catalogs": changes})
        assert result.status_code == 422
    saved = client.get("/api/settings", headers=AUTH).json()["feishu"]["shortcut_catalogs"]
    assert saved == catalogs


def test_pairing_and_reply_delivery_stay_with_origin_and_revoke_is_local(fleet, monkeypatch):
    client, settings, store, _ = fleet
    client.patch(
        BASE,
        headers=AUTH,
        json={
            "app_id": "cli_default",
            "app_secret": "default-secret",
            "event_transport": "websocket",
        },
    )
    bot = add(client, app_id="cli_second", app_secret="second-secret", event_transport="websocket")
    runtimes = client.app.state.feishu_fleet.runtimes
    sent = []
    for bot_id, runtime in runtimes.items():
        monkeypatch.setattr(
            runtime.notifier, "reply", lambda mid, content, owner=bot_id: sent.append((owner, mid))
        )
        monkeypatch.setattr(runtime.cards, "flush_results", lambda *args: None)
    code = client.post(BASE + "/bots/" + bot["bot_id"] + "/pairing", headers=AUTH).json()["command"]
    second = runtimes[bot["bot_id"]]
    payload = event(store.list_terminals()[0]["terminal_id"])
    payload["header"].update(app_id="cli_second")
    payload["event"]["message"].update(
        chat_type="p2p", message_id="om_pair", content=json.dumps({"text": code})
    )
    assert second.ingress.handle_websocket(payload)["handled"]
    assert store.feishu_bound("cli_second", "ou_allowed", "oc_allowed")
    assert not store.feishu_bound("cli_default", "ou_allowed", "oc_allowed")
    client.app.state.feishu_fleet.flush_notifications()
    assert sent == [(bot["bot_id"], "om_pair")]
    store.bind_feishu("cli_default", "ou_default", "oc_default")
    assert (
        client.delete(BASE + "/bots/" + bot["bot_id"] + "/pairing", headers=AUTH).status_code == 200
    )
    assert store.feishu_binding_count("cli_second") == 0
    assert store.feishu_binding_count("cli_default") == 1


def test_disabled_deleted_and_recredentialed_bots_discard_queued_operations(fleet, monkeypatch):
    client, _, store, _ = fleet
    bot = add(client, app_id="cli_second", app_secret="second-secret", event_transport="websocket")
    runtime = client.app.state.feishu_fleet.runtimes[bot["bot_id"]]
    executed = []
    monkeypatch.setattr(runtime.cards.projects, "deliver", lambda *args: executed.append(True))
    path = BASE + "/bots/" + bot["bot_id"]
    for patch in ({"app_secret": "rotated-secret"}, {"enabled": False}):
        runtime.enqueue_reply(runtime.settings, "om_queued", {"project_control": "operation"})
        assert client.patch(path, headers=AUTH, json=patch).status_code == 200
        client.app.state.feishu_fleet.flush_notifications()
        assert not executed
    with pytest.raises(EventError):
        runtime.ingress.handle_websocket(event("not-used"))
    assert client.delete(path, headers=AUTH).status_code == 200
    assert (
        client.post("/feishu/bots/" + bot["bot_id"] + "/events", content=b"{}").status_code == 404
    )
    assert client.delete(BASE + "/bots/default", headers=AUTH).status_code == 409


def test_credential_rotation_releases_stale_queue_capacity_immediately(fleet, monkeypatch):
    client, _, _, _ = fleet
    bot = add(client, app_id="cli_second", app_secret="old-secret")
    runtime = client.app.state.feishu_fleet.runtimes[bot["bot_id"]]
    for index in range(100):
        runtime.enqueue_reply(runtime.settings, f"om_old_{index}", "stale")
    assert runtime.replies.full()
    assert (
        client.patch(
            BASE + "/bots/" + bot["bot_id"], headers=AUTH, json={"app_secret": "new-secret"}
        ).status_code
        == 200
    )
    delivered = []
    monkeypatch.setattr(
        runtime.notifier, "reply", lambda message, content: delivered.append(content)
    )
    runtime.enqueue_reply(runtime.settings, "om_fresh", "fresh")
    client.app.state.feishu_fleet.flush_notifications()
    assert delivered == ["fresh"] and not runtime.reply_failed


def test_webhook_bot_routes_task_results_and_disabled_bot_rejects_events(fleet):
    client, _, store, _ = fleet
    bot = add(
        client,
        app_id="cli_second",
        verification_token="verify-secret",
        encrypt_key="encryption-secret",
        allowed_users=["ou_allowed"],
    )
    payload = event(store.list_terminals()[0]["terminal_id"])
    payload["header"]["app_id"] = "cli_second"
    body, headers = signed(payload, timestamp=str(int(time.time())))
    response = client.post(
        "/feishu/bots/" + bot["bot_id"] + "/events", content=body, headers=headers
    )
    assert response.status_code == 200, response.text
    route = store.feishu_task_route(response.json()["task_id"])
    assert route and route["app_id"] == "cli_second"


def test_connections_expose_all_bot_identities(fleet):
    client, _, _, _ = fleet
    bot = add(client, enabled=False)
    connections = client.get("/api/status", headers=AUTH).json()["feishu_connections"]
    assert [entry["bot_id"] for entry in connections] == ["default", bot["bot_id"]]
    assert connections[1]["state"] == "disabled" and not connections[1]["enabled"]


def test_runtime_processes_rescan_outbox_without_replying_raw_operation(fleet, monkeypatch):
    from .test_feishu_cards import click

    client, _, store, manager = fleet
    client.patch(BASE, headers=AUTH, json={"app_id": "cli_scan"})
    runtime = client.app.state.feishu_fleet.get("default")
    store.bind_feishu("cli_scan", "ou_owner", "oc_private")
    content = runtime.cards._listing(runtime.settings, "ou_owner", "oc_private")
    delivered = []
    monkeypatch.setattr(
        runtime.notifier, "send_card", lambda chat, content, **kw: delivered.append(content)
    )
    monkeypatch.setattr(
        runtime.notifier, "reply", lambda *a, **kw: pytest.fail("must process operation")
    )
    click(runtime.cards, runtime.settings, content, "刷新终端")
    runtime.flush()
    assert store.list_terminals()[0]["screen_state"] == "ready"
    assert len(delivered) == 1 and not runtime.reply_failed
    assert manager.backend.sent == []


def test_same_message_ids_on_two_bots_are_independent_and_results_use_origin(fleet, monkeypatch):
    client, _, store, _ = fleet
    credentials = {
        "app_secret": "fixture-secret",
        "verification_token": "verify-secret",
        "encrypt_key": "encryption-secret",
        "allowed_users": ["ou_allowed"],
    }
    client.patch(BASE, headers=AUTH, json={"app_id": "cli_default", **credentials})
    bot = add(client, app_id="cli_second", **credentials)
    runtimes = client.app.state.feishu_fleet.runtimes
    delivered = []
    for bot_id, runtime in runtimes.items():
        monkeypatch.setattr(
            runtime.notifier,
            "send_card",
            lambda chat, card, owner=bot_id, **kw: delivered.append((owner, chat)),
        )
        monkeypatch.setattr(runtime.notifier, "flush", lambda **kw: None)
    target = store.list_terminals()[0]["terminal_id"]
    task_ids = []
    for bot_id, app_id in (("default", "cli_default"), (bot["bot_id"], "cli_second")):
        payload = event(target)
        payload["header"]["app_id"] = app_id
        body, headers = signed(payload, timestamp=str(int(time.time())))
        path = "/feishu/events" if bot_id == "default" else f"/feishu/bots/{bot_id}/events"
        response = client.post(path, content=body, headers=headers)
        assert response.status_code == 200, response.text
        task_ids.append(response.json()["task_id"])
        store.transition(task_ids[-1], Status.CANCELLED, "fixture cancelled before execution")
        store.release(task_ids[-1], "fixture confirmed idle without terminal execution")
    assert len(set(task_ids)) == 2
    # Both origins are whitelist-authorized and deliberately have no private binding.
    assert (
        store.feishu_binding_count("cli_default") == store.feishu_binding_count("cli_second") == 0
    )
    client.app.state.feishu_fleet.flush_notifications()
    assert delivered == [("default", "oc_allowed"), (bot["bot_id"], "oc_allowed")]
    assert all(store.feishu_task_route(task)["last_status"] == "CANCELLED" for task in task_ids)


def test_rotating_credentials_revokes_durable_old_routes_and_contexts_but_rename_preserves(fleet):
    client, _, store, _ = fleet
    bot = add(client, app_id="cli_second", app_secret="old-secret")
    store.bind_feishu("cli_second", "ou_owner", "oc_private")
    store.save_feishu_card("old-card", {"app_id": "cli_second"}, time.time() + 600, time.time())
    task, _ = store.create_task(
        TaskRequest(
            agent="codex",
            terminal_id=store.list_terminals()[0]["terminal_id"],
            instruction="old task",
        ),
        feishu_origin={"app_id": "cli_second", "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    store.transition(task["task_id"], Status.CANCELLED, "fixture cancelled before execution")
    path = BASE + "/bots/" + bot["bot_id"]
    assert client.patch(path, headers=AUTH, json={"name": "new name"}).status_code == 200
    assert store.feishu_binding_count("cli_second") == 1 and store.feishu_task_route(
        task["task_id"]
    )
    assert client.patch(path, headers=AUTH, json={"app_secret": "new-secret"}).status_code == 200
    assert store.feishu_binding_count("cli_second") == 0
    assert store.feishu_card("old-card", time.time()) is None
    assert store.feishu_task_route(task["task_id"]) is None


def test_failed_atomic_save_retains_ciphertext_bindings_and_current_runtime(fleet, monkeypatch):
    client, _, store, _ = fleet
    bot = add(client, app_id="cli_second", app_secret="old-secret")
    store.bind_feishu("cli_second", "ou_owner", "oc_private")
    before = store.get_feishu_settings()
    runtime = client.app.state.feishu_fleet.runtimes[bot["bot_id"]]
    config = runtime.settings
    original = store.audit

    def fail_audit(*args):
        raise RuntimeError("test storage failure")

    monkeypatch.setattr(store, "audit", fail_audit)
    with pytest.raises(RuntimeError, match="test storage failure"):
        client.patch(
            BASE + "/bots/" + bot["bot_id"], headers=AUTH, json={"app_secret": "new-secret"}
        )
    assert store.get_feishu_settings() == before and runtime.settings is config
    assert store.feishu_binding_count("cli_second") == 1
    monkeypatch.setattr(store, "audit", original)


def test_legacy_unscoped_events_keep_duplicate_protection_after_upgrade(tmp_path):
    store = Store(tmp_path / "old-events.db")
    settings = Settings(
        api_token="fleet-test",
        feishu={
            "app_id": "cli_test",
            "verification_token": "verify-secret",
            "encrypt_key": "encryption-secret",
            "allowed_users": ["ou_allowed"],
        },
    )
    manager = Manager(settings, store, FakeWindows())
    manager.refresh()
    target = store.list_terminals()[0]["terminal_id"]
    old, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="legacy request"),
        event_id="evt1",
        message_id="om1",
    )
    store.transition(old["task_id"], Status.CANCELLED, "fixture cancelled before execution")
    try:
        with TestClient(
            create_app(settings, store=store, manager=manager, background=False)
        ) as client:
            body, headers = signed(event(target), timestamp=str(int(time.time())))
            response = client.post("/feishu/events", content=body, headers=headers)
            assert response.status_code == 200 and response.json() == {
                "task_id": old["task_id"],
                "duplicate": True,
            }
            assert len(store.list_tasks()) == 1
    finally:
        store.close()


def test_both_supervisors_send_only_their_credentials_and_reject_old_callbacks(fleet, monkeypatch):
    import io
    from types import SimpleNamespace

    from terminal_agent import feishu_ws

    client, _, store, _ = fleet
    client.patch(
        BASE,
        headers=AUTH,
        json={
            "app_id": "cli_default",
            "app_secret": "default-secret",
            "event_transport": "websocket",
        },
    )
    bot = add(client, app_id="cli_second", app_secret="second-secret", event_transport="websocket")
    processes = []

    def fake_process(*args, **kwargs):
        process = SimpleNamespace(stdin=io.StringIO(), stdout=io.StringIO(), poll=lambda: None)
        processes.append(process)
        return process

    class FakeReader:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def is_alive(self):
            return True

    monkeypatch.setattr(feishu_ws.subprocess, "Popen", fake_process)
    monkeypatch.setattr(feishu_ws.threading, "Thread", FakeReader)
    runtimes = client.app.state.feishu_fleet.runtimes
    try:
        client.app.state.feishu_fleet.tick()
        assert [json.loads(process.stdin.getvalue()) for process in processes] == [
            {"app_id": "cli_default", "app_secret": "default-secret"},
            {"app_id": "cli_second", "app_secret": "second-secret"},
        ]
        client.app.state.feishu_fleet.tick()
        assert len(processes) == 2
        second = runtimes[bot["bot_id"]]
        old = second.settings
        assert (
            client.patch(
                BASE + "/bots/" + bot["bot_id"], headers=AUTH, json={"enabled": False}
            ).status_code
            == 200
        )
        assert not second.websocket._dispatch(processes[1], old, {"event": event("ignored")})
        assert not store.list_tasks()
    finally:
        # The process and reader doubles never started OS resources.
        for runtime in runtimes.values():
            runtime.websocket.process = None


@pytest.mark.parametrize("transport", ["websocket", "webhook"])
def test_every_transport_bot_can_pair_and_open_project_terminal_cards(fleet, transport):
    client, _, store, _ = fleet
    bot = add(
        client,
        app_id="cli_cards",
        app_secret="fixture",
        verification_token="verify-secret",
        encrypt_key="encryption-secret",
        event_transport=transport,
    )
    runtime = client.app.state.feishu_fleet.runtimes[bot["bot_id"]]
    code = client.post(BASE + "/bots/" + bot["bot_id"] + "/pairing", headers=AUTH).json()["command"]
    payload = event(store.list_terminals()[0]["terminal_id"])
    payload["header"]["app_id"] = "cli_cards"
    payload["event"]["message"].update(
        chat_type="p2p", message_id="om_pair", content=json.dumps({"text": code})
    )
    if transport == "webhook":
        body, headers = signed(payload, timestamp=str(int(time.time())))
        result = client.post(
            f"/feishu/bots/{bot['bot_id']}/events", content=body, headers=headers
        ).json()
    else:
        result = runtime.ingress.handle_websocket(payload)
    assert result["handled"]
    runtime.replies.get_nowait()  # pairing text
    content = runtime.replies.get_nowait()[2]["card"]
    serialized = json.dumps(content, ensure_ascii=False)
    assert "新建项目" in serialized and "新建终端" in serialized
    if transport == "webhook":
        from .test_feishu_cards import buttons

        button = next(item for item in buttons(content) if item["text"]["content"] == "新建项目")
        payload["header"].update(event_type="card.action.trigger", event_id="card-open-project")
        payload["event"] = {
            "operator": {"open_id": "ou_allowed"},
            "action": {"value": button["behaviors"][0]["value"], "tag": "button"},
            "host": "im_message",
            "context": {"open_chat_id": "oc_allowed", "open_message_id": "om_card"},
        }
        body, headers = signed(payload, timestamp=str(int(time.time())))
        response = client.post(
            f"/feishu/bots/{bot['bot_id']}/events", content=body, headers=headers
        )
        assert response.status_code == 200
        assert response.json()["toast"]["type"] == "success"
        assert "callback_response" not in response.json()
