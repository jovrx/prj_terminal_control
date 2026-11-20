from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_agent.config import Settings
from terminal_agent.models import TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict

from .helpers import FakeWindows
from .test_feishu_cards import cards_context as cards_context
from .test_feishu_cards import click
from .test_worktree_flow import development as development
from .test_worktree_flow import git


@pytest.fixture
def managed(cards_context, development):
    store, terminal_id, settings, cards, outgoing = cards_context
    _, _, root = development
    project = store.create_project("Project", str(root), str(root))
    manager = Manager(Settings(), store, FakeWindows())
    w = manager.development.create(project, "managed", "codex")
    store.reserve_launch(
        project["project_id"], "managed", directory=w["path"], agent="codex", parallel=True
    )
    store.assign_project(terminal_id, project["project_id"])
    store.db.execute(
        "UPDATE terminal_launches SET terminal_id=?,status='opened' WHERE request_id='managed'",
        (terminal_id,),
    )
    # Keep the worker's sample fresh, while testing the real Manager checks and Git operations.
    manager.rescan = lambda terminal_id: store.list_terminals()
    return manager, w, root


def development_panel(context):
    _, terminal_id, settings, cards, _ = context
    return cards.development.panel(settings, "ou_owner", "oc_private", terminal_id)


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
    click(cards, settings, sent[-1], "确认合入")
    cards.development.deliver(settings, outgoing[-1][2], notifier, manager)
    assert (root / "feature.txt").exists()
    assert manager.development.request(requests[0]["request_id"])["status"] == "merged"


def test_next_requirement_reuses_terminal_queues_reset_and_snapshots_tasks(cards_context, managed):
    manager, w, root = managed
    store, terminal_id, settings, cards, outgoing = cards_context
    form = development_panel(cards_context)
    click(cards, settings, form, "开始新需求", fields={"development_title": "next"})
    payload = outgoing[-1][2]
    notifier = SimpleNamespace(send_card=lambda *a, **kw: None)
    for _ in range(2):
        cards.development.deliver(settings, payload, notifier, manager)
    current = manager.development.workspace(w["workspace_id"])
    assert current["path"] == w["path"] and current["branch"] != w["branch"]
    tasks = store.list_tasks()
    assert len(tasks) == 1 and tasks[0]["instruction"] == "/new"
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
    form = development_panel(cards_context)
    click(cards, settings, form, "重建新会话")
    cards.development.deliver(
        settings, outgoing[-1][2], SimpleNamespace(send_card=lambda *a, **kw: None), manager
    )
    assert store.list_tasks()[0]["instruction"] == "/new"
    assert manager.development.workspace(w["workspace_id"])["branch"] == current["branch"]
    assert not manager.development.workspace(w["workspace_id"])["reset_required"]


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


def test_old_pending_requests_are_accessible_with_paging(cards_context, managed, monkeypatch):
    import json

    _, w, _ = managed
    _, terminal_id, settings, cards, _ = cards_context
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
    monkeypatch.setattr(cards.development.development, "requests", lambda _: requests.copy())
    first = development_panel(cards_context)
    assert "requirement-6" in json.dumps(first, ensure_ascii=False)
    response = click(cards, settings, first, "下一页")
    assert "requirement-11" in json.dumps(response, ensure_ascii=False)
    assert "上一页" in json.dumps(response, ensure_ascii=False)
    assert (
        cards.development.development.for_terminal(terminal_id)["workspace_id"] == w["workspace_id"]
    )
