"""Verification is local to the execution node and must survive a controller restart."""

import sys
from contextlib import closing

import pytest
from pydantic import ValidationError

from terminal_agent.config import Settings
from terminal_agent.models import TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import FakeWindows
from .test_autonomous_development import finish, setup, versions


def configure(manager, project, directory, scripts, repairs=0):
    settings = Settings(
        autonomous_checks={
            project: {
                "directory": str(directory),
                "commands": [[sys.executable, "-c", s] for s in scripts],
            }
        },
        autonomous_max_repairs=repairs,
    )
    return Manager(settings, manager.store, manager.backend)


def test_command_failure_stops_next_version_and_bounds_repairs(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        manager = configure(manager, project, tmp_path, ["raise SystemExit(5)"], 1)
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        for attempt in range(2):
            task_id = run["steps"][0]["task_id"]
            finish(store, task_id, "TERMLOOPER: PASS")
            auto.reconcile()
            assert len(store.list_tasks()) == attempt + 1
            with pytest.raises(Conflict, match="验收"):
                store.create_task(
                    TaskRequest(
                        agent="codex",
                        terminal_id=terminal,
                        instruction="other",
                    )
                )
            manager.acceptance.tick()
            auto.reconcile()
            run = auto.detail(run["run_id"])
            assert not run["steps"][1]["task_id"]
            assert "exit 5" in run["attempts"][-1]["evidence"]
            if not attempt:
                retry = run["steps"][0]["task_id"]
                assert retry != task_id and "修复" in store.get_task(retry)["instruction"]
                assert "#1 exit 5" in store.get_task(retry)["instruction"]
        assert run["status"] == "FAILED" and len(store.list_tasks()) == 2


def test_restart_continues_only_remaining_checks(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        manager = configure(
            manager,
            project,
            tmp_path,
            [
                "from pathlib import Path; Path('once').touch(exist_ok=False)",
                "from pathlib import Path; assert Path('once').exists()",
            ],
        )
        run = manager.autonomous.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        manager.autonomous.reconcile()
        manager.acceptance.tick()
        assert (tmp_path / "once").is_file()
    with closing(Store(tmp_path / "autonomous.db")) as reopened:
        restarted = Manager(manager.settings, reopened, FakeWindows())
        restarted.acceptance.tick()
        restarted.autonomous.reconcile()
        run = restarted.autonomous.detail(run["run_id"])
        assert run["steps"][1]["task_id"] and run["attempts"][0]["verdict"] == "PASS"
        assert run["attempts"][0]["evidence"].count("exit 0") == 2


def test_no_command_after_target_or_policy_change(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        manager = configure(
            manager, project, tmp_path, ["from pathlib import Path; Path('bad').touch()"]
        )
        run = manager.autonomous.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        manager.autonomous.reconcile()
        store.assign_project(terminal, None)
        manager.acceptance.tick()
        manager.autonomous.reconcile()
        assert not (tmp_path / "bad").exists()
        assert manager.autonomous.detail(run["run_id"])["status"] == "WAITING_MANUAL"


def test_empty_command_rejected(tmp_path):
    with pytest.raises(ValidationError, match="命令"):
        Settings(autonomous_checks={"p": dict(directory=str(tmp_path), commands=[[]])})


@pytest.mark.parametrize("state", ["WAITING_APPROVAL", "WAITING_RECOVERY", "RECOVERING"])
def test_attention_then_completion_does_not_strand_run(tmp_path, state):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        task_id = run["steps"][0]["task_id"]
        store.db.execute("UPDATE tasks SET status=? WHERE task_id=?", (state, task_id))
        auto.reconcile()
        assert auto.detail(run["run_id"])["status"] == "WAITING_MANUAL"
        finish(store, task_id, "TERMLOOPER: PASS")
        auto.reconcile()
        assert auto.detail(run["run_id"])["steps"][1]["task_id"]


def test_uncertain_check_is_not_replayed(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        manager = configure(
            manager, project, tmp_path, ["from pathlib import Path; Path('bad').touch()"], 2
        )
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        auto.reconcile()
        store.db.execute("UPDATE version_checks SET status='RUNNING'")
        manager.acceptance.recover()
        manager.acceptance.tick()
        auto.reconcile()
        assert auto.detail(run["run_id"])["status"] == "WAITING_MANUAL"
        assert not (tmp_path / "bad").exists()
        assert len(store.list_tasks()) == 1


def test_cancel_inflight_stops_remaining_checks(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    store, manager, project, terminal = setup(tmp_path)
    with closing(store), ThreadPoolExecutor(1) as pool:
        manager = configure(
            manager,
            project,
            tmp_path,
            [
                "from pathlib import Path; import time; Path('started').touch(); time.sleep(5)",
                "from pathlib import Path; Path('bad').touch()",
            ],
        )
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        auto.reconcile()
        future = pool.submit(manager.acceptance.tick)
        deadline = monotonic() + 4
        while not (tmp_path / "started").exists():
            assert monotonic() < deadline
            sleep(0.05)
        auto.cancel(run["run_id"])
        future.result(timeout=3)
        manager.acceptance.tick()
        assert not (tmp_path / "bad").exists()
        assert auto.detail(run["run_id"])["status"] == "CANCELLED"


def test_command_timeout_blocks_without_auto_repair(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        manager = configure(manager, project, tmp_path, ["import time; time.sleep(15)"], 2)
        manager.settings.autonomous_checks[project].timeout_seconds = 1
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        auto.reconcile()
        manager.acceptance.tick()
        auto.reconcile()
        report = auto.detail(run["run_id"])
        assert report["status"] == "WAITING_MANUAL"
        assert "超时" in report["attempts"][0]["evidence"]
        assert len(store.list_tasks()) == 1


def test_changed_check_configuration_never_runs_replacement(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        manager = configure(manager, project, tmp_path, ["pass"])
        auto = manager.autonomous
        run = auto.create(project, terminal, "codex", versions())
        finish(store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        auto.reconcile()
        manager.settings.autonomous_checks[project].commands[0][-1] = (
            "from pathlib import Path; Path('bad').touch()"
        )
        manager.acceptance.tick()
        auto.reconcile()
        assert auto.detail(run["run_id"])["status"] == "WAITING_MANUAL"
        assert not (tmp_path / "bad").exists()


def test_planning_directory_change_does_not_consume_another_roadmap(tmp_path):
    store, manager, project, terminal = setup(tmp_path)
    with closing(store):
        plan = manager.roadmap.create(project, terminal, "codex", 1)
        other = tmp_path / "other"
        other.mkdir()
        (other / "ROADMAP.md").write_text("## V1 another\n\nexecute this", encoding="utf8")
        store.update_project(project, dict(directory=str(other), directory_key=str(other)))
        finish(store, plan["task_id"], "TERMLOOPER: PASS")
        manager.roadmap.reconcile()
        assert manager.roadmap.detail(plan["plan_id"])["status"] == "FAILED"
        assert len(store.list_tasks()) == 1
