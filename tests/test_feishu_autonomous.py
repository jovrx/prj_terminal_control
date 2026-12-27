from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict

from .helpers import FakeWindows
from .test_feishu_cards import buttons, click
from .test_feishu_cards import cards_context as base_cards_context  # noqa: F401


@pytest.fixture
def autonomous_context(base_cards_context, tmp_path):  # noqa: F811
    store, terminal_id, settings, cards, outgoing = base_cards_context
    root = tmp_path / "project"
    root.mkdir()
    project = store.create_project("自动开发项目", str(root), str(root))
    store.assign_project(terminal_id, project["project_id"])
    manager = Manager(Settings(completion_stable_samples=2), store, FakeWindows())
    cards.manager = manager
    yield store, terminal_id, settings, cards, outgoing, project, manager, root


def workspace(context):
    store, terminal_id, settings, cards, outgoing, *_ = context
    return cards._workspace(settings, "ou_owner", "oc_private", store.get_terminal(terminal_id))


def test_terminal_card_opens_automatic_development_and_manual_run(autonomous_context):
    store, terminal_id, settings, cards, _, project, manager, _ = autonomous_context
    panel = workspace(autonomous_context)
    assert "自动开发" in {item["text"]["content"] for item in buttons(panel)}

    opened = click(cards, settings, panel, "自动开发")["card"]["data"]
    assert opened["header"]["title"]["content"] == "自动开发"

    form = click(cards, settings, opened, "手动填写版本")["card"]["data"]
    result = click(
        cards,
        settings,
        form,
        "启动自动开发",
        fields={"steps": "V1 初始化\n实现基础功能并运行测试\n---\nV2 完善\n补充验收测试"},
    )
    run = store._rows("SELECT * FROM autonomous_runs")[0]
    assert run["project_id"] == project["project_id"]
    assert run["terminal_id"] == terminal_id
    assert run["status"] == "RUNNING"
    assert "自动开发计划" == result["card"]["data"]["header"]["title"]["content"]
    assert manager.autonomous.detail(run["run_id"])["steps"][0]["status"] == "RUNNING"


def test_roadmap_start_and_plan_controls_are_persisted(autonomous_context):
    store, terminal_id, settings, cards, _, project, manager, root = autonomous_context
    (Path(root) / "ROADMAP.md").write_text(
        "## V1 接入\n状态：待开发\n实现飞书入口\n\n## V2 验证\n状态：待开发\n补充测试\n",
        encoding="utf-8",
    )
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    status = click(cards, settings, opened, "读取 ROADMAP 并启动")["card"]["data"]
    run = store._rows("SELECT * FROM autonomous_runs")[0]
    route = store._rows("SELECT * FROM feishu_autonomous_routes")[0]
    assert route["run_id"] == run["run_id"]
    assert "1/2" in str(status)

    # A second terminal plan cannot be started while the first one owns the terminal.
    with pytest.raises(Conflict):
        manager.autonomous.create(
            project["project_id"],
            terminal_id,
            "codex",
            [{"title": "再次启动", "instruction": "冲突"}],
        )


def test_run_card_controls_pause_resume_and_cancel(autonomous_context):
    store, terminal_id, settings, cards, _, _, _, _ = autonomous_context
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    form = click(cards, settings, opened, "手动填写版本")["card"]["data"]
    status = click(
        cards,
        settings,
        form,
        "启动自动开发",
        fields={"steps": "V1 控制\n验证暂停恢复取消"},
    )["card"]["data"]
    paused = click(cards, settings, status, "暂停后续版本")["card"]["data"]
    assert store._rows("SELECT status FROM autonomous_runs")[0]["status"] == "PAUSED"
    resumed = click(cards, settings, paused, "恢复当前版本")["card"]["data"]
    assert store._rows("SELECT status FROM autonomous_runs")[0]["status"] == "RUNNING"
    click(cards, settings, resumed, "取消计划")
    assert store._rows("SELECT status FROM autonomous_runs")[0]["status"] == "CANCELLED"


def test_planning_card_creates_roadmap_plan_and_status_push_is_idempotent(autonomous_context):
    store, _, settings, cards, _, _, _, _ = autonomous_context
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    form = click(cards, settings, opened, "让 Agent 规划并启动")["card"]["data"]
    result = click(cards, settings, form, "开始规划", fields={"version_count": "3"})
    plan = store._rows("SELECT * FROM roadmap_plans")[0]
    route = store._rows("SELECT * FROM feishu_autonomous_routes")[0]
    assert route["plan_id"] == plan["plan_id"]
    assert "规划中" in str(result)

    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kwargs: sent.append(content))
    assert cards.autonomous.flush(settings, notifier) is None
    assert sent == []

    store.db.execute(
        "UPDATE roadmap_plans SET status='FAILED',last_error='规划失败',"
        "updated_at='2099-01-01 00:00:00' WHERE plan_id=?",
        (plan["plan_id"],),
    )
    assert cards.autonomous.flush(settings, notifier) is True
    assert "失败，可恢复" in str(sent[-1])
    assert cards.autonomous.flush(settings, notifier) is None


def test_old_routes_do_not_starve_new_plan_notifications(autonomous_context):
    store, _, settings, cards, *_ = autonomous_context
    store.db.executemany(
        "INSERT INTO feishu_autonomous_routes("
        "route_id,app_id,user_id,chat_id,created_at,updated_at) "
        "VALUES(?,?,'unpaired','old','2000','2000')",
        [(f"old-{i}", settings.app_id) for i in range(12)],
    )
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    form = click(cards, settings, opened, "让 Agent 规划并启动")["card"]["data"]
    click(cards, settings, form, "开始规划", fields={"version_count": "3"})
    store.db.execute("UPDATE roadmap_plans SET status='FAILED',last_error='规划失败'")
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kwargs: sent.append(content))
    for _ in range(3):
        cards.autonomous.flush(settings, notifier)
    assert len(sent) == 1


def test_approval_card_can_pause_later_versions(autonomous_context):
    store, _, settings, cards, _, _, manager, _ = autonomous_context
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    form = click(cards, settings, opened, "手动填写版本")["card"]["data"]
    status = click(cards, settings, form, "启动自动开发", fields={"steps": "V1 控制\n测试"})[
        "card"
    ]["data"]
    store.db.execute("UPDATE tasks SET status='WAITING_APPROVAL'")
    manager.autonomous.reconcile()
    waiting = click(cards, settings, status, "刷新进度")["card"]["data"]
    click(cards, settings, waiting, "暂停后续版本")
    assert store._rows("SELECT status FROM autonomous_runs")[0]["status"] == "PAUSED"


def test_daily_digest_defers_quiet_notifications_and_deduplicates(autonomous_context):
    from datetime import datetime, timedelta

    from .test_autonomous_development import finish

    store, _, settings, cards, _, _, manager, _ = autonomous_context
    manager.settings.autonomous_quiet_hours = (22, 7)
    manager.settings.autonomous_digest_hour = 8
    today = datetime.now().replace(hour=23, minute=0)
    cards.clock = lambda: today.timestamp()
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    form = click(cards, settings, opened, "手动填写版本")["card"]["data"]
    click(
        cards,
        settings,
        form,
        "启动自动开发",
        fields={"steps": "V1 初始化\n测试\n---\nV2 完善\n测试"},
    )
    finish(store, store.list_tasks()[0]["task_id"], "TERMLOOPER: PASS")
    manager.autonomous.reconcile()
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append((content, kw)))
    assert cards.autonomous.flush(settings, notifier) is None
    today += timedelta(hours=9)
    assert cards.autonomous.flush(settings, notifier) is True
    assert "每日简报" in str(sent[0]) and "已通过 1/2" in str(sent[0])
    assert "自报" in str(sent[0]) and "独立检查通过 0" in str(sent[0])
    assert cards.autonomous.flush(settings, notifier) is None
    assert len(sent) == 1
    today += timedelta(days=1)

    def unavailable(chat, content, **kw):
        sent.append((content, kw))
        raise OSError("temporarily offline")

    assert cards.autonomous.flush(settings, SimpleNamespace(send_card=unavailable)) is False
    assert cards.autonomous.flush(settings, notifier) is None
    today += timedelta(seconds=3)
    assert cards.autonomous.flush(settings, notifier) is True
    assert sent[0][1]["uuid"] != sent[1][1]["uuid"] == sent[2][1]["uuid"]
    assert cards.autonomous.flush(settings, notifier) is None


def test_feishu_manual_window(autonomous_context):
    store, _, settings, cards, _, _, _, _ = autonomous_context
    opened = click(cards, settings, workspace(autonomous_context), "自动开发")["card"]["data"]
    form = click(cards, settings, opened, "手动填写版本")["card"]["data"]
    result = click(
        cards,
        settings,
        form,
        "启动自动开发",
        fields={
            "steps": "V1 开发\n测试",
            "scheduled_at": "2099-01-01 22:00",
            "max_run_minutes": "480",
        },
    )
    assert not store.list_tasks() and "待定时启动" in str(result)
    run = store._rows("SELECT * FROM autonomous_runs")[0]
    assert run["dispatch_until"] - run["scheduled_at"] == 480 * 60


def test_mobile_board_only_pauses_owned_plans_once(autonomous_context):
    store, tid, settings, cards, outgoing, _, manager, _ = autonomous_context
    cards.autonomous._create_run(
        settings, "ou_owner", "oc_private", tid, [{"title": "v1", "instruction": "private goal"}]
    )
    run_id = manager.autonomous.list()[0]["run_id"]
    cards.chat.handle(settings, "ou_owner", "oc_private", "p2p", "e1", "om_board", "工作台")
    board = outgoing[-1][-1]["card"]
    assert "自动开发项目" in str(board) and "private goal" not in str(board)
    confirm = click(cards, settings, board, "暂停全部计划")["card"]["data"]
    assert manager.autonomous.detail(run_id)["status"] == "RUNNING"
    assert click(cards, settings, confirm, "确认暂停", user="ou_other")["toast"]["type"] == "error"
    assert click(cards, settings, confirm, "确认暂停")["toast"]["type"] == "success"
    assert manager.autonomous.detail(run_id)["status"] == "PAUSED"
    manager.autonomous.resume(run_id)
    assert click(cards, settings, confirm, "确认暂停")["toast"]["type"] == "error"
    assert manager.autonomous.detail(run_id)["status"] == "RUNNING"
    with store.transaction():
        store.db.execute("UPDATE feishu_autonomous_routes SET user_id='ou_other'")
    assert click(cards, settings, board, "暂停全部计划")["toast"]["type"] == "error"


def test_mobile_approval_and_template_do_not_send_input(autonomous_context):
    store, tid, settings, cards, outgoing, _, _, _ = autonomous_context
    cards.autonomous._create_run(
        settings, "ou_owner", "oc_private", tid, [{"title": "v1", "instruction": "private goal"}]
    )
    with store.transaction():
        store.db.execute("UPDATE tasks SET status='WAITING_APPROVAL'")
    cards.chat.handle(settings, "ou_owner", "oc_private", "p2p", "e2", "om_board2", "待审批")
    board = outgoing[-1][-1]["card"]
    assert "待审批 1" in str(board)
    assert click(cards, settings, board, "定位终端")["toast"]["type"] == "success"
    template = click(cards, settings, board, "需求模板")["card"]["data"]
    assert "验收标准" in str(template)
    assert len(store.list_tasks()) == 1


def test_private_pause_confirmation_expires_and_respects_project_binding(autonomous_context):
    store, tid, settings, cards, outgoing, _, manager, root = autonomous_context
    now = cards.clock()
    cards.clock = lambda: now
    cards.autonomous._create_run(
        settings, "ou_owner", "oc_private", tid, [{"title": "v1", "instruction": "private goal"}]
    )
    cards.chat.handle(settings, "ou_owner", "oc_private", "p2p", "e3", "om_board3", "项目看板")
    board = outgoing[-1][-1]["card"]
    confirm = click(cards, settings, board, "暂停全部计划")["card"]["data"]
    now += 121
    assert click(cards, settings, confirm, "确认暂停")["toast"]["type"] == "error"
    other = store.create_project("其他项目", str(root.parent), str(root.parent))
    store.set_feishu_project(settings.app_id, other["project_id"], expected=None)
    assert click(cards, settings, board, "定位终端")["toast"]["type"] == "error"
    assert click(cards, settings, board, "暂停全部计划")["toast"]["type"] == "error"
    assert manager.autonomous.list()[0]["status"] == "RUNNING"
