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


def panel(cards, settings, outgoing):
    cards.open(settings, "ou_owner", "oc_private", "om_incoming")
    return outgoing[-1][2]["card"]


def test_click_select_preset_form_and_durable_submit_dedup(cards_context):
    store, target, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    assert listing["schema"] == "2.0"
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    assert "Backend" in json.dumps(selected)
    selected = click(cards, settings, selected, "应用分类", fields={"shortcut_category": "tasks"})[
        "card"
    ]["data"]
    preset = click(cards, settings, selected, "运行测试")["card"]["data"]
    assert not store.list_tasks(), "presets fill the form; they never send terminal input"
    form = next(e for e in preset["body"]["elements"] if e["tag"] == "form")
    assert "测试" in next(e for e in form["elements"] if e["tag"] == "input")["default_value"]
    result = click(cards, settings, preset, "发送任务", form="执行测试", event_id="submit-1")
    assert "已提交" in result["toast"]["content"]
    task = store.list_tasks()[0]
    assert task["terminal_id"] == target
    assert task["instruction"] == "执行测试"
    # Re-delivery may use a new event ID or happen after a receiver restart.
    restarted = FeishuCards(cards.chat, cards.send)
    click(restarted, settings, preset, "发送任务", form="不得重复", event_id="submit-2")
    assert len(store.list_tasks()) == 1
    assert store.feishu_task_route(task["task_id"])["chat_id"] == "oc_private"


def test_wrong_owner_chat_expired_and_revoked_cards_do_not_act(cards_context):
    store, _, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    for changes in [{"user": "ou_other"}, {"chat": "oc_other"}]:
        result = click(cards, settings, listing, "选择此终端", **changes)
        assert result["toast"]["type"] == "error"
    cards.clock = lambda: 10**12
    assert click(cards, settings, listing, "选择此终端")["toast"]["type"] == "error"
    cards.clock = __import__("time").time
    store.revoke_feishu_bindings(settings.app_id)
    assert click(cards, settings, listing, "选择此终端")["toast"]["type"] == "error"
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    assert click(cards, settings, listing, "选择此终端")["toast"]["type"] == "error"
    assert not store.list_tasks()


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


def test_force_release_cannot_release_task_from_another_bound_conversation(cards_context):
    from terminal_agent.models import TaskRequest

    store, target, settings, cards, outgoing = cards_context
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="other private task"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_other", "chat_id": "oc_other"},
    )
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    assert "强制释放占用" not in [b["text"]["content"] for b in buttons(workspace)]
    # Forge the action, using the genuine workspace token for this conversation.
    forged = copy.deepcopy(workspace)
    control = next(b for b in buttons(forged) if b["text"]["content"] == "查看状态")
    token = control.pop("name").split("_")[1]
    control["behaviors"] = [
        {"type": "callback", "value": {"action": "force_release", "token": token}}
    ]
    assert click(cards, settings, forged, "查看状态")["toast"]["type"] == "error"
    assert store.get_task(task["task_id"])["reserved"]


def test_rebinding_cannot_turn_previous_feishu_task_into_local_task(cards_context):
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
    assert "强制释放占用" not in [b["text"]["content"] for b in buttons(workspace)]
    assert store.get_task(task["task_id"])["reserved"]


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
    failures[0] = False
    restarted.clock = lambda: 2000
    restarted.flush_results(settings, notifier)
    restarted.flush_results(settings, notifier)
    assert len(sent) == 1 and uploads == [png]
    assert sent[0][0] == "oc_private"
    assert "img_result" in json.dumps(sent[0][1])
    assert "img_result" in json.dumps(
        restarted.result_card(settings, "ou_owner", "oc_private", task_id)
    )
    assert not store.pending_feishu_results(settings.app_id, 2000)
    store.revoke_feishu_bindings(settings.app_id)
    store.feishu_result_attempt(task_id, status="")
    restarted.flush_results(settings, notifier)
    assert len(sent) == 1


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


def test_history_button_queues_then_captures_current_terminal_once(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import CaptureResult

    store, target, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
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


def test_one_screen_capture_explains_missing_scrollback_and_codex_inline_mode(cards_context):
    from types import SimpleNamespace

    from terminal_agent.scrollshot import CaptureResult

    _, _, settings, cards, outgoing = cards_context
    selected = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    click(cards, settings, selected, "多屏截图（最近3屏）", event_id="single-only")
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
    click(cards, settings, result, "多屏截图（最近3屏）", event_id="history-result")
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
    denied = click(cards, settings, selected, "多屏截图（最近3屏）", user="ou_other")
    assert denied["toast"]["type"] == "error" and len(outgoing) == count
    click(cards, settings, selected, "多屏截图（最近3屏）")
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
    click(cards, settings, selected, "多屏截图（最近3屏）")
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
    click(cards, settings, selected, "多屏截图（最近3屏）")

    def capture(*args):
        store.revoke_feishu_bindings(settings.app_id)
        return CaptureResult(b"private history", 3)

    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        SimpleNamespace(upload_image=lambda _: pytest.fail("binding revoked")),
        SimpleNamespace(history_screenshot=capture),
    )
