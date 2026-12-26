import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.development_history import project_merges
from terminal_agent.models import Screen, Status, TaskRequest
from terminal_agent.service import Manager, raw_window
from terminal_agent.storage import Conflict

from .helpers import TEST_PNG, FakeWindows
from .test_feishu_cards import buttons, click
from .test_feishu_cards import cards_context as cards_context
from .test_worktree_flow import development as development
from .test_worktree_flow import git


@pytest.fixture
def managed(cards_context, development):
    store, terminal_id, settings, cards, outgoing = cards_context
    _, _, root = development
    project = store.create_project("Project", str(root), str(root))
    manager = Manager(
        Settings(completion_stable_samples=2, completion_quiet_seconds=0), store, FakeWindows()
    )
    cards.development.console_settings = lambda: manager.settings
    manager.backend.windows = [raw_window(store.get_terminal(terminal_id))]
    w = manager.development.create(project, "managed", "codex")
    store.reserve_launch(
        project["project_id"], "managed", directory=w["path"], agent="codex", parallel=True
    )
    store.assign_project(terminal_id, project["project_id"])
    store.db.execute(
        "UPDATE terminal_launches SET terminal_id=?,status='opened' WHERE request_id='managed'",
        (terminal_id,),
    )
    store.db.execute(
        "UPDATE terminals SET display_name=? WHERE terminal_id=?",
        (store.get_launch("managed")["display_name"], terminal_id),
    )
    # Keep the worker's sample fresh, while testing the real Manager checks and Git operations.
    manager.rescan = lambda terminal_id: store.list_terminals()
    return manager, w, root


def development_panel(context):
    _, terminal_id, settings, cards, _ = context
    return cards.development.panel(settings, "ou_owner", "oc_private", terminal_id)


def session_tools(context):
    store, terminal_id, settings, cards, _ = context
    terminal = cards._workspace(settings, "ou_owner", "oc_private", store.get_terminal(terminal_id))
    return click(cards, settings, terminal, "需求与会话")["card"]["data"]


def title_input(panel):
    form = next(e for e in panel["body"]["elements"] if e["tag"] == "form")
    return next(e for e in form["elements"] if e["name"] == "development_title")


@pytest.mark.parametrize("source", ["default", "task", "manual"])
def test_feishu_prefills_and_submits_english_merge_title(cards_context, managed, source):
    manager, w, _ = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    if source == "task":
        task, _ = store.create_task(
            TaskRequest(
                terminal_id=terminal_id, agent="codex", instruction="修复终端名称\n补充验证"
            ),
            feishu_origin={
                "app_id": settings.app_id, "user_id": "ou_owner", "chat_id": "oc_private"
            },
        )
        for status in (Status.LOCATING, Status.READY, Status.SENDING, Status.COMPLETED):
            store.transition(task["task_id"], status, "test progress")
        store.release(task["task_id"], "done")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    panel = development_panel(cards_context)
    terminal_name = store.get_launch("managed")["display_name"]
    assert f"终端：{terminal_name}" in json.dumps(panel, ensure_ascii=False)
    title = "Fix terminal naming" if source == "task" else "Implement requirement 1"
    assert title_input(panel)["default_value"] == title
    fields = {"development_title": "调整后台配色"} if source == "manual" else None
    if fields:
        title = "Update admin colors"
    click(cards, settings, panel, "提交并申请合并", fields=fields)
    queued = project_merges(store, w["project_id"])[0]
    assert queued["title"] == title
    notifier = SimpleNamespace(send_card=lambda *args, **kwargs: None)
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert manager.development.requests(w["workspace_id"])[0]["title"] == title
    assert git(w["path"], "log", "-1", "--format=%s") == title


def test_completed_parallel_task_result_offers_merge_request_entry(cards_context, managed):
    manager, workspace, _ = managed
    store, terminal_id, settings, cards, _ = cards_context
    task, _ = store.create_task(
        TaskRequest(terminal_id=terminal_id, agent="codex", instruction="完成实现"),
        event_id="parallel-result",
        message_id="parallel-result-message",
        feishu_origin={
            "app_id": settings.app_id,
            "user_id": "ou_owner",
            "chat_id": "oc_private",
        },
    )
    store.transition(task["task_id"], Status.LOCATING, "located")
    store.transition(task["task_id"], Status.READY, "ready")
    store.transition(task["task_id"], Status.SENDING, "sent")
    store.transition(task["task_id"], Status.COMPLETED, "done")

    result = cards.result_card(
        settings, "ou_owner", "oc_private", task["task_id"], image_key="image-key"
    )
    assert "提交合并申请" in {button["text"]["content"] for button in buttons(result)}

    opened = click(cards, settings, result, "提交合并申请")
    form = opened["card"]["data"]
    assert form["header"]["title"]["content"] == "开发与合并"
    assert "development_form" in {element.get("name") for element in form["body"]["elements"]}


def test_completed_parallel_task_screenshot_offers_merge_request_entry(
    cards_context, managed,
):
    manager, workspace, _ = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    task, _ = store.create_task(
        TaskRequest(terminal_id=terminal_id, agent="codex", instruction="完成实现"),
        event_id="parallel-screenshot",
        message_id="parallel-screenshot-message",
        feishu_origin={
            "app_id": settings.app_id,
            "user_id": "ou_owner",
            "chat_id": "oc_private",
        },
    )
    store.transition(task["task_id"], Status.LOCATING, "located")
    store.transition(task["task_id"], Status.READY, "ready")
    store.transition(task["task_id"], Status.SENDING, "sent")
    store.transition(
        task["task_id"], Status.COMPLETED, "done", screenshot=TEST_PNG, result_summary="完成"
    )
    result = cards.result_card(settings, "ou_owner", "oc_private", task["task_id"])
    click(cards, settings, result, "查看截图")
    payload = outgoing[-1][2]
    sent = []
    notifier = SimpleNamespace(
        upload_image=lambda _: "uploaded-image",
        send_card=lambda _chat, content, **_kwargs: sent.append(content),
    )
    cards.deliver_screenshot(settings, payload, notifier, SimpleNamespace())
    assert "提交合并申请" in {button["text"]["content"] for button in buttons(sent[0])}


def test_feishu_next_requirement_does_not_inherit_prefilled_title(cards_context, managed):
    manager, w, _ = managed
    _, _, settings, cards, outgoing = cards_context
    panel = session_tools(cards_context)
    assert title_input(panel)["default_value"] == ""
    click(cards, settings, panel, "开始新需求")
    notifier = SimpleNamespace(send_card=lambda *args, **kwargs: None)
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert manager.development.workspace(w["workspace_id"])["title"] == ""
    panel = development_panel(cards_context)
    assert title_input(panel)["default_value"] == "Implement requirement 2"


def test_feishu_commit_prepare_confirm_and_replay(cards_context, managed):
    manager, w, root = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    (Path(w["path"]) / "feature.txt").write_text("feature")
    form = development_panel(cards_context)
    click(cards, settings, form, "提交并申请合并", fields={"development_title": "feature"})
    assert not manager.development.requests(w["workspace_id"])  # callback is asynchronous
    payload = outgoing[-1][2]
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))
    for _ in range(2):
        cards.development.deliver(settings, payload, notifier, manager)
    requests = manager.development.requests(w["workspace_id"])
    assert len(requests) == 1 and requests[0]["status"] == "ready"
    elements = sent[-1]["body"]["elements"]
    request_details = next(
        element for element in elements
        if element.get("header", {}).get("title", {}).get("content") == "合并详情"
    )
    assert request_details["expanded"] is False
    assert "git diff --check" in json.dumps(request_details["elements"], ensure_ascii=False)
    visible_actions = [
        action["text"]["content"] for element in elements if element["tag"] != "collapsible_panel"
        for action in buttons(element)
    ]
    assert "确认合入" in visible_actions
    assert "重新准备合并" not in visible_actions
    click(cards, settings, sent[-1], "确认合入")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert (root / "feature.txt").exists()
    assert manager.development.request(requests[0]["request_id"])["status"] == "merged"
    for merged_card in (sent[-1], development_panel(cards_context)):
        next_requirement = click(cards, settings, merged_card, "新需求")["card"]["data"]
        assert title_input(next_requirement)["default_value"] == ""
        assert "开始新需求" in {
            action["text"]["content"] for action in buttons(next_requirement)
        }


def test_project_merge_timeline_tracks_feishu_submission_and_confirmation(cards_context, managed):
    manager, w, _ = managed
    store, _, settings, cards, outgoing = cards_context
    app = create_app(
        Settings(api_token="timeline-token"), store=store, manager=manager, background=False
    )
    auth = {"Authorization": "Bearer timeline-token"}
    endpoint = f"/api/projects/{w['project_id']}/development/merges"
    (Path(w["path"]) / "feature.txt").write_text("feature")
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))

    with TestClient(app) as client:
        queued_card = click(cards, settings, development_panel(cards_context), "提交并申请合并")
        assert client.get(endpoint).status_code == 401
        pending = client.get(endpoint, headers=auth).json()[0]
        assert pending["status"] == "queued" and pending["request_id"] is None
        assert pending["branch"] == w["branch"]
        queued_link = next(
            b for b in buttons(queued_card["card"]["data"])
            if b["text"]["content"] == "查看合并进度"
        )
        assert queued_link["behaviors"][0]["default_url"].endswith(
            f"?mergeProject={w['project_id']}&merge={pending['id']}#terminals"
        )
        payload = outgoing[-1][2]
        for _ in range(2):
            cards.development.deliver(settings, payload, notifier, manager)

        request_id = manager.development.requests(w["workspace_id"])[0]["request_id"]
        details_url = f"{endpoint}/{request_id}"
        ready = client.get(details_url, headers=auth).json()
        assert ready["status"] == "ready"
        assert client.get(f"{endpoint}/{pending['id']}", headers=auth).json() == ready
        assert [event["stage"] for event in ready["events"]] == [
            "queued", "submitting", "committed", "preparing", "integrated", "checking", "ready"
        ]
        assert "git diff --check" in ready["events"][-2]["detail"]
        link = next(b for b in buttons(sent[-1]) if b["text"]["content"] == "查看合并进度")
        assert link["behaviors"][0]["default_url"].endswith(
            f"?mergeProject={w['project_id']}&merge={request_id}#terminals"
        )
        other = store.create_project("Other", str(Path(w["root"]) / "other"), "")
        assert client.get(
            f"/api/projects/{other['project_id']}/development/merges/{request_id}", headers=auth
        ).status_code == 404

        click(cards, settings, sent[-1], "确认合入")
        cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
        merged = client.get(details_url, headers=auth).json()
        assert merged["status"] == "merged" and merged["result_sha"]
        assert [event["stage"] for event in merged["events"][-3:]] == [
            "queued", "confirming", "merged"
        ]
        assert len(client.get(endpoint, headers=auth).json()) == 1


def test_failed_check_output_survives_successful_recheck(cards_context, managed):
    manager, w, _ = managed
    store, _, settings, cards, outgoing = cards_context
    manager.settings.development_check_commands = [
        [sys.executable, "-c", "print('first check failed'); raise SystemExit(1)"],
    ]
    (Path(w["path"]) / "feature.txt").write_text("feature")
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))
    click(cards, settings, development_panel(cards_context), "提交并申请合并")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    request_id = manager.development.requests(w["workspace_id"])[0]["request_id"]
    failed = project_merges(store, w["project_id"], request_id)
    assert failed["status"] == "failed"
    assert "first check failed" in failed["events"][-1]["detail"]
    assert "exit 1" in failed["events"][-1]["detail"]

    manager.settings.development_check_commands = []
    click(cards, settings, sent[-1], "修复后重新检查")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    ready = project_merges(store, w["project_id"], request_id)
    assert ready["status"] == "ready"
    assert ready["events"][:len(failed["events"])] == failed["events"]
    assert [event["stage"] for event in ready["events"][-4:]] == [
        "queued", "rechecking", "checking", "ready"
    ]


@pytest.mark.parametrize("first_result", ["success", "needs_guidance", "keeps_markers"])
def test_feishu_repairs_conflicts_and_checks_without_merging(
    cards_context, managed, monkeypatch, first_result,
):
    manager, w, root = managed
    store, _, settings, cards, outgoing = cards_context
    source = Path(w["path"])
    (source / "base.txt").write_text("feature\n")
    (root / "base.txt").write_text("master\n")
    git(root, "commit", "-am", "master")
    master = git(root, "rev-parse", "HEAD")
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))
    click(cards, settings, development_panel(cards_context), "提交并申请合并")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    merge, = manager.development.requests(w["workspace_id"])
    integration = Path(merge["integration_path"])
    assert merge["status"] == "conflict"
    merge_message = Path(
        git(integration, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_MSG")
    )
    merge_message.write_text("合并：并行开发需求\n", encoding="utf-8")
    assert "一键修复冲突" in {b["text"]["content"] for b in buttons(sent[-1])}

    calls = []

    def run_agent(path, agent, files, guidance, settings, *, guard):
        calls.append((path, agent, files, guidance))
        if first_result == "needs_guidance" and not guidance:
            raise Conflict("请确认合并后的内容。")
        if first_result == "keeps_markers" and not guidance:
            return "Agent reported success without resolving the markers"
        (path / "base.txt").write_text("combined\n")
        return "Combined the changes from both branches."

    monkeypatch.setattr("terminal_agent.development.repair_with_agent", run_agent)
    click(cards, settings, sent[-1], "一键修复冲突")
    payload = outgoing[-1][2]
    cards.development.deliver(settings, payload, notifier, manager)
    cards.development.deliver(settings, payload, notifier, manager)
    assert calls == [(integration, "codex", ["base.txt"], "")]
    if first_result != "success":
        failure = json.dumps(sent[-1], ensure_ascii=False)
        assert "base.txt" in failure
        if first_result == "needs_guidance":
            assert "请确认合并后的内容" in failure
        assert git(integration, "diff", "--name-only", "--diff-filter=U") == "base.txt"
        assert git(integration, "rev-parse", "HEAD") == master
        click(cards, settings, sent[-1], "补充要求并重试",
              fields={"repair_guidance": "保留两边内容"})
        cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
        assert calls[-1] == (integration, "codex", ["base.txt"], "保留两边内容")
    ready = project_merges(store, w["project_id"], merge["request_id"])
    assert ready["status"] == "ready"
    assert "Combined the changes from both branches." in json.dumps(sent[-1], ensure_ascii=False)
    assert git(integration, "log", "-1", "--format=%B") == "Merge: Implement requirement 1"
    assert "确认合入" in {b["text"]["content"] for b in buttons(sent[-1])}
    assert git(integration, "status", "--porcelain") == ""
    assert (integration / "base.txt").read_text() == "combined\n"
    assert git(root, "rev-parse", "master") == master
    assert (source / "base.txt").read_text() == "feature\n"


def test_confirm_after_target_moves_shows_reprepare_on_both_surfaces(cards_context, managed):
    manager, w, root = managed
    store, _, settings, cards, outgoing = cards_context
    (Path(w["path"]) / "feature.txt").write_text("feature")
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))
    click(cards, settings, development_panel(cards_context), "提交并申请合并")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert not any(e["tag"] == "form" for e in sent[-1]["body"]["elements"])

    git(root, "commit", "--allow-empty", "-m", "advance target")
    click(cards, settings, sent[-1], "确认合入")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    actions = {b["text"]["content"] for b in buttons(sent[-1]) if b.get("type") == "primary"}
    assert actions == {"重新准备合并"}
    assert "主分支已变化" in json.dumps(sent[-1], ensure_ascii=False)

    request_id = manager.development.requests(w["workspace_id"])[0]["request_id"]
    progress = project_merges(store, w["project_id"], request_id)
    assert progress["attention"]["next_action"] == "prepare"
    assert "主分支已变化" in progress["attention"]["message"]
    click(cards, settings, sent[-1], "重新准备合并")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert not project_merges(store, w["project_id"], request_id)["attention"]


def test_next_requirement_reuses_terminal_queues_reset_and_snapshots_tasks(cards_context, managed):
    manager, w, root = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    form = session_tools(cards_context)
    click(cards, settings, form, "开始新需求", fields={"development_title": "next"})
    payload = outgoing[-1][2]
    notifier = SimpleNamespace(send_card=lambda *a, **kw: None)
    for _ in range(2):
        cards.development.deliver(settings, payload, notifier, manager)
    current = manager.development.workspace(w["workspace_id"])
    assert current["path"] == w["path"] and current["branch"] != w["branch"]
    assert title_input(development_panel(cards_context))["default_value"] == "next"
    tasks = store.list_tasks()
    assert len(tasks) == 1 and tasks[0]["instruction"] == "/clear"
    assert tasks[0]["development_branch"] == current["branch"]
    assert tasks[0]["development_workspace"] == w["workspace_id"]


@pytest.mark.parametrize("change", ["busy", "revoked", "project", "stale_branch"])
def test_worker_revalidates_before_committing(cards_context, managed, change):
    manager, w, root = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    path = Path(w["path"]) / "feature.txt"
    path.write_text("feature")
    form = development_panel(cards_context)
    click(cards, settings, form, "提交并申请合并")
    payload = outgoing[-1][2]
    before = git(w["path"], "rev-parse", "HEAD")
    if change == "busy":
        store.create_task(TaskRequest(terminal_id=terminal_id, agent="codex", instruction="work"))
    elif change == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    elif change == "project":
        store.assign_project(terminal_id, None)
    else:
        store.db.execute(
            "UPDATE development_workspaces SET branch=? WHERE workspace_id=?",
            ("different", w["workspace_id"]),
        )
    cards.development.deliver(
        settings, payload, SimpleNamespace(send_card=lambda *a, **kw: None), manager
    )
    assert git(w["path"], "rev-parse", "HEAD") == before
    assert path.exists()
    assert not manager.development.requests(w["workspace_id"])


def test_task_submission_is_blocked_during_git_operation(cards_context, managed, monkeypatch):
    manager, w, _ = managed
    store, terminal_id, *_ = cards_context

    def check(*args, **kwargs):
        with pytest.raises(Conflict, match="切换需求"):
            store.create_task(
                TaskRequest(terminal_id=terminal_id, agent="codex", instruction="work")
            )
        raise Conflict("test interrupted")

    monkeypatch.setattr(manager.development, "submit", check)
    with pytest.raises(Conflict, match="interrupted"):
        manager.development_action(
            w["workspace_id"], "submit", "blocked", expected_branch=w["branch"]
        )
    assert terminal_id not in store.developing_windows


def test_interrupted_new_requirement_exposes_reset_and_blocks_old_context(cards_context, managed):
    manager, w, _ = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    current = manager.development.next_requirement(w["workspace_id"], "interrupted")
    with pytest.raises(Conflict, match="重建新会话"):
        store.create_task(TaskRequest(terminal_id=terminal_id, agent="codex", instruction="work"))
    form = session_tools(cards_context)
    click(cards, settings, form, "重建新会话")
    cards.development.deliver(
        settings, outgoing[-1][2], SimpleNamespace(send_card=lambda *a, **kw: None), manager
    )
    assert store.list_tasks()[0]["instruction"] == "/clear"
    assert manager.development.workspace(w["workspace_id"])["branch"] == current["branch"]
    assert manager.development.workspace(w["workspace_id"])["reset_required"]


def test_new_requirement_notifies_feishu_when_new_session_is_ready(cards_context, managed):
    manager, w, _ = managed
    store, _, settings, cards, outgoing = cards_context
    sent = []
    notifier = SimpleNamespace(
        send_card=lambda chat, content, **kw: sent.append((chat, content)),
        upload_image=lambda png: "img_test",
    )
    click(cards, settings, session_tools(cards_context), "开始新需求")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert len(sent) == 1 and "可以发送新需求" not in json.dumps(sent[0], ensure_ascii=False)
    assert "重建新会话" not in {b["text"]["content"] for b in buttons(sent[0][1])}

    manager.backend.screen = Screen(text="OpenAI Codex\nPrevious conversation\n›")
    manager.tick()
    manager.tick()
    assert store.list_tasks()[0]["status"] == Status.SENDING
    assert cards.flush_results(settings, notifier) is None

    manager.backend.screen = Screen(text="OpenAI Codex\n›")
    manager.tick()
    assert cards.flush_results(settings, notifier) is None
    manager.tick()
    assert cards.flush_results(settings, notifier) is True
    assert sent[-1][0] == "oc_private"
    assert "可以发送新需求" in json.dumps(sent[-1][1], ensure_ascii=False)
    assert not manager.development.workspace(w["workspace_id"])["reset_required"]
    workspace = click(cards, settings, sent[-1][1], "发送新需求")["card"]["data"]
    click(cards, settings, workspace, "发送任务", event_id="new-task", form="work")
    task = next(t for t in store.list_tasks() if t["instruction"] == "work")
    assert task["development_branch"] == manager.development.workspace(w["workspace_id"])["branch"]


def test_failed_reset_can_be_retried_without_allowing_an_old_context(cards_context, managed):
    manager, w, _ = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    click(cards, settings, session_tools(cards_context), "开始新需求")
    notifier = SimpleNamespace(send_card=lambda *args, **kwargs: None)
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    task_id = store.list_tasks()[0]["task_id"]
    store.transition(task_id, Status.FAILED, "test failure")
    store.release(task_id, "test release")
    with pytest.raises(Conflict, match="重建新会话"):
        store.create_task(TaskRequest(terminal_id=terminal_id, agent="codex", instruction="work"))
    branch = manager.development.workspace(w["workspace_id"])["branch"]
    click(cards, settings, session_tools(cards_context), "重建新会话")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    retry = next(t for t in store.list_tasks() if t["status"] == Status.RECEIVED)
    assert retry["instruction"] == "/clear"
    assert manager.development.workspace(w["workspace_id"])["branch"] == branch


def test_confirm_reserves_main_terminal_across_connections(cards_context, managed, monkeypatch):
    from terminal_agent import development as module
    from terminal_agent.models import Agent, Observation, RawWindow, ScreenState
    from terminal_agent.storage import Store

    manager, w, root = managed
    store = cards_context[0]
    main = store.sync_windows([RawWindow(11, 21, "WindowsTerminal.exe", 1, "Main")])[0]
    terminal_id = main["terminal_id"]
    subdirectory = root / "subproject"
    subdirectory.mkdir()
    main_project = store.create_project("Main subproject", str(subdirectory), str(subdirectory))
    store.assign_project(terminal_id, main_project["project_id"])
    store.observation(terminal_id, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"))
    (Path(w["path"]) / "feature.txt").write_text("feature")
    request = manager.development.submit(w["workspace_id"], "feature")
    manager.development.prepare(request["request_id"])
    original_git = module.git
    database = store.db.execute("PRAGMA database_list").fetchone()[2]
    peer = Store(database)
    checked = []

    def during_merge(path, *args, **kwargs):
        if args[:2] == ("merge", "--ff-only"):
            with pytest.raises(Conflict, match="正在合入"):
                peer.create_task(
                    TaskRequest(terminal_id=terminal_id, agent="codex", instruction="work")
                )
            with pytest.raises(Conflict, match="稍后关闭"):
                peer.claim_close(terminal_id, "close-during-merge", {})
            checked.append(True)
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(module, "git", during_merge)
    try:
        assert manager.development.confirm(request["request_id"])["status"] == "merged"
        assert checked and (root / "feature.txt").exists()
        assert not store._rows("SELECT * FROM development_terminal_locks")
        assert terminal_id not in store.developing_windows
    finally:
        peer.close()


def test_running_workspace_operation_rejects_another(cards_context, managed):
    manager, w, _ = managed
    store = cards_context[0]
    store.db.execute(
        "INSERT INTO development_operations(operation_id,workspace_id,action,status) "
        "VALUES('ongoing',?,'submit','running')",
        (w["workspace_id"],),
    )
    with pytest.raises(Conflict, match="其他开发操作"):
        manager.development_action(
            w["workspace_id"], "next", "another", expected_branch=w["branch"]
        )
    assert manager.development.workspace(w["workspace_id"])["branch"] == w["branch"]


def test_old_pending_requests_are_accessible_with_paging(cards_context, managed):
    import json

    _, w, _ = managed
    store, terminal_id, settings, cards, _ = cards_context
    requests = [
        dict(
            request_id=str(i),
            title=f"requirement-{i}",
            branch=f"branch-{i}",
            source_sha="a" * 40,
            target_sha="b" * 40,
            result_sha=None,
            status="merged" if i < 6 else "pending",
            integration_path=None,
            detail="",
        )
        for i in range(12)
    ]
    store.db.executemany(
        "INSERT INTO development_merges "
        "(request_id,workspace_id,root,target,branch,source_sha,title,status) "
        "VALUES (? ,?, ?, ?, ?, ?, ?, ?)",
        [
            (r["request_id"], w["workspace_id"], w["root"], w["target"], r["branch"],
             r["source_sha"], r["title"], r["status"])
            for r in requests
        ],
    )
    first = development_panel(cards_context)
    assert "requirement-11" in json.dumps(first, ensure_ascii=False)
    response = click(cards, settings, first, "下一页")
    assert "requirement-6" in json.dumps(response, ensure_ascii=False)
    assert "上一页" in json.dumps(response, ensure_ascii=False)
    assert (
        cards.development.development.for_terminal(terminal_id)["workspace_id"] == w["workspace_id"]
    )


def test_autonomous_target_pins_managed_branch(cards_context, managed):
    from .test_autonomous_development import finish, versions

    manager, workspace, _ = managed
    store, terminal_id, *_ = cards_context
    auto = manager.autonomous
    run = auto.create(workspace["project_id"], terminal_id, "codex", versions())
    first = run["steps"][0]["task_id"]
    store.db.execute(
        "UPDATE development_workspaces SET branch='another' WHERE workspace_id=?",
        (workspace["workspace_id"],),
    )
    assert not store.task_target_matches(store.get_task(first), store.get_terminal(terminal_id))
    finish(store, first, "TERMLOOPER: PASS")
    auto.reconcile()
    assert auto.detail(run["run_id"])["status"] == "WAITING_MANUAL"
    assert not auto.resume(run["run_id"])["steps"][1]["task_id"]


def test_manual_checkout_before_send_blocks_automatic_input(cards_context, managed):
    from .test_autonomous_development import versions

    manager, workspace, _ = managed
    store, terminal_id, *_ = cards_context
    run = manager.autonomous.create(workspace["project_id"], terminal_id, "codex", versions())
    git(workspace["path"], "switch", "-c", "unrelated")
    for _ in range(4):
        manager.tick()
    task = store.get_task(run["steps"][0]["task_id"])
    assert not manager.backend.sent
    assert task["status"] == "NEEDS_MANUAL_CHECK" and "工作区" in task["error"]


def test_draft_uses_planning_checkout_not_main_project(cards_context, managed):
    from terminal_agent.roadmap_draft import DraftStep

    from .test_autonomous_development import finish

    manager, workspace, root = managed
    store, terminal_id, *_ = cards_context
    plan = manager.roadmap.create(
        workspace["project_id"], terminal_id, "codex", 1, requirement="查询订单",
    )
    name = f"ROADMAP.{plan['plan_id']}.md"
    content = "## V1 查询\n风险：低\n前置：无\n开发内容：查询\n验收标准：分页\n测试要求：空数据"
    (Path(workspace["path"]) / name).write_text(content, encoding="utf-8")
    (root / name).write_text(content.replace("查询", "其他需求"), encoding="utf-8")
    finish(store, plan["task_id"], "TERMLOOPER: PASS")
    manager.roadmap.reconcile()
    draft = manager.roadmap.pending_draft(workspace["project_id"])
    step = DraftStep(**draft["draft_steps"][0])
    assert step.title == "查询"
    git(workspace["path"], "switch", "-c", "unrelated")
    with pytest.raises(Conflict):
        manager.roadmap.confirm(plan["plan_id"], [step])
    assert not manager.autonomous.list()
