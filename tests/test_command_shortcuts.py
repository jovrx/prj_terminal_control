import json

import pytest

from terminal_agent.models import Agent, Observation, ScreenState

from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context


def input_value(content):
    form = next(e for e in content["body"]["elements"] if e["tag"] == "form")
    return next(e for e in form["elements"] if e["tag"] == "input")["default_value"]


def workspace(context):
    _, _, settings, cards, outgoing = context
    return click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]


def native_workspace(context):
    _, _, settings, cards, _ = context
    content = click(cards, settings, workspace(context), "更多命令")["card"]["data"]
    return click(cards, settings, content, "原生命令")["card"]["data"]


def more_workspace(context):
    _, _, settings, cards, _ = context
    return click(cards, settings, workspace(context), "更多命令")["card"]["data"]


def test_shortcut_groups_are_buttons_and_open_their_content(cards_context):
    _, _, settings, cards, _ = cards_context
    initial = workspace(cards_context)
    labels = [button["text"]["content"] for button in buttons(initial)]
    assert "常用命令" in labels and "更多命令" in labels
    form = next(element for element in initial["body"]["elements"] if element["tag"] == "form")
    assert not any(
        element.get("tag") == "collapsible_panel"
        and element.get("header", {}).get("title", {}).get("content")
        in {"常用命令", "··· 更多命令"}
        for element in form["elements"]
    )

    favorites = click(cards, settings, initial, "常用命令", form="草稿")["card"]["data"]
    assert "/status 会话状态" in [button["text"]["content"] for button in buttons(favorites)]
    assert input_value(favorites) == "草稿"

    more = click(cards, settings, initial, "更多命令", form="其他草稿")["card"]["data"]
    more_form = next(element for element in more["body"]["elements"] if element["tag"] == "form")
    assert all(isinstance(element, dict) and "tag" in element for element in more_form["elements"])
    assert "原生命令" in [button["text"]["content"] for button in buttons(more_form)]
    assert input_value(more) == "其他草稿"


def test_workspace_groups_favorites_and_routes_categories_in_saved_order(cards_context):
    from terminal_agent.command_catalog import editable_catalogs
    from terminal_agent.config import ShortcutCatalogs

    store, _, settings, cards, _ = cards_context
    catalogs = editable_catalogs(settings)
    git_status = catalogs["codex"]["git"][0]
    catalogs["codex"]["favorites"] = [git_status["id"]]
    catalogs["codex"]["category_order"] = ["git", "tasks", "favorites", "native"]
    git_status.update(label="检查分支状态", instruction="只读查看分支状态并汇报")
    settings.shortcut_catalogs = ShortcutCatalogs.model_validate(catalogs)

    content = more_workspace(cards_context)
    labels = [b["text"]["content"] for b in buttons(content)]
    assert [label for label in labels if label in {"Git", "常用任务", "原生命令"}] == [
        "Git", "常用任务", "原生命令",
    ]
    favorites = click(cards, settings, content, "常用命令")["card"]["data"]
    assert "检查分支状态" in [b["text"]["content"] for b in buttons(favorites)]
    assert "/compact 压缩上下文" not in labels
    native = click(cards, settings, content, "原生命令", form="草稿")["card"]["data"]
    assert input_value(native) == "草稿"
    assert "/compact 压缩上下文" in [b["text"]["content"] for b in buttons(native)]
    result = click(cards, settings, favorites, "检查分支状态")
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "只读查看分支状态并汇报"


def test_native_shortcut_submits_exact_command_and_deduplicates(cards_context):
    store, _, settings, cards, _ = cards_context
    content = native_workspace(cards_context)
    assert "/review 审查代码" in [b["text"]["content"] for b in buttons(content)]
    result = click(
        cards, settings, content, "/compact 压缩上下文", form="草稿", event_id="native-submit"
    )
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "/compact"
    click(cards, settings, content, "/compact 压缩上下文", event_id="native-retry")
    assert len(store.list_tasks()) == 1


@pytest.mark.parametrize("agent", [Agent.CODEX, Agent.CLAUDE])
def test_exit_shortcut_submits_native_command_once(cards_context, agent):
    from terminal_agent.command_catalog import input_kind

    store, target, settings, cards, _ = cards_context
    store.observation(target, Observation(agent, ScreenState.READY, 0.99, "ready"))
    content = native_workspace(cards_context)
    result = click(cards, settings, content, "/exit 退出会话", form="未发送的草稿")
    assert result["toast"]["type"] == "success"
    click(cards, settings, content, "/exit 退出会话", event_id="exit-retry")
    tasks = store.list_tasks()
    assert len(tasks) == 1
    assert tasks[0]["instruction"] == "/exit"
    assert tasks[0]["agent"] == agent
    assert input_kind(agent, tasks[0]["instruction"]) == "command"


def test_shortcut_menu_stays_open_on_status_refresh(cards_context):
    _, _, settings, cards, _ = cards_context
    content = workspace(cards_context)

    favorites = click(cards, settings, content, "常用命令", form="/compact")["card"]["data"]
    refreshed = click(cards, settings, favorites, "查看状态")["card"]["data"]
    assert "常用命令" in [button["text"]["content"] for button in buttons(refreshed)]
    assert input_value(refreshed) == "/compact"


@pytest.mark.parametrize("legacy", [False, True])
def test_category_switch_keeps_draft_and_exposes_configured_tasks(cards_context, legacy):
    store, _, settings, cards, _ = cards_context
    initial = more_workspace(cards_context)
    if legacy:
        control = next(b for b in buttons(initial) if b["text"]["content"] == "常用任务")
        control["name"] = control["name"].rsplit("_", 1)[0]
    content = click(
        cards,
        settings,
        initial,
        "常用任务",
        form="尚未发送的草稿",
        fields={"shortcut_category": "tasks"} if legacy else None,
    )["card"]["data"]
    assert input_value(content) == "尚未发送的草稿"
    result = click(cards, settings, content, "运行测试", form="草稿")
    assert result["toast"]["type"] == "success"
    expected = next(task.instruction for task in settings.quick_tasks if task.label == "运行测试")
    assert store.list_tasks()[0]["instruction"] == expected


def test_status_refresh_is_at_bottom_and_keeps_saved_draft(cards_context):
    store, _, settings, cards, _ = cards_context
    content = more_workspace(cards_context)
    content = click(cards, settings, content, "常用任务", form="尚未发送的任务草稿")["card"][
        "data"
    ]
    elements = content["body"]["elements"]
    assert [b["text"]["content"] for b in buttons(elements[-1])] == ["查看状态", "最近任务"]
    assert "切换终端" not in [b["text"]["content"] for b in buttons(content)]
    form = next(element for element in elements if element["tag"] == "form")
    assert "查看状态" not in [b["text"]["content"] for b in buttons(form)]
    refreshed = click(cards, settings, content, "查看状态")["card"]["data"]
    assert input_value(refreshed) == "尚未发送的任务草稿"
    assert not store.list_tasks()


@pytest.mark.parametrize("more", [False, True])
@pytest.mark.parametrize("invalid", ["busy", "revoked", "wrong_owner"])
def test_direct_shortcuts_revalidate_terminal_and_authorization(cards_context, more, invalid):
    store, target, settings, cards, _ = cards_context
    content = native_workspace(cards_context)
    if invalid == "busy":
        store.observation(target, Observation(Agent.CODEX, ScreenState.BUSY, 0.99, "busy"))
    elif invalid == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    result = click(
        cards, settings, content,
        "发送所选内容" if more else "/compact 压缩上下文",
        fields={"more_command": "4"} if more else None,
        user="ou_intruder" if invalid == "wrong_owner" else "ou_owner",
    )
    assert result["toast"]["type"] == "error"
    assert not store.list_tasks()


def test_claude_catalog_and_more_command_are_bound_to_current_agent(cards_context):
    store, target, settings, cards, _ = cards_context
    store.observation(target, Observation(Agent.CLAUDE, ScreenState.READY, 0.99, "ready"))
    content = native_workspace(cards_context)
    labels = [b["text"]["content"] for b in buttons(content)]
    assert "/help 使用帮助" in labels and "/review 审查代码" not in labels
    denied = click(
        cards, settings, content, "发送所选内容", fields={"more_command": "/not-a-catalog-command"}
    )
    assert denied["toast"]["type"] == "error"
    assert not store.list_tasks()
    result = click(
        cards, settings, content, "发送所选内容", form="草稿", fields={"more_command": "4"}
    )
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "/model"
    assert store.list_tasks()[0]["agent"] == "claude"


def test_git_shortcut_asks_agent_to_execute_read_only_command(cards_context):
    store, _, settings, cards, _ = cards_context
    content = click(
        cards, settings, more_workspace(cards_context), "Git", fields={"shortcut_category": "git"}
    )["card"]["data"]
    result = click(cards, settings, content, "git status 查看状态", form="草稿")
    assert result["toast"]["type"] == "success"
    instruction = store.list_tasks()[0]["instruction"]
    assert "git status" in instruction and instruction != "git status"
    assert "当前" in instruction


def test_clear_requires_pinned_confirmation_and_deduplicates(cards_context):
    store, _, settings, cards, _ = cards_context
    content = native_workspace(cards_context)
    confirmation = click(
        cards, settings, content, "/clear 清空并新建会话", form="草稿"
    )["card"]["data"]
    assert "上下文" in json.dumps(confirmation, ensure_ascii=False)
    assert not store.list_tasks()
    denied = click(cards, settings, confirmation, "确认发送 /clear", user="ou_intruder")
    assert denied["toast"]["type"] == "error"
    click(cards, settings, confirmation, "确认发送 /clear", form="篡改的正文", event_id="clear-1")
    click(cards, settings, confirmation, "确认发送 /clear", event_id="clear-2")
    assert len(store.list_tasks()) == 1 and store.list_tasks()[0]["instruction"] == "/clear"


@pytest.mark.parametrize("category", ["tasks", "git"])
def test_shortcut_controls_cannot_bypass_binding(cards_context, category):
    store, _, settings, cards, _ = cards_context
    denied = click(
        cards,
        settings,
        more_workspace(cards_context),
        "常用任务" if category == "tasks" else "Git",
        user="ou_intruder",
        fields={"shortcut_category": category},
    )
    assert denied["toast"]["type"] == "error" and not store.list_tasks()


def test_native_command_delivers_completion_card_and_saved_screenshot(cards_context):
    from types import SimpleNamespace

    from terminal_agent.config import Settings
    from terminal_agent.service import Manager

    from .helpers import FakeWindows

    store, target, settings, cards, _ = cards_context
    result = click(
        cards, settings, native_workspace(cards_context), "/status 会话状态",
        event_id="status-submit",
    )
    task = store.list_tasks()[0]
    backend = FakeWindows()
    # The service fixture uses the very same window identity as the card fixture.
    from terminal_agent.models import RawWindow, Screen

    backend.window = RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")
    backend.windows = [backend.window]
    manager = Manager(
        Settings(completion_stable_samples=2, completion_quiet_seconds=0), store, backend
    )
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "SENDING"
    assert store.get_terminal(target)["agent"] == "unknown"
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda *a, **kw: sent.append(a), upload_image=lambda _: "img_command"
    )
    cards.flush_results(settings, notifier)
    assert not sent
    backend.screen = Screen(text="OpenAI Codex\nSession status: ready\n›")
    manager.tick()
    manager.tick()
    assert store.get_task(task["task_id"])["status"] == "COMPLETED"
    cards.flush_results(settings, notifier)
    content = json.dumps(sent[-1][1], ensure_ascii=False)
    assert "命令已完成" not in content and "img_command" in content
    assert "header" not in sent[-1][1]
    assert "仅确认命令已发送" not in content
    cards.flush_results(settings, notifier)
    assert len(sent) == 1
    click(cards, settings, result["card"]["data"], "查看截图", event_id="command-shot")
    # Use the authenticated context produced by the ordinary screenshot button.
    outgoing = cards_context[-1]
    cards.deliver_screenshot(settings, outgoing[-1][2], notifier, backend)
    assert backend.screenshots and "img_command" in json.dumps(sent[-1][1])


def test_legacy_command_sent_record_keeps_notice_and_live_screenshot(cards_context):
    from types import SimpleNamespace

    from terminal_agent.models import RawWindow, Status, TaskRequest

    from .helpers import FakeWindows

    store, target, settings, cards, _ = cards_context
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="/clear"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    for status in (Status.LOCATING, Status.READY, Status.SENDING, Status.COMMAND_SENT):
        store.transition(task["task_id"], status, "legacy record")
    content = cards.result_card(settings, "ou_owner", "oc_private", task["task_id"])
    assert "仅确认命令已发送" in json.dumps(content, ensure_ascii=False)
    store.observation(target, Observation(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "new session"))
    backend = FakeWindows()
    backend.windows = [RawWindow(10, 20, "WindowsTerminal.exe", 1, "Backend")]
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda *a, **kw: sent.append(a), upload_image=lambda _: "img_legacy"
    )
    click(cards, settings, content, "查看截图", event_id="legacy-shot")
    cards.deliver_screenshot(settings, cards_context[-1][-1][2], notifier, backend)
    assert "img_legacy" in json.dumps(sent[-1][1])
    assert store.get_task(task["task_id"])["status"] == "COMMAND_SENT"


def test_more_tasks_submit_selected_instruction(cards_context):
    from terminal_agent.config import QuickTask

    store, _, settings, cards, _ = cards_context
    settings.quick_tasks = [
        QuickTask(label=f"自定义{i}", instruction=f"执行自定义任务{i}") for i in range(6)
    ]
    content = click(
        cards, settings, more_workspace(cards_context), "常用任务",
        fields={"shortcut_category": "tasks"},
    )["card"]["data"]
    result = click(
        cards, settings, content, "发送所选内容", form="草稿", fields={"more_command": "8"}
    )
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "执行自定义任务5"


def test_clear_confirmation_checks_busy_and_revoked_binding(cards_context):
    store, target, settings, cards, _ = cards_context
    content = more_workspace(cards_context)
    confirm = click(cards, settings, content, "发送任务", form="/clear")["card"]["data"]
    store.observation(target, Observation(Agent.CODEX, ScreenState.BUSY, 0.99, "busy"))
    assert click(cards, settings, confirm, "确认发送 /clear")["toast"]["type"] == "error"
    store.observation(target, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"))
    store.revoke_feishu_bindings(settings.app_id)
    assert click(cards, settings, confirm, "确认发送 /clear")["toast"]["type"] == "error"
    assert not store.list_tasks()


@pytest.mark.parametrize("command", ["/status", "/clear"])
@pytest.mark.parametrize("operation", ["status", "category"])
def test_historical_workspace_rerenders_cannot_submit_twice(cards_context, command, operation):
    store, target, settings, cards, _ = cards_context
    old = more_workspace(cards_context)
    refreshed = (
        click(cards, settings, old, "查看状态", form=command)
        if operation == "status"
        else click(cards, settings, old, "Git", form=command, fields={"shortcut_category": "git"})
    )["card"]["data"]
    for index, content in enumerate([refreshed, old]):
        result = click(
            cards, settings, content, "发送命令" if index == 0 else "发送任务",
            form=command, event_id=f"history-submit-{index}"
        )
        if result["card"]["data"]["header"]["title"]["content"] == "确认清空当前会话":
            click(
                cards,
                settings,
                result["card"]["data"],
                "确认发送 /clear",
                event_id=f"history-confirm-{index}",
            )
        if index == 0:
            store.force_release(store.list_tasks()[0]["task_id"], target, "test fixture")
    assert len(store.list_tasks()) == 1


def test_common_tasks_keep_builtins_with_custom_configuration():
    from terminal_agent.command_catalog import shortcut_catalog

    tasks = shortcut_catalog("codex", [{"label": "自定义", "instruction": "执行自定义"}])["tasks"]
    assert {"继续上次任务", "审查代码", "运行测试", "自定义"} <= {t["label"] for t in tasks}
    customized = shortcut_catalog(
        "codex", [{"label": "运行测试", "instruction": "只运行单元测试"}]
    )["tasks"]
    matching = [t for t in customized if t["label"] == "运行测试"]
    assert len(matching) == 1 and matching[0]["instruction"] == "只运行单元测试"
