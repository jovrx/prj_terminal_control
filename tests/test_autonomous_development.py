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

        finish(store, first, "V1 passed")
        manager.autonomous.reconcile()
        middle = manager.autonomous.detail(run["run_id"])
        assert middle["steps"][0]["status"] == "COMPLETED"
        second = middle["steps"][1]["task_id"]
        assert second and second != first
        assert store.get_task(second)["instruction"].startswith("【自动开发版本 2/2：V2】")

        finish(store, second, "V2 passed")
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
