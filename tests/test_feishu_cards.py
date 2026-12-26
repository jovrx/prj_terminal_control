import copy
import json

import httpx
import pytest

from terminal_agent.config import FeishuSettings
from terminal_agent.feishu import FeishuIngress, Notifier
from terminal_agent.feishu_cards import FeishuCards
from terminal_agent.feishu_chat import FeishuChat
from terminal_agent.models import Agent, Observation, RawWindow, ScreenState, Status
from terminal_agent.storage import Store


def buttons(card):
    def walk(value):
        if isinstance(value, dict):
            if value.get("tag") == "button":
                yield value
            for child in value.values():
                yield from walk(child)
        elif isinstance(value, list):
            for child in value:
                yield from walk(child)

    return list(walk(card))


@pytest.fixture
def cards_context(tmp_path):
    store = Store(tmp_path / "cards.db")
    row = store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")])[0]
    store.observation(
        row["terminal_id"], Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
    )
    settings = FeishuSettings(event_transport="websocket", app_id="cli_test", app_secret="test")
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    outgoing = []
    chat = FeishuChat(store, lambda *args: outgoing.append(args), lambda: 0.9)
    cards = FeishuCards(chat, lambda *args: outgoing.append(args))
    chat.cards = cards
    try:
        yield store, row["terminal_id"], settings, cards, outgoing
    finally:
        store.close()


def click(
    cards,
    settings,
    card,
    label,
    *,
    event_id="click-1",
    form=None,
    fields=None,
    user="ou_owner",
    chat="oc_private",
):
    button = next(b for b in buttons(card) if b["text"]["content"] == label)
    action = {"tag": "button", "name": button.get("name", "")}
    if button.get("behaviors"):
        action["value"] = button["behaviors"][0]["value"]
    if form is not None or fields is not None:
        action["form_value"] = {"instruction": form or "", **(fields or {})}
    return cards.handle_action(
        settings,
        {"event_id": event_id},
        {
            "operator": {"open_id": user},
            "action": action,
            "host": "im_message",
            "context": {"open_chat_id": chat, "open_message_id": "om_card"},
        },
    )


def legacy_history_card(content):
    # Replay a previously issued card: the legacy callback remains supported.
    import copy

    from terminal_agent.feishu_cards import button

    content = copy.deepcopy(content)
    shot = next(b for b in buttons(content) if b["text"]["content"] == "查看截图")
    token = (
        shot["name"].split("_")[1] if shot.get("name") else shot["behaviors"][0]["value"]["token"]
    )
    content["body"]["elements"].append(button("多屏截图（最近3屏）", token, "history_screenshot"))
    return content


def panel(cards, settings, outgoing):
    cards.open(settings, "ou_owner", "oc_private", "om_incoming")
    return next(
        content["card"] for _, _, content in reversed(outgoing)
        if isinstance(content, dict) and "card" in content
    )


@pytest.mark.parametrize("selected", [False, True])
def test_explicit_rescan_reads_live_state_in_worker_and_returns_new_card(cards_context, selected):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.service import Manager

    from .helpers import FakeWindows

    store, target, settings, cards, outgoing = cards_context
    store.observation(target, Observation(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "old unknown"))
    content = panel(cards, settings, outgoing)
    if selected:
        content = click(cards, settings, content, "选择此终端")["card"]["data"]
    click(cards, settings, content, "重新识别" if selected else "刷新终端")
    payload = outgoing[-1][2]
    assert store.get_terminal(target)["screen_state"] == "unknown", "callback must not read UIA"
    backend = FakeWindows()
    backend.windows = [RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")]
    manager = Manager(Settings(), store, backend)
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))
    cards.deliver_rescan(settings, payload, notifier, manager)
    assert store.get_terminal(target)["screen_state"] == "ready"
    assert len(sent) == 1 and "Codex" in json.dumps(sent[0])
    assert backend.sent == []
    cards.deliver_rescan(settings, payload, notifier, manager)
    assert len(sent) == 1


@pytest.mark.parametrize("invalid", ["revoked", "expired", "wrong_user", "revoked_during_scan"])
def test_rescan_revalidates_authorization_and_does_not_deliver_stale_cards(cards_context, invalid):
    from types import SimpleNamespace

    store, _, settings, cards, outgoing = cards_context
    content = panel(cards, settings, outgoing)
    before = len(outgoing)
    result = click(
        cards,
        settings,
        content,
        "刷新终端",
        user="ou_other" if invalid == "wrong_user" else "ou_owner",
    )
    if invalid == "wrong_user":
        assert result["toast"]["type"] == "error" and len(outgoing) == before
        return
    payload = outgoing[-1][2]
    if invalid == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    elif invalid == "expired":
        cards.clock = lambda: payload["queued_at"] + 121

    def rescan(*args):
        assert invalid == "revoked_during_scan", "invalid requests must not read UIA"
        store.revoke_feishu_bindings(settings.app_id)

    notifier = SimpleNamespace(send_card=lambda *a, **kw: pytest.fail("must not deliver"))
    cards.deliver_rescan(settings, payload, notifier, SimpleNamespace(rescan=rescan))


def test_workspace_uses_buttons_for_favorites_and_other_shortcut_categories(cards_context):
    _, _, settings, cards, outgoing = cards_context
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    labels = {button["text"]["content"] for button in buttons(workspace)}
    assert {"常用命令", "更多命令"} <= labels
    assert {"原生命令", "常用任务", "Git"}.isdisjoint(labels)

    favorites = click(cards, settings, workspace, "常用命令", form="正在编辑的需求")["card"][
        "data"
    ]
    assert "/status 会话状态" in {button["text"]["content"] for button in buttons(favorites)}
    assert next(
        item for item in favorites["body"]["elements"] if item["tag"] == "form"
    )["elements"][0]["default_value"] == "正在编辑的需求"

    more = click(cards, settings, workspace, "更多命令", form="其他草稿")["card"]["data"]
    assert {"原生命令", "常用任务", "Git"} <= {
        button["text"]["content"] for button in buttons(more)
    }
    assert next(item for item in more["body"]["elements"] if item["tag"] == "form")["elements"][
        0
    ]["default_value"] == "其他草稿"


def test_click_select_shortcut_and_durable_submit_dedup(cards_context):
    store, target, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    assert listing["schema"] == "2.0"
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    assert "Backend" in json.dumps(selected)
    selected = click(cards, settings, selected, "更多命令")["card"]["data"]
    selected = click(cards, settings, selected, "常用任务", fields={"shortcut_category": "tasks"})[
        "card"
    ]["data"]
    result = click(cards, settings, selected, "运行测试", form="草稿", event_id="submit-1")
    assert "已提交" in result["toast"]["content"]
    task = store.list_tasks()[0]
    assert task["terminal_id"] == target
    expected = next(item.instruction for item in settings.quick_tasks if item.label == "运行测试")
    assert task["instruction"] == expected
    # Re-delivery may use a new event ID or happen after a receiver restart.
    restarted = FeishuCards(cards.chat, cards.send)
    click(restarted, settings, selected, "运行测试", form="不得重复", event_id="submit-2")
    assert len(store.list_tasks()) == 1
    assert store.feishu_task_route(task["task_id"])["chat_id"] == "oc_private"


def test_wrong_owner_chat_expired_and_revoked_cards_do_not_act(cards_context):
    store, _, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    for changes in [{"user": "ou_other"}, {"chat": "oc_other"}]:
        result = click(cards, settings, listing, "选择此终端", **changes)
        assert result["toast"]["type"] == "error"
    store.db.execute("UPDATE feishu_card_contexts SET expires=1")
    cards.clock = lambda: 10**12
    assert click(cards, settings, listing, "选择此终端")["toast"]["type"] == "error"
    cards.clock = __import__("time").time
    store.revoke_feishu_bindings(settings.app_id)
    assert click(cards, settings, listing, "选择此终端")["toast"]["type"] == "error"
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    assert click(cards, settings, listing, "选择此终端")["toast"]["type"] == "error"
    assert not store.list_tasks()


def test_old_workspace_still_refreshes_after_restart_and_rechecks_live_state(cards_context):
    store, target, settings, cards, outgoing = cards_context
    cards.clock = lambda: 100
    listing = panel(cards, settings, outgoing)
    workspace = click(cards, settings, listing, "选择此终端")["card"]["data"]
    restarted = FeishuCards(cards.chat, cards.send, clock=lambda: 100 + 30 * 86400)
    # Saving another card also runs expired-context cleanup.
    panel(restarted, settings, outgoing)
    store.observation(target, Observation(Agent.CODEX, ScreenState.BUSY, 0.99, "busy"))
    result = click(restarted, settings, workspace, "查看状态")
    assert result["toast"]["type"] == "success"
    assert "暂不可发送" in json.dumps(result["card"]["data"], ensure_ascii=False)
    rejected = click(restarted, settings, workspace, "发送任务", form="work")
    assert rejected["toast"]["type"] == "error" and not store.list_tasks()
    assert click(restarted, settings, listing, "选择此终端")["toast"]["type"] == "success"


def test_old_result_card_refreshes_current_task_state(result_context):
    store, settings, cards, task_id = result_context
    cards.clock = lambda: 100
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    cards.clock = lambda: 100 + 30 * 86400
    store.transition(task_id, Status.TIMEOUT, "task time limit reached; agent may still be running")
    refreshed = click(cards, settings, content, "刷新状态")
    assert refreshed["toast"]["type"] == "success"
    assert "超时，结果待确认" in json.dumps(refreshed["card"]["data"], ensure_ascii=False)


@pytest.mark.parametrize("invalid,expected", [
    ("expired", "卡片已过期"),
    ("revoked", "未获授权"),
    ("wrong_user", "不属于当前用户或会话"),
])
def test_invalid_card_reports_distinct_reason(cards_context, invalid, expected):
    store, _, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    if invalid == "expired":
        store.db.execute("UPDATE feishu_card_contexts SET expires=1")
    elif invalid == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    result = click(
        cards, settings, listing, "选择此终端",
        user="ou_other" if invalid == "wrong_user" else "ou_owner",
    )
    assert result["toast"]["type"] == "error"
    assert expected in result["toast"]["content"]
    assert "过期或此私聊" not in result["toast"]["content"]


def test_force_release_confirmation_expires_even_though_workspace_remains_valid(cards_context):
    from terminal_agent.models import TaskRequest

    store, target, settings, cards, outgoing = cards_context
    cards.clock = lambda: 100
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    confirmation = click(cards, settings, workspace, "强制释放占用")["card"]["data"]
    cards.clock = lambda: 221
    expired = click(cards, settings, confirmation, "确认强制释放")
    assert expired["toast"]["type"] == "error" and "过期" in expired["toast"]["content"]
    assert store.get_task(task["task_id"])["reserved"]
    assert click(cards, settings, workspace, "查看状态")["toast"]["type"] == "success"


def test_old_card_never_targets_replacement_window_and_busy_form_is_rejected(cards_context):
    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    store.observation(target, Observation(Agent.CODEX, ScreenState.BUSY, 0.99, "busy"))
    assert click(cards, settings, selected, "发送任务", form="work")["toast"]["type"] == "error"
    store.sync_windows([RawWindow(10, 21, "WindowsTerminal.exe", 2, "Replacement")])
    assert click(cards, settings, selected, "发送任务", form="work")["toast"]["type"] == "error"
    assert not store.list_tasks()


def test_reserved_ready_terminal_card_explains_old_task_and_refreshes_after_release(cards_context):
    from terminal_agent.models import TaskRequest

    store, target, settings, cards, outgoing = cards_context
    old_task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="old task")
    )
    store.transition(
        old_task["task_id"], Status.NEEDS_MANUAL_CHECK, "fixture: aborted before paste"
    )
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    serialized = json.dumps(workspace, ensure_ascii=False)
    assert "待人工检查" in serialized and "仍占用" in serialized
    assert old_task["task_id"][:8] in serialized
    assert "请确认终端空闲且已识别" not in serialized
    assert next(b for b in buttons(workspace) if b["text"]["content"] == "发送任务")["disabled"]
    assert "old task" not in serialized
    store.release(old_task["task_id"], "verified idle")
    refreshed = click(cards, settings, workspace, "查看状态")["card"]["data"]
    assert not next(b for b in buttons(refreshed) if b["text"]["content"] == "发送任务")["disabled"]


def test_force_release_requires_confirmation_queues_work_and_keeps_busy_gate(cards_context):
    from types import SimpleNamespace

    from terminal_agent.models import TaskRequest
    from terminal_agent.service import Manager

    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))
    for status in [Status.LOCATING, Status.READY, Status.SENDING, Status.RUNNING]:
        store.transition(task["task_id"], status, "fixture")
    store.observation(target, Observation(Agent.CODEX, ScreenState.BUSY, 0.99, "busy"))
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    confirmation = click(cards, settings, workspace, "强制释放占用")["card"]["data"]
    assert "不会中断" in json.dumps(confirmation, ensure_ascii=False)
    assert store.get_task(task["task_id"])["reserved"] == 1
    assert (
        click(cards, settings, confirmation, "确认强制释放", user="ou_intruder")["toast"]["type"]
        == "error"
    )
    assert not any(isinstance(v[2], dict) and "force_release" in v[2] for v in outgoing)
    result = click(cards, settings, confirmation, "确认强制释放")
    assert "请求" in result["toast"]["content"]
    assert store.get_task(task["task_id"])["reserved"] == 1, "callback must not wait for Manager"
    payload = outgoing[-1][2]
    from terminal_agent.config import Settings

    manager = Manager(Settings(), store, SimpleNamespace())
    manager.runtimes[task["task_id"]] = object()
    sent = []
    notifier = SimpleNamespace(send_card=lambda *args, **kw: sent.append(args))
    cards.deliver_force_release(settings, payload, notifier, manager)
    released = store.get_task(task["task_id"])
    assert released["status"] == "CANCELLED" and not released["reserved"]
    assert task["task_id"] not in manager.runtimes
    assert "正在执行" in json.dumps(sent[-1][1], ensure_ascii=False)
    assert next(b for b in buttons(sent[-1][1]) if b["text"]["content"] == "发送任务")["disabled"]
    # Confirmation replay cannot affect a later reservation on the same terminal.
    replacement, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="new")
    )
    cards.deliver_force_release(settings, payload, notifier, manager)
    assert store.get_task(replacement["task_id"])["reserved"] == 1


@pytest.mark.parametrize(
    "origin", ["other_bot", "other_conversation", "legacy_event", "removed_bot"]
)
def test_force_release_can_release_tasks_from_other_channels(cards_context, origin):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.models import TaskRequest
    from terminal_agent.service import Manager

    store, target, settings, cards, outgoing = cards_context
    source = {
        "app_id": settings.app_id if origin == "other_conversation" else "cli_source",
        "user_id": "ou_source",
        "chat_id": "oc_source",
    }
    store.bind_feishu(source["app_id"], source["user_id"], source["chat_id"])
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="other private task"),
        **(
            {"event_id": "legacy-event", "message_id": "legacy-message"}
            if origin == "legacy_event"
            else {"feishu_origin": source}
        ),
    )
    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, "restart fixture")
    if origin == "removed_bot":
        store.revoke_feishu_bindings(source["app_id"])
    route_before = store.feishu_task_route(task["task_id"])
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    assert "other private task" not in json.dumps(workspace)
    confirmation = click(cards, settings, workspace, "强制释放占用")["card"]["data"]
    assert store.get_task(task["task_id"])["reserved"] == 1
    assert (
        click(cards, settings, confirmation, "确认强制释放", user="ou_intruder")["toast"]["type"]
        == "error"
    )
    click(cards, settings, confirmation, "确认强制释放")
    payload = outgoing[-1][2]
    manager = Manager(Settings(), store, SimpleNamespace())
    sent = []
    cards.deliver_force_release(
        settings, payload, SimpleNamespace(send_card=lambda *args, **kw: sent.append(args)), manager
    )
    released = store.get_task(task["task_id"])
    assert released["reserved"] == 0 and released["status"] == "NEEDS_MANUAL_CHECK"
    assert released["feishu_managed"] == 1
    assert store.feishu_task_route(task["task_id"]) == route_before
    assert sent[-1][0] == "oc_private"
    audit = store.db.execute(
        "SELECT detail FROM audit WHERE task_id=? AND action='reservation_force_released'",
        (task["task_id"],),
    ).fetchone()[0]
    assert settings.app_id in audit and "ou_owner" in audit and "oc_private" in audit
    replacement, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="new reservation")
    )
    cards.deliver_force_release(
        settings, payload, SimpleNamespace(send_card=lambda *a, **kw: None), manager
    )
    assert store.get_task(replacement["task_id"])["reserved"] == 1


def test_rebinding_can_release_previous_task_without_changing_its_provenance(cards_context):
    from terminal_agent.models import TaskRequest

    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="original private task"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_old", "chat_id": "oc_old"},
    )
    store.revoke_feishu_bindings(settings.app_id)
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    assert "强制释放占用" in [b["text"]["content"] for b in buttons(workspace)]
    assert store.get_task(task["task_id"])["reserved"]
    assert store.get_task(task["task_id"])["feishu_managed"] == 1
    assert store.feishu_task_route(task["task_id"]) is None


@pytest.mark.parametrize("origin", ["routed", "legacy_event"])
def test_existing_feishu_tasks_migrate_provenance_and_keep_it_after_revoke(tmp_path, origin):
    from terminal_agent.models import TaskRequest

    database = tmp_path / "migration.db"
    store = Store(database)
    target = store.sync_windows([RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")])[0]
    kwargs = (
        {"feishu_origin": {"app_id": "cli_test", "user_id": "ou_old", "chat_id": "oc_old"}}
        if origin == "routed"
        else {"event_id": "evt", "message_id": "om_legacy"}
    )
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target["terminal_id"], instruction="work"), **kwargs
    )
    store.db.execute("ALTER TABLE tasks DROP COLUMN feishu_managed")
    store.close()
    migrated = Store(database)
    try:
        assert migrated.get_task(task["task_id"])["feishu_managed"] == 1
        migrated.revoke_feishu_bindings("cli_test")
    finally:
        migrated.close()
    restarted = Store(database)
    try:
        assert restarted.get_task(task["task_id"])["feishu_managed"] == 1
    finally:
        restarted.close()


def test_store_force_release_checks_exact_terminal_and_writes_atomic_history(cards_context):
    from terminal_agent.models import TaskRequest
    from terminal_agent.storage import Conflict

    store, target, _, _, _ = cards_context
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))
    with pytest.raises(Conflict):
        store.force_release(task["task_id"], "wrong-terminal", "confirmed")
    assert store.get_task(task["task_id"])["reserved"]
    result = store.force_release(task["task_id"], target, "Feishu user confirmed")
    assert result["status"] == "CANCELLED" and not result["reserved"]
    assert store.history(task["task_id"])[-1]["status"] == "CANCELLED"
    history_count = len(store.history(task["task_id"]))
    store.force_release(task["task_id"], target, "duplicate")
    assert len(store.history(task["task_id"])) == history_count


@pytest.mark.parametrize("invalidated", ["expired", "revoked", "other_app"])
def test_queued_force_release_rechecks_authorization(cards_context, invalidated):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.models import TaskRequest
    from terminal_agent.service import Manager

    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    confirm = click(cards, settings, workspace, "强制释放占用")["card"]["data"]
    click(cards, settings, confirm, "确认强制释放")
    payload = outgoing[-1][2]
    if invalidated == "expired":
        cards.clock = lambda: 10**12
    elif invalidated == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
        store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    else:
        settings = settings.model_copy(update={"app_id": "cli_other"})
    manager = Manager(Settings(), store, SimpleNamespace())
    # No notifier methods: invalidated actions must neither mutate nor send.
    cards.deliver_force_release(settings, payload, SimpleNamespace(), manager)
    assert store.get_task(task["task_id"])["reserved"]


@pytest.mark.parametrize("state", ["unknown", "closed"])
def test_confirmed_force_release_works_after_terminal_becomes_unavailable(cards_context, state):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.models import TaskRequest
    from terminal_agent.service import Manager

    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))
    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, "fixture")
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    confirm = click(cards, settings, workspace, "强制释放占用")["card"]["data"]
    if state == "closed":
        store.sync_windows([])
    else:
        store.observation(target, Observation(Agent.UNKNOWN, ScreenState.UNKNOWN, 0.1, "unknown"))
    click(cards, settings, confirm, "确认强制释放")
    sent = []
    cards.deliver_force_release(
        settings,
        outgoing[-1][2],
        SimpleNamespace(send_card=lambda *a, **kw: sent.append(a)),
        Manager(Settings(), store, SimpleNamespace()),
    )
    released = store.get_task(task["task_id"])
    assert released["status"] == "NEEDS_MANUAL_CHECK" and not released["reserved"]
    assert sent


def test_result_card_exposes_force_release_for_its_own_reservation(cards_context):
    store, _, settings, cards, outgoing = cards_context
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    result = click(cards, settings, workspace, "发送任务", form="work")["card"]["data"]
    assert click(cards, settings, result, "强制释放占用")["card"]["data"]
    assert store.list_tasks()[0]["reserved"]


def test_force_release_rolls_back_if_history_fails(cards_context, monkeypatch):
    from terminal_agent.models import TaskRequest

    store, target, _, _, _ = cards_context
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))

    def broken_record(*args):
        raise RuntimeError("fixture history unavailable")

    monkeypatch.setattr(store, "_record", broken_record)
    with pytest.raises(RuntimeError):
        store.force_release(task["task_id"], target, "confirmed")
    unchanged = store.get_task(task["task_id"])
    assert unchanged["status"] == task["status"] and unchanged["reserved"]


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"screen_state": "busy"}, "正在执行"),
        ({"agent": "unknown", "screen_state": "unknown", "confidence": 0.1}, "未识别"),
        ({"agent": "unknown", "reason": "unrecognized Codex status footer"}, "状态栏"),
        ({"updated_at": "invalid-time"}, "采样"),
        ({"confidence": 0.5}, "置信度"),
        ({"screen_state": "approval"}, "确认"),
    ],
)
def test_submit_block_reason_names_actual_condition(cards_context, changes, expected):
    store, target, _, cards, _ = cards_context
    terminal = next(t for t in store.list_terminals() if t["terminal_id"] == target) | changes
    assert expected in cards.chat.submit_block_reason(terminal, terminal["agent"])
    assert not cards.chat._can_submit(terminal, terminal["agent"])


def test_busy_workspace_without_reservation_offers_rescan_and_disabled_release(cards_context):
    store, target, settings, cards, outgoing = cards_context
    store.observation(target, Observation(Agent.CODEX, ScreenState.BUSY, 0.95, "running"))
    listing = panel(cards, settings, outgoing)
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    controls = {item["text"]["content"]: item for item in buttons(selected)}
    assert controls["发送任务"]["disabled"]
    assert "重新识别" in controls
    assert controls["强制释放占用"]["disabled"]
    assert "没有任务占用" in str(selected)


def test_workspace_screenshot_is_independent_of_task_form(cards_context):
    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    task_form = next(e for e in selected["body"]["elements"] if e.get("tag") == "form")
    assert "查看截图" not in {b["text"]["content"] for b in buttons(task_form)}
    shot = next(b for b in buttons(selected) if b["text"]["content"] == "查看截图")
    assert shot["behaviors"][0]["value"]["action"] == "screenshot"
    assert "form_action_type" not in shot
    result = click(cards, settings, selected, "查看截图", form="")
    assert result["toast"]["type"] == "success"
    assert outgoing[-1][2]["screenshot"]["kind"] == "workspace"
    assert not store.list_tasks()


def test_screenshot_callback_accepts_null_button_name(cards_context):
    from terminal_agent.feishu_cards import button

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    shot = next(b for b in buttons(selected) if b["text"]["content"] == "查看截图")
    token = shot["name"].split("_")[1] if shot.get("name") else (
        shot["behaviors"][0]["value"]["token"]
    )
    shot.clear()
    shot.update(button("查看截图", token, "screenshot"), name=None)
    result = click(cards, settings, selected, "查看截图")
    assert result["toast"]["type"] == "success"
    assert outgoing[-1][2]["screenshot"]
    assert not store.list_tasks()


def test_legacy_form_screenshot_remains_usable_with_empty_instruction(cards_context):
    from terminal_agent.feishu_cards import form_button

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    shot = next(b for b in buttons(selected) if b["text"]["content"] == "查看截图")
    token = shot["name"].split("_")[1] if shot.get("name") else (
        shot["behaviors"][0]["value"]["token"]
    )
    shot.clear()
    shot.update(form_button("查看截图", token, "screenshot"))
    result = click(cards, settings, selected, "查看截图", form="")
    assert result["toast"]["type"] == "success"
    assert outgoing[-1][2]["screenshot"]
    assert not store.list_tasks()


@pytest.mark.parametrize("instruction", ["", "   ", "x" * 1001])
def test_invalid_task_content_keeps_specific_error(cards_context, instruction):
    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    result = click(cards, settings, selected, "发送任务", form=instruction)
    assert result["toast"]["type"] == "error"
    assert "任务正文不能为空或超过 1000 字" in result["toast"]["content"]
    assert not store.list_tasks()


def test_invalid_callback_does_not_report_task_content_error(cards_context, caplog):
    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    shot = next(b for b in buttons(selected) if b["text"]["content"] == "查看截图")
    shot["behaviors"][0]["value"]["action"] = "unsupported"
    result = click(cards, settings, selected, "查看截图", form="private draft")
    assert result["toast"]["type"] == "error"
    assert "任务正文" not in result["toast"]["content"]
    assert "重新打开" in result["toast"]["content"]
    assert "Feishu card callback rejected" in caplog.text
    assert "private draft" not in caplog.text
    assert not store.list_tasks()


def test_screenshot_callback_only_enqueues_and_menu_opens_bound_private_chat(cards_context):
    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    result = click(cards, settings, selected, "查看截图")
    assert "稍后" in result["toast"]["content"]
    assert outgoing[-1][2]["screenshot"]
    cards.handle_menu(
        settings,
        {"event_id": "menu-1"},
        {"operator": {"operator_id": {"open_id": "ou_owner"}}, "event_key": "terminal_console"},
    )
    assert outgoing[-1][2]["chat_id"] == "oc_private"
    assert outgoing[-1][2]["card"]["schema"] == "2.0"


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("↑ 上一条历史", "up"), ("↓ 下一条历史", "down"), ("Esc", "esc"),
        ("回车", "enter"), ("Ctrl+C 中断", "ctrl_c"),
    ],
)
def test_terminal_key_buttons_enqueue_real_key_actions(cards_context, label, key):
    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    result = click(cards, settings, selected, label, event_id=f"key-{key}")
    assert "已请求" in result["toast"]["content"]
    assert outgoing[-1][2]["terminal_key"]
    assert outgoing[-1][2]["key"] == key


@pytest.mark.parametrize("invalid", [None, "revoked", "expired"])
@pytest.mark.parametrize("label,key", [("回车", "enter"), ("Ctrl+C 中断", "ctrl_c")])
def test_key_worker_delivers_once_and_respects_authorization(cards_context, invalid, label, key):
    from types import SimpleNamespace

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, label, event_id="key-once")
    payload = outgoing[-1][2]
    if invalid == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    elif invalid == "expired":
        cards.clock = lambda: payload["queued_at"] + 121
    calls, sent = [], []
    manager = SimpleNamespace(
        send_key=lambda terminal_id, key_agent, key, **kw: (
            calls.append((terminal_id, key_agent, key)) if kw["guard"]() else None
        )
    )
    notifier = SimpleNamespace(
        send_card=lambda *a, **kw: sent.append(a), send_text=lambda *a, **kw: sent.append(a)
    )
    cards.deliver_terminal_key(settings, payload, notifier, manager)
    cards.deliver_terminal_key(settings, payload, notifier, manager)
    assert calls == ([] if invalid else [(target, "codex", key)])
    assert not store.list_tasks()


@pytest.mark.parametrize(
    "label,key",
    [
        ("↑ 上一条历史", "up"), ("↓ 下一条历史", "down"), ("Esc", "esc"),
        ("回车", "enter"), ("Ctrl+C 中断", "ctrl_c"),
    ],
)
@pytest.mark.parametrize("after", ["busy", "unknown"])
def test_successful_key_does_not_report_task_availability(cards_context, label, key, after):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.service import Manager

    from .helpers import FakeWindows

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, label, event_id="key-feedback")
    payload = outgoing[-1][2]
    backend, calls = FakeWindows(), []

    def send_key(window, actual, **kwargs):
        calls.append(actual)
        store.observation(
            target,
            Observation(
                Agent.CODEX if after == "busy" else Agent.UNKNOWN,
                ScreenState.BUSY if after == "busy" else ScreenState.UNKNOWN,
                0.95 if after == "busy" else 0,
                "agent execution indicator" if after == "busy" else "temporary sampling failure",
            ),
        )

    backend.send_key = send_key
    manager = Manager(Settings(), store, backend)
    sent_cards, sent_text = [], []
    notifier = SimpleNamespace(
        send_card=lambda chat, content, **kw: sent_cards.append(content),
        send_text=lambda chat, text, **kw: sent_text.append(text),
    )
    cards.deliver_terminal_key(settings, payload, notifier, manager)
    cards.deliver_terminal_key(settings, payload, notifier, manager)
    assert calls == [key]
    assert not sent_cards
    assert len(sent_text) == 1 and "已发送" in sent_text[0]
    assert label.removeprefix("↑ ").removeprefix("↓ ") in sent_text[0]
    assert not store.list_tasks()


def test_enter_rechecks_revocation_after_waiting_for_manager(cards_context):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.service import Manager

    from .helpers import FakeWindows

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "回车", event_id="enter-revoked-wait")
    backend = FakeWindows()
    backend.send_key = lambda *a, **kw: pytest.fail("revoked Enter must not write")
    manager = Manager(Settings(), store, backend)
    original = manager.send_key

    def after_wait(*args, **kwargs):
        store.revoke_feishu_bindings(settings.app_id)
        return original(*args, **kwargs)

    manager.send_key = after_wait
    notifier = SimpleNamespace(
        send_card=lambda *a, **kw: pytest.fail("revoked delivery"), send_text=lambda *a, **kw: None
    )
    cards.deliver_terminal_key(settings, outgoing[-1][2], notifier, manager)


def test_verified_terminal_draft_allows_feishu_submit(cards_context):
    from terminal_agent.detector import Detector
    from terminal_agent.models import Screen

    store, target, settings, cards, outgoing = cards_context
    store.observation(
        target, Detector().detect(Screen(text="OpenAI Codex\n› old", cursor_offset=18))
    )
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    result = click(cards, settings, selected, "发送任务", form="new instruction")
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "new instruction"


def test_temporary_topmost_button_brings_to_front_and_worker_refreshes_card(cards_context):
    from types import SimpleNamespace

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "临时置顶", event_id="topmost-1")
    payload = outgoing[-1][2]
    assert payload["topmost"]
    sent, calls = [], []
    manager = SimpleNamespace(
        bring_to_front=lambda terminal_id: calls.append(terminal_id),
    )
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append((chat, content)))
    cards.deliver_topmost(settings, payload, notifier, manager)
    assert calls == [target]
    assert sent and "已调到前台" in json.dumps(sent[0][1], ensure_ascii=False)
    assert "不会保持始终置顶" in json.dumps(sent[0][1], ensure_ascii=False)
    cards.deliver_topmost(settings, payload, notifier, manager)
    assert calls == [target]


def test_ingress_routes_card_and_menu_events(cards_context):
    store, _, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    button = buttons(listing)[0]
    payload = {
        "schema": "2.0",
        "header": {
            "app_id": settings.app_id,
            "event_id": "callback",
            "event_type": "card.action.trigger",
        },
        "event": {
            "operator": {"open_id": "ou_owner"},
            "host": "im_message",
            "context": {"open_chat_id": "oc_private", "open_message_id": "om_card"},
            "action": {"tag": "button", "value": button["behaviors"][0]["value"]},
        },
    }
    ingress = FeishuIngress(settings, store, chat=cards.chat)
    result = ingress.handle_websocket(copy.deepcopy(payload))
    assert result["callback_response"]["card"]["data"]["schema"] == "2.0"
    payload["header"].update(event_type="application.bot.menu_v6", event_id="menu")
    payload["event"] = {
        "operator": {"operator_id": {"open_id": "ou_owner"}},
        "event_key": "terminal_console",
    }
    assert ingress.handle_websocket(payload)["handled"]


def test_card_listing_keeps_legacy_numbered_selection_working(cards_context):
    _, target, settings, cards, outgoing = cards_context
    panel(cards, settings, outgoing)
    result = cards.chat.handle(
        settings, "ou_owner", "oc_private", "p2p", "select-text", "om_text", "选择 1"
    )
    assert result["handled"]
    assert "已选中" in outgoing[-1][2]
    assert (
        cards.chat.conversations[(settings.app_id, "ou_owner", "oc_private")].terminal_id == target
    )


def test_card_and_multipart_image_delivery(cards_context):
    store, _, settings, _, _ = cards_context
    requests = []

    def server(request):
        requests.append(request)
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "fixture", "expire": 3600}
            )
        if request.url.path.endswith("/images"):
            assert "multipart/form-data" in request.headers["content-type"]
            assert b'name="image_type"' in request.content
            assert b"PNG fixture" in request.content
            return httpx.Response(200, json={"code": 0, "data": {"image_key": "img_fixture"}})
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        notifier = Notifier(settings, store, client=client)
        assert notifier.upload_image(b"PNG fixture") == "img_fixture"
        notifier.reply("om_card", {"card": {"schema": "2.0"}})
        notifier.send_card("oc_private", {"schema": "2.0"}, uuid="result-fixture")
    assert json.loads(requests[-2].content)["msg_type"] == "interactive"
    assert json.loads(requests[-1].content)["receive_id"] == "oc_private"


def test_completed_result_survives_receiver_restart_retries_and_respects_revocation(cards_context):
    from types import SimpleNamespace

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "发送任务", form="test")
    task_id = store.list_tasks()[0]["task_id"]
    for state in [Status.LOCATING, Status.READY, Status.SENDING]:
        store.transition(task_id, state, "fixture")
    png = b"\x89PNG\r\n\x1a\nfixture"
    store.transition(task_id, Status.COMPLETED, "fixture", screenshot=png)
    sent, uploads = [], []
    failures = [True]

    def send(chat_id, content, *, uuid):
        if failures[0]:
            raise RuntimeError("temporary delivery error")
        sent.append((chat_id, content, uuid))

    notifier = SimpleNamespace(
        upload_image=lambda image: uploads.append(image) or "img_result", send_card=send
    )
    restarted = FeishuCards(cards.chat, cards.send, clock=lambda: 1000)
    restarted.flush_results(settings, notifier)
    assert not sent
    assert store.feishu_task_route(task_id)["attempts"] == 1
    pending = restarted.result_card(settings, "ou_owner", "oc_private", task_id)
    assert pending["body"]["elements"][0]["tag"] == "img"
    assert store.get_task(task_id)["status"] == "COMPLETED"
    failures[0] = False
    restarted.clock = lambda: 2000
    restarted.flush_results(settings, notifier)
    restarted.flush_results(settings, notifier)
    assert len(sent) == 1 and uploads == [png]
    assert sent[0][0] == "oc_private"
    assert "img_result" in json.dumps(sent[0][1])
    assert "正在自动重试" not in json.dumps(sent[0][1], ensure_ascii=False)
    assert "img_result" in json.dumps(
        restarted.result_card(settings, "ou_owner", "oc_private", task_id)
    )
    assert not store.pending_feishu_results(settings.app_id, 2000)
    store.revoke_feishu_bindings(settings.app_id)
    store.feishu_result_attempt(task_id, status="")
    restarted.flush_results(settings, notifier)
    assert len(sent) == 1


@pytest.fixture
def result_context(cards_context):
    from terminal_agent.models import TaskRequest

    store, target, settings, cards, _ = cards_context
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="优化飞书卡片"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    for state in (Status.LOCATING, Status.READY, Status.SENDING):
        store.transition(task["task_id"], state, "fixture")
    return store, settings, cards, task["task_id"]


@pytest.mark.parametrize("entry", ["status_card", "workspace"])
def test_running_card_queues_multiple_requirements_for_the_same_terminal(
    result_context, cards_context, entry,
):
    from terminal_agent.config import Settings
    from terminal_agent.models import Screen
    from terminal_agent.service import Manager

    from .helpers import FakeWindows

    store, settings, cards, task_id = result_context
    store.transition(task_id, Status.RUNNING, "fixture")
    terminal_id = store.get_task(task_id)["terminal_id"]
    store.observation(terminal_id, Observation(Agent.CODEX, ScreenState.BUSY, 0.99, "busy"))
    if entry == "workspace":
        listing = panel(cards, settings, cards_context[-1])
        content = click(cards, settings, listing, "选择此终端")["card"]["data"]
    else:
        content = cards.result_card(settings, "ou_owner", "oc_private", task_id)

    form = next(element for element in content["body"]["elements"] if element["tag"] == "form")
    instruction = next(element for element in form["elements"] if element["tag"] == "input")
    assert "现在提交" in instruction["placeholder"]["content"]
    submit = next(button for button in buttons(form) if button["text"]["content"] == "追加需求")
    assert not submit.get("disabled", False)
    denied = click(cards, settings, content, "追加需求", form="外部输入", user="ou_intruder")
    assert denied["toast"]["type"] == "error"
    command = click(cards, settings, content, "追加需求", form="/clear", event_id="command")
    assert command["toast"]["type"] == "error"
    first = click(cards, settings, content, "追加需求", form="补充第一条", event_id="first")
    assert "已提交" in first["toast"]["content"]
    assert "当前任务完成后" in first["toast"]["content"]
    assert store.get_task(task_id)["status"] == Status.RUNNING
    click(cards, settings, content, "追加需求", form="补充第一条", event_id="retry")
    second = click(
        cards, settings, first["card"]["data"], "追加需求", form="补充第二条", event_id="second",
    )
    assert second["toast"]["type"] == "success"
    queued = {task["instruction"]: task for task in store.list_tasks(status=Status.QUEUED)}
    assert set(queued) == {"补充第一条", "补充第二条"}
    assert all(task["status"] == Status.QUEUED and not task["reserved"] for task in queued.values())
    assert [task["task_id"] for task in store.active_tasks()] == [task_id]

    backend = FakeWindows("OpenAI Codex\n• Working (esc to interrupt)")
    backend.window = RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")
    backend.windows = [backend.window]
    manager = Manager(Settings(stable_samples=2), store, backend)
    store.transition(task_id, Status.COMPLETED, "fixture")
    store.recover()
    manager.tick()
    assert not backend.sent
    backend.screen = Screen(text="OpenAI Codex v1\n›")
    manager.tick()
    manager.tick()
    assert backend.sent == ["补充第一条"]
    first_id = queued["补充第一条"]["task_id"]
    store.transition(first_id, Status.COMPLETED, "fixture")
    manager.tick()
    manager.tick()
    assert backend.sent == ["补充第一条", "补充第二条"]
    assert store.get_task(queued["补充第二条"]["task_id"])["reserved"]


def test_force_release_cancels_queued_requirements(result_context):
    store, settings, cards, task_id = result_context
    store.transition(task_id, Status.RUNNING, "fixture")
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    result = click(cards, settings, content, "追加需求", form="补充需求")
    assert result["toast"]["type"] == "success"
    queued = next(task for task in store.list_tasks() if task["status"] == Status.QUEUED)

    store.force_release(task_id, queued["terminal_id"], "fixture")

    assert store.get_task(queued["task_id"])["status"] == Status.CANCELLED
    assert not store.active_tasks()


@pytest.mark.parametrize("instruction", ["优化飞书卡片", "/status"])
def test_completed_result_card_displays_screenshot_and_followup_actions(
    result_context, instruction,
):
    store, settings, cards, task_id = result_context
    store.db.execute(
        "UPDATE tasks SET instruction=?,input_kind=? WHERE task_id=?",
        (instruction, "command" if instruction.startswith("/") else "task", task_id),
    )
    store.transition(
        task_id, Status.COMPLETED, "internal completion evidence",
        result_summary="完成四项优化\n168 项测试通过",
        screenshot=b"\x89PNG\r\n\x1a\nsaved screenshot",
    )
    store.feishu_result_image(task_id, "img_result")
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    assert "header" not in content
    assert content["body"]["elements"][0] == {
        "tag": "img", "img_key": "img_result",
        "alt": {"tag": "plain_text", "content": "终端执行结果截图"},
        "preview": True, "scale_type": "fit_horizontal",
    }
    assert [b["text"]["content"] for b in buttons(content)] == [
        "截取最近3屏", "新任务", "查看任务结果",
    ]
    assert "完成四项优化" not in json.dumps(content, ensure_ascii=False)
    assert store.get_task(task_id)["result_summary"] == "完成四项优化\n168 项测试通过"


def test_result_screenshot_history_and_new_task_remain_available_on_every_page(
    result_context, cards_context,
):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_command_shortcuts import input_value
    from .test_scrollshot import Viewport

    store, settings, cards, task_id = result_context
    target = store.get_task(task_id)["terminal_id"]
    saved = b"\x89PNG\r\n\x1a\nsaved"
    store.transition(task_id, Status.COMPLETED, "fixture", screenshot=saved)
    store.feishu_result_image(task_id, "img_result")
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    sent, captures = [], []
    viewport = Viewport(total=66)

    def capture(terminal_id, agent, **options):
        captures.append((terminal_id, agent, options))
        return capture_history(viewport, **options)

    manager = SimpleNamespace(history_screenshot=capture)
    notifier = SimpleNamespace(
        upload_image=lambda _: "img_history",
        send_card=lambda chat, card, **kw: sent.append(card),
    )
    denied = click(cards, settings, content, "新任务", user="ou_intruder")
    assert denied["toast"]["type"] == "error"
    opened = click(cards, settings, content, "新任务")["card"]["data"]
    assert input_value(opened) == ""
    assert store.list_tasks()[0]["task_id"] == task_id and len(store.list_tasks()) == 1

    click(cards, settings, content, "截取最近3屏", event_id="result-history")
    cards.deliver_history_screenshot(settings, cards_context[-1][-1][2], notifier, manager)
    assert captures[0] == (target, "codex", {})
    assert "累计已查看 3 页" in json.dumps(sent[-1], ensure_ascii=False)
    for total in (6, 9):
        opened = click(cards, settings, sent[-1], "新任务")["card"]["data"]
        assert input_value(opened) == ""
        click(cards, settings, sent[-1], "再往上查3页截图", event_id=f"result-older-{total}")
        cards.deliver_history_screenshot(settings, cards_context[-1][-1][2], notifier, manager)
        assert "cursor" in captures[-1][2]
        assert f"累计已查看 {total} 页" in json.dumps(sent[-1], ensure_ascii=False)
    assert [b["text"]["content"] for b in buttons(sent[-1])] == ["新任务"]
    assert store.task_screenshot(task_id) == saved


def test_result_card_does_not_invent_summary_or_offer_missing_saved_screenshot(result_context):
    store, settings, cards, task_id = result_context
    store.transition(
        task_id, Status.COMPLETED, "internal completion evidence",
        screenshot_error="window screenshot unavailable (RuntimeError)",
    )
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    visible = "\n".join(
        e["text"]["content"] for e in content["body"]["elements"] if e["tag"] == "div"
    )
    assert content["header"]["template"] == "green"
    assert "截图不可用" in visible and "暂无文字摘要" not in visible
    assert "internal completion evidence" not in visible and "RuntimeError" not in visible
    labels = [b["text"]["content"] for b in buttons(content)]
    assert "继续任务" in labels and "查看截图" not in labels


def test_result_card_explains_capture_failure_and_can_request_current_terminal(
    result_context, cards_context,
):
    from types import SimpleNamespace

    store, settings, cards, task_id = result_context
    store.transition(task_id, Status.COMPLETED, "fixture", screenshot_error="WINDOW_NOT_VISIBLE")
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    assert "最小化或隐藏" in json.dumps(content, ensure_ascii=False)
    denied = click(cards, settings, content, "截取当前终端", user="ou_intruder")
    assert denied["toast"]["type"] == "error"
    click(cards, settings, content, "截取当前终端")
    payload = cards_context[-1][-1][2]
    sent = []
    current = b"current terminal image"
    manager = SimpleNamespace(
        history_screenshot=lambda *_: SimpleNamespace(
            png=current, pages=2, cursor=None, reached_top=True,
        ),
    )
    notifier = SimpleNamespace(
        upload_image=lambda png: "img_current" if png == current else "img_wrong",
        send_card=lambda chat, card, **kw: sent.append((chat, card)),
    )
    cards.deliver_history_screenshot(settings, payload, notifier, manager)
    chat, card = sent[0]
    assert chat == "oc_private"
    assert "当前终端最近 2 屏" in json.dumps(card, ensure_ascii=False)
    assert "img_current" in json.dumps(card)
    assert store.get_task(task_id)["screenshot_status"] == "failed"


@pytest.mark.parametrize("reason,explanation", [
    ("service restarted; inspect terminal before releasing reservation", "服务重启"),
    ("execution/completion cannot be reliably confirmed", "无法可靠确认"),
    ("cannot read target terminal", "无法读取"),
])
def test_manual_check_card_explains_tracking_stop_instead_of_completion(
    result_context, reason, explanation,
):
    store, settings, cards, task_id = result_context
    store.mark_sent(task_id)
    store.transition(task_id, Status.NEEDS_MANUAL_CHECK, reason)
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    visible = "\n".join(
        e["text"]["content"] for e in content["body"]["elements"] if e["tag"] == "div"
    )
    assert "执行状态待确认" in visible
    assert "已跟踪" in visible and "耗时" not in visible
    assert "可能仍在执行" in visible and explanation in visible


def test_uncertain_running_task_does_not_send_premature_result_card(cards_context):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.models import Screen, TaskRequest
    from terminal_agent.service import Manager

    from .helpers import Clock, FakeWindows

    store, target, settings, cards, _ = cards_context
    backend, clock = FakeWindows(), Clock()
    backend.window = RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")
    backend.windows = [backend.window]
    manager = Manager(
        Settings(unknown_seconds=10, completion_stable_samples=2, completion_quiet_seconds=0),
        store, backend, clock=clock,
    )
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="修复状态跟踪"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    manager.tick()
    manager.tick()
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    backend.screen = Screen(text="temporary unrecognized output")
    manager.tick()
    clock.advance(11)
    manager.tick()
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda *a, **kw: sent.append(a), upload_image=lambda _: "img_result",
    )
    cards.flush_results(settings, notifier)
    cards.flush_results(settings, notifier)
    assert not sent
    content = cards.result_card(settings, "ou_owner", "oc_private", task["task_id"])
    visible = "\n".join(
        e["text"]["content"] for e in content["body"]["elements"] if e["tag"] == "div"
    )
    assert "继续跟踪" in visible and "跟踪已停止" not in visible
    backend.screen = Screen(text="OpenAI Codex\n• Working (esc to interrupt)")
    manager.tick()
    assert store.get_task(task["task_id"])["summary"] == "agent execution observed"
    backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\nDone\n›")
    manager.tick()
    manager.tick()
    cards.flush_results(settings, notifier)
    cards.flush_results(settings, notifier)
    assert len(sent) == 1
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize("instruction", ["优化飞书卡片", "/status"])
@pytest.mark.parametrize("status,color", [(Status.FAILED, "red"), (Status.TIMEOUT, "orange")])
def test_result_card_distinguishes_execution_failure_from_unconfirmed_timeout(
    result_context, instruction, status, color
):
    store, settings, cards, task_id = result_context
    store.db.execute(
        "UPDATE tasks SET instruction=?,input_kind=? WHERE task_id=?",
        (instruction, "command" if instruction.startswith("/") else "task", task_id),
    )
    store.transition(task_id, status, "raw internal reason")
    content = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    visible = "\n".join(
        e["text"]["content"] for e in content["body"]["elements"] if e["tag"] == "div"
    )
    assert content["header"]["template"] == color
    if status == Status.TIMEOUT:
        assert "结果待确认" in visible and "可能仍在执行" in visible
        assert "执行失败" not in visible
    else:
        assert "执行失败" in visible
    assert "raw internal reason" not in visible


def test_image_upload_failure_offers_retry_without_result_text(
    result_context, cards_context
):
    from types import SimpleNamespace

    store, settings, cards, task_id = result_context
    png = b"\x89PNG\r\n\x1a\nfixture"
    store.transition(
        task_id, Status.COMPLETED, "fixture", screenshot=png, result_summary="完成卡片优化"
    )
    sent = []

    def upload(_):
        raise RuntimeError("image permission denied")

    notifier = SimpleNamespace(
        upload_image=upload, send_card=lambda chat, content, **kw: sent.append(content)
    )
    assert cards.flush_results(settings, notifier)
    assert len(sent) == 1 and sent[0]["header"]["template"] == "green"
    visible = json.dumps(sent[0], ensure_ascii=False)
    assert "完成卡片优化" not in visible and "截图上传失败" in visible
    assert "image permission denied" not in visible
    assert store.get_task(task_id)["status"] == "COMPLETED"
    assert store.feishu_task_route(task_id)["last_status"] == "COMPLETED"
    assert not store.pending_feishu_results(settings.app_id, cards.clock())
    click(cards, settings, sent[0], "查看截图", event_id="retry-result-image")
    notifier.upload_image = lambda _: "img_recovered"
    cards.deliver_screenshot(settings, cards_context[-1][-1][2], notifier, SimpleNamespace())
    assert "img_recovered" in json.dumps(sent[-1])
    assert store.task_screenshot(task_id) == png


def test_running_task_screenshot_captures_exact_current_target(cards_context):
    from types import SimpleNamespace

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    status_card = click(cards, settings, selected, "发送任务", form="test")["card"]["data"]
    click(cards, settings, status_card, "查看截图")
    payload = outgoing[-1][2]
    captured, sent = [], []
    backend = SimpleNamespace(
        screenshot=lambda window: captured.append(window) or b"live screenshot"
    )
    notifier = SimpleNamespace(
        upload_image=lambda _: "img_live", send_card=lambda *args, **kw: sent.append(args)
    )
    cards.deliver_screenshot(settings, payload, notifier, backend)
    assert len(captured) == 1 and captured[0].hwnd == store.get_terminal(target)["hwnd"]
    assert "img_live" in json.dumps(sent[0][1])


@pytest.mark.parametrize("failure,expected", [
    ("capture", "未能截取目标窗口"),
    ("network", "连接飞书失败"),
    ("permission", "缺少上传图片权限"),
])
def test_screenshot_reports_which_step_failed(cards_context, failure, expected):
    from types import SimpleNamespace

    from terminal_agent.feishu import FeishuAPIError
    from terminal_agent.windows import InputError

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "查看截图")
    sent = []

    def capture(_):
        if failure == "capture":
            raise InputError("window identity changed")
        return b"screenshot"

    def api(request):
        if request.url.path.endswith("/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test", "expire": 3600}
            )
        if failure == "network":
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(403, json={"code": 99991672})

    with httpx.Client(transport=httpx.MockTransport(api)) as client:
        notifier = Notifier(settings, cards.store, client=client)
        notifier.wait = lambda _: False
        notifier.send_text = lambda chat, message, **kw: sent.append(message)
        with pytest.raises((InputError, httpx.ConnectError, FeishuAPIError)):
            cards.deliver_screenshot(
                settings, outgoing[-1][2], notifier, SimpleNamespace(screenshot=capture)
            )
    assert expected in sent[0]


def test_history_button_queues_then_captures_current_terminal_once(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import CaptureResult

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    selected = legacy_history_card(selected)
    label = "多屏截图（最近3屏）"
    assert any(b["text"]["content"] == label for b in buttons(selected))
    click(cards, settings, selected, label, event_id="history-1")
    payload = outgoing[-1][2]
    captured, sent, uploaded = [], [], []
    manager = SimpleNamespace(
        history_screenshot=lambda tid, agent: (
            captured.append((tid, agent)) or CaptureResult(b"long png", 3)
        )
    )
    notifier = SimpleNamespace(
        upload_image=lambda png: uploaded.append(png) or "img_long",
        send_card=lambda *args, **kw: sent.append(args),
    )
    cards.deliver_history_screenshot(settings, payload, notifier, manager)
    cards.deliver_history_screenshot(settings, payload, notifier, manager)
    assert captured == [(target, "codex")]
    assert uploaded == [b"long png"]
    assert len(sent) == 1 and sent[0][0] == "oc_private"
    content = json.dumps(sent[0][1], ensure_ascii=False)
    assert "3 屏" in content and "已回到底部" in content and "当前" in content


def test_history_continues_to_six_and_nine_without_reupload_or_double_click(cards_context):
    import io
    from types import SimpleNamespace

    from PIL import Image

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    _, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    viewport = Viewport(total=66)
    captured, sent, uploaded = [], [], []

    def capture(tid, agent, *, cursor=None):
        assert (tid, agent) == (target, "codex")
        captured.append(cursor)
        return capture_history(viewport, cursor=cursor)

    manager = SimpleNamespace(history_screenshot=capture)
    notifier = SimpleNamespace(
        upload_image=lambda png: uploaded.append(png) or "image",
        send_card=lambda chat, content, **kw: sent.append(content),
    )
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）", event_id="batch-1")
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    for batch in [2, 3]:
        previous = sent[-1]
        click(cards, settings, previous, "再往上查3页截图", event_id=f"batch-{batch}")
        payload = outgoing[-1][2]
        cards.deliver_history_screenshot(settings, payload, notifier, manager)
        cards.deliver_history_screenshot(settings, payload, notifier, manager)
        click(cards, settings, previous, "再往上查3页截图", event_id=f"double-{batch}")
        cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
        assert len(sent) == batch and len(captured) == batch
        assert f"累计已查看 {batch * 3} 页" in json.dumps(sent[-1], ensure_ascii=False)
        assert viewport.at_bottom()
    rows = []
    for png in uploaded:
        image = Image.open(io.BytesIO(png))
        rows.append([image.getpixel((0, y))[0] for y in range(0, image.height, 2)])
    assert rows == [list(range(42, 66)), list(range(21, 42)), list(range(21))]
    assert not buttons(sent[-1])
    assert "已到历史顶部" in json.dumps(sent[-1], ensure_ascii=False)


def test_changed_history_offers_restart_instead_of_uploading_stale_content(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import HistoryChanged, capture_history

    from .test_scrollshot import Viewport

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    sent, uploaded = [], []

    def capture(tid, agent, *, cursor=None):
        if cursor:
            raise HistoryChanged()
        return capture_history(Viewport(total=80))

    manager = SimpleNamespace(history_screenshot=capture)
    notifier = SimpleNamespace(
        upload_image=lambda png: uploaded.append(png) or "image",
        send_card=lambda chat, content, **kw: sent.append(content),
    )
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）", event_id="initial")
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    click(cards, settings, sent[-1], "再往上查3页截图", event_id="changed")
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    assert len(uploaded) == 1
    assert "变化" in json.dumps(sent[-1], ensure_ascii=False)
    assert [b["text"]["content"] for b in buttons(sent[-1])] == ["查看截图"]
    click(cards, settings, sent[-1], "查看截图", event_id="restart")
    cards.deliver_screenshot(
        settings, outgoing[-1][2], notifier, SimpleNamespace(screenshot=lambda _: b"fresh")
    )
    assert len(uploaded) == 2
    assert [b["text"]["content"] for b in buttons(sent[-1])] == ["查看截图"]


@pytest.mark.parametrize("failure", ["capture", "upload", "send"])
def test_failed_continuation_can_be_retried_with_stable_delivery_id(cards_context, failure):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history
    from terminal_agent.storage import Conflict

    from .test_scrollshot import Viewport

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    sent, messages, delivery_ids = [], [], []
    failing = False
    viewport = Viewport(total=80)

    def capture(tid, agent, *, cursor=None):
        if failing and failure == "capture":
            raise Conflict("暂时不可用，请重试。")
        return capture_history(viewport, cursor=cursor)

    def upload(png):
        if failing and failure == "upload":
            raise RuntimeError("transient upload error")
        return "image"

    def send(chat, content, *, uuid):
        delivery_ids.append(uuid)
        if failing and failure == "send":
            raise RuntimeError("response lost after send")
        sent.append(content)

    notifier = SimpleNamespace(
        upload_image=upload,
        send_card=send,
        send_text=lambda chat, message, **kw: messages.append(message),
    )
    manager = SimpleNamespace(history_screenshot=capture)
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）", event_id="first")
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    previous = sent[-1]
    failing = True
    click(cards, settings, previous, "再往上查3页截图", event_id="failed-page")
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    assert messages and len(sent) == 1
    failing = False
    click(cards, settings, previous, "再往上查3页截图", event_id="retry-page")
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    assert len(sent) == 2
    assert "累计已查看 6 页" in json.dumps(sent[-1], ensure_ascii=False)
    if failure == "send":
        assert delivery_ids[-2] == delivery_ids[-1]


@pytest.mark.parametrize("invalid", ["wrong_user", "expired", "revoked"])
def test_continuation_rechecks_actor_expiration_and_binding(cards_context, invalid):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    sent = []
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）", event_id="initial")
    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(
            upload_image=lambda png: "image",
            send_card=lambda chat, content, **kw: sent.append(content),
        ),
        SimpleNamespace(history_screenshot=lambda *args: capture_history(Viewport(total=80))),
    )
    if invalid == "expired":
        now = cards.clock()
        cards.clock = lambda: now + 24 * 3600 + 1
    before = len(outgoing)
    response = click(
        cards,
        settings,
        sent[0],
        "再往上查3页截图",
        event_id="continue",
        user="ou_other" if invalid == "wrong_user" else "ou_owner",
    )
    if invalid != "revoked":
        assert response["toast"]["type"] == "error" and len(outgoing) == before
        return
    store.revoke_feishu_bindings(settings.app_id)
    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(),
        SimpleNamespace(history_screenshot=lambda *a, **kw: pytest.fail("revoked continuation")),
    )


def test_one_screen_capture_explains_missing_scrollback_and_codex_inline_mode(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import CaptureResult

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(
        cards,
        settings,
        legacy_history_card(selected),
        "多屏截图（最近3屏）",
        event_id="single-only",
    )
    sent = []
    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(
            upload_image=lambda png: "image",
            send_card=lambda chat, content, **kw: sent.append(content),
        ),
        SimpleNamespace(history_screenshot=lambda *args: CaptureResult(b"single", 1)),
    )
    text = json.dumps(sent[0], ensure_ascii=False)
    assert "仅取得 1 屏" in text and "未生成多屏长图" in text
    assert "--no-alt-screen" in text and "新建" in text
    assert "已到历史顶部" not in text and "已回到底部" in text


def test_result_history_is_current_capture_and_single_screenshot_stays_saved(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import CaptureResult

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "发送任务", form="test")
    task_id = store.list_tasks()[0]["task_id"]
    for state in [Status.LOCATING, Status.READY, Status.SENDING]:
        store.transition(task_id, state, "fixture")
    saved = b"\x89PNG\r\n\x1a\noriginal saved screenshot"
    store.transition(task_id, Status.COMPLETED, "fixture", screenshot=saved)
    result = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    click(
        cards,
        settings,
        legacy_history_card(result),
        "多屏截图（最近3屏）",
        event_id="history-result",
    )
    captured, uploaded = [], []
    manager = SimpleNamespace(
        history_screenshot=lambda tid, agent: (
            captured.append(tid) or CaptureResult(b"current history", 2)
        )
    )
    notifier = SimpleNamespace(
        upload_image=lambda png: uploaded.append(png) or "image", send_card=lambda *a, **kw: None
    )
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    assert captured == [target] and uploaded == [b"current history"]
    assert store.task_screenshot(task_id) == saved
    click(cards, settings, result, "查看截图", event_id="original-single")
    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(screenshot=lambda _: pytest.fail("must use saved single screen")),
    )
    assert uploaded[-1] == saved


def test_history_revocation_expiration_and_forwarding_never_capture(cards_context):
    from types import SimpleNamespace

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    count = len(outgoing)
    denied = click(
        cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）", user="ou_other"
    )
    assert denied["toast"]["type"] == "error" and len(outgoing) == count
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）")
    payload = outgoing[-1][2]
    manager = SimpleNamespace(
        history_screenshot=lambda *a: pytest.fail("revoked or stale request must not scroll")
    )
    notifier = SimpleNamespace()
    cards.clock = lambda: payload["queued_at"] + 121
    cards.deliver_history_screenshot(settings, payload, notifier, manager)
    cards.clock = lambda: payload["queued_at"]
    store.revoke_feishu_bindings(settings.app_id)
    cards.deliver_history_screenshot(settings, payload, notifier, manager)


def test_history_restore_failure_is_reported_and_not_uploaded(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import RestoreError

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）")
    messages = []
    manager = SimpleNamespace(
        history_screenshot=lambda *a: (_ for _ in ()).throw(RestoreError("请手动回到底部"))
    )
    notifier = SimpleNamespace(
        upload_image=lambda _: pytest.fail("failed capture cannot be uploaded"),
        send_text=lambda chat, text, **kw: messages.append(text),
    )
    cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    assert "手动回到底部" in messages[0]


def test_history_revocation_after_capture_prevents_image_upload(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import CaptureResult

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, legacy_history_card(selected), "多屏截图（最近3屏）")

    def capture(*args):
        store.revoke_feishu_bindings(settings.app_id)
        return CaptureResult(b"private history", 3)

    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(upload_image=lambda _: pytest.fail("binding revoked")),
        SimpleNamespace(history_screenshot=capture),
    )


def test_single_screenshot_is_only_entry_and_offers_three_older_pages(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    _, target, settings, cards, outgoing = cards_context
    cards.clock = lambda: 100
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    assert [b["text"]["content"] for b in buttons(selected) if "截图" in b["text"]["content"]] == [
        "查看截图"
    ]
    click(cards, settings, selected, "查看截图", event_id="single-first")
    sent, uploaded = [], []
    notifier = SimpleNamespace(
        upload_image=lambda png: uploaded.append(png) or "image",
        send_card=lambda chat, content, **kw: sent.append(content),
    )
    viewport = Viewport(total=66)
    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(history_screenshot=lambda window, **kw: capture_history(viewport, **kw)),
    )
    assert [b["text"]["content"] for b in buttons(sent[-1])] == ["再往上查3页截图"]
    cards.clock = lambda: 100 + 3600
    manager = SimpleNamespace(
        history_screenshot=lambda tid, agent, **kw: capture_history(viewport, **kw)
    )
    for total in (4, 7, 9):
        response = click(cards, settings, sent[-1], "再往上查3页截图", event_id=f"older-{total}")
        assert response["toast"]["type"] == "success"
        cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
        assert f"累计已查看 {total} 页" in json.dumps(sent[-1], ensure_ascii=False)
    assert len(uploaded) == 4 and not buttons(sent[-1])


def test_first_older_page_rejects_output_changed_since_single_screen(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    sent, uploads = [], []
    notifier = SimpleNamespace(
        upload_image=lambda png: uploads.append(png) or "image",
        send_card=lambda chat, content, **kw: sent.append(content),
    )
    viewport = Viewport(total=66)
    click(cards, settings, selected, "查看截图")
    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(history_screenshot=lambda window, **kw: capture_history(viewport, **kw)),
    )
    viewport.total += 1
    original = viewport.view

    def changed():
        view = original()
        view.content_token = "new output"
        return view

    viewport.view = changed
    click(cards, settings, sent[-1], "再往上查3页截图", event_id="new-output")
    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(
            history_screenshot=lambda tid, agent, **kw: capture_history(viewport, **kw)
        ),
    )
    assert len(uploads) == 1
    assert "变化" in json.dumps(sent[-1], ensure_ascii=False)
    assert [b["text"]["content"] for b in buttons(sent[-1])] == ["查看截图"]


def test_first_older_page_is_consumed_once_and_partial_top_is_reported(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    sent, uploads = [], []
    notifier = SimpleNamespace(
        upload_image=lambda png: uploads.append(png) or "image",
        send_card=lambda chat, content, **kw: sent.append(content),
    )
    viewport = Viewport(total=11)
    click(cards, settings, selected, "查看截图")
    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(history_screenshot=lambda window, **kw: capture_history(viewport, **kw)),
    )
    first = sent[-1]
    manager = SimpleNamespace(
        history_screenshot=lambda tid, agent, **kw: capture_history(viewport, **kw)
    )
    for event in ["older-one", "older-double"]:
        click(cards, settings, first, "再往上查3页截图", event_id=event)
        cards.deliver_history_screenshot(settings, outgoing[-1][2], notifier, manager)
    assert len(sent) == len(uploads) == 2 and not buttons(sent[-1])
    text = json.dumps(sent[-1], ensure_ascii=False)
    assert "已到历史顶部" in text and "累计已查看 2 页" in text
    assert "未生成多屏长图" not in text


def test_single_screen_at_top_has_no_older_button(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "查看截图")
    sent = []
    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(
            upload_image=lambda _: "image",
            send_card=lambda chat, content, **kw: sent.append(content),
        ),
        SimpleNamespace(
            history_screenshot=lambda window, **kw: capture_history(Viewport(total=10), **kw)
        ),
    )
    assert not buttons(sent[-1])
    assert "已到历史顶部" in json.dumps(sent[-1], ensure_ascii=False)


def test_unverified_single_screen_offers_refresh_instead_of_unanchored_history(cards_context):
    from types import SimpleNamespace

    from terminal_agent.windows import InputError

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "查看截图")
    sent = []

    def capture(*a, **kw):
        raise InputError("cannot verify history")

    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(
            upload_image=lambda _: "image",
            send_card=lambda chat, content, **kw: sent.append(content),
        ),
        SimpleNamespace(history_screenshot=capture, screenshot=lambda window: b"single"),
    )
    assert [b["text"]["content"] for b in buttons(sent[-1])] == ["查看截图"]
    assert "无法校验历史位置" in json.dumps(sent[-1], ensure_ascii=False)


def test_saved_result_continuation_starts_current_history_without_skipping_bottom(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import capture_history

    from .test_scrollshot import Viewport

    store, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "发送任务", form="test")
    task_id = store.list_tasks()[0]["task_id"]
    for state in [Status.LOCATING, Status.READY, Status.SENDING]:
        store.transition(task_id, state, "fixture")
    saved = b"\x89PNG\r\n\x1a\nsaved"
    store.transition(task_id, Status.COMPLETED, "fixture", screenshot=saved)
    result = cards.result_card(settings, "ou_owner", "oc_private", task_id)
    click(cards, settings, result, "查看截图")
    sent, uploads = [], []
    notifier = SimpleNamespace(
        upload_image=lambda png: uploads.append(png) or "image",
        send_card=lambda chat, content, **kw: sent.append(content),
    )
    cards.deliver_screenshot(settings, outgoing[-1][2], notifier, SimpleNamespace())
    assert uploads == [saved]
    click(cards, settings, sent[-1], "再往上查3页截图", event_id="current-history")
    expected = capture_history(Viewport(total=66))
    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(
            history_screenshot=lambda tid, agent, **kw: capture_history(Viewport(total=66), **kw)
        ),
    )
    assert uploads[-1] == expected.png and store.task_screenshot(task_id) == saved
    assert "累计已查看 3 页" in json.dumps(sent[-1], ensure_ascii=False)


def test_single_screen_restore_failure_reports_manual_recovery(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import RestoreError

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "查看截图")
    messages = []

    def capture(*args, **kw):
        raise RestoreError("请手动回到底部")

    with pytest.raises(RestoreError):
        cards.deliver_screenshot(
            settings,
            outgoing[-1][2],
            SimpleNamespace(send_text=lambda chat, text, **kw: messages.append(text)),
            SimpleNamespace(history_screenshot=capture),
        )
    assert "手动回到底部" in messages[0]


def test_release_from_stale_workspace_does_not_offer_new_task(cards_context):
    from terminal_agent.models import TaskRequest

    store, tid, settings, cards, outgoing = cards_context
    request = TaskRequest(terminal_id=tid, agent="codex", instruction="test")
    first, _ = store.create_task(request)
    listing = panel(cards, settings, outgoing)
    workspace = click(cards, settings, listing, "选择此终端")["card"]["data"]
    store.force_release(first["task_id"], tid, "fixture")
    second, _ = store.create_task(request)
    rejected = click(cards, settings, workspace, "强制释放占用")
    assert rejected["toast"]["type"] == "error" and "card" not in rejected
    assert store.get_task(second["task_id"])["reserved"]
