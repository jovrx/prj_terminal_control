from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows


@pytest.fixture
def client(tmp_path):
    settings = Settings(database_path=str(tmp_path / "api.db"), api_token="local-test-token")
    store = Store(settings.database_path)
    backend = FakeWindows()
    manager = Manager(settings, store, backend)
    manager.refresh()
    app = create_app(settings, store=store, manager=manager, background=False)
    with TestClient(app) as session:
        yield session, store, manager
    store.close()


AUTH = {"Authorization": "Bearer local-test-token"}


def test_project_cleanup_requires_review_and_preserves_merge_history(client, tmp_path):
    from pathlib import Path

    from terminal_agent.development import git

    session, store, manager = client
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    (root / ".gitignore").write_text(".worktrees/\nkeep.local\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "initial")
    project = store.create_project("Cleanup", str(root), str(root))
    project_id = project["project_id"]
    endpoint = f"/api/projects/{project_id}/development/cleanup"
    development = manager.development
    workspace = development.create(project, "cleanup", "codex")
    (Path(workspace["path"]) / "feature.txt").write_text("feature")
    merge = development.submit(workspace["workspace_id"], "feature")
    development.prepare(merge["request_id"])
    merged = development.confirm(merge["request_id"])
    integration = Path(merged["integration_path"])
    integration_branch = git(integration, "branch", "--show-current")
    development.next_requirement(workspace["workspace_id"], "next")
    git(root, "branch", "parallel/manual")

    assert session.get(endpoint).status_code == 401
    preview = session.get(endpoint, headers=AUTH)
    assert preview.status_code == 200, preview.text
    entries = {entry["branch"]: entry for entry in preview.json()}
    assert "parallel/manual" not in entries
    assert entries[integration_branch]["reason"] is None
    assert entries[workspace["branch"]]["reason"] is None
    assert integration.is_dir()

    (integration / "keep.local").write_text("local changes")
    reviewed = [
        {"branch": branch, "revision": entries[branch]["revision"]}
        for branch in (integration_branch, workspace["branch"])
    ]
    manual = {"branch": "parallel/manual", "revision": entries[integration_branch]["revision"]}
    result = session.post(endpoint, headers=AUTH, json={"items": [*reviewed, manual]})
    assert result.status_code == 200, result.text
    assert {entry["branch"]: entry["status"] for entry in result.json()} == {
        integration_branch: "skipped",
        workspace["branch"]: "removed",
        "parallel/manual": "skipped",
    }, result.json()
    assert (integration / "keep.local").read_text() == "local changes"
    assert workspace["branch"] not in git(root, "branch", "--list", "parallel/*")
    assert git(root, "branch", "--list", "parallel/manual") == "parallel/manual"

    (integration / "keep.local").unlink()
    result = session.post(endpoint, headers=AUTH, json={"items": [reviewed[0]]})
    assert result.json()[0]["status"] == "removed", result.json()
    assert not integration.exists()
    assert development.request(merge["request_id"])["status"] == "merged"


def test_refresh_reads_current_terminal_state_without_advancing_tasks(client):
    session, store, manager = client
    result = session.post("/api/terminals/refresh", headers=AUTH)
    assert result.status_code == 200
    assert result.json()[0]["screen_state"] == "ready"
    assert store.list_terminals()[0]["agent"] == "codex"
    assert manager.backend.sent == []


def test_management_data_and_input_require_bearer(client):
    session, _, _ = client
    assert session.get("/health").status_code == 200
    assert session.get("/api/terminals").status_code == 401
    assert session.get("/api/tasks").status_code == 401
    assert session.post("/api/tasks", json={}).status_code == 401


def test_sampling_diagnostics_require_bearer_and_include_periodic_scan(client):
    session, _, manager = client
    url = "/api/settings/sampling"
    assert session.get(url).status_code == 401
    assert session.get(url, headers=AUTH).json()["rounds"]["count"] == 0
    manager.tick()
    metrics = session.get(url, headers=AUTH).json()
    assert metrics["rounds"]["count"] == metrics["captures"] == 1
    assert metrics["timeouts"] == 0


def test_submit_inspect_cancel_and_explicit_release(client):
    session, store, manager = client
    terminal_id = session.get("/api/terminals", headers=AUTH).json()[0]["terminal_id"]
    body = {"agent": "codex", "terminal_id": terminal_id, "instruction": "修复\n测试"}
    response = session.post("/api/tasks", json=body, headers=AUTH)
    assert response.status_code == 201
    task_id = response.json()["task_id"]
    assert session.post("/api/tasks", json=body, headers=AUTH).status_code == 409
    assert (
        session.get(f"/api/tasks/{task_id}/history", headers=AUTH).json()[0]["status"] == "RECEIVED"
    )
    assert (
        session.post(
            f"/api/tasks/{task_id}/release",
            json={"confirmed_idle": True, "reason": "checked"},
            headers=AUTH,
        ).status_code
        == 409
    )
    assert session.post(f"/api/tasks/{task_id}/cancel", headers=AUTH).status_code == 200
    assert (
        session.post(
            f"/api/tasks/{task_id}/release",
            json={"confirmed_idle": False, "reason": "checked"},
            headers=AUTH,
        ).status_code
        == 422
    )
    assert (
        session.post(
            f"/api/tasks/{task_id}/release",
            json={"confirmed_idle": True, "reason": "checked terminal"},
            headers=AUTH,
        ).status_code
        == 200
    )
    manager.tick()
    assert session.post("/api/tasks", json=body, headers=AUTH).status_code == 201
    assert session.get("/api/logs", params={"task_id": task_id}, headers=AUTH).json()


def test_invalid_task_and_missing_task(client):
    session, _, _ = client
    assert (
        session.post(
            "/api/tasks", headers=AUTH, json={"agent": "shell", "instruction": "run"}
        ).status_code
        == 422
    )
    assert session.get("/api/tasks/missing", headers=AUTH).status_code == 404
    assert session.post("/feishu/events", content=b"{}").status_code == 503


def test_task_pool_endpoints_require_auth_and_support_crud_and_consumption(client):
    session, store, _ = client
    session.post("/api/terminals/refresh", headers=AUTH)
    assert session.get("/api/task-pool").status_code == 401
    assert session.post("/api/task-pool", json={}).status_code == 401
    response = session.post(
        "/api/task-pool",
        headers=AUTH,
        json={"title": "模板", "instruction": "原始正文"},
    )
    assert response.status_code == 201
    pool = response.json()
    assert pool["project_name"] == "未分组"
    assert (
        session.patch(
            f"/api/task-pool/{pool['pool_id']}",
            headers=AUTH,
            json={"title": "新模板"},
        ).json()["title"]
        == "新模板"
    )
    terminal_id = store.list_terminals()[0]["terminal_id"]
    task = session.post(
        "/api/tasks",
        headers=AUTH,
        json={
            "task_id": "api-pool-retry",
            "agent": "codex",
            "terminal_id": terminal_id,
            "instruction": "用户修改后的正文",
            "pool_id": pool["pool_id"],
        },
    )
    assert task.status_code == 201
    assert task.json()["source"] == "task_pool"
    assert task.json()["pool_title"] == "新模板"
    assert session.get("/api/task-pool", headers=AUTH).json() == []
    retry = session.post(
        "/api/tasks",
        headers=AUTH,
        json={
            "task_id": "api-pool-retry",
            "agent": "codex",
            "terminal_id": terminal_id,
            "instruction": "用户修改后的正文",
            "pool_id": pool["pool_id"],
        },
    )
    assert retry.status_code == 201
    assert retry.json()["task_id"] == task.json()["task_id"]


def test_task_pool_endpoint_validation_and_missing_records(client):
    session, _, _ = client
    assert (
        session.post(
            "/api/task-pool", headers=AUTH, json={"title": "x" * 121, "instruction": "body"}
        ).status_code
        == 422
    )
    assert (
        session.post(
            "/api/task-pool", headers=AUTH, json={"title": "title", "instruction": "x" * 1001}
        ).status_code
        == 422
    )
    assert (
        session.post(
            "/api/task-pool", headers=AUTH, json={"title": "title", "instruction": ""}
        ).status_code
        == 422
    )
    assert (
        session.patch("/api/task-pool/missing", headers=AUTH, json={"title": "updated"}).status_code
        == 404
    )
    assert session.delete("/api/task-pool/missing", headers=AUTH).status_code == 404


def test_startup_recovery_keeps_reservation_and_never_sends(client):
    session, store, manager = client
    terminal_id = store.list_terminals()[0]["terminal_id"]
    response = session.post(
        "/api/tasks",
        headers=AUTH,
        json={"agent": "codex", "terminal_id": terminal_id, "instruction": "work"},
    )
    task_id = response.json()["task_id"]
    restarted = create_app(manager.settings, store=store, manager=manager, background=False)
    with TestClient(restarted):
        manager.tick()
        assert store.get_task(task_id)["status"] == "NEEDS_MANUAL_CHECK"
        assert manager.backend.sent == []


def test_autonomous_run_api_starts_and_controls_sequential_development(client, tmp_path):
    session, store, manager = client
    project = store.create_project("Autonomous", str(tmp_path), str(tmp_path))
    terminal_id = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal_id, project["project_id"])
    endpoint = f"/api/projects/{project['project_id']}/autonomous-runs"
    response = session.post(
        endpoint,
        headers=AUTH,
        json={
            "terminal_id": terminal_id,
            "agent": "codex",
            "steps": [
                {"title": "V1", "instruction": "实现第一版并测试"},
                {"title": "V2", "instruction": "实现第二版并回归测试"},
            ],
        },
    )
    assert response.status_code == 201, response.text
    run = response.json()
    assert run["status"] == "RUNNING" and run["steps"][0]["task_id"]
    run_id = run["run_id"]
    assert (
        session.post(f"/api/autonomous-runs/{run_id}/pause", headers=AUTH).json()["status"]
        == "PAUSED"
    )
    assert (
        session.post(f"/api/autonomous-runs/{run_id}/resume", headers=AUTH).json()["status"]
        == "RUNNING"
    )
    assert session.get(endpoint, headers=AUTH).json()[0]["run_id"] == run_id


def test_roadmap_api_plans_and_imports_versions(client, tmp_path):
    session, store, manager = client
    root = Path(tmp_path) / "roadmap-project"
    root.mkdir()
    (root / "ROADMAP.md").write_text(
        "## V1 连接优化\n状态：待开发\n\n### 开发内容\n- 实现重连\n### 验收标准\n- 测试通过\n\n"
        "## V2 已完成\n状态：已完成\n\n无需执行\n",
        encoding="utf-8",
    )
    project = store.create_project("Roadmap", str(root), str(root))
    terminal_id = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal_id, project["project_id"])
    prefix = f"/api/projects/{project['project_id']}"

    snapshot = session.get(f"{prefix}/roadmap", headers=AUTH)
    assert snapshot.status_code == 200
    assert [step["title"] for step in snapshot.json()["steps"]] == ["V1 连接优化"]

    planned = session.post(
        f"{prefix}/roadmap/plan",
        headers=AUTH,
        json={"terminal_id": terminal_id, "agent": "codex", "version_count": 3},
    )
    assert planned.status_code == 201, planned.text
    planning_task_id = planned.json()["task_id"]
    assert store.get_task(planning_task_id)["source"] == "roadmap"
    with store.transaction():
        store.db.execute(
            "UPDATE tasks SET status='COMPLETED', reserved=0, "
            "result_summary='TERMLOOPER: PASS', completed_at=updated_at WHERE task_id=?",
            (planning_task_id,),
        )
    manager.tick()
    plan = session.get(f"/api/roadmap-plans/{planned.json()['plan_id']}", headers=AUTH)
    assert plan.status_code == 200
    assert plan.json()["status"] == "RUNNING"
    assert plan.json()["run_id"]

    cancelled = session.post(
        f"/api/autonomous-runs/{plan.json()['run_id']}/cancel", headers=AUTH
    )
    assert cancelled.status_code == 200
    with store.transaction():
        store.db.execute(
            "UPDATE tasks SET reserved=0 WHERE terminal_id=? AND reserved=1", (terminal_id,)
        )

    created = session.post(
        f"{prefix}/autonomous-runs/from-roadmap",
        headers=AUTH,
        json={"terminal_id": terminal_id, "agent": "codex"},
    )
    assert created.status_code == 201, created.text
    run = created.json()
    assert [step["title"] for step in run["steps"]] == ["V1 连接优化"]
    assert run["steps"][0]["task_id"]


def test_dependencies_gate_other_agent_and_block_on_failure(client, tmp_path):
    from terminal_agent.models import RawWindow

    from .test_autonomous_development import finish, versions

    session, store, manager = client
    manager.backend.windows.append(RawWindow(11, 101, "WindowsTerminal.exe", 1.0, "Claude"))
    manager.refresh()
    first, second = [t["terminal_id"] for t in store.list_terminals()]
    project = store.create_project("Team", str(tmp_path), str(tmp_path))["project_id"]
    for terminal in [first, second]:
        store.assign_project(terminal, project)
    endpoint = f"/api/projects/{project}/autonomous-runs"
    lead = manager.autonomous.create(project, first, "codex", versions()[:1])
    body = dict(terminal_id=second, agent="claude", steps=versions()[:1])
    assert (
        session.post(endpoint, headers=AUTH, json=body | dict(depends_on=["missing"])).status_code
        == 409
    )
    result = session.post(endpoint, headers=AUTH, json=body | dict(depends_on=[lead["run_id"]]))
    assert result.status_code == 201
    review = result.json()
    assert not review["steps"][0]["task_id"] and review["dependencies"][0]["status"] == "RUNNING"
    finish(store, lead["steps"][0]["task_id"], "TERMLOOPER: FAIL")
    auto = manager.autonomous
    auto.reconcile()
    auto.reconcile()
    assert auto.detail(review["run_id"])["status"] == "WAITING_MANUAL"
    assert not auto.resume(review["run_id"])["steps"][0]["task_id"]
    retry = auto.resume(lead["run_id"])
    finish(store, retry["steps"][0]["task_id"], "TERMLOOPER: PASS")
    auto.reconcile()
    reviewer = auto.resume(review["run_id"])
    task = store.get_task(reviewer["steps"][0]["task_id"])
    assert task["terminal_id"] == second and task["agent"] == "claude"


def test_runtime_diagnostics_are_protected_and_aggregate_only(client):
    from terminal_agent.models import TaskRequest

    session, store, manager = client
    terminal = store.list_terminals()[0]["terminal_id"]
    store.create_task(TaskRequest(terminal_id=terminal, agent="codex", instruction="private task"))
    endpoint = "/api/diagnostics/runtime"
    assert session.get(endpoint).status_code == 401
    result = session.get(endpoint, headers=AUTH)
    assert result.status_code == 200
    assert "private task" not in result.text and manager.settings.api_token not in result.text
    assert result.json()["local_tasks"]["by_status"] == {"RECEIVED": 1}
    assert result.json()["nodes"][0]["acceptance"] is True
    assert result.json()["screenshot_retention_days"] is None


def test_auto_retention_is_opt_in_and_preserves_pending_delivery(client):
    from terminal_agent.models import TaskRequest
    from terminal_agent.storage_maintenance import run_retention

    _, store, manager = client
    terminal = store.list_terminals()[0]["terminal_id"]
    for task_id in ("done", "pending"):
        store.create_task(
            TaskRequest(task_id=task_id, terminal_id=terminal, agent="codex", instruction="work")
        )
        store.db.execute(
            "UPDATE tasks SET status='COMPLETED',reserved=0,screenshot_status='captured',"
            "screenshot_at='2020-01-01T00:00:00+00:00' WHERE task_id=?",
            (task_id,),
        )
        store.db.execute("INSERT INTO task_screenshots VALUES(?,?)", (task_id, b"png"))
    store.db.execute(
        "INSERT INTO feishu_task_routes(task_id,app_id,user_id,chat_id) "
        "VALUES('pending','a','u','c')"
    )
    assert run_retention(store, manager.settings) is None
    assert store.task_screenshot("done") == b"png"
    manager.settings.screenshot_retention_days = 30
    assert run_retention(store, manager.settings)["count"] == 1
    assert store.task_screenshot("pending") == b"png"
    assert store.get_task("done")["screenshot_status"] == "pruned"


def test_runtime_diagnostics_count_unknown_codex_footer_without_text(client):
    from terminal_agent.models import Screen

    session, store, manager = client
    tid = store.list_terminals()[0]["terminal_id"]
    screen = Screen(text="› Ask Codex to do anything\nGPT-7 future effort · private-path")
    store.observation(tid, manager.detector.detect(screen))
    result = session.get("/api/diagnostics/runtime", headers=AUTH)
    assert "private-path" not in result.text
    assert result.json()["terminal_detection"] == {
        "visible": 1, "unknown_agent": 1, "unrecognized_codex_footer": 1,
    }


def test_scheduled_run_api_limits_dispatch_window(client, tmp_path):
    from .test_autonomous_development import finish, versions

    session, store, manager = client
    clock = [1893456000.0]  # 2030-01-01 00:00 UTC
    auto = manager.autonomous
    auto.wall_clock = lambda: clock[0]
    terminal = store.list_terminals()[0]["terminal_id"]
    project = store.create_project("Night", str(tmp_path), str(tmp_path))["project_id"]
    store.assign_project(terminal, project)
    endpoint = f"/api/projects/{project}/autonomous-runs"
    body = dict(terminal_id=terminal, agent="codex", steps=versions(), max_run_minutes=60)
    for value in ("2030-01-01T00:30", "2029-12-31T00:30Z"):
        invalid = session.post(endpoint, headers=AUTH, json=body | dict(scheduled_at=value))
        assert invalid.status_code == 422
    result = session.post(
        endpoint, headers=AUTH, json=body | dict(scheduled_at="2030-01-01T08:30+08:00")
    )
    assert result.status_code == 201
    run_id = result.json()["run_id"]
    auto.reconcile()
    assert not store.list_tasks()
    auto.pause(run_id)
    clock[0] += 1800
    auto.reconcile()
    assert not store.list_tasks()
    first = auto.resume(run_id)["steps"][0]["task_id"]
    assert first
    clock[0] += 3600
    finish(store, first, "TERMLOOPER: PASS")
    auto.reconcile()
    paused = auto.detail(run_id)
    assert paused["status"] == "PAUSED" and not paused["steps"][1]["task_id"]
    assert paused["steps"][0]["status"] == "COMPLETED"
    assert auto.resume(run_id)["steps"][1]["task_id"]
    assert len(store.list_tasks()) == 2


def test_runtime_reports_only_blocker_counts(client):
    from terminal_agent.models import Status, TaskRequest

    session, store, manager = client
    terminal = store.list_terminals()[0]["terminal_id"]
    task, _ = store.create_task(
        TaskRequest(terminal_id=terminal, agent="codex", instruction="private task")
    )
    reason = manager.detector.manual_blocker("", "API Error: 400 context_length_exceeded secret")
    store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, reason)
    response = session.get("/api/diagnostics/runtime", headers=AUTH)
    assert response.json()["manual_blockers"] == {"context": 1, "quota": 0, "auth": 0}
    assert "secret" not in response.text and "private task" not in response.text


@pytest.fixture
def roadmap_draft(client, tmp_path):
    session, store, manager = client
    project = store.create_project("Draft", str(tmp_path), str(tmp_path))
    terminal = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal, project["project_id"])
    endpoint = f"/api/projects/{project['project_id']}/roadmap/draft"
    body = {
        "terminal_id": terminal, "agent": "codex", "version_count": 2, "requirement": "导出订单",
    }
    response = session.post(endpoint, headers=AUTH, json=body)
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["status"] == "DRAFTING"
    path = tmp_path / f"ROADMAP.{plan['plan_id']}.md"
    instruction = store.get_task(plan["task_id"])["instruction"]
    assert path.name in instruction and "导出订单" in instruction
    path.write_text(
        "## V1 查询\n风险：中\n前置：无\n开发内容：查询订单\n验收标准：分页\n测试要求：空数据\n"
        "## V2 导出\n风险：高\n前置：V1\n开发内容：导出\n验收标准：CSV\n测试要求：编码\n",
        encoding="utf-8",
    )

    def finish(verdict="PASS"):
        with store.transaction():
            store.db.execute(
                "UPDATE tasks SET status='COMPLETED',reserved=0,completed_at=updated_at,"
                "result_summary=? WHERE task_id=?", (f"TERMLOOPER: {verdict}", plan["task_id"]),
            )
        manager.tick()
        return session.get(f"/api/roadmap-plans/{plan['plan_id']}", headers=AUTH).json()

    return endpoint, plan, path, finish


def test_roadmap_draft_requires_confirmation_and_freezes_steps(client, roadmap_draft):
    session, store, manager = client
    endpoint, plan, path, finish = roadmap_draft
    url = f"/api/roadmap-plans/{plan['plan_id']}/confirm"
    draft = finish()
    assert draft["status"] == "AWAITING_CONFIRMATION" and not draft["run_id"]
    path.unlink()
    manager.tick()
    restored = session.get(endpoint, headers=AUTH).json()
    assert restored["requirement"] == "导出订单"
    first, second = restored["draft_steps"]
    assert second["requires"] == ["V1"] and second["risk"] == "高"
    for steps in ([second, first], [second], [first, first], [dict(first, tests=" ")]):
        assert session.post(url, headers=AUTH, json={"steps": steps}).status_code == 422
    assert not manager.autonomous.list()
    assert len(store._rows("SELECT task_id FROM tasks")) == 1
    edited = dict(first, title="按客户查询", acceptance="只返回本人的订单")
    payload = {"steps": [edited, second], "scheduled_at": "2099-01-01T02:00:00Z",
               "max_run_minutes": 90}
    result = session.post(url, headers=AUTH, json=payload)
    assert result.status_code == 201, result.text
    run = result.json()["run"]
    assert run["max_run_minutes"] == 90 and not run["steps"][0]["task_id"]
    delivery = session.get(f"/api/autonomous-runs/{run['run_id']}/delivery", headers=AUTH)
    assert delivery.json()["requirement"] == "导出订单"
    assert delivery.json()["versions"][0]["attempts"] == []
    assert run["steps"][0]["title"] == "V1 按客户查询"
    assert "只返回本人的订单" in run["steps"][0]["instruction"]
    assert "前置：V1" in run["steps"][1]["instruction"]
    assert session.post(url, headers=AUTH, json=payload).status_code == 409
    assert session.get(endpoint, headers=AUTH).json() is None
    assert len(manager.autonomous.list()) == 1


def test_roadmap_draft_target_change_blocks_confirmation_and_allows_discard(client, roadmap_draft):
    session, store, manager = client
    _, plan, _, finish = roadmap_draft
    base = f"/api/roadmap-plans/{plan['plan_id']}"
    steps = finish()["draft_steps"]
    store.assign_project(plan["terminal_id"], None)
    response = session.post(f"{base}/confirm", headers=AUTH, json={"steps": steps})
    assert response.status_code == 409
    assert session.post(f"{base}/discard", headers=AUTH).json()["status"] == "CANCELLED"
    assert not manager.autonomous.list()


@pytest.mark.parametrize("verdict", ["FAIL", "PASS"])
def test_roadmap_draft_rejects_failed_or_incomplete_plan(client, roadmap_draft, verdict):
    _, _, manager = client
    _, _, path, finish = roadmap_draft
    if verdict == "PASS":
        path.write_text("## V1 不完整\n没有验收标准", encoding="utf-8")
    draft = finish(verdict)
    assert draft["status"] == "FAILED" and draft["last_error"]
    assert not manager.autonomous.list()


def test_confirmed_draft_runs_in_edited_order_and_stops_on_failure(client, roadmap_draft):
    from .test_autonomous_development import finish as complete

    session, store, manager = client
    endpoint, plan, _, finish = roadmap_draft
    first, second = finish()["draft_steps"]
    duplicate = {"terminal_id": plan["terminal_id"], "agent": "codex", "requirement": "覆盖"}
    assert session.post(endpoint, headers=AUTH, json=duplicate).status_code == 409
    url = f"/api/roadmap-plans/{plan['plan_id']}/confirm"
    steps = [dict(second, requires=[]), dict(first, requires=["V2"])]
    assert session.post(url, json={"steps": steps}).status_code == 401
    result = session.post(url, headers=AUTH, json={"steps": steps})
    assert result.status_code == 201, result.text
    run = result.json()["run"]
    assert [s["title"] for s in run["steps"]] == ["V2 导出", "V1 查询"]
    task = store.get_task(run["steps"][0]["task_id"])
    assert "测试要求：编码" in task["instruction"]
    complete(store, task["task_id"], "TERMLOOPER: FAIL")
    manager.autonomous.reconcile()
    assert not manager.autonomous.detail(run["run_id"])["steps"][1]["task_id"]


ROLE = {
    "name": "接口工程师",
    "scope": "src/api",
    "responsibilities": "接口兼容",
    "prompt": "先加测试",
}


def test_role_versions_auth_and_immutable_task(client):
    session, store, _ = client
    path = "/api/agent-roles"
    assert session.get(path).status_code == 401
    for changes in ({"name": " "}, {"scope": "\x1b[1m"}, {"agent": "claude"}):
        assert session.post(path, headers=AUTH, json=ROLE | changes).status_code == 422
    created = session.post(path, headers=AUTH, json=ROLE)
    assert created.status_code == 201, created.text
    role = created.json()
    assert session.get(path, headers=AUTH).json() == [role]
    assert session.post(path, headers=AUTH, json=ROLE).status_code == 409
    url = f"{path}/{role['role_id']}"
    changed = session.put(url, headers=AUTH, json=ROLE | {"revision": 1, "prompt": "检查回归"})
    assert changed.json()["revision"] == 2
    assert session.put(url, headers=AUTH, json=ROLE | {"revision": 1}).status_code == 409
    task = dict(
        terminal_id=store.list_terminals()[0]["terminal_id"],
        agent="codex",
        instruction="添加分页",
        task_id="role-task",
        role={"role_id": role["role_id"], "revision": 1},
    )
    assert session.post("/api/tasks", headers=AUTH, json=task).status_code == 409
    task["role"]["revision"] = 2
    for bad in ("/clear", "x" * 1000):
        assert (
            session.post("/api/tasks", headers=AUTH, json=task | {"instruction": bad}).status_code
            == 422
        )
    result = session.post("/api/tasks", headers=AUTH, json=task)
    assert result.status_code == 201, result.text
    assert session.post("/api/tasks", headers=AUTH, json=task).status_code == 201
    assert session.delete(url + "?revision=1", headers=AUTH).status_code == 409
    assert session.delete(url + "?revision=2", headers=AUTH).status_code == 200
    assert session.get(path, headers=AUTH).json() == []
    assert store.get_task("role-task")["instruction"] == changed.json()["prefix"] + "添加分页"
    assert (
        session.post("/api/tasks", headers=AUTH, json=task | {"task_id": "new"}).status_code == 404
    )


def test_role_frozen_for_all_plan_steps(client, tmp_path):
    session, store, _ = client
    project = store.create_project("Example", str(tmp_path), str(tmp_path))["project_id"]
    terminal = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal, project)
    role = session.post("/api/agent-roles", headers=AUTH, json=ROLE).json()
    body = dict(
        terminal_id=terminal,
        agent="codex",
        role={"role_id": role["role_id"], "revision": 1},
        steps=[{"title": title, "instruction": "添加分页"} for title in ("V1", "V2")],
    )
    path = f"/api/projects/{project}/autonomous-runs"
    res = session.post(path, headers=AUTH, json=body)
    assert res.status_code == 201, res.text
    session.delete(f"/api/agent-roles/{role['role_id']}?revision=1", headers=AUTH)
    run = session.get(path, headers=AUTH).json()[0]
    assert all(step["instruction"] == role["prefix"] + "添加分页" for step in run["steps"])
    assert "接口工程师" in store.get_task(run["steps"][0]["task_id"])["instruction"]


def test_desktop_settings_protected_and_not_enabled_on_source(client):
    session, _, _ = client
    endpoint = "/api/settings/desktop"
    options = {"startup": True, "updates": False}
    assert session.patch(endpoint, json=options).status_code == 401
    assert session.patch(endpoint, json=options, headers=AUTH).status_code == 409
    state = session.get("/api/settings", headers=AUTH).json()["desktop"]
    assert not state["installed"] and isinstance(state["terminal"], bool)


def test_workbench_reports_plan_progress_without_prompt(client, tmp_path):
    session, store, manager = client
    project = store.create_project("Workbench", str(tmp_path), str(tmp_path))
    terminal = store.list_terminals()[0]["terminal_id"]
    store.assign_project(terminal, project["project_id"])
    run = manager.autonomous.create(
        project["project_id"],
        terminal,
        "codex",
        [{"title": "Step", "instruction": "private prompt"}],
    )
    manager.autonomous.pause(run["run_id"])
    assert session.get("/api/workbench").status_code == 401
    response = session.get("/api/workbench", headers=AUTH)
    assert "private prompt" not in response.text
    state = response.json()
    assert state["runs"][0]["status"] == "PAUSED"
    assert state["runs"][0]["total"] == 1 and not state["runs"][0]["done"]
    assert state["merges"] == []
