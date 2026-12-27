from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import FeishuSettings, FleetSettings, Settings
from terminal_agent.machine_fleet import (
    ACCEPTANCE_HEADER,
    CONTROLS_HEADER,
    ROADMAP_HEADER,
    SOCKET_PATH,
    TARGET_HEADER,
    DispatchBatch,
    ExecutionNode,
    FleetGateway,
    TaskUpdate,
)
from terminal_agent.models import Screen, Status
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import FakeWindows
from .test_feishu_cards import click
from .test_machine_fleet import CHAT, NODE_TOKEN, incoming, register_project

VERSIONS = [
    {"title": "V1", "instruction": "完成第一版本"},
    {"title": "V2", "instruction": "完成第二版本"},
]


@pytest.fixture
def fleet(tmp_path):
    settings = Settings(
        machine_id="dev-a",
        database_path=str(tmp_path / "a.db"),
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN}),
        feishu=FeishuSettings(event_transport="websocket", app_id=CHAT[0], app_secret="fixture"),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    directory = tmp_path / "remote"
    directory.mkdir()
    with TestClient(app) as client, closing(Store(tmp_path / "b.db", machine_id="dev-b")) as remote:
        backend = FakeWindows()
        project, terminal = register_project(remote, backend, "远程项目", directory)
        node = ExecutionNode(Manager(Settings(completion_quiet_seconds=0), remote, backend))
        gateway.store.bind_feishu(*CHAT)
        target = dict(machine_id="dev-b", project_id=project, terminal_id=terminal, agent="codex")
        yield client, gateway, node, target, directory


def exchange(gateway, node, *reports):
    return gateway.exchange(
        "dev-b",
        node.snapshot(reports),
        task_controls=True,
        roadmap=True,
        acceptance=True,
    ).tasks


def test_feishu_private_fleet_submits_from_terminal_workspace(fleet):
    client, gateway, node, target, _ = fleet
    runtime = client.app.state.feishu_fleet.get("default")
    exchange(gateway, node)
    projects = incoming(runtime, 30, "多机项目")["card"]
    terminals = click(runtime.cards, runtime.settings, projects, "选择项目")["card"]["data"]
    workspace = click(runtime.cards, runtime.settings, terminals, "选择此终端")["card"]["data"]
    assert workspace["header"]["title"]["content"] == "终端操作"
    submitted = click(runtime.cards, runtime.settings, workspace, "发送任务", form="检查项目")
    assert submitted["toast"]["type"] == "success"
    (job,) = exchange(gateway, node)
    assert job.terminal_id == target["terminal_id"] and job.instruction == "检查项目"
    assert not job.group_scoped


def test_feishu_manual_dispatch_pause_restart_and_duplicate_reports(fleet, monkeypatch):
    client, gateway, node, target, directory = fleet
    runtime = client.app.state.feishu_fleet.get("default")
    exchange(gateway, node)
    projects = incoming(runtime, 30, "多机项目")["card"]
    terminals = click(runtime.cards, runtime.settings, projects, "选择项目")["card"]["data"]
    selection = click(runtime.cards, runtime.settings, terminals, "选择此终端")["card"]["data"]
    panel = click(runtime.cards, runtime.settings, selection, "自动开发")["card"]["data"]
    manual = click(runtime.cards, runtime.settings, panel, "手动填写版本")["card"]["data"]
    fields = {"steps": "V1\n完成第一版本\n---\nV2\n完成第二版本"}
    started = click(runtime.cards, runtime.settings, manual, "启动自动开发", fields=fields)
    replay = click(
        runtime.cards,
        runtime.settings,
        manual,
        "启动自动开发",
        fields=fields,
        event_id="replay",
    )
    assert started["toast"]["type"] == replay["toast"]["type"] == "success"
    run = gateway.autonomous.active(CHAT, target)
    assert [step["title"] for step in run["steps"]] == ["V1", "V2"]
    (first,) = exchange(gateway, node)
    assert first.instruction.endswith("完成第一版本")
    status_card = started["card"]["data"]
    paused = click(runtime.cards, runtime.settings, status_card, "暂停后续版本")
    assert paused["toast"]["type"] == "success"
    first_done = TaskUpdate(
        task_id=first.task_id, status=Status.COMPLETED, result="TERMLOOPER: PASS"
    )
    assert not exchange(gateway, node, first_done)

    with closing(Store(directory.parent / "a.db", machine_id="dev-a")) as store:
        reopened = FleetGateway(store, gateway.node, gateway.credentials)
        assert not exchange(reopened, node, first_done)
        paused_run = reopened.autonomous.detail(run["run_id"], CHAT)
        assert [step["status"] for step in paused_run["steps"]] == ["COMPLETED", "PENDING"]
        reopened.autonomous.control(CHAT, run["run_id"], "resume")
        (second,) = exchange(reopened, node, first_done)
        assert second.task_id != first.task_id and second.instruction.endswith("完成第二版本")
        completed = TaskUpdate(
            task_id=second.task_id, status=Status.COMPLETED, result="TERMLOOPER: PASS"
        )
        assert not exchange(reopened, node, completed)
        assert reopened.autonomous.detail(run["run_id"], CHAT)["status"] == "COMPLETED"
    assert not gateway.store.list_tasks()

    sends = []
    clock = [gateway.clock()]
    gateway.clock = lambda: clock[0]

    def send_card(*args, **kwargs):
        sends.append(kwargs["uuid"])
        if len(sends) == 1:
            raise RuntimeError("temporary delivery failure")

    monkeypatch.setattr(runtime.notifier, "send_card", send_card)
    runtime.chat.fleet.flush_autonomous_notice(runtime.settings, runtime.notifier)
    runtime.chat.fleet.flush_autonomous_notice(runtime.settings, runtime.notifier)
    assert len(sends) == 1
    clock[0] += 2
    runtime.chat.fleet.flush_autonomous_notice(runtime.settings, runtime.notifier)
    runtime.chat.fleet.flush_autonomous_notice(runtime.settings, runtime.notifier)
    assert len(sends) == 2 and sends[0] == sends[1]


def test_remote_roadmap_fetches_only_selected_project_over_websocket(fleet):
    client, gateway, node, target, directory = fleet
    headers = {
        "X-TermLooper-Node": "dev-b",
        "Authorization": f"Bearer {NODE_TOKEN}",
        CONTROLS_HEADER: "1",
        ROADMAP_HEADER: "1",
        ACCEPTANCE_HEADER: "1",
        TARGET_HEADER: "1",
    }
    (directory / "ROADMAP.md").write_text(
        "## V0 [已完成]\n完成\n## V1\n开发节点上的版本",
        encoding="utf-8",
    )
    with client.websocket_connect(SOCKET_PATH, headers=headers) as socket:
        assert (ROADMAP_HEADER.encode(), b"1") in socket.extra_headers

        def transfer(*reports):
            snapshot = node.snapshot(reports)
            socket.send_text(snapshot.model_dump_json(exclude_defaults=True))
            return DispatchBatch.model_validate_json(socket.receive_text()).tasks

        assert not transfer()
        assert "ROADMAP" not in node.snapshot([]).model_dump_json()
        run = gateway.autonomous.create(CHAT, target, "read", roadmap_mode="read")
        (read,) = transfer()
        report = node.execute(read)
        assert report.roadmap[0].title == "V1"
        (first,) = transfer(report)
        assert first.instruction.endswith("开发节点上的版本")
        assert not node.store.list_tasks()
        (repeated,) = transfer(report)
        assert repeated.task_id == first.task_id
        assert len(gateway.autonomous.detail(run["run_id"], CHAT)["steps"]) == 1


def test_remote_planning_waits_for_agent_to_write_roadmap(fleet):
    _, gateway, node, target, directory = fleet
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "plan", roadmap_mode="plan", count=2)
    (plan,) = exchange(gateway, node)
    assert "接下来的 2 个" in plan.instruction
    assert node.execute(plan).status == Status.RECEIVED
    for _ in range(10):
        node.manager.tick()
        if node.manager.backend.sent:
            break
    assert node.manager.backend.sent == [plan.instruction]
    (directory / "ROADMAP.md").write_text(
        "## V1\n第一个版本\n## V2\n第二个版本",
        encoding="utf-8",
    )
    node.manager.backend.screen = Screen(
        text="OpenAI Codex\nWorked for 2s\n规划完成\nTERMLOOPER: PASS\n›"
    )
    for _ in range(10):
        node.manager.tick()
        if node.store.get_task(plan.task_id)["status"] == Status.COMPLETED:
            break
    report = node.execute(plan)
    assert report.status == Status.COMPLETED and len(report.roadmap) == 2
    (first,) = exchange(gateway, node, report)
    assert first.instruction.endswith("第一个版本")
    assert gateway.autonomous.detail(run["run_id"], CHAT)["status"] == "RUNNING"


def test_missing_remote_roadmap_can_be_retried_after_it_is_added(fleet):
    _, gateway, node, target, directory = fleet
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "read", roadmap_mode="read")
    first_read, = exchange(gateway, node)
    assert not exchange(gateway, node, node.execute(first_read))
    failed = gateway.autonomous.detail(run["run_id"], CHAT)
    assert failed["status"] == "FAILED" and "ROADMAP.md" in failed["last_error"]
    (directory / "ROADMAP.md").write_text("## V1\n第一版本", encoding="utf-8")
    gateway.autonomous.control(CHAT, run["run_id"], "resume")
    retry, = exchange(gateway, node)
    assert retry.task_id != first_read.task_id
    version, = exchange(gateway, node, node.execute(retry))
    assert version.instruction.endswith("第一版本")


def test_failure_retry_and_offline_cancel(fleet):
    _, gateway, node, target, _ = fleet
    with pytest.raises(Conflict, match="离线"):
        gateway.autonomous.create(CHAT, target, "offline", steps=VERSIONS)
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "manual", steps=VERSIONS)
    run_id = run["run_id"]
    (first,) = exchange(gateway, node)
    failed = TaskUpdate(task_id=first.task_id, status=Status.NEEDS_MANUAL_CHECK)
    assert not exchange(gateway, node, failed)
    assert gateway.autonomous.detail(run_id, CHAT)["status"] == "WAITING_MANUAL"
    gateway.autonomous.control(CHAT, run_id, "resume")
    (retry,) = exchange(gateway, node)
    assert retry.task_id != first.task_id and retry.instruction == first.instruction
    gateway.snapshots.clear()
    cancelled = gateway.autonomous.control(CHAT, run_id, "cancel")
    assert cancelled["status"] == "CANCELLED"
    (stop,) = exchange(gateway, node)
    assert stop.task_id == retry.task_id and stop.stop_tracking
    assert not exchange(gateway, node, node.execute(stop))


def test_node_capabilities_and_feishu_route_ownership(fleet):
    _, gateway, node, target, _ = fleet
    gateway.exchange("dev-b", node.snapshot([]), task_controls=True)
    with pytest.raises(Conflict, match="更新"):
        gateway.autonomous.create(CHAT, target, "read", roadmap_mode="read")
    with pytest.raises(Conflict, match="更新"):
        gateway.autonomous.create(CHAT, target, "legacy", steps=VERSIONS)
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "manual", steps=VERSIONS)
    other = (CHAT[0], "other", "other-chat")
    gateway.store.bind_feishu(*other)
    with pytest.raises(Conflict, match="不属于"):
        gateway.autonomous.control(other, run["run_id"], "cancel")
    (first,) = exchange(gateway, node)
    gateway.store.db.execute("DELETE FROM feishu_bindings WHERE user_id=?", (CHAT[1],))
    assert not exchange(
        gateway,
        node,
        TaskUpdate(task_id=first.task_id, status=Status.COMPLETED, result="TERMLOOPER: PASS"),
    )
    blocked = gateway.autonomous.detail(run["run_id"], CHAT)
    assert blocked["status"] == "FAILED" and "授权" in blocked["last_error"]


def test_fleet_unaccepted_result_requires_explicit_retry(fleet):
    _, gateway, node, target, _ = fleet
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "unknown", steps=VERSIONS)
    (first,) = exchange(gateway, node)
    done = TaskUpdate(task_id=first.task_id, status=Status.COMPLETED, result="请确认？")
    assert not exchange(gateway, node, done)
    assert gateway.autonomous.detail(run["run_id"], CHAT)["status"] == "WAITING_MANUAL"
    gateway.autonomous.control(CHAT, run["run_id"], "resume")
    (retry,) = exchange(gateway, node)
    assert first.instruction == retry.instruction and first.task_id != retry.task_id


def test_fleet_checks_run_on_node_and_repair_is_bounded(fleet):
    from .test_acceptance import configure
    from .test_autonomous_development import finish

    _, gateway, node, target, directory = fleet
    gateway.node.manager.settings.autonomous_max_repairs = 1
    node.manager = configure(node.manager, target["project_id"], directory, ["raise SystemExit(7)"])
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "verify", steps=VERSIONS)
    (first,) = exchange(gateway, node)
    node.execute(first)
    finish(node.store, first.task_id, "TERMLOOPER: PASS")
    assert node.execute(first).status == Status.RUNNING
    node.manager.acceptance.tick()
    (retry,) = exchange(gateway, node, node.execute(first))
    assert retry.task_id != first.task_id and "修复" in retry.instruction
    node.execute(retry)
    finish(node.store, retry.task_id, "TERMLOOPER: FAIL")
    assert not exchange(gateway, node, node.execute(retry))
    detail = gateway.autonomous.detail(run["run_id"], CHAT)
    assert detail["status"] == "FAILED" and len(detail["attempts"]) == 2


@pytest.mark.parametrize("mode", ["", "plan", "read"])
def test_fleet_rejects_directory_change_after_dispatch(fleet, mode):
    _, gateway, node, target, directory = fleet
    exchange(gateway, node)
    gateway.autonomous.create(
        CHAT,
        target,
        "pin",
        steps=VERSIONS,
        roadmap_mode=mode,
        count=2,
    )
    (job,) = exchange(gateway, node)
    other = directory.parent / "other"
    other.mkdir()
    (other / "ROADMAP.md").write_text("## V1\nwrong project", encoding="utf-8")
    node.store.update_project(
        target["project_id"], dict(directory=str(other), directory_key=str(other))
    )
    report = node.execute(job)
    assert report.status == "REJECTED" and "目录" in report.result
    assert not node.store.list_tasks() and not report.roadmap


def test_fleet_pins_target_across_restart_and_repeated_reports(fleet):
    _, gateway, node, target, directory = fleet
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "restart-pin", steps=VERSIONS)
    (first,) = exchange(gateway, node)
    other = str(directory.parent / "changed")
    node.store.update_project(target["project_id"], dict(directory=other, directory_key=other))
    done = TaskUpdate(task_id=first.task_id, status=Status.COMPLETED, result="TERMLOOPER: PASS")
    with closing(Store(directory.parent / "a.db", machine_id="dev-a")) as store:
        reopened = FleetGateway(store, gateway.node, gateway.credentials)
        for _ in range(2):
            assert not exchange(reopened, node, done)
        blocked = reopened.autonomous.detail(run["run_id"], CHAT)
        assert blocked["status"] == "WAITING_MANUAL" and "目录" in blocked["last_error"]
        assert not reopened.autonomous.control(CHAT, run["run_id"], "resume")["steps"][1]["task_id"]
        node.store.update_project(
            target["project_id"], dict(directory=str(directory), directory_key=str(directory))
        )
        assert not exchange(reopened, node, done)
        reopened.autonomous.control(CHAT, run["run_id"], "resume")
        (second,) = exchange(reopened, node, done)
        assert second.task_id != first.task_id and second.instruction.endswith("完成第二版本")


def test_node_without_target_stamp_retains_only_ordinary_dispatch(fleet):
    client, gateway, node, target, _ = fleet
    headers = {
        "X-TermLooper-Node": "dev-b",
        "Authorization": f"Bearer {NODE_TOKEN}",
        CONTROLS_HEADER: "1",
        ACCEPTANCE_HEADER: "1",
    }
    with client.websocket_connect(SOCKET_PATH, headers=headers) as socket:
        snapshot = node.snapshot([], target_stamps=False).model_dump_json(exclude_defaults=True)
        assert "target_stamp" not in snapshot
        socket.send_text(snapshot)
        assert not DispatchBatch.model_validate_json(socket.receive_text()).tasks
        with pytest.raises(Conflict, match="更新"):
            gateway.autonomous.create(CHAT, target, "legacy-node", steps=VERSIONS)
        gateway.enqueue("feishu", CHAT, "ordinary", "普通任务", target)
        socket.send_text(snapshot)
        frame = socket.receive_text()
        assert "target_stamp" not in frame
        (job,) = DispatchBatch.model_validate_json(frame).tasks
        assert node.execute(job).status == Status.RECEIVED


def test_fleet_l2_pins_node_revision_without_exporting_file_names(fleet):
    from terminal_agent.config import ProjectChecks
    from terminal_agent.development import git

    from .test_autonomous_development import finish
    from .test_verification import commit

    _, gateway, node, target, directory = fleet
    git(directory, "init", "-b", "feature")
    git(directory, "config", "user.name", "Test")
    git(directory, "config", "user.email", "test@example.com")
    commit(directory, "base")
    node.manager.settings.autonomous_checks[target["project_id"]] = ProjectChecks(
        directory=directory, minimum_level=2,
    )
    exchange(gateway, node)
    gateway.autonomous.create(CHAT, target, "verify", steps=VERSIONS)
    (first,) = exchange(gateway, node)
    assert node.execute(first).status == Status.RECEIVED
    assert node.execute(first).status == Status.RECEIVED
    commit(directory, "first")
    finish(node.store, first.task_id, "TERMLOOPER: PASS")
    assert node.execute(first).status == Status.RUNNING
    node.manager.acceptance.tick()
    result = node.execute(first)
    assert "L2" in result.result and "orders.py" not in result.result
    (second,) = exchange(gateway, node, result)
    assert second.task_id != first.task_id


def test_mobile_workbench_pauses_private_fleet_runs(fleet):
    client, gateway, node, target, _ = fleet
    runtime = client.app.state.feishu_fleet.get("default")
    exchange(gateway, node)
    run = gateway.autonomous.create(CHAT, target, "manual", steps=VERSIONS)
    board = incoming(runtime, 543, "工作台")["card"]
    assert "远程项目" in str(board) and "0/2 版" in str(board)
    confirm = click(runtime.cards, runtime.settings, board, "暂停全部计划")["card"]["data"]
    outcome = click(runtime.cards, runtime.settings, confirm, "确认暂停")
    assert outcome["toast"]["type"] == "success"
    assert gateway.autonomous.detail(run["run_id"], CHAT)["status"] == "PAUSED"
