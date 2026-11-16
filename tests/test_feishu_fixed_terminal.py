import json

import pytest

from terminal_agent.feishu_cards import FeishuCards
from terminal_agent.feishu_chat import FeishuChat
from terminal_agent.models import Agent, Observation, RawWindow, ScreenState
from terminal_agent.storage import Store

from .test_command_shortcuts import workspace
from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context


def pin(context):
    _, _, settings, cards, _ = context
    return click(cards, settings, workspace(context), "固定到此机器人")["card"]["data"]


def add_terminal(store):
    rows = store.sync_windows([
        RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend"),
        RawWindow(11, 21, "WindowsTerminal.exe", 2, "Frontend"),
    ])
    target = rows[1]["terminal_id"]
    store.observation(target, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "ready"))
    return target


def choose(cards, settings, content, terminal_id):
    control = next(
        b for b in buttons(content)
        if b.get("behaviors", [{}])[0].get("value", {}).get("terminal_id") == terminal_id
    )
    return cards.handle_action(settings, {"event_id": "replace-terminal"}, {
        "operator": {"open_id": "ou_owner"},
        "host": "im_message",
        "context": {"open_chat_id": "oc_private", "open_message_id": "om_card"},
        "action": {"tag": "button", "value": control["behaviors"][0]["value"]},
    })


def test_fixed_terminal_survives_restart_and_routes_menu_and_text(cards_context):
    store, target, settings, _, _ = cards_context
    pinned = pin(cards_context)
    assert "更换固定终端" in [b["text"]["content"] for b in buttons(pinned)]
    path = store.db.execute("PRAGMA database_list").fetchone()[2]
    restarted_store = Store(path)
    outgoing = []
    try:
        chat = FeishuChat(restarted_store, lambda *a: outgoing.append(a), lambda: 0.9)
        cards = FeishuCards(chat, lambda *a: outgoing.append(a))
        chat.cards = cards
        content = panel(cards, settings, outgoing)
        assert "Backend" in json.dumps(content)
        assert "发送任务" in [b["text"]["content"] for b in buttons(content)]
        cards.handle_menu(settings, {"event_id": "fixed-menu"}, {
            "operator": {"operator_id": {"open_id": "ou_owner"}},
            "event_key": "terminal_console",
        })
        assert "更换固定终端" in [
            b["text"]["content"] for b in buttons(outgoing[-1][2]["card"])
        ]
        result = chat.handle(
            settings, "ou_owner", "oc_private", "p2p", "fixed-task", "om_fixed", "任务：检查代码"
        )
        task = restarted_store.get_task(result["task_id"])
        assert task["terminal_id"] == target
        assert task["instruction"] == "检查代码"
    finally:
        restarted_store.close()


def test_card_replaces_fixed_terminal_and_old_cards_cannot_send(cards_context):
    store, _, settings, cards, outgoing = cards_context
    old = pin(cards_context)
    second = add_terminal(store)
    listing = click(cards, settings, old, "更换固定终端")["card"]["data"]
    changed = choose(cards, settings, listing, second)
    assert changed["toast"]["type"] == "success"
    assert "Frontend" in json.dumps(panel(cards, settings, outgoing))
    denied = click(cards, settings, old, "发送任务", form="不要发到旧终端")
    assert denied["toast"]["type"] == "error"
    denied = click(cards, settings, old, "回车")
    assert denied["toast"]["type"] == "error"
    assert not store.list_tasks()
    result = cards.chat.handle(
        settings, "ou_owner", "oc_private", "p2p", "changed-task", "om_changed", "任务：新任务"
    )
    assert store.get_task(result["task_id"])["terminal_id"] == second
    assert store.get_task(result["task_id"])["agent"] == "claude"


def test_replayed_pin_callback_cannot_undo_a_later_replacement(cards_context):
    store, _, settings, cards, outgoing = cards_context
    original = workspace(cards_context)
    pinned = click(cards, settings, original, "固定到此机器人")["card"]["data"]
    second = add_terminal(store)
    listing = click(cards, settings, pinned, "更换固定终端")["card"]["data"]
    choose(cards, settings, listing, second)
    replayed = click(cards, settings, original, "固定到此机器人")
    assert replayed["toast"]["type"] == "error"
    assert "Frontend" in json.dumps(panel(cards, settings, outgoing))


@pytest.mark.parametrize("invalid", ["closed", "agent_changed"])
def test_unavailable_fixed_terminal_requires_explicit_replacement(cards_context, invalid):
    store, target, settings, cards, outgoing = cards_context
    pin(cards_context)
    second = add_terminal(store)
    if invalid == "closed":
        store.sync_windows([RawWindow(11, 21, "WindowsTerminal.exe", 2, "Frontend")])
    else:
        store.observation(target, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "changed"))
    content = panel(cards, settings, outgoing)
    assert "固定终端不可用" in json.dumps(content, ensure_ascii=False)
    assert "发送任务" not in [b["text"]["content"] for b in buttons(content)]
    cards.chat.handle(
        settings, "ou_owner", "oc_private", "p2p", "invalid-task", "om_invalid", "任务：不得执行"
    )
    assert not store.list_tasks()
    listing = click(cards, settings, content, "更换固定终端")["card"]["data"]
    assert choose(cards, settings, listing, second)["toast"]["type"] == "success"
    assert "Frontend" in json.dumps(panel(cards, settings, outgoing))


def test_fixed_terminal_is_scoped_to_bot_and_revocation_clears_only_that_bot(cards_context):
    store, target, settings, cards, outgoing = cards_context
    old = pin(cards_context)
    other = settings.model_copy(update={"app_id": "cli_other"})
    store.bind_feishu(other.app_id, "ou_owner", "oc_private")
    other_workspace = click(
        cards, other, panel(cards, other, outgoing), "选择此终端"
    )["card"]["data"]
    click(cards, other, other_workspace, "固定到此机器人")
    second = add_terminal(store)
    listing = click(cards, settings, old, "更换固定终端")["card"]["data"]
    choose(cards, settings, listing, second)
    assert "Frontend" in json.dumps(panel(cards, settings, outgoing))
    assert "Backend" in json.dumps(panel(cards, other, outgoing))
    store.revoke_feishu_bindings(settings.app_id)
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    assert "选择此终端" in [
        b["text"]["content"] for b in buttons(panel(cards, settings, outgoing))
    ]
    result = cards.chat.handle(
        other, "ou_owner", "oc_private", "p2p", "other-task", "om_other", "任务：检查后端"
    )
    assert store.get_task(result["task_id"])["terminal_id"] == target


@pytest.mark.parametrize("invalid", ["wrong_owner", "expired", "revoked"])
def test_pin_respects_card_authorization(cards_context, invalid):
    store, _, settings, cards, outgoing = cards_context
    content = workspace(cards_context)
    if invalid == "expired":
        cards.clock = lambda: 10**12
    elif invalid == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    result = click(
        cards, settings, content, "固定到此机器人",
        user="ou_intruder" if invalid == "wrong_owner" else "ou_owner",
    )
    assert result["toast"]["type"] == "error"
    cards.clock = __import__("time").time
    store.bind_feishu(settings.app_id, "ou_owner", "oc_private")
    assert "选择此终端" in [
        b["text"]["content"] for b in buttons(panel(cards, settings, outgoing))
    ]
