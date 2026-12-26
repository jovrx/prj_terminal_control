"""Integration scenarios for opt-in, project-local acceptance levels."""

import json
import sys
from contextlib import closing

import pytest
from pydantic import ValidationError

from terminal_agent.config import ProjectChecks
from terminal_agent.development import git
from terminal_agent.storage import Conflict

from .test_autonomous_development import finish, setup, versions


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "feature")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    commit(root, "base")
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        store.update_project(project, dict(directory=str(root), directory_key=str(root)))
        yield root, manager, project, terminal


def commit(root, text):
    (root / "orders.py").write_text(text, encoding="utf-8")
    git(root, "add", "orders.py")
    git(root, "commit", "-m", text)
    return git(root, "rev-parse", "HEAD")


def command(script="pass"):
    return [sys.executable, "-c", script]


def start(repo, level=2, **kwargs):
    root, manager, project, terminal = repo
    manager.settings.autonomous_checks[project] = ProjectChecks(
        directory=root,
        minimum_level=level,
        **kwargs,
    )
    return manager.autonomous.create(project, terminal, "codex", versions())


def check(manager, run, ticks=1):
    finish(manager.store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
    manager.autonomous.reconcile()
    for _ in range(ticks):
        manager.acceptance.tick()
        manager.autonomous.reconcile()
    return manager.autonomous.detail(run["run_id"])


def test_l4_requires_both_command_categories(repo):
    for missing in ({"commands": [command()]}, {"test_commands": [command()]}):
        with pytest.raises(ValidationError, match="L[34]"):
            start(repo, 4, **missing)


def test_l4_persists_range_and_separate_results_and_rejects_failed_tests(repo):
    root, manager, *_ = repo
    base = git(root, "rev-parse", "HEAD")
    run = start(repo, 4, commands=[command()], test_commands=[command("raise SystemExit(7)")])
    head = commit(root, "feature implementation")
    run = check(manager, run, 2)
    assert run["status"] == "FAILED" and not run["steps"][1]["task_id"]
    assert "L4" in run["attempts"][0]["evidence"]
    row = manager.store._rows("SELECT * FROM version_evidence")[0]
    delta = json.loads(row["git_json"])
    assert delta["base"] == base and delta["head"] == head
    assert delta["branch"] == "feature" and delta["files"] == ["orders.py"]
    checks = json.loads(row["checks_json"])
    assert [(c["level"], c["exit_code"]) for c in checks] == [(3, 0), (4, 7)]


def test_l2_advances_only_with_git_evidence(repo):
    root, manager, *_ = repo
    run = start(repo)
    commit(root, "first change")
    run = check(manager, run)
    assert run["steps"][1]["task_id"] and "L2" in run["attempts"][0]["evidence"]


@pytest.mark.parametrize("change", ["none", "dirty", "branch", "policy", "missing"])
def test_l2_no_change_or_missing_or_stale_evidence_never_advances(repo, change):
    root, manager, project, _ = repo
    run = start(repo)
    if change != "none":
        commit(root, "new feature")
    if change == "dirty":
        (root / "orders.py").write_text("unverified")
    if change == "branch":
        git(root, "switch", "-c", "another")
    if change == "policy":
        del manager.settings.autonomous_checks[project]
    if change == "missing":
        manager.store.db.execute("DELETE FROM version_evidence")
    result = check(manager, run)
    assert result["status"] == "WAITING_MANUAL" and not result["steps"][1]["task_id"]


def test_l4_cannot_combine_checks_across_commits(repo):
    root, manager, *_ = repo
    run = start(repo, 4, commands=[command()], test_commands=[command()])
    commit(root, "new feature")
    run = check(manager, run)
    assert not run["steps"][1]["task_id"]
    commit(root, "unverified edit")
    manager.acceptance.tick()
    manager.autonomous.reconcile()
    assert manager.autonomous.detail(run["run_id"])["status"] == "WAITING_MANUAL"


def test_main_protected_before_dispatch(repo):
    root, manager, *_ = repo
    git(root, "switch", "-c", "main")
    with pytest.raises(Conflict):
        start(repo)
    assert not manager.store.list_tasks()


def reviewer(repo):
    from terminal_agent.models import RawWindow

    _, manager, project, developer = repo
    manager.backend.windows.append(RawWindow(11, 101, "WindowsTerminal.exe", 1.0, "Review"))
    manager.refresh()
    terminal = next(
        t["terminal_id"] for t in manager.store.list_terminals() if t["terminal_id"] != developer
    )
    manager.store.assign_project(terminal, project)
    return terminal


def reviewed(repo, terminal):
    return start(
        repo,
        5,
        commands=[command()],
        test_commands=[command()],
        functional_commands=[command()],
        reviewer_terminal_id=terminal,
        reviewer_agent="claude",
    )


def test_review_never_uses_development_terminal(repo):
    _, manager, _, terminal = repo
    with pytest.raises(Conflict, match="审查"):
        reviewed(repo, terminal)
    assert not manager.store.list_tasks()


def review_task(manager, task_id):
    row = manager.store._rows("SELECT * FROM version_reviews WHERE task_id=?", (task_id,))[0]
    return manager.store.get_task(row["review_task_id"])


def test_l5_rechecks_full_range_after_review_rejection_and_bounds_repair(repo):
    root, manager, *_ = repo
    manager.settings.autonomous_max_repairs = 1
    terminal = reviewer(repo)
    base = git(root, "rev-parse", "HEAD")
    run = reviewed(repo, terminal)
    for index in range(2):
        head = commit(root, f"attempt {index}")
        run = check(manager, run, 3)
        assert not run["steps"][1]["task_id"]
        task_id = run["steps"][0]["task_id"]
        review = review_task(manager, task_id)
        assert review["terminal_id"] == terminal and review["agent"] == "claude"
        assert base in review["instruction"] and head in review["instruction"]
        assert "实现并测试" in review["instruction"]
        manager.autonomous.reconcile()
        assert review_task(manager, task_id)["task_id"] == review["task_id"]
        finish(manager.store, review["task_id"], "TESTS: 缺少回归\nTERMLOOPER: FAIL")
        manager.autonomous.reconcile()
        run = manager.autonomous.detail(run["run_id"])
        assert not run["steps"][1]["task_id"]
        if not index:
            retry = manager.store.get_task(run["steps"][0]["task_id"])
            assert "审查" in retry["instruction"] and "测试" in retry["instruction"]
            assert "缺少回归" not in retry["instruction"]
    assert run["status"] == "FAILED" and len(run["attempts"]) == 2


@pytest.mark.parametrize("case", ["pass", "empty", "drift", "rebound", "cancel", "missing"])
def test_review_requires_real_opinion_and_stable_targets(repo, case):
    root, manager, *_ = repo
    terminal = reviewer(repo)
    run = reviewed(repo, terminal)
    commit(root, "implemented")
    run = check(manager, run, 3)
    task_id = run["steps"][0]["task_id"]
    review = review_task(manager, task_id)
    if case == "cancel":
        manager.autonomous.cancel(run["run_id"])
        assert manager.store.get_task(review["task_id"])["status"] == "CANCELLED"
        return
    if case == "drift":
        commit(root, "unreviewed")
    if case == "rebound":
        manager.store.assign_project(terminal, None)
    if case == "missing":
        manager.store.db.execute("UPDATE version_evidence SET checks_json='[]'")
    opinion = "" if case == "empty" else "已核对需求与测试。\n"
    finish(manager.store, review["task_id"], opinion + "TERMLOOPER: PASS")
    manager.autonomous.reconcile()
    run = manager.autonomous.detail(run["run_id"])
    if case == "pass":
        assert run["steps"][1]["task_id"] and "审查" in run["attempts"][0]["evidence"]
    else:
        assert run["status"] == "WAITING_MANUAL" and not run["steps"][1]["task_id"]


def test_change_before_input_never_sends_commit_instruction(repo):
    root, manager, *_ = repo
    run = start(repo)
    git(root, "switch", "-c", "main")
    for _ in range(5):
        manager.tick()
    assert not manager.backend.sent
    task = manager.store.get_task(run["steps"][0]["task_id"])
    assert task["status"] == "NEEDS_MANUAL_CHECK"


def test_removed_policy_does_not_downgrade_scheduled_plan(repo):
    root, manager, project, terminal = repo
    manager.settings.autonomous_checks[project] = ProjectChecks(directory=root, minimum_level=2)
    manager.autonomous.wall_clock = lambda: 100
    run = manager.autonomous.create(project, terminal, "codex", versions(), scheduled_at=200)
    del manager.settings.autonomous_checks[project]
    manager.autonomous.wall_clock = lambda: 250
    manager.autonomous.reconcile()
    run = manager.autonomous.detail(run["run_id"])
    assert run["status"] == "WAITING_MANUAL" and not run["steps"][0]["task_id"]


def test_delivery_links_checks_reviews_and_scoped_diff_without_merging(repo):
    from fastapi.testclient import TestClient

    from terminal_agent.api import create_app

    from .test_api import AUTH

    root, manager, project, _ = repo
    store = manager.store
    run = reviewed(repo, reviewer(repo))
    head = commit(root, "feature delivery")
    run = check(manager, run, 3)
    task_id = run["steps"][0]["task_id"]
    review = review_task(manager, task_id)
    finish(store, review["task_id"], "已核对需求与测试。\nTERMLOOPER: PASS")
    manager.autonomous.reconcile()
    manager.settings.api_token = "local-test-token"
    url = f"/api/autonomous-runs/{run['run_id']}/delivery"
    app = create_app(manager.settings, store=store, manager=manager, background=False)
    with TestClient(app) as client:
        assert client.get(url).status_code == 401
        response = client.get(url, headers=AUTH)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["project_id"] == project
        first, second = data["versions"]
        assert first["status"] == "COMPLETED" and first["instruction"] == "实现并测试"
        attempt = first["attempts"][0]
        assert attempt["review"]["verdict"] == "PASS"
        assert "已核对需求" in attempt["review"]["opinion"]
        assert attempt["git"]["head"] == head and attempt["verdict"] == "PASS"
        assert [c["level"] for c in attempt["checks"]] == [3, 4, 5]
        assert not attempt["merge"] and not second["attempts"][0]["verdict"]
        assert "local-test-token" not in response.text and sys.executable not in response.text
        diff = f"{url}/{task_id}/diff"
        assert client.get(diff).status_code == 401
        assert client.get(f"{url}/{review['task_id']}/diff", headers=AUTH).status_code == 404
        assert "+feature delivery" in client.get(diff, headers=AUTH).json()["text"]
        assert git(root, "rev-parse", "HEAD") == head
        assert not store._rows("SELECT * FROM development_merges")


def test_l5_review_restart_keeps_original_task_and_rechecks_evidence(repo):
    from terminal_agent.service import Manager

    root, manager, *_ = repo
    run = reviewed(repo, reviewer(repo))
    commit(root, "ready for review")
    run = check(manager, run, 3)
    task_id = run["steps"][0]["task_id"]
    review = review_task(manager, task_id)
    restarted = Manager(manager.settings, manager.store, manager.backend)
    restarted.acceptance.recover()
    restarted.autonomous.reconcile()
    assert review_task(restarted, task_id)["task_id"] == review["task_id"]
    assert len(restarted.store.list_tasks()) == 2
    finish(restarted.store, review["task_id"], "核对通过\nTERMLOOPER: PASS")
    restarted.autonomous.reconcile()
    assert restarted.autonomous.detail(run["run_id"])["steps"][1]["task_id"]


def test_l4_missing_evidence_after_command_completion_blocks(repo):
    root, manager, *_ = repo
    run = start(repo, 4, commands=[command()], test_commands=[command()])
    commit(root, "new feature")
    check(manager, run)
    manager.acceptance.tick()
    manager.store.db.execute("UPDATE version_evidence SET checks_json='[]'")
    manager.autonomous.reconcile()
    run = manager.autonomous.detail(run["run_id"])
    assert run["status"] == "WAITING_MANUAL" and not run["steps"][1]["task_id"]


def test_draft_through_l5_delivery_keeps_main_unchanged(repo):
    from terminal_agent.delivery import report
    from terminal_agent.roadmap_draft import DraftStep

    root, manager, project, terminal = repo
    main_head = git(root, "rev-parse", "HEAD")
    git(root, "branch", "main", main_head)
    manager.settings.autonomous_checks[project] = ProjectChecks(
        directory=root,
        minimum_level=5,
        commands=[command()],
        test_commands=[command()],
        functional_commands=[command()],
        reviewer_terminal_id=reviewer(repo),
        reviewer_agent="claude",
    )
    plan = manager.roadmap.create(project, terminal, "codex", 2, requirement="查询与导出")
    path = root / f"ROADMAP.{plan['plan_id']}.md"
    path.write_text(
        "## V1 查询\n风险：低\n前置：无\n开发内容：查询\n验收标准：分页\n测试要求：空数据\n"
        "## V2 导出\n风险：高\n前置：V1\n开发内容：导出\n验收标准：CSV\n测试要求：编码\n",
        encoding="utf-8",
    )
    finish(manager.store, plan["task_id"], "TERMLOOPER: PASS")
    manager.roadmap.reconcile()
    draft = manager.roadmap.pending_draft(project)
    steps = [DraftStep(**s) for s in draft["draft_steps"]]
    steps[0].tests = "空数据和分页回归"
    assert not manager.autonomous.list()
    path.unlink()
    run = manager.roadmap.confirm(plan["plan_id"], steps)["run"]
    for index in range(2):
        dev = run["steps"][index]["task_id"]
        assert dev
        commit(root, f"version {index + 1}")
        finish(manager.store, dev, "开发完成\nTERMLOOPER: PASS")
        manager.autonomous.reconcile()
        for _ in range(3):
            manager.acceptance.tick()
            manager.autonomous.reconcile()
        review = review_task(manager, dev)
        assert steps[index].tests in review["instruction"]
        if not index:
            assert not manager.autonomous.detail(run["run_id"])["steps"][1]["task_id"]
        finish(manager.store, review["task_id"], "检查符合要求\nTERMLOOPER: PASS")
        manager.autonomous.reconcile()
        run = manager.autonomous.detail(run["run_id"])
    data = report(manager, run["run_id"])
    assert data["requirement"] == "查询与导出" and data["status"] == "COMPLETED"
    before, after = (v["attempts"][0] for v in data["versions"])
    assert before["git"]["head"] == after["git"]["base"]
    assert before["review"]["verdict"] == after["review"]["verdict"] == "PASS"
    assert git(root, "rev-parse", "main") == main_head


@pytest.mark.parametrize("gate", ["commit", "included"])
def test_parent_delivery_gate_pins_input_and_checks_ancestry(repo, gate):
    root, manager, project, terminal = repo
    auto = manager.autonomous
    second = reviewer(repo)
    manager.settings.autonomous_checks[project] = ProjectChecks(directory=root, minimum_level=2)
    lead = auto.create(project, terminal, "codex", versions()[:1])
    child = auto.create(
        project, second, "codex", versions()[:1], depends_on=[lead["run_id"]], dependency_gate=gate
    )
    assert not child["steps"][0]["task_id"]
    head = commit(root, "lead")
    finish(manager.store, lead["steps"][0]["task_id"], "untrusted text\nTERMLOOPER: PASS")
    auto.pause(child["run_id"])
    auto.reconcile()
    manager.acceptance.tick()
    auto.reconcile()
    assert auto.detail(lead["run_id"])["status"] == "COMPLETED"
    git(root, "switch", "-c", "independent", "HEAD~1")
    state = auto.resume(child["run_id"])
    assert state["dependencies"][0]["head"] == head
    assert state["dependencies"][0]["branch"] == "feature"
    assert state["dependency_gate"] == gate
    if gate == "included":
        assert state["status"] == "WAITING_MANUAL" and not state["steps"][0]["task_id"]
        assert "未包含" in state["last_error"]
        git(root, "merge", "--ff-only", head)
        state = auto.resume(child["run_id"])
    task = manager.store.get_task(state["steps"][0]["task_id"])
    assert head in task["instruction"] and "untrusted text" not in task["instruction"]
    assert lead["run_id"] in task["instruction"]
    assert "feature" in task["instruction"]
    assert ("未确认包含" if gate == "commit" else "已包含") in task["instruction"]


def test_strict_gate_rejects_self_report_and_missing_parent(repo):
    _, manager, project, terminal = repo
    auto = manager.autonomous
    lead = auto.create(project, terminal, "codex", versions()[:1])
    check(manager, lead, 0)
    with pytest.raises(ValueError):
        auto.create(project, terminal, "codex", versions()[:1], dependency_gate="commit")
    child = auto.create(
        project,
        terminal,
        "codex",
        versions()[:1],
        depends_on=[lead["run_id"]],
        dependency_gate="commit",
    )
    assert child["status"] == "WAITING_MANUAL"
    assert "提交证据" in child["last_error"] and not child["steps"][0]["task_id"]
