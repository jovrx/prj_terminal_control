import json
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from terminal_agent.api import create_app
from terminal_agent.config import FeishuSettings, FleetSettings, Settings
from terminal_agent.machine_fleet import (
    CONTROLS_HEADER,
    SOCKET_PATH,
    TASK_HISTORY_HEADER,
    TASK_TIMING_HEADER,
    DispatchBatch,
    ExecutionNode,
    TaskUpdate,
)
from terminal_agent.models import Agent, Observation, Screen, ScreenState, Status, TaskRequest
from terminal_agent.service import Manager
from terminal_agent.storage import Store
from terminal_agent.storage_maintenance import prune_screenshots, screenshot_preview, usage

from .helpers import TEST_PNG, FakeWindows
from .test_feishu import event
from .test_feishu_cards import buttons, click

NODE_TOKEN = "b" * 40
ADMIN_TOKEN = "admin-" * 6
CHAT = ("cli_test", "ou_owner", "oc_private")


def register_project(store, backend, name, directory):
    project = store.create_project(name, str(directory), str(directory))
    terminal_id = store.sync_windows(backend.windows)[0]["terminal_id"]
    store.assign_project(terminal_id, project["project_id"])
    store.observation(terminal_id, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"))
    return project["project_id"], terminal_id


def incoming(runtime, number, text):
    payload = event("")
    payload["header"]["event_id"] = f"fleet-event-{number}"
    payload["event"]["sender"]["sender_id"]["open_id"] = CHAT[1]
    payload["event"]["message"].update(
        chat_type="p2p", chat_id=CHAT[2], message_id=f"om_fleet_{number}",
        content=json.dumps({"text": text}),
    )
    assert runtime.ingress.handle_websocket(payload)["handled"]
    return runtime.replies.get_nowait()[2]


def test_feishu_dispatches_on_selected_node_and_delivers_result(tmp_path, monkeypatch):
    settings = Settings(
        machine_id="dev-a", machine_name="Developer A", api_token=ADMIN_TOKEN,
        database_path=str(tmp_path / "a.db"),
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN}),
        feishu=FeishuSettings(event_transport="websocket", app_id=CHAT[0], app_secret="fixture"),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    runtime = app.state.feishu_fleet.get("default")
    gateway.store.bind_feishu(*CHAT)
    register_project(gateway.store, FakeWindows(), "Project", tmp_path / "local")
    headers = {
        "X-TermLooper-Node": "dev-b", "Authorization": f"Bearer {NODE_TOKEN}", CONTROLS_HEADER: "1",
    }
    with TestClient(app) as client, closing(
        Store(tmp_path / "b.db", machine_id="dev-b", machine_name="Developer B")
    ) as store:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(SOCKET_PATH, headers=headers | {
                "Authorization": f"Bearer {ADMIN_TOKEN}",
            }):
                pytest.fail("The local API token must not authorize a node")
        backend = FakeWindows()
        _, terminal_id = register_project(store, backend, "Project", tmp_path)
        manager = Manager(Settings(completion_quiet_seconds=0), store, backend)
        node = ExecutionNode(manager)

        with client.websocket_connect(SOCKET_PATH, headers=headers) as socket:
            assert (CONTROLS_HEADER.encode(), b"1") in socket.extra_headers
            socket.send_text(node.snapshot([]).model_dump_json())
            assert socket.receive_json() == {"tasks": []}
            projects = incoming(runtime, 1, "多机项目")["card"]
            assert "Developer A" in json.dumps(projects) and "Developer B" in json.dumps(projects)
            # Both machines report the same project name. The second choice is the node's.
            choices = [b for b in buttons(projects) if b["text"]["content"] == "选择项目"]
            assert len(choices) == 2
            choices[1]["text"]["content"] = "Remote project"
            terminals = click(runtime.cards, settings.feishu, projects, "Remote project")
            selected = click(
                runtime.cards, settings.feishu, terminals["card"]["data"], "选择此终端",
            )
            assert "Developer B" in json.dumps(selected)
            assert "已排队" in incoming(runtime, 2, "多机任务：检查项目")
            assert "已受理" in incoming(runtime, 2, "多机任务：检查项目")

            socket.send_text(node.snapshot([]).model_dump_json())
            job, = DispatchBatch.model_validate_json(socket.receive_text()).tasks
            assert job.terminal_id == terminal_id
            created = node.execute(job)
            assert created.status == Status.RECEIVED
            assert node.execute(job) == created
            assert not gateway.store.list_tasks()

            for _ in range(8):
                manager.tick()
                if backend.sent:
                    break
            assert backend.sent == ["检查项目"]
            socket.send_text(node.snapshot([node.execute(job)]).model_dump_json())
            socket.receive_json()
            notices = []
            monkeypatch.setattr(
                runtime.notifier, "send_text", lambda chat, text, **_: notices.append((chat, text)),
            )
            runtime.flush()
            assert notices[0][0] == CHAT[2] and "Developer B" in notices[0][1]

            backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\n检查完成\n›")
            for _ in range(8):
                manager.tick()
                if store.get_task(job.task_id)["status"] == Status.COMPLETED:
                    break
            assert store.get_task(job.task_id)["status"] == Status.COMPLETED
            clock = [gateway.clock()]
            gateway.clock = lambda: clock[0]
            uploads, images = [], []

            def upload(png):
                uploads.append(png)
                return "img_fleet"

            def send_image(chat, content, *, uuid):
                images.append((chat, content, uuid))
                if len(images) == 1:
                    raise RuntimeError("temporary delivery failure")

            monkeypatch.setattr(runtime.notifier, "upload_image", upload)
            monkeypatch.setattr(runtime.notifier, "send_card", send_image)
            reports = node.reports(DispatchBatch(tasks=[job]), include_screenshot=True)
            assert reports[0].screenshot == TEST_PNG
            socket.send_text(node.snapshot(reports).model_dump_json())
            assert socket.receive_json() == {"tasks": []}
            runtime.flush()
            assert notices[-1][0] == CHAT[2] and "检查完成" in notices[-1][1]
            assert uploads == [TEST_PNG]
            assert len(images) == 1
            runtime.flush()
            assert len(images) == 1
            clock[0] += 2
            runtime.flush()
            assert len(images) == 2 and images[0] == images[1]
            assert images[1][0] == CHAT[2]
            assert any(e.get("img_key") == "img_fleet" for e in images[1][1]["body"]["elements"])
            assert uploads == [TEST_PNG]
            assert gateway.pending_image(CHAT[0]) is None
            task_path = f"/api/fleet/tasks/{job.task_id}"
            admin = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
            assert client.get(task_path, headers=admin).json()["source"] == "feishu"
            assert client.get(f"{task_path}/screenshot", headers=admin).content == TEST_PNG
            assert len(store.list_tasks()) == 1

        assert "离线" in incoming(runtime, 3, "多机任务：再检查一次")
        machines = client.get(
            "/api/machines", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        ).json()
        assert next(m for m in machines if m["machine_id"] == "dev-b")["status"] == "offline"


def test_dispatch_rechecks_project_and_accepts_reports_only_from_owner(tmp_path):
    settings = Settings(
        machine_id="dev-a", database_path=str(tmp_path / "a.db"),
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN, "dev-c": "c" * 40}),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    with TestClient(app), closing(Store(tmp_path / "b.db", machine_id="dev-b")) as store:
        backend = FakeWindows()
        project_id, terminal_id = register_project(store, backend, "Project", tmp_path)
        node = ExecutionNode(Manager(Settings(), store, backend))
        gateway.exchange("dev-b", node.snapshot([]))
        gateway.store.bind_feishu(*CHAT)
        gateway.select(CHAT, "dev-b", project_id, terminal_id, "codex")
        task_id, _ = gateway.queue(CHAT, "om_job", "检查测试")
        job, = gateway.exchange("dev-b", node.snapshot([])).tasks
        gateway.exchange("dev-c", node.snapshot([
            TaskUpdate(
                task_id=task_id, status=Status.COMPLETED, result="wrong node", screenshot=TEST_PNG,
            ),
        ]))
        assert gateway.pending_notice(CHAT[0]) is None
        assert not gateway.store._rows("SELECT task_id FROM fleet_result_images")
        store.assign_project(terminal_id, None)
        update = node.execute(job)
        assert update.status == "REJECTED"
        assert "项目已变化" in update.result
        assert not store.list_tasks()
        gateway.exchange("dev-b", node.snapshot([update]))
        assert gateway.pending_notice(CHAT[0])["status"] == "REJECTED"


def test_stop_tracking_requires_owner_confirmation_and_runs_on_target_node(tmp_path):
    settings = Settings(
        machine_id="dev-a", database_path=str(tmp_path / "a.db"),
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN}),
        feishu=FeishuSettings(event_transport="websocket", app_id=CHAT[0], app_secret="fixture"),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    runtime = app.state.feishu_fleet.get("default")
    with TestClient(app) as client, closing(Store(tmp_path / "b.db", machine_id="dev-b")) as store:
        backend = FakeWindows()
        project_id, terminal_id = register_project(store, backend, "Project", tmp_path)
        manager = Manager(Settings(), store, backend)
        node = ExecutionNode(manager)
        gateway.store.bind_feishu(*CHAT)
        gateway.store.bind_feishu(CHAT[0], "ou_other", "oc_other")
        headers = {
            "X-TermLooper-Node": "dev-b", "Authorization": f"Bearer {NODE_TOKEN}",
            CONTROLS_HEADER: "1",
        }
        with client.websocket_connect(SOCKET_PATH, headers=headers) as socket:
            socket.send_text(node.snapshot([]).model_dump_json())
            assert socket.receive_json() == {"tasks": []}
            gateway.select(CHAT, "dev-b", project_id, terminal_id, "codex")
            waiting, _ = gateway.queue(CHAT, "om_waiting", "检查排队任务")
            confirmation = incoming(runtime, 11, f"多机停止跟踪 {waiting[:8]}")["card"]
            assert gateway.owned_task(CHAT, waiting)["finished"] == 0
            other = click(
                runtime.cards, settings.feishu, confirmation, "确认停止跟踪",
                user="ou_other", chat="oc_other",
            )
            assert other["toast"]["type"] == "error"
            stopped = click(runtime.cards, settings.feishu, confirmation, "确认停止跟踪")
            assert "已撤回" in stopped["toast"]["content"]
            socket.send_text(node.snapshot([]).model_dump_json())
            assert socket.receive_json() == {"tasks": []}
            assert not store.list_tasks()

            running, _ = gateway.queue(CHAT, "om_running", "运行检查")
            socket.send_text(node.snapshot([]).model_dump_json())
            job, = DispatchBatch.model_validate_json(socket.receive_text()).tasks
            assert node.execute(job).status == Status.RECEIVED
            for _ in range(8):
                manager.tick()
                if backend.sent:
                    break
            assert backend.sent == ["运行检查"]
            confirmation = incoming(runtime, 12, f"多机停止跟踪 {running[:8]}")["card"]
            stopped = click(runtime.cards, settings.feishu, confirmation, "确认停止跟踪")
            assert "等待执行节点确认" in stopped["toast"]["content"]
            stopped = click(runtime.cards, settings.feishu, confirmation, "确认停止跟踪")
            assert "等待执行节点确认" in stopped["toast"]["content"]
            socket.send_text(node.snapshot([]).model_dump_json())
            stop, = DispatchBatch.model_validate_json(socket.receive_text()).tasks
            assert stop.task_id == running and stop.stop_tracking
            report = node.execute(stop)
            assert report.status == Status.CANCELLED and node.execute(stop) == report
            socket.send_text(node.snapshot([report]).model_dump_json())
            assert socket.receive_json() == {"tasks": []}
            assert gateway.owned_task(CHAT, running)["finished"] == 1
            assert not gateway.store.list_tasks()
            assert store.get_task(running)["reserved"] == 1
            assert backend.sent == ["运行检查"]


def test_web_console_dispatches_to_selected_machine_and_keeps_results(tmp_path):
    path = tmp_path / "a.db"
    settings = Settings(
        machine_id="dev-a", machine_name="网关本机", database_path=str(path),
        api_token=ADMIN_TOKEN,
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN, "dev-c": "c" * 40}),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    local_project, _ = register_project(gateway.store, FakeWindows(), "同名项目", tmp_path / "a")
    with TestClient(app) as client, closing(
        Store(tmp_path / "b.db", machine_id="dev-b", machine_name="远程节点")
    ) as store:
        headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        backend = FakeWindows()
        project, terminal = register_project(store, backend, "同名项目", tmp_path / "b")
        manager = Manager(Settings(completion_quiet_seconds=0), store, backend)
        node = ExecutionNode(manager)
        assert client.get("/api/fleet/machines").status_code == 401
        assert client.get("/api/status", headers=headers).json()["fleet_gateway"]
        gateway.exchange("dev-b", node.snapshot([]), task_controls=True)
        inventory = client.get("/api/fleet/machines", headers=headers).json()
        summary = client.get("/api/workbench", headers=headers).json()
        assert summary["machines"][0]["idle"] == ["codex"]
        assert not summary["machines"][1]["online"]
        a, b, c = inventory
        assert a["local"] and b["online"] and not c["online"] and c["last_seen"] is None
        assert a["projects"][0]["name"] == b["projects"][0]["name"]
        assert b["projects"][0]["project_id"] == project

        body = dict(
            request_id=str(uuid.uuid4()), machine_id="dev-b", project_id=project,
            terminal_id=terminal, agent="codex", instruction="检查远程项目",
        )
        route = "/api/fleet/tasks"
        assert client.post(route, json=body).status_code == 401
        wrong_project = body | {"project_id": local_project}
        assert client.post(route, json=wrong_project, headers=headers).status_code == 409
        assert client.post(
            route, json=body | {"machine_id": "dev-c"}, headers=headers,
        ).status_code == 409
        assert client.post(
            route, json=body | {"agent": "claude"}, headers=headers,
        ).status_code == 409
        response = client.post(route, json=body, headers=headers)
        assert response.status_code == 201
        task = response.json()
        task_path = f"{route}/{task['task_id']}"
        assert task["machine_id"] == "dev-b" and task["source"] == "web"
        assert client.post(route, json=body, headers=headers).json()["task_id"] == task["task_id"]
        assert client.post(
            route, json=body | {"instruction": "不同的任务"}, headers=headers,
        ).status_code == 409
        assert client.post(
            route, json=body | {"request_id": str(uuid.uuid4())}, headers=headers,
        ).status_code == 409
        inventory = client.get("/api/fleet/machines", headers=headers).json()
        assert not inventory[1]["terminals"][0]["ready"]

        gateway.local_tick()
        assert not gateway.store.list_tasks()
        job, = gateway.exchange("dev-b", node.snapshot([]), task_controls=True).tasks
        assert job.task_id == task["task_id"]
        assert node.execute(job).status == Status.RECEIVED
        for _ in range(8):
            manager.tick()
            if backend.sent:
                break
        assert backend.sent == ["检查远程项目"]
        backend.screen = Screen(text="OpenAI Codex\nWorked for 2s\n远程检查完成\n›")
        for _ in range(8):
            manager.tick()
            if store.get_task(job.task_id)["status"] == Status.COMPLETED:
                break
        update = node.execute(job, include_screenshot=True)
        assert update.screenshot == TEST_PNG
        assert not node.task_history().task_history
        gateway.exchange("dev-b", node.snapshot([update]), task_controls=True)
        assert gateway.pending_notice("") is None
        assert gateway.pending_image("") is None
        completed = client.get(task_path, headers=headers).json()
        assert completed["status"] == Status.COMPLETED and "远程检查完成" in completed["result"]
        assert completed["has_screenshot"]
        executed = store.get_task(job.task_id)
        started_at = datetime.fromisoformat(executed["started_at"]).timestamp()
        completed_at = datetime.fromisoformat(executed["completed_at"]).timestamp()
        assert (completed["started_at"], completed["completed_at"]) == (started_at, completed_at)
        period = {"from_time": started_at, "to_time": completed_at + 1, "status": "COMPLETED"}
        timeline = client.get(route, params=period, headers=headers).json()
        assert timeline["total"] == 1 and timeline["tasks"][0]["started_at"] == started_at
        after = period | {"from_time": completed_at + 1, "to_time": completed_at + 2}
        assert client.get(route, params=after, headers=headers).json()["total"] == 0
        incomplete_period = client.get(route, params={"from_time": started_at}, headers=headers)
        assert incomplete_period.status_code == 422
        assert client.get(f"{task_path}/screenshot").status_code == 401
        assert client.get(f"{task_path}/screenshot", headers=headers).content == TEST_PNG
        assert client.get(f"{route}?machine_id=dev-a", headers=headers).json()["total"] == 0
        assert client.get(f"{route}?machine_id=dev-b", headers=headers).json()["total"] == 1
        assert usage(path)["screenshot_bytes"] == len(TEST_PNG)

        gateway.store.db.execute("UPDATE fleet_result_images SET captured_at=1")
        assert screenshot_preview(path, 1)["count"] == 1
        assert prune_screenshots(gateway.store, datetime.now(UTC) - timedelta(days=2))["count"] == 1
        assert client.get(f"{task_path}/screenshot", headers=headers).status_code == 404
        assert client.get(task_path, headers=headers).json()["status"] == Status.COMPLETED

        next_task = client.post(
            route, json=body | {"request_id": str(uuid.uuid4())}, headers=headers,
        ).json()
        cancel_path = f"{route}/{next_task['task_id']}/stop-tracking"
        assert client.post(cancel_path).status_code == 401
        stopped = client.post(cancel_path, headers=headers).json()["task"]
        assert stopped["status"] == Status.CANCELLED
        assert not gateway.exchange("dev-b", node.snapshot([]), task_controls=True).tasks


def test_gateway_shows_node_created_tasks_after_disconnect(tmp_path):
    settings = Settings(
        machine_id="dev-a", database_path=str(tmp_path / "a.db"), api_token=ADMIN_TOKEN,
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN}),
    )
    app = create_app(settings, background=False)
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    node_headers = {
        "Authorization": f"Bearer {NODE_TOKEN}",
        "X-TermLooper-Node": "dev-b",
        TASK_HISTORY_HEADER: "1",
        TASK_TIMING_HEADER: "1",
    }
    with TestClient(app) as client, closing(
        Store(tmp_path / "b.db", machine_id="dev-b", machine_name="远程节点")
    ) as store:
        backend = FakeWindows()
        project, terminal = register_project(store, backend, "订单系统", tmp_path / "orders")
        node = ExecutionNode(Manager(Settings(), store, backend))
        task, _ = store.create_task(TaskRequest(
            task_id="node-task", terminal_id=terminal, agent=Agent.CODEX, instruction="检查订单",
        ))
        store.assign_project(terminal, None)
        store.delete_project(project)

        with client.websocket_connect(SOCKET_PATH, headers=node_headers) as socket:
            assert (TASK_HISTORY_HEADER.encode(), b"1") in socket.extra_headers
            assert (TASK_TIMING_HEADER.encode(), b"1") in socket.extra_headers
            socket.send_text(node.snapshot([]).model_dump_json(exclude_defaults=True))
            assert socket.receive_json() == {"tasks": []}

            socket.send_text(node.task_history().model_dump_json())
            assert socket.receive_text() == "ok"
            for status in (Status.LOCATING, Status.READY, Status.SENDING):
                store.transition(task["task_id"], status, "正在启动")
            store.mark_sent(task["task_id"])
            store.transition(task["task_id"], Status.FAILED, "检查失败")
            socket.send_text(node.task_history().model_dump_json())
            assert socket.receive_text() == "ok"

        route = "/api/fleet/tasks"
        assert client.get(route).status_code == 401
        listed = client.get(f"{route}?machine_id=dev-b", headers=headers).json()
        assert listed["total"] == 1
        record, = listed["tasks"]
        assert (record["task_id"], record["project_name"], record["status"], record["source"]) == (
            "node-task", "订单系统", "FAILED", "node",
        )
        assert record["started_at"] <= record["completed_at"]
        legacy_history = node.task_history(include_timing=False).model_dump(exclude_none=True)
        assert "started_at" not in legacy_history["task_history"][0]
        assert "completed_at" not in legacy_history["task_history"][0]
        assert client.get(f"{route}?machine_id=dev-a", headers=headers).json()["total"] == 0
        detail_path = "/api/fleet/nodes/dev-b/tasks/node-task"
        assert client.get(detail_path).status_code == 401
        assert client.get(detail_path, headers=headers).json()["result"] == "检查失败"

    with TestClient(create_app(settings, background=False)) as client:
        assert client.get(detail_path, headers=headers).json()["project_name"] == "订单系统"


def test_recommendations_pin_checkout_and_never_reroute(tmp_path):
    settings = Settings(
        machine_id="dev-a",
        database_path=str(tmp_path / "a.db"),
        api_token=ADMIN_TOKEN,
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN}),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    auth = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    with TestClient(app) as client, closing(Store(tmp_path / "b.db", machine_id="dev-b")) as store:
        backend = FakeWindows()
        project, terminal = register_project(store, backend, "orders", tmp_path / "remote")
        local, _ = register_project(gateway.store, FakeWindows(), "orders", tmp_path / "local")
        node = ExecutionNode(Manager(Settings(), store, backend))
        route = "/api/fleet/recommendations"
        remote = dict(machine_id="dev-b", project_id=project, priority=10)
        body = dict(projects=[remote], agent="codex")
        assert client.post(route, json=body).status_code == 401

        def choices(**kw):
            result = client.post(route, headers=auth, json=body | kw)
            assert result.status_code == 200, result.text
            return result.json()

        assert not choices()
        gateway.exchange("dev-b", node.snapshot([]))
        assert not choices()
        snapshot = node.snapshot([], scheduling=True)
        assert 0 <= snapshot.load.memory <= 100
        gateway.exchange("dev-b", snapshot)
        assert not choices(agent="claude")
        both = choices(projects=[remote, dict(machine_id="dev-a", project_id=local)])
        assert [c["machine_id"] for c in both] == ["dev-b", "dev-a"]
        role = client.post("/api/agent-roles", headers=auth, json=dict(
            name="接口工程师", scope="api", responsibilities="实现接口", prompt="先加测试",
        )).json()
        ref = dict(role_id=role["role_id"], revision=1)
        (top,) = choices(role=ref)
        assert not top["role_match"]
        task = dict(
            role=ref,
            request_id=str(uuid.uuid4()),
            machine_id="dev-b",
            project_id=project,
            terminal_id=terminal,
            agent="codex",
            instruction="检查接口",
            target_stamp=top["target_stamp"],
        )
        tasks = "/api/fleet/tasks"
        assert (
            client.post(tasks, headers=auth, json=task | {"target_stamp": "0" * 64}).status_code
            == 409
        )
        result = client.post(tasks, headers=auth, json=task)
        assert result.status_code == 201, result.text
        assert client.post(tasks, headers=auth, json=task).json() == result.json()
        assert not choices()
        assert not gateway.exchange("dev-b", node.snapshot([])).tasks
        (job,) = gateway.exchange("dev-b", snapshot).tasks
        assert job.target_stamp == task["target_stamp"]
        assert job.instruction == role["prefix"] + task["instruction"]
        store.update_project(project, dict(directory="new", directory_key="new"))
        assert node.execute(job, include_screenshot=False).status == "REJECTED"
        assert not store.list_tasks() and not gateway.store.list_tasks()
        gateway.update_tasks("dev-b", [TaskUpdate(task_id=job.task_id, status="COMPLETED")])
        assert choices(role=ref)[0]["role_match"]
        assert not choices()[0]["role_match"]
        gateway.exchange("dev-b", node.snapshot([], scheduling=True))
        assert not choices(role=ref)[0]["role_match"]
