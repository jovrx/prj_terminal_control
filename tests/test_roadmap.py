from pathlib import Path

import pytest

from terminal_agent.roadmap import RoadmapError, parse_roadmap, read_roadmap


def test_parse_roadmap_skips_completed_versions_and_keeps_development_text(tmp_path):
    path = tmp_path / "ROADMAP.md"
    path.write_text(
        """# 路线图

## V1 已完成
状态：已完成

### 开发内容
- 已经做过

## V2 终端重连
状态：待开发

### 开发内容
- 实现自动重连

### 验收标准
- 断线后可以恢复

### 测试要求
- 补充回归测试
""",
        encoding="utf-8",
    )

    assert parse_roadmap(path) == [
        {
            "title": "V2 终端重连",
            "instruction": (
                "### 开发内容\n- 实现自动重连\n\n"
                "### 验收标准\n- 断线后可以恢复\n\n"
                "### 测试要求\n- 补充回归测试"
            ),
            "status": "PENDING",
        }
    ]


def test_read_roadmap_returns_empty_snapshot_when_file_is_absent(tmp_path):
    result = read_roadmap(tmp_path)
    assert result["exists"] is False
    assert result["steps"] == []
    assert result["updated_at"] is None


def test_parse_roadmap_rejects_missing_sections_and_overlong_content(tmp_path):
    path = tmp_path / "ROADMAP.md"
    path.write_text("# 只有标题", encoding="utf-8")
    with pytest.raises(RoadmapError, match="二级标题"):
        parse_roadmap(path)

    path.write_text("## V1\n" + ("x" * 851), encoding="utf-8")
    with pytest.raises(RoadmapError, match="超过 850"):
        parse_roadmap(path)


def test_parse_roadmap_accepts_status_in_heading(tmp_path):
    path = Path(tmp_path) / "ROADMAP.md"
    path.write_text("## V1 新功能 [开发中]\n\n实现并测试", encoding="utf-8")
    assert parse_roadmap(path)[0]["status"] == "IN_PROGRESS"


def test_completed_planning_task_automatically_starts_autonomous_run(tmp_path):
    from terminal_agent.config import Settings
    from terminal_agent.service import Manager
    from terminal_agent.storage import Store

    from .helpers import FakeWindows

    store = Store(tmp_path / "roadmap-auto.db")
    manager = Manager(Settings(), store, FakeWindows())
    try:
        manager.refresh()
        terminal = store.list_terminals()[0]
        project = store.create_project("Project", str(tmp_path), str(tmp_path))
        store.assign_project(terminal["terminal_id"], project["project_id"])
        (tmp_path / "ROADMAP.md").write_text(
            "## V1 自动启动\n状态：待开发\n\n实现并测试\n", encoding="utf-8"
        )

        plan = manager.roadmap.create(project["project_id"], terminal["terminal_id"], "codex", 1)
        planning_task_id = plan["task_id"]
        with store.transaction():
            store.db.execute(
                "UPDATE tasks SET status='COMPLETED', reserved=0, completed_at=updated_at,"
                "result_summary='TERMLOOPER: PASS' "
                "WHERE task_id=?",
                (planning_task_id,),
            )
        manager.tick()

        detail = manager.roadmap.detail(plan["plan_id"])
        assert detail["status"] == "RUNNING"
        assert detail["run_id"]
        assert detail["run"]["steps"][0]["title"] == "V1 自动启动"
    finally:
        store.close()
