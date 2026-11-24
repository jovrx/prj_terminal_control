import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from terminal_agent.config import Settings
from terminal_agent.models import Agent, Observation, ScreenState, Status, TaskRequest
from terminal_agent.service import Manager

from .helpers import FakeWindows
from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context


def setup_project(context, tmp_path):
    store, target, _, _, _ = context
    project = store.create_project("项目甲", str(tmp_path), str(tmp_path))
    store.assign_project(target, project["project_id"])
    return project


def test_resume_form_submits_only_a_listed_session_to_the_same_terminal(
    cards_context, tmp_path, monkeypatch
):
    store, target, settings, cards, outgoing = cards_context
    session = "01902b92-89f1-7901-9d16-123456789abc"
    backend = FakeWindows()
    backend.working_directory = lambda _: str(tmp_path)
    manager = Manager(Settings(), store, backend)
    listing = panel(cards, settings, outgoing)
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    click(cards, settings, selected, "恢复 Codex 会话", event_id="open-resume")

    monkeypatch.setattr(
        "terminal_agent.feishu_resume.list_sessions",
        lambda config, directory: [(session, "修复卡片 · 2026-11-21 10:00")],
    )
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda chat, content, **kw: sent.append(content),
        send_text=lambda chat, message, **kw: sent.append(message),
    )
    cards.resume.deliver(settings, outgoing[-1][2], notifier, manager)
    form = sent[-1]
    assert "修复卡片" in json.dumps(form, ensure_ascii=False)
    invalid = click(cards, settings, form, "恢复所选会话", fields={"session_id": "other"})
    assert invalid["toast"]["type"] == "error"
    moved = tmp_path / "other-worktree"
    moved.mkdir()
    backend.working_directory = lambda _: str(moved)
    click(
        cards, settings, form, "恢复所选会话", fields={"session_id": session}, event_id="moved"
    )
    cards.resume.deliver(settings, outgoing[-1][2], notifier, manager)
    assert "目录或会话选项已变化" in sent[-1]
    assert not store.active_tasks()
    backend.working_directory = lambda _: str(tmp_path)
    for event_id in ("resume-first", "resume-repeat"):
        click(
            cards, settings, form, "恢复所选会话", fields={"session_id": session}, event_id=event_id
        )
        cards.resume.deliver(settings, outgoing[-1][2], notifier, manager)

    task, = store.active_tasks()
    assert task["terminal_id"] == target
    assert task["instruction"] == f"/resume {session}"
    assert task["input_kind"] == "command"


def test_codex_session_list_keeps_only_exact_worktree(tmp_path, monkeypatch):
    from terminal_agent import codex_sessions

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    own = "01902b92-89f1-7901-9d16-123456789abc"
    other = "01902b92-89f1-7901-9d16-111111111111"
    monkeypatch.setattr(
        codex_sessions, "discover_agents",
        lambda _: [{"agent": "codex", "executable": "codex"}],
    )
    monkeypatch.setattr(codex_sessions, "_read_list", lambda *_: [
        {"id": other, "name": "主分支", "cwd": str(tmp_path)},
        {"id": own, "name": "工作区会话", "cwd": str(worktree)},
        {"id": "forged; command", "name": "无效值", "cwd": str(worktree)},
    ])
    assert codex_sessions.list_sessions(Settings(), str(worktree)) == [(own, "工作区会话")]


def test_terminal_menu_shows_fresh_screenshot_and_consumes_old_controls(cards_context):
    store, target, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    click(cards, settings, selected, "操作终端菜单", event_id="open-menu")
    backend = FakeWindows()
    backend.windows = [store_window(store, target)]
    keys, captures, sent = [], [], []
    backend.send_key = lambda window, key, **kw: keys.append(key)
    backend.screenshot = lambda window: f"highlight-{len(keys)}".encode()
    manager = Manager(Settings(), store, backend)
    notifier = SimpleNamespace(
        upload_image=lambda data: captures.append(data) or f"img_{len(captures)}",
        send_card=lambda chat, content, **kw: sent.append(content),
        send_text=lambda chat, message, **kw: None,
    )
    cards.deliver_terminal_menu(settings, outgoing[-1][2], notifier, manager)
    first = sent[-1]
    store.observation(target, Observation(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "menu"))
    click(cards, settings, first, "↓ 下移", event_id="move-menu")
    cards.deliver_terminal_menu(settings, outgoing[-1][2], notifier, manager)
    second = sent[-1]
    click(cards, settings, first, "确认", event_id="confirm-old-menu")
    cards.deliver_terminal_menu(settings, outgoing[-1][2], notifier, manager)
    click(cards, settings, second, "确认", event_id="confirm-current-menu")
    cards.deliver_terminal_menu(settings, outgoing[-1][2], notifier, manager)

    assert keys == ["down", "enter"]
    assert captures == [b"highlight-0", b"highlight-1", b"highlight-2"]


def deliver(context, payload, manager):
    _, _, settings, cards, _ = context
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda chat, content, **kw: sent.append(content),
        send_text=lambda chat, text, **kw: sent.append(text),
    )
    cards.terminal_controls.deliver(settings, payload, notifier, manager)
    return sent


def test_project_groups_keep_names_and_collapsed_directory_details(cards_context, tmp_path):
    store, target, settings, cards, outgoing = cards_context
    setup_project(cards_context, tmp_path)
    store.sync_windows(
        [store_window(store, target), replace(store_window(store, target), hwnd=99, title="other")]
    )
    content = panel(cards, settings, outgoing)
    elements = content["body"]["elements"]
    headings = [
        e for e in elements if e["tag"] == "div" and e["text"]["content"].startswith("📁 ")
    ]
    assert len(headings) == 2
    assert "项目甲" in json.dumps(headings[0], ensure_ascii=False)
    assert "未分组" in json.dumps(headings[1], ensure_ascii=False)
    details = next(e for e in elements if e["tag"] == "collapsible_panel")
    assert not details["expanded"]
    assert str(tmp_path) in details["elements"][0]["text"]["content"]
    assert "新建终端" in [b["text"]["content"] for b in buttons(content)]


def store_window(store, target):
    from terminal_agent.service import raw_window

    return raw_window(store.get_terminal(target))


@pytest.mark.parametrize("use_display_name", [False, True])
def test_terminal_cards_show_full_name(cards_context, use_display_name):
    store, target, settings, cards, outgoing = cards_context
    title = "这是一个很长很长的终端窗口标题，后面还有很多文字"
    display_name = "保留完整名称  包括连续空格的终端名称" if use_display_name else None
    name = display_name or title
    store.db.execute(
        "UPDATE terminals SET title=?,display_name=? WHERE terminal_id=?",
        (title, display_name, target),
    )
    listing = panel(cards, settings, outgoing)
    assert f"1. {name}" in json.dumps(listing, ensure_ascii=False)
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    summary = selected["body"]["elements"][0]["text"]["content"]
    assert summary.splitlines()[0] == f"未分组 · {name}"
    details = next(
        e
        for e in selected["body"]["elements"]
        if e.get("tag") == "collapsible_panel" and e["header"]["title"]["content"] == "终端详情"
    )
    assert not details["expanded"]
    assert title in details["elements"][0]["text"]["content"]


def test_create_form_queues_then_launches_project_once_and_preserves_directory(
    cards_context, tmp_path
):
    store, _, settings, cards, outgoing = cards_context
    project = setup_project(cards_context, tmp_path)
    listing = panel(cards, settings, outgoing)
    form = click(cards, settings, listing, "新建终端")["card"]["data"]
    assert str(tmp_path).replace("\\", "\\\\") in json.dumps(form, ensure_ascii=False)
    result = click(
        cards,
        settings,
        form,
        "创建终端",
        fields={"project_id": project["project_id"], "terminal_name": "调试窗口"},
    )
    assert "请求" in result["toast"]["content"]
    assert not store.list_launches(), "callback must not create a window synchronously"
    backend = FakeWindows()
    starts = []
    backend.launch_terminal = lambda directory, marker: starts.append((directory, marker))
    manager = Manager(Settings(), store, backend)
    payload = outgoing[-1][2]
    first = deliver(cards_context, payload, manager)
    deliver(cards_context, payload, manager)
    click(
        cards,
        settings,
        form,
        "创建终端",
        event_id="another-event",
        fields={"project_id": project["project_id"], "terminal_name": "调试窗口"},
    )
    deliver(cards_context, outgoing[-1][2], manager)
    assert len(starts) == 1 and starts[0][0] == str(tmp_path)
    assert store.list_launches()[0]["display_name"] == "调试窗口"
    assert "已请求" in json.dumps(first, ensure_ascii=False)


def test_create_ungrouped_rejects_forged_project_and_changed_directory(
    cards_context, tmp_path, monkeypatch
):
    store, _, settings, cards, outgoing = cards_context
    project = setup_project(cards_context, tmp_path)
    monkeypatch.chdir(tmp_path)
    form = click(cards, settings, panel(cards, settings, outgoing), "新建终端")["card"]["data"]
    assert "未分组" in json.dumps(form, ensure_ascii=False)
    assert (
        click(cards, settings, form, "创建终端", fields={"project_id": "project-forged"})["toast"][
            "type"
        ]
        == "error"
    )
    backend = FakeWindows()
    starts = []
    backend.launch_terminal = lambda directory, marker: starts.append(directory)
    manager = Manager(Settings(), store, backend)
    click(cards, settings, form, "创建终端", fields={"project_id": "__ungrouped__"})
    deliver(cards_context, outgoing[-1][2], manager)
    assert starts == [str(tmp_path)]
    assert store.list_launches()[0]["project_id"] is None
    form = click(cards, settings, panel(cards, settings, outgoing), "新建终端")["card"]["data"]
    click(cards, settings, form, "创建终端", fields={"project_id": project["project_id"]})
    new_dir = tmp_path / "changed"
    new_dir.mkdir()
    store.update_project(
        project["project_id"], {"directory": str(new_dir), "directory_key": str(new_dir)}
    )
    sent = deliver(cards_context, outgoing[-1][2], manager)
    assert len(starts) == 1 and "目录" in json.dumps(sent, ensure_ascii=False)


@pytest.mark.parametrize("agent", ["codex", "claude", "deepseek", "shell"])
@pytest.mark.parametrize("grouped", [True, False])
def test_create_selected_agent_uses_backend_command_after_project_directory(
    cards_context, tmp_path, monkeypatch, agent, grouped
):
    store, _, settings, cards, outgoing = cards_context
    project = setup_project(cards_context, tmp_path)
    monkeypatch.chdir(tmp_path)
    form = click(cards, settings, panel(cards, settings, outgoing), "新建终端")["card"]["data"]
    controls = form["body"]["elements"][1]["elements"]
    selector = next(e for e in controls if e.get("name") == "agent")
    assert {o["value"] for o in selector["options"]} == {"codex", "claude", "deepseek", "shell"}
    assert selector["initial_option"] == "codex"
    fields = {
        "project_id": project["project_id"] if grouped else "__ungrouped__",
        "agent": agent,
        "command": "untrusted-card-command",
    }
    result = click(cards, settings, form, "创建终端", fields=fields)
    assert result["toast"]["type"] == "success"
    assert not store.list_launches()
    backend = FakeWindows()
    starts = []
    backend.launch_terminal = lambda directory, marker, command=None: starts.append(
        (directory, command)
    )
    config = Settings(
        codex_command="configured-codex --profile work",
        claude_command="configured-claude --verbose",
    )
    manager = Manager(config, store, backend)
    # A queued form carries the type, not a stale or client-supplied command.
    if agent == "deepseek":
        launcher = tmp_path / "DeepSeek Harness CLI.cmd"
        launcher.touch()
        config.deepseek_command = str(launcher)
    elif agent != "shell":
        setattr(config, f"{agent}_command", "latest-agent-command --configured")
    payload = outgoing[-1][2]
    sent = deliver(cards_context, payload, manager)
    deliver(cards_context, payload, manager)
    expected = None if agent == "shell" else "latest-agent-command --configured"
    if agent == "deepseek":
        assert len(starts) == 1 and starts[0][0] == str(tmp_path)
        assert "terminal_agent.deepseek" in starts[0][1] and str(launcher) in starts[0][1]
    else:
        assert starts == [(str(tmp_path), expected)]
    launch = store.list_launches()[0]
    assert launch["project_id"] == (project["project_id"] if grouped else None)
    assert launch["agent"] == (None if agent == "shell" else agent)
    names = {
        "codex": "Codex",
        "claude": "Claude Code",
        "deepseek": "DeepSeek Harness",
        "shell": "仅打开终端",
    }
    assert names[agent] in json.dumps(sent, ensure_ascii=False)


@pytest.mark.parametrize("agent", ["arbitrary", "codex; malicious", {"value": "codex"}])
def test_create_rejects_forged_agent_before_queueing(cards_context, agent):
    _, _, settings, cards, outgoing = cards_context
    form = click(cards, settings, panel(cards, settings, outgoing), "新建终端")["card"]["data"]
    count = len(outgoing)
    result = click(
        cards, settings, form, "创建终端", fields={"project_id": "__ungrouped__", "agent": agent}
    )
    assert result["toast"]["type"] == "error"
    assert len(outgoing) == count


def assignment_form(context):
    _, _, settings, cards, outgoing = context
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    return click(cards, settings, workspace, "分配项目")["card"]["data"]


def test_assign_project_and_ungroup_in_feishu_preserves_tasks_and_window(cards_context, tmp_path):
    store, target, settings, cards, outgoing = cards_context
    project = store.create_project("目标项目", str(tmp_path), str(tmp_path))
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="keep"),
        feishu_origin={"app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"},
    )
    before = store_window(store, target)
    form = assignment_form(cards_context)
    assert "工作目录" in json.dumps(form, ensure_ascii=False)
    result = click(
        cards, settings, form, "保存项目归属", fields={"project_id": project["project_id"]}
    )
    assert result["toast"]["type"] == "success"
    assert "目标项目" in json.dumps(result["card"], ensure_ascii=False)
    assert store.get_terminal(target)["project_id"] == project["project_id"]
    assert store.get_task(task["task_id"])["reserved"] == 1
    assert store_window(store, target) == before
    assert not store.list_launches()
    assert len([payload for _, _, payload in outgoing if "card" in payload]) == 1
    assert all("card" in payload or "project_suggestions" in payload for _, _, payload in outgoing)
    # A consumed form cannot overwrite the newly selected project.
    assert (
        click(cards, settings, form, "保存项目归属", fields={"project_id": "__ungrouped__"})[
            "toast"
        ]["type"]
        == "error"
    )
    form = assignment_form(cards_context)
    result = click(cards, settings, form, "保存项目归属", fields={"project_id": "__ungrouped__"})
    assert result["toast"]["type"] == "success" and store.get_terminal(target)["project_id"] is None
    result_card = cards.result_card(settings, "ou_owner", "oc_private", task["task_id"])
    assert "分配项目" in [b["text"]["content"] for b in buttons(result_card)]


@pytest.mark.parametrize(
    "change", ["forged", "deleted", "replaced", "closed", "project_changed", "revoked", "expired"]
)
def test_assign_project_rejects_stale_or_invalid_form(cards_context, tmp_path, change):
    store, target, settings, cards, _ = cards_context
    project = store.create_project("目标", str(tmp_path), str(tmp_path))
    form = assignment_form(cards_context)
    chosen = project["project_id"]
    if change == "forged":
        chosen = "not-an-option"
    elif change == "deleted":
        store.delete_project(chosen)
    elif change == "replaced":
        store.db.execute(
            "UPDATE terminals SET window_token=window_token+1 WHERE terminal_id=?", (target,)
        )
    elif change == "closed":
        store.sync_windows([])
    elif change == "project_changed":
        store.assign_project(target, chosen)
        chosen = "__ungrouped__"
    elif change == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    elif change == "expired":
        cards.clock = lambda: 10**12
    before = store.get_terminal(target)["project_id"]
    result = click(cards, settings, form, "保存项目归属", fields={"project_id": chosen})
    assert result["toast"]["type"] == "error"
    assert store.get_terminal(target)["project_id"] == before


def test_assignment_project_pagination_includes_empty_projects_and_cancel(cards_context, tmp_path):
    store, target, settings, cards, _ = cards_context
    projects = []
    for i in range(12):
        directory = tmp_path / str(i)
        directory.mkdir()
        projects.append(
            store.create_project(f"项目{i:02d}", str(directory), str(directory))["project_id"]
        )
    form = assignment_form(cards_context)
    second = click(cards, settings, form, "下一页项目")["card"]["data"]
    fields = second["body"]["elements"][1]["elements"]
    options = next(e for e in fields if e.get("name") == "project_id")["options"]
    assert [o["value"] for o in options] == projects[10:] + ["__ungrouped__"]
    click(cards, settings, second, "取消分配")
    assert store.get_terminal(target)["project_id"] is None
    assert (
        click(cards, settings, second, "保存项目归属", fields={"project_id": projects[10]})[
            "toast"
        ]["type"]
        == "error"
    )
    assert (
        click(cards, settings, form, "保存项目归属", fields={"project_id": projects[0]})["toast"][
            "type"
        ]
        == "error"
    ), "previous page must be invalid after navigation and cancellation"


@pytest.mark.parametrize("cancel", [False, True])
def test_assignment_response_preserves_reserved_task_controls(cards_context, tmp_path, cancel):
    store, target, settings, cards, _ = cards_context
    project = store.create_project("目标", str(tmp_path), str(tmp_path))
    task, _ = store.create_task(
        TaskRequest(agent="codex", terminal_id=target, instruction="reserved")
    )
    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, "fixture")
    form = assignment_form(cards_context)
    result = (
        click(cards, settings, form, "取消分配")
        if cancel
        else click(
            cards, settings, form, "保存项目归属", fields={"project_id": project["project_id"]}
        )
    )
    controls = buttons(result["card"]["data"])
    send = next(b for b in controls if b["text"]["content"] == "发送任务")
    assert send.get("disabled") is True
    assert any(b["text"]["content"] == "强制释放占用" for b in controls)
    assert store.get_task(task["task_id"])["reserved"] == 1


def test_close_requires_warning_confirm_and_durable_once(cards_context, tmp_path):
    store, target, settings, cards, outgoing = cards_context
    setup_project(cards_context, tmp_path)
    content = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]
    confirmation = click(cards, settings, content, "关闭终端")["card"]["data"]
    text = json.dumps(confirmation, ensure_ascii=False)
    assert "项目甲" in text and target in text and "中断" in text and "不会删除" in text
    assert not any(isinstance(o[2], dict) and "terminal_control" in o[2] for o in outgoing)
    cancelled = click(cards, settings, confirmation, "取消关闭")["card"]["data"]
    assert "关闭终端" in [b["text"]["content"] for b in buttons(cancelled)]
    confirmation = click(cards, settings, content, "关闭终端")["card"]["data"]
    click(cards, settings, confirmation, "确认关闭终端")
    payload = outgoing[-1][2]
    backend = FakeWindows()
    closed = []
    backend.close_terminal = lambda window: closed.append(window)
    backend.window_gone = lambda _: False
    manager = Manager(Settings(), store, backend)
    first = deliver(cards_context, payload, manager)
    deliver(cards_context, payload, manager)
    assert len(closed) == 1 and closed[0].hwnd == 10
    assert "已请求关闭" in json.dumps(first, ensure_ascii=False)


@pytest.mark.parametrize("failure", ["revoked", "expired", "queue_expired", "reserved", "replaced"])
def test_close_rechecks_binding_expiry_task_and_identity(cards_context, failure):
    store, target, settings, cards, outgoing = cards_context
    content = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]
    confirmation = click(cards, settings, content, "关闭终端")["card"]["data"]
    if failure == "expired":
        now = cards.clock()
        cards.clock = lambda: now + 121
        assert click(cards, settings, confirmation, "确认关闭终端")["toast"]["type"] == "error"
        return
    click(cards, settings, confirmation, "确认关闭终端")
    payload = copy.deepcopy(outgoing[-1][2])
    if failure == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    elif failure == "queue_expired":
        payload["queued_at"] -= 121
    elif failure == "reserved":
        store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="reserved"))
    else:
        store.db.execute("UPDATE terminals SET window_token=123 WHERE terminal_id=?", (target,))
    backend = FakeWindows()
    backend.close_terminal = lambda _: pytest.fail("must not close")
    deliver(cards_context, payload, Manager(Settings(), store, backend))


def test_shell_can_be_selected_for_close_with_custom_shortcut_configuration(cards_context):
    store, target, settings, cards, outgoing = cards_context
    from .test_feishu_project_shortcuts import catalogs

    settings.shortcut_catalogs = catalogs()
    store.observation(target, Observation(Agent.SHELL, ScreenState.READY, 0.99, "ready shell"))
    content = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]
    assert "关闭终端" in [b["text"]["content"] for b in buttons(content)]


@pytest.mark.parametrize("operation", ["create", "close"])
def test_revocation_while_waiting_for_manager_lock_prevents_native_work(
    cards_context, tmp_path, operation
):
    store, target, settings, cards, outgoing = cards_context
    project = setup_project(cards_context, tmp_path)
    listing = panel(cards, settings, outgoing)
    backend = FakeWindows()
    backend.launch_terminal = lambda *a: pytest.fail("must not launch after revoke")
    backend.close_terminal = lambda *a: pytest.fail("must not close after revoke")
    manager = Manager(Settings(), store, backend)
    if operation == "create":
        form = click(cards, settings, listing, "新建终端")["card"]["data"]
        click(cards, settings, form, "创建终端", fields={"project_id": project["project_id"]})
        original = manager.create_terminal

        def after_wait(*args, **kwargs):
            store.revoke_feishu_bindings(settings.app_id)
            return original(*args, **kwargs)

        manager.create_terminal = after_wait
    else:
        content = click(cards, settings, listing, "选择此终端")["card"]["data"]
        form = click(cards, settings, content, "关闭终端")["card"]["data"]
        click(cards, settings, form, "确认关闭终端")
        original = manager.close_terminal

        def after_wait(*args, **kwargs):
            store.revoke_feishu_bindings(settings.app_id)
            return original(*args, **kwargs)

        manager.close_terminal = after_wait
    deliver(cards_context, outgoing[-1][2], manager)
    assert not store.list_launches()


def test_cancelled_close_confirmation_cannot_be_used_later(cards_context):
    _, _, settings, cards, outgoing = cards_context
    content = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]
    confirmation = click(cards, settings, content, "关闭终端")["card"]["data"]
    click(cards, settings, confirmation, "取消关闭")
    assert click(cards, settings, confirmation, "确认关闭终端")["toast"]["type"] == "error"


def test_close_recovery_requires_manual_confirmation_and_fresh_ready_check(cards_context):
    store, target, settings, cards, outgoing = cards_context
    content = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]
    confirmation = click(cards, settings, content, "关闭终端")["card"]["data"]
    click(cards, settings, confirmation, "确认关闭终端")
    backend = FakeWindows()
    backend.windows = [store_window(store, target)]
    backend.close_terminal = lambda _: None
    backend.window_gone = lambda _: False
    manager = Manager(Settings(), store, backend)
    deliver(cards_context, outgoing[-1][2], manager)
    content = click(cards, settings, content, "查看状态")["card"]["data"]
    assert next(b for b in buttons(content) if b["text"]["content"] == "发送任务")["disabled"]
    recovery = click(cards, settings, content, "解除关闭保护")["card"]["data"]
    assert "取消关闭提示" in json.dumps(recovery, ensure_ascii=False)
    assert store.closing_terminal(target)
    store.db.execute("UPDATE terminal_close_requests SET created_at='2000-01-01T00:00:00+00:00'")
    click(cards, settings, recovery, "确认保留并解除保护")
    deliver(cards_context, outgoing[-1][2], manager)
    assert not store.closing_terminal(target)


def test_cancelling_confirmation_while_worker_waits_prevents_close(cards_context):
    store, _, settings, cards, outgoing = cards_context
    content = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"]["data"]
    confirmation = click(cards, settings, content, "关闭终端")["card"]["data"]
    click(cards, settings, confirmation, "确认关闭终端")
    payload = outgoing[-1][2]
    backend = FakeWindows()
    backend.close_terminal = lambda _: pytest.fail("cancelled confirmation must not close")
    manager = Manager(Settings(), store, backend)
    original = manager.close_terminal

    def after_wait(*args, **kwargs):
        click(cards, settings, confirmation, "取消关闭")
        return original(*args, **kwargs)

    manager.close_terminal = after_wait
    deliver(cards_context, payload, manager)


def test_create_form_includes_projects_without_terminals_and_pages_options(cards_context, tmp_path):
    store, _, settings, cards, outgoing = cards_context
    project_ids = []
    for i in range(12):
        project = store.create_project(f"空项目{i}", str(tmp_path / str(i)), str(i))
        project_ids.append(project["project_id"])
    form = click(cards, settings, panel(cards, settings, outgoing), "新建终端")["card"]["data"]
    second = click(cards, settings, form, "下一页项目")["card"]["data"]
    controls = second["body"]["elements"][1]["elements"]
    options = next(e for e in controls if e.get("name") == "project_id")["options"]
    assert [o["value"] for o in options] == project_ids[10:] + ["__ungrouped__"]
