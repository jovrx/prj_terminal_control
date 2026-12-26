"""Persistent sequential autonomous development runs."""

from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import FakeWindows


def setup(tmp_path):
    store = Store(tmp_path / "autonomous.db")
    manager = Manager(Settings(), store, FakeWindows())
    manager.refresh()
    terminal = store.list_terminals()[0]
    project = store.create_project("Project", str(tmp_path), str(tmp_path))
    store.assign_project(terminal["terminal_id"], project["project_id"])
    return store, manager, project["project_id"], terminal["terminal_id"]


def finish(store, task_id, summary="ok"):
    with store.transaction():
        store.db.execute(
            "UPDATE tasks SET status='COMPLETED',reserved=0,completed_at=updated_at,result_summary=? WHERE task_id=?",  # noqa: E501
            (summary, task_id),
        )


def test_autonomous_run_advances_versions_until_complete(tmp_path):
    store, manager, project_id, terminal_id = setup(tmp_path)
    try:
        run = manager.autonomous.create(
            project_id,
            terminal_id,
            "codex",
            [
                {"title": "V1", "instruction": "实现第一版并测试"},
                {"title": "V2", "instruction": "实现第二版并回归测试"},
            ],
        )
        first = run["steps"][0]["task_id"]
        assert run["status"] == "RUNNING"
        assert store.get_task(first)["source"] == "autonomous"

        finish(store, first, "V1 passed\nTERMLOOPER: PASS")
        manager.autonomous.reconcile()
        middle = manager.autonomous.detail(run["run_id"])
        assert middle["steps"][0]["status"] == "COMPLETED"
        second = middle["steps"][1]["task_id"]
        assert second and second != first
        assert store.get_task(second)["instruction"].startswith("【自动开发版本 2/2：V2】")

        finish(store, second, "V2 passed\nTERMLOOPER: PASS")
        manager.autonomous.reconcile()
        done = manager.autonomous.detail(run["run_id"])
        assert done["status"] == "COMPLETED"
        assert [step["status"] for step in done["steps"]] == ["COMPLETED", "COMPLETED"]
    finally:
        store.close()


def test_autonomous_run_pauses_on_failure_and_resume_retries_same_version(tmp_path):
    store, manager, project_id, terminal_id = setup(tmp_path)
    try:
        run = manager.autonomous.create(
            project_id, terminal_id, "codex", [{"title": "V1", "instruction": "实现并测试"}]
        )
        task_id = run["steps"][0]["task_id"]
        with store.transaction():
            store.db.execute(
                "UPDATE tasks SET status='FAILED',reserved=0,error='测试失败',summary='测试失败' WHERE task_id=?",  # noqa: E501
                (task_id,),
            )
        manager.autonomous.reconcile()
        failed = manager.autonomous.detail(run["run_id"])
        assert failed["status"] == "FAILED"
        assert "测试失败" in failed["last_error"]

        resumed = manager.autonomous.resume(run["run_id"])
        assert resumed["status"] == "RUNNING"
        assert resumed["steps"][0]["task_id"] != task_id
        assert resumed["steps"][0]["status"] == "RUNNING"
    finally:
        store.close()


def versions():
    return [dict(title=v, instruction="实现并测试") for v in ("V1", "V2")]


def test_rebind_before_input_stops_task(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        run = manager.autonomous.create(project, terminal, "codex", versions())
        store.assign_project(terminal, None)
        for _ in range(4):
            manager.tick()
        assert not manager.backend.sent
        assert manager.autonomous.detail(run["run_id"])["status"] == "WAITING_MANUAL"
    finally:
        store.close()


def test_rebind_and_restore_paused_run_keeps_timeout_and_activity(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions(), timeout_seconds=123)
        task_id = run["steps"][0]["task_id"]
        auto.pause(run["run_id"])
        manager.tick()
        manager.tick()
        assert store.get_task(task_id)["sent_at"]
        finish(store, task_id, "TERMLOOPER: PASS")
        other = store.create_project("B", str(tmp_path / "b"), str(tmp_path / "b"))
        store.assign_project(terminal, other["project_id"])
        paused = auto.resume(run["run_id"])
        assert paused["status"] == "WAITING_MANUAL" and not paused["steps"][1]["task_id"]
        assert store.fleet_projects_by_activity()[0]["project_id"] == project
        store.assign_project(terminal, project)
        resumed = auto.resume(run["run_id"])
        assert store.get_task(resumed["steps"][1]["task_id"])["timeout_seconds"] == 123
    finally:
        store.close()


def test_unaccepted_completion_requires_retry_not_skip(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions(), timeout_seconds=123)
        for answer in (
            "测试未通过，未完成实现。",
            "请确认是否允许修改数据库结构？",
            "",
            "TERMLOOPER: FAIL",
        ):
            first = run["steps"][0]["task_id"]
            finish(store, first, answer)
            auto.reconcile()
            blocked = auto.detail(run["run_id"])
            assert blocked["status"] in {"WAITING_MANUAL", "FAILED"}
            run = auto.resume(run["run_id"])
            assert run["steps"][0]["task_id"] != first and not run["steps"][1]["task_id"]
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        auto.reconcile()
        next_task = auto.detail(run["run_id"])["steps"][1]["task_id"]
        assert store.get_task(next_task)["timeout_seconds"] == 123
    finally:
        store.close()


def test_validate_all_steps_before_start_and_handle_legacy_invalid_step(tmp_path):
    import pytest

    store, manager, project, terminal = setup(tmp_path)
    try:
        steps = versions()
        steps[1] = {"title": "t" * 120, "instruction": "x" * 850}
        with pytest.raises(ValueError, match="1000"):
            manager.autonomous.create(project, terminal, "codex", steps)
        assert not store.list_tasks()
        run = manager.autonomous.create(project, terminal, "codex", versions())
        store.db.execute("UPDATE autonomous_steps SET instruction=? WHERE step_no=1", ("x" * 1000,))
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        manager.autonomous.reconcile()
        result = manager.autonomous.detail(run["run_id"])
        assert result["status"] == "FAILED" and result["steps"][0]["status"] == "COMPLETED"
    finally:
        store.close()


def test_directory_change_blocks_next_version(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        other = str(tmp_path / "other")
        store.update_project(project, dict(directory=other, directory_key=other))
        auto.reconcile()
        assert auto.detail(run["run_id"])["status"] == "WAITING_MANUAL"
        assert not auto.resume(run["run_id"])["steps"][1]["task_id"]
    finally:
        store.close()


def test_pause_during_approval_survives_completion_and_restart(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        task_id = run["steps"][0]["task_id"]
        store.db.execute("UPDATE tasks SET status='WAITING_APPROVAL' WHERE task_id=?", (task_id,))
        auto.reconcile()
        assert auto.pause(run["run_id"])["status"] == "PAUSED"
        finish(store, task_id, "TERMLOOPER: PASS")
    finally:
        store.close()
    store = Store(tmp_path / "autonomous.db")
    try:
        auto = Manager(Settings(), store, FakeWindows()).autonomous
        auto.reconcile()
        assert not auto.detail(run["run_id"])["steps"][1]["task_id"]
        second = auto.resume(run["run_id"])["steps"][1]["task_id"]
        assert second and second != task_id
        assert auto.resume(run["run_id"])["steps"][1]["task_id"] == second
    finally:
        store.close()


def test_ten_scheduled_versions_reopen_db_without_duplicate_dispatch(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        manager.autonomous.wall_clock = lambda: 100
        run = manager.autonomous.create(
            project, terminal, "codex", versions() * 5, scheduled_at=200
        )
        assert not store.list_tasks()
    finally:
        store.close()
    for step in range(10):
        store = Store(tmp_path / "autonomous.db")
        try:
            auto = Manager(Settings(), store, FakeWindows(), wall_clock=lambda: 200).autonomous
            auto.reconcile()
            auto.reconcile()
            current = auto.detail(run["run_id"])["steps"][step]
            assert current["task_id"] and len(store.list_tasks()) == step + 1
            finish(store, current["task_id"], "TERMLOOPER: PASS")
            if step == 9:
                auto.reconcile()
                result = auto.detail(run["run_id"])
                assert result["status"] == "COMPLETED" and len(result["attempts"]) == 10
        finally:
            store.close()


def test_missing_legacy_snapshot_and_expired_schedule_do_not_dispatch(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    try:
        auto = manager.autonomous
        auto.wall_clock = lambda: 100
        run = auto.create(
            project, terminal, "codex", versions(), scheduled_at=200, max_run_minutes=1
        )
        auto.wall_clock = lambda: 300
        auto.reconcile()
        assert auto.detail(run["run_id"])["status"] == "PAUSED" and not store.list_tasks()
        store.db.execute("UPDATE autonomous_runs SET target_stamp=NULL")
        assert auto.resume(run["run_id"])["status"] == "WAITING_MANUAL"
        assert not store.list_tasks()
    finally:
        store.close()
