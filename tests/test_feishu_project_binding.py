import json
from types import SimpleNamespace

import pytest

from terminal_agent.feishu_cards import FeishuCards
from terminal_agent.feishu_chat import FeishuChat
from terminal_agent.models import Agent, Observation, ScreenState, Status, TaskRequest
from terminal_agent.storage import Store

from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context
from .test_feishu_fixed_terminal import add_terminal, choose, menu


def project(store, target=None, name="Backend project"):
    result = store.create_project(name, f"D:/{name}", f"d:/{name.lower()}")
    if target:
        store.assign_project(target, result["project_id"])
    return result


def bind(context, name="Backend project"):
    _, _, settings, cards, _ = context
    _, listing = menu(context, "terminal_bind")
    return click(cards, settings, listing, f"绑定项目：{name}")["card"]["data"]


def test_project_menu_enters_single_terminal_and_survives_restart(cards_context):
    store, target, settings, _, _ = cards_context
    p = project(store, target)
    content = bind(cards_context)
    assert "发送任务" in [b["text"]["content"] for b in buttons(content)]
    assert "更换绑定项目" not in [b["text"]["content"] for b in buttons(content)]
    restarted = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    outgoing = []
    try:
        chat = FeishuChat(restarted, lambda *args: outgoing.append(args), lambda: 0.9)
        cards = FeishuCards(chat, lambda *args: outgoing.append(args))
        chat.cards = cards
        content = panel(cards, settings, outgoing)
        assert "发送任务" in [b["text"]["content"] for b in buttons(content)]
        assert restarted.feishu_project(settings.app_id) == {"project_id": p["project_id"]}
        result = chat.handle(
            settings, "ou_owner", "oc_private", "p2p", "project-task", "om_project", "任务：检查"
        )
        assert restarted.get_task(result["task_id"])["terminal_id"] == target
    finally:
        restarted.close()


def test_project_terminal_menu_keeps_release_in_management(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project(store, target)
    bind(cards_context)
    task, _ = store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="work"))
    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, "fixture")
    _, content = menu(cards_context, "terminal_console")
    visible = [
        element for element in content["body"]["elements"]
        if element["tag"] != "collapsible_panel"
    ]
    assert "强制释放占用" not in [b["text"]["content"] for b in buttons(visible)]
    management = next(
        element for element in content["body"]["elements"]
        if element["tag"] == "collapsible_panel"
        and element["header"]["title"]["content"] == "终端管理"
    )
    assert management["expanded"] is False
    release = next(b for b in buttons(management) if b["text"]["content"] == "强制释放占用")
    assert not release.get("disabled", False)
    confirmation = click(cards, settings, management, "强制释放占用")["card"]["data"]
    assert store.get_task(task["task_id"])["reserved"]
    click(cards, settings, confirmation, "确认强制释放")
    sent = []
    cards.deliver_force_release(
        settings,
        outgoing[-1][2],
        SimpleNamespace(send_card=lambda chat, content, **kwargs: sent.append(content)),
        SimpleNamespace(lock=store.lock, force_release=store.force_release),
    )

    assert not store.get_task(task["task_id"])["reserved"]
    assert not next(b for b in buttons(sent[-1]) if b["text"]["content"] == "发送任务")["disabled"]
    stale = click(cards, settings, management, "强制释放占用")
    assert "没有任务占用" in stale["toast"]["content"]
    submission = click(cards, settings, sent[-1], "发送任务", form="/status")
    assert submission["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "/status"


def test_project_terminal_menu_can_rescan_an_unready_terminal(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project(store, target)
    bind(cards_context)
    store.observation(target, Observation(Agent.CODEX, ScreenState.UNKNOWN, 0.5, "unknown"))
    _, content = menu(cards_context, "terminal_console")
    visible = [
        element for element in content["body"]["elements"]
        if element["tag"] != "collapsible_panel"
    ]
    labels = [b["text"]["content"] for b in buttons(visible)]
    assert "重新识别" not in labels
    assert "强制释放占用" not in labels
    management = next(
        element for element in content["body"]["elements"]
        if element["tag"] == "collapsible_panel"
        and element["header"]["title"]["content"] == "终端管理"
    )
    labels = [b["text"]["content"] for b in buttons(management)]
    assert "重新识别" in labels
    release = next(b for b in buttons(management) if b["text"]["content"] == "强制释放占用")
    assert release["disabled"]
    assert next(b for b in buttons(content) if b["text"]["content"] == "发送任务")["disabled"]

    click(cards, settings, management, "重新识别")
    sent = []
    cards.deliver_rescan(
        settings,
        outgoing[-1][2],
        SimpleNamespace(send_card=lambda chat, content, **kwargs: sent.append(content)),
        SimpleNamespace(rescan=lambda terminal_id: store.observation(
            terminal_id, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
        )),
    )
    assert not next(b for b in buttons(sent[-1]) if b["text"]["content"] == "发送任务")["disabled"]


def test_multiple_project_terminals_require_selection_and_exclude_other_projects(cards_context):
    store, target, settings, cards, outgoing = cards_context
    p = project(store, target)
    second = add_terminal(store)
    project(store, second, "Other project")
    bind(cards_context)
    content = panel(cards, settings, outgoing)
    assert "Frontend" not in json.dumps(content)
    store.assign_project(second, p["project_id"])
    content = panel(cards, settings, outgoing)
    assert len([b for b in buttons(content) if b["text"]["content"] == "选择此终端"]) == 2
    cards.chat.handle(
        settings, "ou_owner", "oc_private", "p2p", "no-choice", "om_nochoice", "任务：不应执行"
    )
    assert not store.list_tasks()
    assert choose(cards, settings, content, second)["toast"]["type"] == "success"
    result = cards.chat.handle(
        settings, "ou_owner", "oc_private", "p2p", "chosen", "om_chosen", "任务：执行"
    )
    assert store.get_task(result["task_id"])["terminal_id"] == second


@pytest.mark.parametrize("restart", [False, True])
def test_new_tasks_keep_chosen_project_terminal_until_menu_selection(cards_context, restart):
    store, target, settings, cards, outgoing = cards_context
    p = project(store, target)
    second = add_terminal(store)
    store.assign_project(second, p["project_id"])
    listing = bind(cards_context)
    workspace = choose(cards, settings, listing, second)["card"]["data"]
    click(cards, settings, workspace, "发送任务", form="第一项任务")
    first = store.list_tasks()[0]
    for state in (Status.LOCATING, Status.READY, Status.SENDING, Status.COMPLETED):
        store.transition(first["task_id"], state, "fixture")
    if restart:
        chat = FeishuChat(store, lambda *args: outgoing.append(args), lambda: 0.9)
        cards = FeishuCards(chat, lambda *args: outgoing.append(args))
        chat.cards = cards
    for index in range(2):
        task = store.list_tasks()[0]
        result = cards.result_card(
            settings, "ou_owner", "oc_private", task["task_id"], image_key="img_result"
        )
        workspace = click(cards, settings, result, "新任务")["card"]["data"]
        assert "选择此终端" not in [b["text"]["content"] for b in buttons(workspace)]
        submitted = click(
            cards, settings, workspace, "发送任务", form=f"后续任务 {index}",
            event_id=f"followup-{index}",
        )
        assert submitted["toast"]["type"] == "success"
        task = store.list_tasks()[0]
        assert task["terminal_id"] == second
        for state in (Status.LOCATING, Status.READY, Status.SENDING, Status.COMPLETED):
            store.transition(task["task_id"], state, "fixture")
    context = store, target, settings, cards, outgoing
    _, listing = menu(context, "terminal_console")
    assert len([b for b in buttons(listing) if b["text"]["content"] == "选择此终端"]) == 2
    workspace = choose(cards, settings, listing, target)["card"]["data"]
    click(cards, settings, workspace, "发送任务", form="切换终端后的任务", event_id="switched")
    assert store.list_tasks()[0]["terminal_id"] == target


def test_empty_project_can_bind_without_exposing_unrelated_terminals(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project(store)
    content = bind(cards_context)
    assert target not in json.dumps(content)
    assert "选择此终端" not in [b["text"]["content"] for b in buttons(content)]
    assert "发送任务" not in [b["text"]["content"] for b in buttons(content)]
    assert panel(cards, settings, outgoing)["header"] == content["header"]


def test_new_terminal_defaults_to_the_bound_project(cards_context):
    store, _, settings, cards, _ = cards_context
    p = project(store)
    content = bind(cards_context)
    form = click(cards, settings, content, "新建终端")["card"]["data"]
    fields = form["body"]["elements"][1]["elements"]
    selector = next(field for field in fields if field.get("name") == "project_id")
    assert selector["initial_option"] == p["project_id"]


@pytest.mark.parametrize("change", ["replace", "move", "unbind"])
def test_old_project_cards_cannot_send_after_scope_changes(cards_context, change):
    store, target, settings, cards, _ = cards_context
    project(store, target)
    old = bind(cards_context)
    other = project(store, name="Other project")
    if change == "replace":
        bind(cards_context, "Other project")
    elif change == "move":
        store.assign_project(target, other["project_id"])
    else:
        _, confirmation = menu(cards_context, "terminal_unbind")
        assert click(cards, settings, confirmation, "确认解绑")["toast"]["type"] == "success"
        assert store.feishu_bound(settings.app_id, "ou_owner", "oc_private")
    assert click(cards, settings, old, "发送任务", form="不应执行")["toast"]["type"] == "error"
    assert click(cards, settings, old, "回车")["toast"]["type"] == "error"
    assert not store.list_tasks()


def test_legacy_terminal_binding_migrates_to_its_project(cards_context):
    store, target, settings, _, _ = cards_context
    p = project(store, target)
    store.set_feishu_terminal(settings.app_id, target, "codex", expected=None)
    restarted = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        assert restarted.feishu_project(settings.app_id) == {"project_id": p["project_id"]}
        assert restarted.feishu_terminal(settings.app_id) is None
    finally:
        restarted.close()


def test_project_rebind_and_stale_unbind_are_scoped_to_bot(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project(store, target)
    bind(cards_context)
    _, confirmation = menu(cards_context, "terminal_unbind")
    other = settings.model_copy(update={"app_id": "cli_other"})
    store.bind_feishu(other.app_id, "ou_owner", "oc_private")
    store.set_feishu_project(other.app_id, store.get_terminal(target)["project_id"], expected=None)
    project(store, name="Other project")
    bind(cards_context, "Other project")
    assert click(cards, settings, confirmation, "确认解绑")["toast"]["type"] == "error"
    store.revoke_feishu_bindings(settings.app_id)
    assert store.feishu_project(settings.app_id) is None
    assert "发送任务" in [
        b["text"]["content"] for b in buttons(panel(cards, other, outgoing))
    ]


def test_project_binding_pagination_and_menu_aliases(cards_context):
    store, _, settings, cards, _ = cards_context
    for index in range(5):
        project(store, name=f"Project {index}")
    _, listing = menu(cards_context, "project_bind")
    assert "绑定项目：Project 4" not in [b["text"]["content"] for b in buttons(listing)]
    listing = click(cards, settings, listing, "下一页")["card"]["data"]
    assert click(cards, settings, listing, "绑定项目：Project 4")["toast"]["type"] == "success"
    _, confirmation = menu(cards_context, "project_unbind")
    assert click(cards, settings, confirmation, "确认解绑")["toast"]["type"] == "success"
    assert store.feishu_project(settings.app_id) is None


def test_deleted_project_does_not_fall_back_to_global_terminals(cards_context):
    store, _, settings, cards, outgoing = cards_context
    p = project(store)
    bind(cards_context)
    store.delete_project(p["project_id"])
    content = panel(cards, settings, outgoing)
    assert "选择此终端" not in [b["text"]["content"] for b in buttons(content)]
    assert "更换绑定项目" in [b["text"]["content"] for b in buttons(content)]


@pytest.mark.parametrize("invalid", ["wrong_owner", "expired", "revoked"])
def test_project_binding_rechecks_card_authorization(cards_context, invalid):
    store, _, settings, cards, _ = cards_context
    project(store)
    _, listing = menu(cards_context, "terminal_bind")
    if invalid == "expired":
        cards.clock = lambda: 10**12
    elif invalid == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    result = click(
        cards, settings, listing, "绑定项目：Backend project",
        user="ou_intruder" if invalid == "wrong_owner" else "ou_owner",
    )
    assert result["toast"]["type"] == "error"
    assert store.feishu_project(settings.app_id) is None


def test_project_binding_follows_remaining_terminal_after_original_closes(cards_context):
    from terminal_agent.models import RawWindow

    store, target, settings, cards, outgoing = cards_context
    p = project(store, target)
    bind(cards_context)
    second = add_terminal(store)
    store.assign_project(second, p["project_id"])
    store.sync_windows([RawWindow(11, 21, "WindowsTerminal.exe", 2, "Frontend")])
    content = panel(cards, settings, outgoing)
    assert "Frontend" in json.dumps(content)
    assert "发送任务" in [b["text"]["content"] for b in buttons(content)]
    result = cards.chat.handle(
        settings, "ou_owner", "oc_private", "p2p", "remaining", "om_remaining", "任务：继续"
    )
    assert store.get_task(result["task_id"])["terminal_id"] == second
