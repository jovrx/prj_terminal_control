import json
from types import SimpleNamespace

import pytest

from terminal_agent.config import FeishuSettings
from terminal_agent.feishu_cards import FeishuCards
from terminal_agent.feishu_chat import FeishuChat

from .test_api import AUTH
from .test_api import client as client
from .test_feishu_bots import AUTH as FLEET_AUTH
from .test_feishu_bots import BASE
from .test_feishu_bots import fleet as fleet
from .test_feishu_cards import buttons, click
from .test_projects import create


@pytest.fixture
def context(client, tmp_path, monkeypatch):
    session, store, manager = client
    directory = tmp_path / "project"
    directory.mkdir()
    child = directory / "src"
    child.mkdir()
    project = create(session, directory, "Target project").json()
    reads = []

    def working_directory(window):
        reads.append(window)
        return str(child)

    monkeypatch.setattr(manager.backend, "working_directory", working_directory, raising=False)
    settings = FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="test")
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    outgoing, delivered, errors = [], [], []
    chat = FeishuChat(store, lambda *args: outgoing.append(args), lambda: 0.9)
    cards = FeishuCards(chat, lambda *args: outgoing.append(args))
    chat.cards = cards
    notifier = SimpleNamespace(
        send_card=lambda chat, content, **kw: delivered.append(content),
        send_text=lambda chat, text, **kw: errors.append(text),
    )
    return SimpleNamespace(
        session=session,
        store=store,
        manager=manager,
        project=project,
        directory=child,
        settings=settings,
        cards=cards,
        outgoing=outgoing,
        delivered=delivered,
        errors=errors,
        notifier=notifier,
        reads=reads,
        target=store.list_terminals()[0]["terminal_id"],
    )


def open_and_detect(context, *, manual=False):
    c = context
    c.cards.open(c.settings, "ou_owner", "oc_private", "om_open")
    if manual:
        initial = next(p["card"] for _, _, p in reversed(c.outgoing) if "card" in p)
        click(c.cards, c.settings, initial, "检测项目归属")
    payload = c.outgoing[-1][2]
    assert "project_suggestions" in payload
    c.cards.project_suggestions.deliver(c.settings, payload, c.notifier, c.manager)
    return c.delivered[-1]


def test_open_automatically_queues_detection_and_confirmation_assigns_only_in_worker(context):
    c = context
    content = open_and_detect(c)
    assert len(c.reads) == 1
    assert c.store.get_terminal(c.target)["project_id"] is None
    visible = "\n".join(
        item["text"]["content"] for item in content["body"]["elements"] if item["tag"] == "div"
    )
    assert str(c.directory) in visible
    assert "Target project" in json.dumps(content)
    assert click(c.cards, c.settings, content, "归入此项目")["toast"]["type"] == "success"
    assert c.store.get_terminal(c.target)["project_id"] is None
    payload = c.outgoing[-1][2]
    c.cards.project_suggestions.deliver(c.settings, payload, c.notifier, c.manager)
    c.cards.project_suggestions.deliver(c.settings, payload, c.notifier, c.manager)
    assert c.store.get_terminal(c.target)["project_id"] == c.project["project_id"]
    assert len(c.reads) == 2
    assert "Target project" in json.dumps(c.delivered[-1])
    assert c.manager.backend.sent == []


def test_open_and_select_callbacks_never_read_terminal_directories(context):
    c = context
    c.cards.open(c.settings, "ou_owner", "oc_private", "om_open")
    initial = next(v[2]["card"] for v in c.outgoing if "card" in v[2])
    selected = click(c.cards, c.settings, initial, "选择此终端")["card"]["data"]
    assert "检测项目归属" in [b["text"]["content"] for b in buttons(selected)]
    assert c.reads == []


def test_returning_to_console_does_not_repeat_automatic_detection(context):
    c = context
    content = open_and_detect(c)
    before = len(c.outgoing)
    click(c.cards, c.settings, content, "返回终端")
    assert len(c.outgoing) == before
    c.cards.open(c.settings, "ou_owner", "oc_private", "om_another")
    assert len([p for _, _, p in c.outgoing if "project_suggestions" in p]) == 1


@pytest.mark.parametrize("change", ["cooldown", "project", "terminal", "bot"])
def test_automatic_detection_runs_again_after_cooldown_or_scope_change(context, change):
    from dataclasses import replace

    c = context
    c.cards.clock = lambda: 1000
    open_and_detect(c)
    # A new controller must retain the same cooldown through the shared store.
    c.cards = FeishuCards(c.cards.chat, c.cards.send, clock=lambda: 1001)
    c.cards.open(c.settings, "ou_owner", "oc_private", "om_suppressed")
    assert len([p for _, _, p in c.outgoing if "project_suggestions" in p]) == 1
    if change == "cooldown":
        c.cards.clock = lambda: 1600
    elif change == "project":
        create(c.session, c.directory, "Nested").raise_for_status()
    elif change == "terminal":
        window = c.manager.backend.windows[0]
        c.manager.backend.windows.append(replace(window, hwnd=window.hwnd + 1))
        c.manager.refresh()
    else:
        c.settings = c.settings.model_copy(update={"app_id": "cli_another"})
        c.store.bind_feishu(c.settings.app_id, "ou_owner", "oc_private")
    c.cards.open(c.settings, "ou_owner", "oc_private", "om_changed")
    assert len([p for _, _, p in c.outgoing if "project_suggestions" in p]) == 2


def test_auto_cooldown_does_not_expire_other_operation_deduplication(context):
    store = context.store
    assert store.claim_capture_request("screenshot-once", 1000)
    assert store.claim_capture_request("auto-scope", 1000, ttl_seconds=600)
    assert store.claim_capture_request("auto-scope", 1600, ttl_seconds=600)
    assert not store.claim_capture_request("screenshot-once", 1600)


@pytest.mark.parametrize("entry", ["message", "menu"])
def test_replayed_console_entry_does_not_send_more_cards_or_scans(context, entry):
    c = context

    def receive():
        if entry == "message":
            c.cards.chat.handle(
                c.settings, "ou_owner", "oc_private", "p2p", "event-replayed", "om_replayed", "终端"
            )
        else:
            c.cards.handle_menu(
                c.settings,
                {"event_id": "menu-replayed"},
                {
                    "event_key": "terminal_console",
                    "operator": {"operator_id": {"open_id": "ou_owner"}},
                },
            )

    receive()
    assert len(c.outgoing) == 2
    c.cards = FeishuCards(c.cards.chat, c.cards.send)
    c.cards.chat.cards = c.cards
    receive()
    assert len(c.outgoing) == 2


def test_empty_bound_auto_detection_is_silent_but_manual_detection_returns_result(context):
    c = context
    other = c.directory.parent.parent / "other"
    other.mkdir()
    project = create(c.session, other, "Other").json()
    c.store.set_feishu_project(c.settings.app_id, project["project_id"], expected=None)
    c.cards.open(c.settings, "ou_owner", "oc_private", "om_open")
    initial = c.outgoing[0][2]["card"]
    c.cards.project_suggestions.deliver(c.settings, c.outgoing[-1][2], c.notifier, c.manager)
    assert c.delivered == []
    click(c.cards, c.settings, initial, "检测项目归属")
    c.cards.project_suggestions.deliver(c.settings, c.outgoing[-1][2], c.notifier, c.manager)
    assert len(c.delivered) == 1
    assert "未发现可归入绑定项目的终端" in json.dumps(c.delivered[0], ensure_ascii=False)


@pytest.mark.parametrize(
    "change", ["directory", "assigned", "identity", "revoked", "rebound", "project", "nested"]
)
def test_confirmation_rechecks_scope_directory_and_original_window(context, monkeypatch, change):
    c = context
    content = open_and_detect(c)
    click(c.cards, c.settings, content, "归入此项目")
    payload = c.outgoing[-1][2]
    if change == "directory":
        other = c.directory / "other"
        other.mkdir()
        monkeypatch.setattr(c.manager.backend, "working_directory", lambda window: str(other))
    elif change == "assigned":
        c.store.assign_project(c.target, c.project["project_id"])
    elif change == "identity":
        c.store.db.execute("UPDATE terminals SET window_token=100 WHERE terminal_id=?", (c.target,))
        c.manager.backend.windows = []
    elif change == "revoked":
        c.store.revoke_feishu_bindings(c.settings.app_id)
    elif change == "project":
        other = c.directory.parent.parent / "other"
        other.mkdir()
        c.session.patch(
            f"/api/projects/{c.project['project_id']}",
            headers=AUTH,
            json={"directory": str(other)},
        ).raise_for_status()
    elif change == "nested":
        create(c.session, c.directory, "More specific project").raise_for_status()
    else:
        c.store.set_feishu_project(c.settings.app_id, c.project["project_id"], expected=None)
    c.cards.project_suggestions.deliver(c.settings, payload, c.notifier, c.manager)
    assert c.store.get_terminal(c.target)["project_id"] == (
        c.project["project_id"] if change == "assigned" else None
    )


def test_bound_empty_project_shows_only_matching_suggestions_and_enters_assigned_terminal(context):
    c = context
    c.store.set_feishu_project(c.settings.app_id, c.project["project_id"], expected=None)
    content = open_and_detect(c)
    assert "归入此项目" in [b["text"]["content"] for b in buttons(content)]
    click(c.cards, c.settings, content, "归入此项目")
    c.cards.project_suggestions.deliver(c.settings, c.outgoing[-1][2], c.notifier, c.manager)
    assert "发送任务" in [b["text"]["content"] for b in buttons(c.delivered[-1])]


def test_bound_project_never_offers_terminal_from_another_project(context):
    c = context
    other = c.directory.parent.parent / "other"
    other.mkdir()
    p = create(c.session, other, "Other project").json()
    c.store.set_feishu_project(c.settings.app_id, p["project_id"], expected=None)
    content = open_and_detect(c, manual=True)
    assert "Target project" not in json.dumps(content)
    assert "归入此项目" not in [b["text"]["content"] for b in buttons(content)]


@pytest.mark.parametrize("label", ["下一页", "重新检测", "手动选择", "归入此项目"])
def test_old_suggestion_actions_reject_changed_bot_project_binding(context, label):
    from terminal_agent.models import RawWindow

    c = context
    c.manager.backend.windows = [
        RawWindow(10 + i, 100 + i, "WindowsTerminal.exe", 1.0, f"Terminal {i}") for i in range(5)
    ]
    c.manager.refresh()
    content = open_and_detect(c)
    c.store.set_feishu_project(c.settings.app_id, c.project["project_id"], expected=None)
    queued = len(c.outgoing)
    result = click(c.cards, c.settings, content, label)
    assert result["toast"]["type"] == "error"
    assert len(c.outgoing) == queued
    assert all(t["project_id"] is None for t in c.store.list_terminals())


def test_unreadable_directory_explains_failure_and_allows_manual_assignment(context, monkeypatch):
    c = context

    def unavailable(window):
        raise OSError("unreadable")

    monkeypatch.setattr(c.manager.backend, "working_directory", unavailable)
    content = open_and_detect(c, manual=True)
    assert "归入此项目" not in [b["text"]["content"] for b in buttons(content)]
    response = click(c.cards, c.settings, content, "手动选择")
    assert "保存项目归属" in [b["text"]["content"] for b in buttons(response["card"]["data"])]


@pytest.mark.parametrize("invalid", ["wrong_owner", "expired"])
def test_suggestion_buttons_reject_wrong_owner_or_expired_cards(context, invalid):
    c = context
    content = open_and_detect(c)
    if invalid == "expired":
        c.cards.clock = lambda: 10**12
    response = click(
        c.cards,
        c.settings,
        content,
        "归入此项目",
        user="ou_intruder" if invalid == "wrong_owner" else "ou_owner",
    )
    assert response["toast"]["type"] == "error"
    assert c.store.get_terminal(c.target)["project_id"] is None


@pytest.mark.parametrize("confirming", [False, True])
def test_revocation_during_directory_read_prevents_assignment_and_delivery(
    context, monkeypatch, confirming
):
    c = context
    if confirming:
        content = open_and_detect(c)
        click(c.cards, c.settings, content, "归入此项目")
    else:
        c.cards.open(c.settings, "ou_owner", "oc_private", "om_open")
    payload = c.outgoing[-1][2]
    before = len(c.delivered)

    def revoked(window):
        c.store.revoke_feishu_bindings(c.settings.app_id)
        return str(c.directory)

    monkeypatch.setattr(c.manager.backend, "working_directory", revoked)
    c.cards.project_suggestions.deliver(c.settings, payload, c.notifier, c.manager)
    assert c.store.get_terminal(c.target)["project_id"] is None
    assert len(c.delivered) == before


def test_suggestions_paginate_and_confirm_the_terminal_on_that_page(context):
    from terminal_agent.models import RawWindow

    c = context
    c.manager.backend.windows = [
        RawWindow(10 + i, 100 + i, "WindowsTerminal.exe", 1.0, f"Terminal {i}") for i in range(5)
    ]
    c.manager.refresh()
    content = open_and_detect(c)
    assert len([b for b in buttons(content) if b["text"]["content"] == "归入此项目"]) == 4
    last = click(c.cards, c.settings, content, "下一页")["card"]["data"]
    control = next(b for b in buttons(last) if b["text"]["content"] == "归入此项目")
    token = control["behaviors"][0]["value"]["token"]
    target = c.store.feishu_card(token, c.cards.clock())["terminal_id"]
    click(c.cards, c.settings, last, "归入此项目")
    c.cards.project_suggestions.deliver(c.settings, c.outgoing[-1][2], c.notifier, c.manager)
    assert c.store.get_terminal(target)["project_id"] == c.project["project_id"]
    assert sum(t["project_id"] is not None for t in c.store.list_terminals()) == 1


def test_runtime_delivers_initial_card_before_automatic_suggestions_and_confirmation(
    fleet, tmp_path, monkeypatch
):
    session, _, store, manager = fleet
    session.patch(BASE, headers=FLEET_AUTH, json={"app_id": "cli_suggestions"}).raise_for_status()
    runtime = session.app.state.feishu_fleet.get("default")
    response = session.post(
        "/api/projects",
        headers=FLEET_AUTH,
        json={"name": "Runtime project", "directory": str(tmp_path)},
    )
    response.raise_for_status()
    project = response.json()
    reads, delivered = [], []

    def directory(window):
        reads.append(window)
        return str(tmp_path)

    monkeypatch.setattr(manager.backend, "working_directory", directory, raising=False)
    monkeypatch.setattr(
        runtime.notifier, "send_card", lambda chat, content, **kw: delivered.append(content)
    )
    monkeypatch.setattr(
        runtime.notifier, "reply", lambda mid, content: delivered.append(content["card"])
    )
    store.bind_feishu(runtime.settings.app_id, "ou_owner", "oc_private")
    runtime.cards.open(runtime.settings, "ou_owner", "oc_private", "om_open")
    assert reads == []
    runtime.flush()
    assert len(delivered) == 1 and reads == []
    runtime.flush()
    assert len(delivered) == 2 and len(reads) == 1
    click(runtime.cards, runtime.settings, delivered[-1], "归入此项目")
    runtime.flush()
    assert store.list_terminals()[0]["project_id"] == project["project_id"]
    assert manager.backend.sent == []
    assert not runtime.reply_failed
