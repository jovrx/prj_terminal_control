import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import FeishuSettings, FleetSettings, Settings
from terminal_agent.feishu_cards import form_button
from terminal_agent.feishu_groups import ProjectGroups
from terminal_agent.machine_fleet import (
    CONTROLS_HEADER,
    PROJECT_ACTIVITY_HEADER,
    PROJECT_ASSIGNMENT_HEADER,
    PROJECT_GROUPS_HEADER,
    SOCKET_PATH,
    ExecutionNode,
    ProjectAssignmentRequest,
    TaskUpdate,
)
from terminal_agent.models import FLEET_GROUP_SOURCE, Agent, Status, TaskRequest
from terminal_agent.recovery import record_notice
from terminal_agent.service import Manager
from terminal_agent.storage import Store

from .helpers import TEST_PNG, FakeWindows
from .test_feishu import event
from .test_feishu_cards import buttons, click
from .test_machine_fleet import ADMIN_TOKEN, CHAT, NODE_TOKEN, register_project

BOT = "ou_project_bot"
GROUP_A = "oc_project_a"
GROUP_B = "oc_project_b"
URL = "/api/settings/feishu/bots/default/project-groups"
SETTINGS_URL = "/api/settings/feishu/bots/default"
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def groups(tmp_path, monkeypatch):
    settings = Settings(
        machine_id="dev-a", api_token=ADMIN_TOKEN, database_path=str(tmp_path / "a.db"),
        fleet=FleetSettings(role="gateway", node_tokens={"dev-b": NODE_TOKEN}),
        feishu=FeishuSettings(
            event_transport="websocket", app_id=CHAT[0], app_secret="fixture",
            allowed_users=["ou_legacy"],
        ),
    )
    app = create_app(settings, background=False)
    gateway = app.state.machine_gateway
    runtime = app.state.feishu_fleet.get("default")
    requests = []

    def bot_info(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test", "expire": 60},
            )
        assert request.headers["Authorization"] == "Bearer test"
        return httpx.Response(200, json={"code": 0, "bot": {"open_id": BOT}})

    with (
        httpx.Client(transport=httpx.MockTransport(bot_info)) as bot_client,
        TestClient(app) as client,
        closing(Store(tmp_path / "b.db", machine_id="dev-b")) as remote,
    ):
        monkeypatch.setattr(runtime.notifier, "client", bot_client)
        local_project, _ = register_project(gateway.store, FakeWindows(), "本地 A", tmp_path / "a")
        backend = FakeWindows()
        remote_project, terminal = register_project(remote, backend, "远程 B", tmp_path / "b")
        node = ExecutionNode(Manager(settings, remote, backend))
        gateway.exchange(
            "dev-b", node.snapshot([]), task_controls=True, project_groups=True, acceptance=True
        )
        local = {"machine_id": "dev-a", "project_id": local_project, "operators": [CHAT[1]]}
        other = {"machine_id": "dev-b", "project_id": remote_project, "operators": [CHAT[1]]}
        assert client.get(URL).status_code == 401
        assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=local).status_code == 200
        assert client.put(f"{URL}/{GROUP_B}", headers=ADMIN, json=other).status_code == 200
        assert requests == [
            ("POST", "/open-apis/auth/v3/tenant_access_token/internal"),
            ("GET", "/open-apis/bot/v3/info"),
            ("GET", "/open-apis/bot/v3/info"),
        ]
        yield client, runtime, gateway, node, local, other, terminal


def incoming(runtime, group, number, command, *, user=CHAT[1], mentioned=BOT, kind="text"):
    payload = event("")
    payload["header"]["event_id"] = f"group-event-{number}"
    payload["event"]["sender"]["sender_id"]["open_id"] = user
    payload["event"]["message"].update(
        chat_id=group, message_id=f"om_group_{number}", message_type=kind,
        content=json.dumps({"text": f"@_user_1 {command}" if mentioned else command}),
        mentions=[{"key": "@_user_1", "id": {"open_id": mentioned}}] if mentioned else [],
    )
    return runtime.ingress.handle_websocket(payload)


def open_group(runtime, group, number):
    assert incoming(runtime, group, number, "终端") == {"handled": True}
    return runtime.replies.get_nowait()[2]["group_reply"]["card"]


def press(runtime, group, card, label, **kwargs):
    return click(runtime.cards, runtime.settings, card, label, chat=group, **kwargs)


def shortcut(runtime, group, panel, label, event_id="shortcut"):
    result = press(runtime, group, panel, label, event_id=event_id)
    assert result["toast"]["type"] == "success" and "card" not in result
    _, message_id, payload = runtime.replies.get_nowait()
    assert not message_id and payload["key"][2] == group
    return payload["group_panel"]


def check_shortcuts(panel):
    footer = panel["body"]["elements"][-1]
    labels = ["终端", "最近任务", "自动开发"]
    assert [btn["text"]["content"] for btn in buttons(footer)] == labels
    for label in labels:
        assert sum(b["text"]["content"] == label for b in buttons(panel)) == 1


def test_group_plain_terminal_is_exact_authorized_and_idempotent(groups):
    _, runtime, gateway, *_ = groups
    for number, text in enumerate(("终端", "任务：执行", "菜单", "自动开发", "我的终端")):
        user = "ou_legacy" if not number else CHAT[1]
        assert incoming(runtime, GROUP_A, number, text, mentioned=None, user=user) == {
            "ignored": True,
        }
    assert runtime.replies.empty()
    assert incoming(runtime, GROUP_A, 9, " 终端 ", mentioned=None) == {"handled": True}
    assert incoming(runtime, GROUP_A, 9, "终端", mentioned=None)["duplicate"]
    panel = runtime.replies.get_nowait()[2]["group_reply"]["card"]
    assert panel["header"]["title"]["content"] == "终端操作"
    check_shortcuts(panel)
    assert runtime.replies.empty() and not gateway.store.list_tasks()


def test_group_shortcuts_post_fresh_scoped_cards(groups, monkeypatch):
    client, runtime, gateway, _, local, remote, _ = groups
    local = dict(local, operators=[CHAT[1], "ou_second"])
    assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=local).status_code == 200
    panel = open_group(runtime, GROUP_A, 10)
    check_shortcuts(panel)
    assert press(runtime, GROUP_B, panel, "终端")["toast"]["type"] == "error"
    assert press(runtime, GROUP_A, panel, "终端", user="ou_legacy")["toast"]["type"] == "error"
    delivered = []

    def send(chat, card, *, uuid, valid):
        if valid():
            delivered.append((chat, uuid, card))

    monkeypatch.setattr(runtime.notifier, "send_card", send)
    for event_id in ("first", "first", "second"):
        result = press(runtime, GROUP_A, panel, "终端", user="ou_second", event_id=event_id)
        assert "card" not in result and result["toast"]["type"] == "success"
    assert runtime.replies.qsize() == 2
    runtime.flush()
    runtime.flush()
    assert [chat for chat, _, _ in delivered] == [GROUP_A, GROUP_A]
    assert delivered[0][1] != delivered[1][1]
    assert delivered[0][2] != delivered[1][2]
    assert gateway.selection((CHAT[0], "ou_second", GROUP_A))["project_id"] == local["project_id"]
    assert press(runtime, GROUP_A, delivered[0][2], "查看状态")["toast"]["type"] == "error"
    assert press(runtime, GROUP_A, panel, "终端", event_id="queued")["toast"]["type"] == "success"
    assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=remote).status_code == 200
    assert press(runtime, GROUP_A, panel, "终端", event_id="stale")["toast"]["type"] == "error"
    runtime.flush()
    assert not runtime.reply_failed and len(delivered) == 2


def test_terminal_shortcut_uses_current_project_inventory(groups):
    _, runtime, gateway, _, local, *_ = groups
    panel = open_group(runtime, GROUP_A, 11)
    backend = FakeWindows()
    backend.windows.append(replace(backend.window, hwnd=11, pid=101, title="第二个终端"))
    rows = gateway.store.sync_windows(backend.windows)
    second = next(row["terminal_id"] for row in rows if row["hwnd"] == 11)
    gateway.store.assign_project(second, local["project_id"])
    listing = shortcut(runtime, GROUP_A, panel, "终端", event_id="many")
    assert listing["header"]["title"]["content"] == "终端控制台"
    assert sum(b["text"]["content"] == "选择此终端" for b in buttons(listing)) == 2
    check_shortcuts(listing)
    gateway.store.assign_project(second, None)
    workspace = shortcut(runtime, GROUP_A, listing, "终端", event_id="one")
    assert workspace["header"]["title"]["content"] == "终端操作"
    check_shortcuts(workspace)


def select_project(runtime, group, projects, project_label):
    item = next(
        row for row in projects["body"]["elements"]
        if row["tag"] == "column_set" and project_label in json.dumps(row, ensure_ascii=False)
    )
    return press(runtime, group, item, "选择项目", user=CHAT[1])["card"]["data"]


@pytest.mark.parametrize("first_kind,first_mention", [
    ("text", None),
    ("text", "ou_other"),
    ("text", BOT),
    ("post", None),
])
def test_first_group_message_initializes_before_binding(
    groups, monkeypatch, first_kind, first_mention,
):
    client, runtime, gateway, _, local, _, _ = groups
    result = client.patch(SETTINGS_URL, headers=ADMIN, json={"project_group_admins": [CHAT[1]]})
    assert result.status_code == 200
    assert result.json()["feishu"]["project_group_admins"] == [CHAT[1]]
    group = "oc_new_project"
    payload = {
        "schema": "2.0",
        "header": {
            "app_id": CHAT[0], "event_type": "im.chat.member.bot.added_v1", "event_id": "join-1",
        },
        "event": {"chat_id": group, "operator_id": {"open_id": "ou_inviter"}},
    }
    received, statuses, installs, edits = [], [], [], []

    def publish(chat_id, panel, *, uuid, valid):
        if not valid():
            return {}
        received.append((chat_id, panel))
        return {"message_id": "om_card", "message_position": 1}

    def update(message_id, panel, *, valid):
        assert message_id == "om_card" and valid()
        edits.append(panel)
        return True

    def install(chat_id, links, *, valid):
        assert chat_id == group and valid()
        assert set(links) == {"终端", "绑定项目", "解绑项目"}
        assert len(set(links.values())) == 1
        installs.append(links)
        return len(installs) > 1

    monkeypatch.setattr(runtime.notifier, "publish_group_console", publish)
    monkeypatch.setattr(runtime.notifier, "update_group_console", update)
    monkeypatch.setattr(runtime.notifier, "install_group_menu", install)
    monkeypatch.setattr(
        runtime.notifier, "reply",
        lambda message_id, text, *, valid: statuses.append(text) if valid() else None,
    )
    monkeypatch.setattr(
        runtime.notifier, "send_card",
        lambda chat_id, card, *, uuid, valid: received.append((chat_id, card)) if valid() else None,
    )
    assert runtime.ingress.handle_websocket(payload) == {"ignored": True}
    assert runtime.replies.empty()
    assert incoming(
        runtime, group, 101, "你好", user="ou_member", mentioned=first_mention, kind=first_kind,
    ) == {"handled": True}
    assert incoming(runtime, group, 102, "你好", mentioned="ou_other") == {"handled": True}
    assert runtime.replies.qsize() == 1
    runtime.flush()
    [(chat_id, intro)] = received
    assert chat_id == group and intro["header"]["title"]["content"] == "初始化项目群"
    assert incoming(runtime, group, 103, "继续聊天", mentioned=None) == {"ignored": True}
    assert incoming(runtime, group, 104, "你好", mentioned="ou_other") == {"ignored": True}
    assert runtime.replies.empty()
    assert gateway.groups.get(CHAT[0], group) is None
    denied = press(runtime, group, intro, "初始化群菜单", user="ou_legacy")
    assert denied["toast"]["type"] == "error"
    denied = press(runtime, GROUP_A, intro, "初始化群菜单", user=CHAT[1])
    assert denied["toast"]["type"] == "error"
    for _ in range(2):
        assert press(runtime, group, intro, "初始化群菜单", user=CHAT[1])["toast"]["type"] == (
            "success"
        )
    assert runtime.replies.qsize() == 1
    runtime.flush()
    assert len(installs) == 1 and "未建成" in statuses[-1]
    assert gateway.groups.menu_setup(CHAT[0], group) == (True, False)
    [console] = edits
    assert len(received) == 1
    assert press(runtime, group, console, "绑定项目", user=CHAT[1])["toast"]["type"] == "error"
    press(runtime, group, console, "初始化群菜单", user=CHAT[1])
    runtime.flush()
    assert len(installs) == 2 and len(received) == 1
    console = edits[-1]
    assert "初始化群菜单" not in [b["text"]["content"] for b in buttons(console)]
    assert "已初始化" in statuses[-1]
    assert gateway.groups.menu_setup(CHAT[0], group) == (True, True)
    assert gateway.groups.get(CHAT[0], group) is None
    assert incoming(runtime, group, 105, "继续聊天", mentioned=None) == {"ignored": True}
    assert press(runtime, group, console, "绑定项目", user=CHAT[1])["toast"]["type"] == "success"
    runtime.flush()
    projects = received[-1][1]
    selected = select_project(runtime, group, projects, "本地 A")
    assert gateway.groups.get(CHAT[0], group) is None
    assert "card" not in press(runtime, group, selected, "确认绑定", user="ou_legacy")

    # The callbacks use the current administrator list, even for cards already opened.
    assert client.patch(
        SETTINGS_URL, headers=ADMIN, json={"project_group_admins": []},
    ).status_code == 200
    assert "card" not in press(runtime, group, selected, "确认绑定", user=CHAT[1])
    assert gateway.groups.get(CHAT[0], group) is None
    assert client.patch(
        SETTINGS_URL, headers=ADMIN, json={"project_group_admins": [CHAT[1]]},
    ).status_code == 200
    assert "card" in press(runtime, group, selected, "确认绑定", user=CHAT[1])
    route = gateway.groups.get(CHAT[0], group)
    assert {key: route[key] for key in local} == local
    assert route["bot_open_id"] == BOT
    runtime.flush()
    assert runtime.replies.empty()
    assert "本地 A" in json.dumps(open_group(runtime, group, 201), ensure_ascii=False)
    assert "card" not in press(runtime, group, selected, "确认绑定", user=CHAT[1])
    assert gateway.groups.get(CHAT[0], group) == route
    assert client.delete(f"{URL}/{group}", headers=ADMIN).status_code == 200
    assert "card" not in press(runtime, group, selected, "确认绑定", user=CHAT[1])
    assert gateway.groups.get(CHAT[0], group)["operators"] == []


@pytest.mark.parametrize("outcome", ["success", "denied", "unbound"])
def test_binding_renames_only_the_current_group(groups, monkeypatch, outcome):
    client, runtime, gateway, _, local, _, _ = groups
    assert client.patch(
        SETTINGS_URL, headers=ADMIN, json={"project_group_admins": [CHAT[1]]},
    ).status_code == 200
    group = "oc_rename_project"
    with gateway.store.transaction():
        gateway.groups.record_menu_setup(CHAT[0], group, ready=True)
    machine_name, _, _ = gateway.target(local["machine_id"], local["project_id"])
    group_name = f"本地 A · {machine_name}"
    names, replies = [], []

    def handler(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test", "expire": 3600},
            )
        assert request.headers["Authorization"] == "Bearer test"
        if request.url.path.endswith("/bot/v3/info"):
            return httpx.Response(200, json={"code": 0, "bot": {"open_id": BOT}})
        assert request.method == "PUT"
        assert request.url.path == f"/open-apis/im/v1/chats/{group}"
        names.append(json.loads(request.content))
        if outcome == "denied":
            return httpx.Response(403, json={"code": 99991672})
        return httpx.Response(200, json={"code": 0})

    def reply(message_id, content, *, valid):
        if valid():
            replies.append((message_id, content))

    monkeypatch.setattr(runtime.notifier, "reply", reply)
    with httpx.Client(transport=httpx.MockTransport(handler)) as bot_client:
        monkeypatch.setattr(runtime.notifier, "client", bot_client)
        assert incoming(runtime, group, 301, "绑定项目") == {"handled": True}
        runtime.flush()
        intro = replies.pop()[1]["card"]
        projects = press(runtime, group, intro, "绑定项目", user=CHAT[1])["card"]["data"]
        selected = select_project(runtime, group, projects, "本地 A")
        assert group_name in json.dumps(selected, ensure_ascii=False)
        assert not names

        assert "card" in press(runtime, group, selected, "确认绑定", user=CHAT[1])
        assert gateway.groups.get(CHAT[0], group)["project_id"] == local["project_id"]
        assert not names
        if outcome == "unbound":
            assert client.delete(f"{URL}/{group}", headers=ADMIN).status_code == 200
        runtime.flush()

    if outcome == "unbound":
        assert not names and not replies
        return
    assert names == [{"name": group_name}]
    [(message_id, text)] = replies
    assert message_id == "om_card"
    assert ("群名更新失败" if outcome == "denied" else f"群名已更新为「{group_name}」") in text
    assert gateway.groups.get(CHAT[0], group)["project_id"] == local["project_id"]


def test_project_group_menu_publishes_shared_console_and_opens_scoped_cards(groups, monkeypatch):
    client, runtime, gateway, _, _, remote, _ = groups
    cards, menus, replies, menu_writes = [], [], [], []
    expired = False
    menu_path = f"/open-apis/im/v1/chats/{GROUP_A}/menu_tree"
    link = f"https://applink.feishu.cn/client/chat/open?openChatId={GROUP_A}&position="

    def menu_item(name, position):
        return {"chat_menu_item": {
            "name": name, "action_type": "REDIRECT_LINK",
            "redirect_link": {"common_url": f"{link}{position}"},
        }}

    def handler(request):
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test", "expire": 3600},
            )
        if request.method == "GET":
            assert path == menu_path
            return httpx.Response(200, json={
                "code": 0, "data": {"menu_tree": {"chat_menu_top_levels": menus}},
            })
        data = json.loads(request.content)
        if path == menu_path:
            addition = data["menu_tree"]["chat_menu_top_levels"]
            assert addition == [
                menu_item("定位面板", 12),
                {
                    "chat_menu_item": {"name": "项目管理", "action_type": "NONE"},
                    "children": [menu_item("绑定项目", 12), menu_item("解绑项目", 12)],
                },
            ]
            menu_writes.append(addition)
            if len(menu_writes) == 1:
                return httpx.Response(400, json={"code": 232055})
            menus.append(addition[0] | {"chat_menu_top_level_id": "terminal"})
            menus.append(addition[1] | {
                "chat_menu_top_level_id": "management",
                "children": [
                    child | {"chat_menu_second_level_id": str(index)}
                    for index, child in enumerate(addition[1]["children"], 1)
                ],
            })
        elif path.endswith("/reply"):
            replies.append(json.loads(data["content"])["text"])
        elif request.method == "PUT":
            assert path == f"/open-apis/im/v1/chats/{GROUP_A}"
        elif "/menu_items/" in path:
            assert request.method == "PATCH" and data["update_fields"] == ["REDIRECT_LINK"]
            item_id = path.rsplit("/", 1)[-1]
            target = menus[0] if item_id == "terminal" else menus[1]["children"][int(item_id) - 1]
            target["chat_menu_item"].update(data["chat_menu_item"])
        elif request.method == "PATCH":
            assert path == "/open-apis/im/v1/messages/om_card_1"
            if expired:
                return httpx.Response(400, json={"code": 230031})
            cards[0] = json.loads(data["content"])
        else:
            assert path == "/open-apis/im/v1/messages"
            assert data["receive_id"] == GROUP_A
            cards.append(json.loads(data["content"]))
            return httpx.Response(200, json={
                "code": 0, "data": {
                    "message_id": f"om_card_{len(cards)}", "message_position": 11 + len(cards),
                },
            })
        return httpx.Response(200, json={"code": 0})

    with httpx.Client(transport=httpx.MockTransport(handler)) as bot_client:
        monkeypatch.setattr(runtime.notifier, "client", bot_client)
        assert client.patch(
            SETTINGS_URL, headers=ADMIN, json={"project_group_admins": [CHAT[1]]},
        ).status_code == 200
        for number in (401, 402, 403):
            assert incoming(runtime, GROUP_A, number, "菜单") == {"handled": True}
            runtime.flush()
        [console] = cards
        assert len(menus) == 2
        assert len(menu_writes) == 2
        assert f"{link}12" in replies[0]
        assert replies[1:] == ["已设置群菜单「定位面板」和「项目管理」。"] * 2
        assert console["header"]["title"]["content"] == "终端控制台"
        assert [btn["text"]["content"] for btn in buttons(console)] == [
            "选择此终端", "刷新终端", "检测项目归属", "绑定项目", "解绑项目",
            "终端", "最近任务", "自动开发",
        ]
        denied = press(runtime, GROUP_A, console, "选择此终端", user="ou_legacy")
        assert denied["toast"]["type"] == "error"
        denied = press(runtime, GROUP_B, console, "选择此终端", user=CHAT[1])
        assert denied["toast"]["type"] == "error"
        for _ in range(2):
            result = press(runtime, GROUP_A, console, "选择此终端", event_id="terminal-a")
            assert result["toast"]["type"] == "success" and "card" not in result
        runtime.flush()
        assert len(cards) == 2
        terminal_a = cards[-1]
        assert "本地 A" in json.dumps(terminal_a, ensure_ascii=False)
        assert "card" not in press(runtime, GROUP_A, terminal_a, "查看状态", user="ou_legacy")
        assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=remote).status_code == 200
        assert press(runtime, GROUP_A, console, "选择此终端")["toast"]["type"] == "error"
        runtime.flush()
        console = cards[0]
        assert len(cards) == 2 and "远程 B" in json.dumps(console, ensure_ascii=False)
        assert press(
            runtime, GROUP_A, console, "选择此终端", event_id="terminal-b",
        )["toast"]["type"] == "success"
        runtime.flush()
        assert "远程 B" in json.dumps(cards[-1], ensure_ascii=False)
        assert "card" not in press(runtime, GROUP_A, terminal_a, "查看状态", user=CHAT[1])
        denied = press(runtime, GROUP_A, console, "绑定项目", user=CHAT[1], event_id="bound")
        assert denied["toast"]["type"] == "error"
        denied = press(runtime, GROUP_A, console, "解绑项目", user="ou_legacy")
        assert denied["toast"]["type"] == "error"
        assert press(
            runtime, GROUP_A, console, "解绑项目", user=CHAT[1], event_id="unbind",
        )["toast"]["type"] == "success"
        runtime.flush()
        confirmation = cards[-1]
        assert confirmation["header"]["title"]["content"] == "确认解绑项目"
        assert "card" not in press(runtime, GROUP_B, confirmation, "确认解绑", user=CHAT[1])
        assert gateway.groups.get(CHAT[0], GROUP_A)["operators"] == [CHAT[1]]
        assert "card" in press(runtime, GROUP_A, confirmation, "确认解绑", user=CHAT[1])
        assert not gateway.groups.get(CHAT[0], GROUP_A)["operators"]
        denied = press(runtime, GROUP_A, console, "最近任务", user=CHAT[1])
        assert denied["toast"]["type"] == "error"
        assert press(
            runtime, GROUP_A, console, "绑定项目", user=CHAT[1], event_id="bind-again",
        )["toast"]["type"] == "success"
        runtime.flush()
        selected = select_project(runtime, GROUP_A, cards[-1], "本地 A")
        assert "card" in press(runtime, GROUP_A, selected, "确认绑定", user=CHAT[1])
        runtime.flush()
        assert len(cards) == 5 and len(menus) == 2 and len(menu_writes) == 2
        assert "card" not in press(runtime, GROUP_A, confirmation, "确认解绑", user=CHAT[1])
        assert gateway.groups.get(CHAT[0], GROUP_A)["operators"] == [CHAT[1]]
        assert gateway.groups.menu_card(CHAT[0], GROUP_A, "终端")["message_app_link"] == f"{link}12"

        expired = True
        advanced = runtime.cards.clock() + 3601
        monkeypatch.setattr(runtime.cards, "clock", lambda: advanced)
        runtime.flush()
        assert len(cards) == 6 and len(menus) == 2 and len(menu_writes) == 2
        assert cards[-1]["header"]["title"]["content"] == "终端控制台"
        for entry in (menus[0], *menus[1]["children"]):
            assert entry["chat_menu_item"]["redirect_link"]["common_url"] == f"{link}17"
        assert gateway.groups.menu_card(CHAT[0], GROUP_A, "终端")["message_app_link"] == f"{link}17"


@pytest.mark.parametrize("old_name", ["项目控制台", "终端"])
def test_project_group_menu_upgrades_the_managed_legacy_entry(groups, monkeypatch, old_name):
    _, runtime, gateway, _, _, _, _ = groups
    app_id = runtime.settings.app_id
    links = {
        name: f"https://applink.feishu.cn/client/chat/open?openChatId={GROUP_A}&position={position}"
        for position, name in enumerate(("终端", "绑定项目", "解绑项目"), 1)
    }
    with gateway.store.transaction():
        gateway.store.db.execute(
            "INSERT INTO feishu_group_consoles VALUES(?,?,?,?)",
            (app_id, GROUP_A, "om_old_console", links["终端"]),
        )
    migrated = ProjectGroups(gateway.store).menu_card(app_id, GROUP_A, "终端")
    assert migrated == {"message_id": "om_old_console", "message_app_link": links["终端"]}
    menus = [
        {"chat_menu_top_level_id": "other", "chat_menu_item": {"name": "群资料"}},
        {
            "chat_menu_top_level_id": "old",
            "chat_menu_item": {
                "name": old_name, "action_type": "REDIRECT_LINK",
                "redirect_link": {"common_url": links["终端"]},
            },
        },
    ]
    writes = []

    def handler(request):
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test", "expire": 3600},
            )
        if request.method != "GET":
            writes.append(path.rsplit("/", 1)[-1])
            data = json.loads(request.content)
            if path.endswith("/menu_tree"):
                [manager] = data["menu_tree"]["chat_menu_top_levels"]
                assert manager["chat_menu_item"]["name"] == "项目管理"
                menus.append(manager | {"chat_menu_top_level_id": "new"})
            elif request.method == "PATCH":
                assert path.endswith("/menu_items/old")
                assert data == {"update_fields": ["NAME"], "chat_menu_item": {"name": "定位面板"}}
                menus[1]["chat_menu_item"]["name"] = "定位面板"
            else:
                order = data["chat_menu_top_level_ids"]
                assert order == ["old", "new", "other"]
                menus.sort(key=lambda menu: order.index(menu["chat_menu_top_level_id"]))
        return httpx.Response(200, json={
            "code": 0, "data": {"menu_tree": {"chat_menu_top_levels": menus}},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as bot_client:
        monkeypatch.setattr(runtime.notifier, "client", bot_client)
        for _ in range(2):
            assert runtime.notifier.install_group_menu(GROUP_A, links, valid=lambda: True)
    assert writes == ["menu_tree", "old", "sort"]
    assert [item["chat_menu_item"]["name"] for item in menus] == ["定位面板", "项目管理", "群资料"]


def test_group_binding_command_checks_actual_mention_and_target_availability(groups, monkeypatch):
    client, runtime, gateway, node, _, _, _ = groups
    assert client.patch(
        SETTINGS_URL, headers=ADMIN, json={"project_group_admins": [CHAT[1]]},
    ).status_code == 200
    group = "oc_existing_project"
    with gateway.store.transaction():
        gateway.groups.record_menu_setup(CHAT[0], group, ready=True)
    received = []
    monkeypatch.setattr(
        runtime.notifier, "reply",
        lambda mid, content, *, valid: received.append((mid, content["card"])) if valid() else None,
    )
    incoming(runtime, group, 202, "绑定项目", mentioned="ou_other")
    runtime.flush()
    assert not received
    assert incoming(runtime, group, 203, "绑定项目") == {"handled": True}
    runtime.flush()
    [(mid, intro)] = received
    assert mid == "om_group_203"
    projects = press(runtime, group, intro, "绑定项目", user=CHAT[1])["card"]["data"]
    select_buttons = [b for b in buttons(projects) if b["text"]["content"] == "选择项目"]
    assert len(select_buttons) == 2
    selected = select_project(runtime, group, projects, "远程 B")
    gateway.exchange("dev-b", node.snapshot([]), task_controls=True, project_groups=False)
    assert "更新目标机器" in press(
        runtime, group, selected, "确认绑定", user=CHAT[1],
    )["toast"]["content"]
    assert gateway.groups.get(CHAT[0], group) is None


def test_unbound_group_menu_reopens_project_binding_card(groups, monkeypatch):
    client, runtime, gateway, _, _, _, _ = groups
    assert client.patch(
        SETTINGS_URL, headers=ADMIN, json={"project_group_admins": [CHAT[1]]},
    ).status_code == 200
    group = "oc_unbound_menu"
    with gateway.store.transaction():
        gateway.groups.record_menu_setup(CHAT[0], group, ready=True)
    received = []
    monkeypatch.setattr(
        runtime.notifier, "reply",
        lambda mid, content, *, valid: received.append((mid, content["card"])) if valid() else None,
    )

    assert incoming(runtime, group, 204, "菜单") == {"handled": True}
    runtime.flush()

    [(message_id, panel)] = received
    assert message_id == "om_group_204"
    assert panel["header"]["title"]["content"] == "绑定项目"
    assert gateway.groups.get(CHAT[0], group) is None


def test_group_projects_prioritize_activity_across_machines(groups, tmp_path):
    client, runtime, gateway, node, local, remote, remote_terminal = groups
    store = gateway.store
    local_terminal = next(
        terminal["terminal_id"] for terminal in store.list_terminals()
        if terminal["project_id"] == local["project_id"]
    )
    older = store.create_project("最早创建", str(tmp_path / "older"), str(tmp_path / "older"))
    newer = store.create_project("最新创建", str(tmp_path / "newer"), str(tmp_path / "newer"))
    for project, created in [(older, "2026-01-01T00:00:00Z"), (newer, "2026-12-01T00:00:00Z")]:
        store.db.execute(
            "UPDATE projects SET created_at=? WHERE project_id=?", (created, project["project_id"]),
        )
    for task_store, terminal, sent in [
        (store, local_terminal, "2026-12-20T10:15:00+08:00"),
        (node.store, remote_terminal, "2026-12-20T02:45:00Z"),
    ]:
        task, _ = task_store.create_task(TaskRequest(
            terminal_id=terminal, agent=Agent.CODEX, instruction="测试项目最近使用",
        ))
        task_store.db.execute("UPDATE tasks SET sent_at=? WHERE task_id=?", (sent, task["task_id"]))
    with client.websocket_connect(SOCKET_PATH, headers={
        "X-TermLooper-Node": "dev-b", "Authorization": f"Bearer {NODE_TOKEN}",
        CONTROLS_HEADER: "1", PROJECT_GROUPS_HEADER: "1", PROJECT_ACTIVITY_HEADER: "1",
    }) as socket:
        assert (PROJECT_ACTIVITY_HEADER.encode(), b"1") in socket.extra_headers
        socket.send_text(node.snapshot([]).model_dump_json(exclude_defaults=True))
        assert socket.receive_json() == {"tasks": []}

        panel = runtime.chat.fleet.projects(
            runtime.settings, (CHAT[0], CHAT[1], GROUP_A),
            binding={"revision": None, "bot_open_id": BOT},
        )
        token = buttons(panel)[0]["behaviors"][0]["value"]["token"]
        assert gateway.store.feishu_card(token, runtime.cards.clock())["targets"] == [
            ["dev-b", remote["project_id"]], ["dev-a", local["project_id"]],
            ["dev-a", newer["project_id"]], ["dev-a", older["project_id"]],
        ]
    legacy = node.snapshot([], project_activity=False).model_dump(exclude_defaults=True)
    assert legacy["projects"] == [{"project_id": remote["project_id"], "name": "远程 B"}]


@pytest.mark.parametrize("legacy_card", [False, True])
def test_same_bot_isolates_two_project_groups_and_dispatches_scoped_task(
    groups, monkeypatch, legacy_card,
):
    client, runtime, gateway, node, _, other, terminal = groups
    bindings = client.get(URL, headers=ADMIN).json()
    assert [item["chat_id"] for item in bindings["groups"]] == [GROUP_A, GROUP_B]
    assert incoming(runtime, GROUP_A, 1, "终端", user="ou_legacy") == {"ignored": True}
    assert incoming(runtime, GROUP_A, 2, "终端", mentioned="ou_other") == {"ignored": True}
    assert incoming(runtime, GROUP_A, 3, "终端状态", mentioned=None) == {"ignored": True}
    assert runtime.replies.empty()

    a = open_group(runtime, GROUP_A, 4)
    b = open_group(runtime, GROUP_B, 5)
    assert "本地 A" in json.dumps(a, ensure_ascii=False)
    assert "远程 B" in json.dumps(b, ensure_ascii=False)
    assert "返回项目" not in [item["text"]["content"] for item in buttons(b)]
    assert press(runtime, GROUP_A, b, "查看状态")["toast"]["type"] == "error"
    assert press(runtime, GROUP_B, b, "查看状态", user="ou_legacy")["toast"]["type"] == "error"
    assert next(b for b in buttons(b) if b["text"]["content"] == "查看截图")["disabled"]
    listing = press(runtime, GROUP_B, b, "切换终端")["card"]["data"]
    assert listing["header"]["title"]["content"] == "终端控制台"
    selected = press(runtime, GROUP_B, listing, "选择此终端")["card"]["data"]
    assert gateway.selection((CHAT[0], CHAT[1], GROUP_B))["project_id"] == other["project_id"]
    assert gateway.selection((CHAT[0], CHAT[1], GROUP_A))["machine_id"] == "dev-a"
    denied = press(runtime, GROUP_A, selected, "发送任务", form="检查远程项目")
    assert denied["toast"]["type"] == "error"
    submit_card, label = selected, "发送任务"
    if legacy_card:
        key = (CHAT[0], CHAT[1], GROUP_B)
        token = runtime.cards.chat.fleet.context(
            runtime.settings, key, kind="fleet_group_task", label="远程 B",
            **gateway.selection(key),
        )
        label = "提交项目任务"
        submit_card = form_button(label, token, "fleet_group_submit")
    first = press(runtime, GROUP_B, submit_card, label, form="检查远程项目")
    replay = press(runtime, GROUP_B, submit_card, label, form="检查远程项目")
    assert first["toast"] == replay["toast"]
    assert first["toast"]["type"] == "success"

    assert not gateway.exchange("dev-b", node.snapshot([]), task_controls=True).tasks
    (job,) = gateway.exchange(
        "dev-b", node.snapshot([]), task_controls=True, project_groups=True,
    ).tasks
    assert job.group_scoped and job.terminal_id == terminal
    assert node.execute(job).status == Status.RECEIVED
    assert node.store.get_task(job.task_id)["source"] == FLEET_GROUP_SOURCE
    record_notice(node.store, job.task_id, "interrupted", "", 0)
    assert not node.store.pending_notifications(0)
    delivered = []
    monkeypatch.setattr(
        runtime.notifier, "send_text", lambda *args, **kwargs: pytest.fail("Unexpected text push"),
    )
    monkeypatch.setattr(
        runtime.notifier, "send_card",
        lambda chat, panel, *, uuid, valid: delivered.append((chat, panel)) if valid() else None,
    )
    uploads = []

    def upload(png):
        uploads.append(png)
        return "img_group"

    monkeypatch.setattr(runtime.notifier, "upload_image", upload)

    def report(status, **values):
        gateway.exchange("dev-b", node.snapshot([
            TaskUpdate(task_id=job.task_id, status=status, **values),
        ]), task_controls=True, project_groups=True)
        runtime.flush()

    for status in (Status.RECEIVED, Status.QUEUED, Status.SENDING, Status.RUNNING):
        report(status)
    assert not delivered
    report(Status.WAITING_APPROVAL)
    check_shortcuts(delivered[-1][1])
    assert "等待人工确认" in json.dumps(delivered[-1][1], ensure_ascii=False)
    report(Status.RUNNING, tracking_overdue=True)
    assert "执行时间较长" in json.dumps(delivered[-1][1], ensure_ascii=False)
    report(Status.RUNNING, tracking_overdue=True)
    assert len(delivered) == 2
    report(Status.COMPLETED, result="只发项目 B", screenshot=None if legacy_card else TEST_PNG)
    runtime.flush()
    assert len(delivered) == 3 and {chat for chat, _ in delivered} == {GROUP_B}
    result = delivered[-1][1]
    assert "只发项目 B" not in json.dumps(result, ensure_ascii=False)
    if legacy_card:
        assert result["header"]["title"]["content"] == "结果截图" and not uploads
    else:
        assert result["body"]["elements"][0]["img_key"] == "img_group"
        assert uploads == [TEST_PNG]
    text = press(runtime, GROUP_B, result, "查看任务结果")["card"]["data"]
    assert "只发项目 B" in json.dumps(text, ensure_ascii=False)
    assert press(runtime, GROUP_A, result, "查看任务结果")["toast"]["type"] == "error"
    check_shortcuts(result)
    check_shortcuts(text)
    recent = shortcut(runtime, GROUP_B, result, "最近任务")
    assert recent["header"]["title"]["content"] == "最近任务"
    assert press(runtime, GROUP_A, recent, "查看任务")["toast"]["type"] == "error"
    task = press(runtime, GROUP_B, recent, "查看任务")["card"]["data"]
    check_shortcuts(task)
    assert "查看任务结果" in [item["text"]["content"] for item in buttons(task)]


def test_rebinding_revokes_old_cards_queued_replies_and_autonomous_runs(groups, monkeypatch):
    client, runtime, gateway, node, local, target, _ = groups
    terminal = open_group(runtime, GROUP_B, 6)
    panel = shortcut(runtime, GROUP_B, terminal, "自动开发")
    manual = press(runtime, GROUP_B, panel, "手动填写版本")["card"]["data"]
    started = press(
        runtime, GROUP_B, manual, "启动自动开发", fields={"steps": "V1\n执行第一版\n---\nV2\n继续"},
    )
    assert started["toast"]["type"] == "success"
    key = (CHAT[0], CHAT[1], GROUP_B)
    run = gateway.autonomous.active(key, gateway.selection(key))
    assert run["project_id"] == target["project_id"]
    assert incoming(runtime, GROUP_B, 7, "终端")["handled"]

    sent = []
    monkeypatch.setattr(runtime.notifier, "send_card", lambda *args, **kwargs: sent.append(args))
    monkeypatch.setattr(runtime.notifier, "_post", lambda *args, **kwargs: sent.append(args))
    assert client.put(f"{URL}/{GROUP_B}", headers=ADMIN, json=local).status_code == 200
    assert press(runtime, GROUP_B, terminal, "自动开发")["toast"]["type"] == "error"
    assert press(runtime, GROUP_B, terminal, "最近任务")["toast"]["type"] == "error"
    assert press(runtime, GROUP_B, terminal, "发送任务", form="旧项目")["toast"]["type"] == "error"
    assert press(runtime, GROUP_B, started["card"]["data"], "刷新进度")["toast"]["type"] == "error"
    assert gateway.autonomous.detail(run["run_id"], key)["status"] == "CANCELLED"
    assert not gateway.exchange(
        "dev-b", node.snapshot([]), task_controls=True, project_groups=True,
    ).tasks
    runtime.flush()
    assert not sent
    assert "本地 A" in json.dumps(open_group(runtime, GROUP_B, 8), ensure_ascii=False)

    assert client.delete(f"{URL}/{GROUP_B}", headers=ADMIN).status_code == 200
    assert incoming(runtime, GROUP_B, 9, "终端", user="ou_legacy") == {"ignored": True}
    assert runtime.replies.empty()


def test_standalone_group_dispatch_preserves_private_terminal_card(tmp_path, monkeypatch):
    settings = Settings(
        api_token=ADMIN_TOKEN, database_path=str(tmp_path / "local.db"),
        feishu=FeishuSettings(event_transport="websocket", app_id=CHAT[0], app_secret="fixture"),
    )
    app = create_app(settings, background=False)
    fleet = app.state.feishu_fleet
    gateway = fleet.project_gateway
    runtime = fleet.get("default")
    monkeypatch.setattr(runtime.notifier, "bot_open_id", lambda: BOT)

    with TestClient(app) as client:
        machine_id = gateway.store.machine_id
        project, terminal = register_project(gateway.store, FakeWindows(), "独立项目", tmp_path)
        gateway.store.bind_feishu(*CHAT)
        body = {"machine_id": machine_id, "project_id": project, "operators": [CHAT[1]]}
        assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=body).status_code == 200
        assert app.state.machine_gateway is None

        selected = open_group(runtime, GROUP_A, 10)
        private = event("")
        private["event"]["sender"]["sender_id"]["open_id"] = CHAT[1]
        private["event"]["message"].update(
            chat_type="p2p", chat_id=CHAT[2], content=json.dumps({"text": "终端"}),
        )
        assert runtime.ingress.handle_websocket(private)["handled"]
        private_listing = runtime.replies.get_nowait()[2]["card"]
        private_panel = press(runtime, CHAT[2], private_listing, "选择此终端")["card"]["data"]
        assert selected["header"] == private_panel["header"]
        group_form, private_form = [
            next(item for item in panel["body"]["elements"] if item["tag"] == "form")
            for panel in (selected, private_panel)
        ]
        assert group_form["name"] == private_form["name"] == "task_form"
        assert group_form["vertical_spacing"] == private_form["vertical_spacing"]
        assert group_form["elements"][0]["label"] == private_form["elements"][0]["label"]
        assert [b["text"] for b in buttons(group_form)] == [
            b["text"] for b in buttons(private_form)
        ]
        group_panels, private_panels = [
            [item["header"]["title"] for item in panel["body"]["elements"]
             if item["tag"] == "collapsible_panel"]
            for panel in (selected, private_panel)
        ]
        assert group_panels == private_panels
        group_labels = {
            b["text"]["content"] for b in buttons(selected) if not b.get("disabled")
        }
        assert {"查看截图", "查看当前终端文字", "回车", "最近任务"} <= group_labels
        group_auto = shortcut(runtime, GROUP_A, selected, "自动开发")
        private_auto = press(runtime, CHAT[2], private_panel, "自动开发")["card"]["data"]
        assert group_auto["header"] == private_auto["header"]
        assert [b["text"] for b in buttons(group_auto)] == [
            b["text"] for b in buttons(private_auto)
        ]

        more = press(runtime, GROUP_A, selected, "更多命令", form="保留草稿")["card"]["data"]
        tasks = press(runtime, GROUP_A, more, "常用任务")["card"]["data"]
        assert "保留草稿" in json.dumps(tasks, ensure_ascii=False)
        result = press(runtime, GROUP_A, tasks, "运行测试")
        assert result["toast"]["type"] == "success"
        gateway.local_tick()
        (task,) = gateway.store.list_tasks()
        assert (task["terminal_id"], task["source"]) == (terminal, FLEET_GROUP_SOURCE)
        template = next(item for item in runtime.settings.quick_tasks if item.label == "运行测试")
        assert task["instruction"] == template.instruction


def test_local_group_terminal_controls_recheck_route_and_project(groups, monkeypatch):
    client, runtime, gateway, _, _, other, _ = groups
    terminal = open_group(runtime, GROUP_A, 20)
    backend = FakeWindows("OpenAI Codex v1\n项目内文字\n›")
    delivered, keys = [], []
    monkeypatch.setattr(runtime.manager, "backend", backend)
    monkeypatch.setattr(runtime.notifier, "upload_image", lambda image: "img_fixture")
    monkeypatch.setattr(
        runtime.notifier, "send_card",
        lambda chat, panel, *, uuid, valid: delivered.append((chat, panel)) if valid() else None,
    )
    monkeypatch.setattr(runtime.notifier, "send_text", lambda *args, **kwargs: None)

    def send_key(terminal_id, agent, key, *, guard):
        assert guard()
        keys.append(key)

    monkeypatch.setattr(runtime.manager, "send_key", send_key)
    for index, label in enumerate(("查看截图", "查看当前终端文字", "回车")):
        assert press(runtime, GROUP_A, terminal, label, event_id=f"control-{index}")["toast"][
            "type"
        ] == "success"
        runtime.flush()
    assert [chat for chat, _ in delivered] == [GROUP_A, GROUP_A]
    assert "img_fixture" in json.dumps(delivered[0][1])
    assert "项目内文字" in json.dumps(delivered[1][1], ensure_ascii=False)
    assert keys == ["enter"]

    assert press(runtime, GROUP_A, terminal, "查看截图", event_id="stale")["toast"][
        "type"
    ] == "success"
    assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=other).status_code == 200
    runtime.flush()
    assert len(backend.screenshots) == 1
    assert len(delivered) == 2


@pytest.mark.parametrize("change", [None, "directory", "binding"])
def test_group_terminal_auto_detects_project_and_confirms_in_worker(
    groups, monkeypatch, tmp_path, change,
):
    client, runtime, gateway, _, local, other, _ = groups
    backend = FakeWindows()
    candidate = replace(backend.window, hwnd=11, pid=101, title="匹配的终端")
    unrelated = replace(backend.window, hwnd=12, pid=102, title="其他项目终端")
    backend.windows.extend([candidate, unrelated])
    monkeypatch.setattr(runtime.manager, "backend", backend)
    terminals = {t["hwnd"]: t["terminal_id"] for t in runtime.manager.refresh()}
    candidate_id = terminals[candidate.hwnd]
    directory = tmp_path / "a" / "src"
    nested = tmp_path / "a" / "nested"
    for path in (directory, nested):
        path.mkdir(parents=True)
    gateway.store.create_project("另一个项目", str(nested), str(nested))
    gateway.store.create_project(
        "同目录的远程项目", str(directory), str(directory), machine_id="dev-b",
    )
    paths = {candidate.hwnd: directory, unrelated.hwnd: nested}
    probes, delivered = [], []

    def working_directory(window):
        probes.append(window.hwnd)
        return str(paths[window.hwnd])

    monkeypatch.setattr(backend, "working_directory", working_directory, raising=False)
    monkeypatch.setattr(
        runtime.notifier, "reply",
        lambda message, reply, *, valid: delivered.append(reply["card"]) if valid() else None,
    )
    monkeypatch.setattr(
        runtime.notifier, "send_card",
        lambda chat, panel, *, uuid, valid: delivered.append(panel) if valid() else None,
    )
    assert incoming(runtime, GROUP_A, 600, "终端") == {"handled": True}
    runtime.flush()
    [terminal_panel] = delivered
    assert any(btn["text"]["content"] == "检测项目归属" for btn in buttons(terminal_panel))
    assert not probes
    runtime.flush()
    assert sorted(probes) == [candidate.hwnd, unrelated.hwnd]
    suggestions = delivered[-1]
    contents = json.dumps(suggestions, ensure_ascii=False)
    assert "匹配的终端" in contents and "其他项目终端" not in contents
    assert press(runtime, GROUP_B, suggestions, "归入此项目")["toast"]["type"] == "error"
    assert press(runtime, GROUP_A, suggestions, "归入此项目")["toast"]["type"] == "success"
    assert gateway.store.get_terminal(candidate_id)["project_id"] is None
    if change == "binding":
        assert client.put(f"{URL}/{GROUP_A}", headers=ADMIN, json=other).status_code == 200
    elif change == "directory":
        paths[candidate.hwnd] = directory.parent
    runtime.flush()
    assert gateway.store.get_terminal(candidate_id)["project_id"] == (
        None if change else local["project_id"]
    )
    assert gateway.store.get_terminal(terminals[unrelated.hwnd])["project_id"] is None
    if change == "binding":
        assert len(delivered) == 2
    elif change == "directory":
        assert "目录已变化" in json.dumps(delivered[-1], ensure_ascii=False)
    else:
        assert "匹配的终端" in json.dumps(delivered[-1], ensure_ascii=False)


def test_remote_group_terminal_detects_and_assigns_on_bound_node(groups, monkeypatch, tmp_path):
    client, runtime, gateway, node, _, remote, _ = groups
    candidate = replace(node.manager.backend.window, hwnd=11, pid=101, title="远程待归入")
    node.manager.backend.windows.append(candidate)
    directory = tmp_path / "b"
    directory.mkdir()
    monkeypatch.setattr(
        node.manager.backend, "working_directory", lambda window: str(directory), raising=False,
    )
    candidate_id = next(
        t["terminal_id"] for t in node.manager.refresh() if t["hwnd"] == candidate.hwnd
    )
    delivered = []
    monkeypatch.setattr(
        runtime.notifier, "send_card",
        lambda chat, panel, *, uuid, valid: delivered.append((chat, panel)) if valid() else None,
    )
    assert not gateway.project_assignment_supported("dev-b")
    with client.websocket_connect(SOCKET_PATH, headers={
        "X-TermLooper-Node": "dev-b", "Authorization": f"Bearer {NODE_TOKEN}",
        CONTROLS_HEADER: "1", PROJECT_GROUPS_HEADER: "1", PROJECT_ASSIGNMENT_HEADER: "1",
    }) as socket, ThreadPoolExecutor(max_workers=1) as worker:
        assert (PROJECT_ASSIGNMENT_HEADER.encode(), b"1") in socket.extra_headers

        def exchange(report=None):
            snapshot = node.snapshot([], project_assignment=True)
            snapshot.project_assignment = report
            socket.send_text(snapshot.model_dump_json(exclude_defaults=True))
            return socket.receive_json()

        def complete_request():
            flush = worker.submit(runtime.flush)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if request := exchange().get("project_assignment"):
                    job = ProjectAssignmentRequest.model_validate(request)
                    assert job.project_id == remote["project_id"]
                    assert exchange() == {"tasks": []}
                    exchange(node.project_assignment(job))
                    flush.result(timeout=5)
                    return
                time.sleep(0.01)
            pytest.fail("Expected project assignment over the node connection")

        assert exchange() == {"tasks": []}
        panel = open_group(runtime, GROUP_B, 650)
        assert press(runtime, GROUP_B, panel, "检测项目归属", event_id="scan")["toast"]["type"] == (
            "success"
        )
        complete_request()
        [(chat, suggestions)] = delivered
        assert chat == GROUP_B
        assert "远程待归入" in json.dumps(suggestions, ensure_ascii=False)
        assert node.store.get_terminal(candidate_id)["project_id"] is None
        assert press(runtime, GROUP_B, suggestions, "归入此项目", event_id="assign")["toast"][
            "type"
        ] == "success"
        complete_request()
        assert node.store.get_terminal(candidate_id)["project_id"] == remote["project_id"]
        assert "远程待归入" in json.dumps(delivered[-1][1], ensure_ascii=False)


def test_group_notice_rounds_retry_isolation_and_image_cleanup(groups, monkeypatch):
    from terminal_agent.storage_maintenance import screenshot_preview

    client, runtime, gateway, node, local, remote, _ = groups
    sent = []
    now = time.time()
    monkeypatch.setattr(gateway, "clock", lambda: now)

    def send(chat, panel, *, uuid, valid):
        assert valid()
        sent.append((chat, uuid))
        if len(sent) == 1:
            raise httpx.ConnectError("offline")

    monkeypatch.setattr(runtime.notifier, "send_card", send)
    monkeypatch.setattr(runtime.notifier, "upload_image", lambda png: "img_group")
    for group, target in [(GROUP_B, remote), (GROUP_A, local)]:
        machine = target["machine_id"]
        terminal = gateway.target(machine, target["project_id"])[2][0]
        key = (CHAT[0], CHAT[1], group)
        task, _ = gateway.queue(
            key,
            group,
            "test",
            target=dict(
                target,
                terminal_id=terminal.terminal_id,
                agent=terminal.agent,
            ),
        )
        gateway.exchange(
            machine, gateway.inventory()[machine], task_controls=True, project_groups=True
        )
        gateway.update_tasks(machine, [TaskUpdate(task_id=task, status=Status.WAITING_APPROVAL)])
    runtime.flush()
    runtime.flush()
    assert [s[0] for s in sent] == [GROUP_B, GROUP_A]
    now += 60
    runtime.flush()
    assert sent[-1] == sent[0]
    for status in (Status.RUNNING, Status.WAITING_APPROVAL, Status.WAITING_APPROVAL):
        gateway.update_tasks(machine, [TaskUpdate(task_id=task, status=status)])
        runtime.flush()
    assert len(sent) == 4 and sent[-1][1] != sent[1][1]
    gateway.update_tasks(
        machine,
        [
            TaskUpdate(
                task_id=task,
                status=Status.COMPLETED,
                screenshot=TEST_PNG,
            )
        ],
    )
    runtime.flush()
    gateway.store.db.execute("UPDATE fleet_result_images SET captured_at=1")
    assert screenshot_preview(gateway.store.path, 7)["count"] == 1


def test_deferred_card_ack_only_after_success(groups, monkeypatch):
    _, runtime, *_ = groups
    notifier = runtime.notifier
    sent = []
    monkeypatch.setattr(notifier, "_post", lambda *args, **kwargs: {})
    with notifier.defer_messages():
        notifier.send_card(GROUP_A, {}, uuid="test", sent=lambda: sent.append(True))
    assert not sent
    notifier.retry_messages()
    assert sent == [True]


def test_local_group_rescan_unknown_and_no_release_without_reservation(groups, monkeypatch):
    from terminal_agent.models import Observation, ScreenState

    _, runtime, gateway, _, _, _, _ = groups
    tid = gateway.store.list_terminals()[0]["terminal_id"]
    gateway.store.observation(tid, Observation(Agent.UNKNOWN, ScreenState.UNKNOWN, 0.1, "unknown"))
    panel = open_group(runtime, GROUP_A, 824)
    assert "尚未识别" in str(panel)
    controls = {item["text"]["content"]: item for item in buttons(panel)}
    assert controls["强制释放占用"]["disabled"] and controls["发送任务"]["disabled"]
    assert press(runtime, GROUP_A, panel, "强制释放占用")["toast"]["type"] == "error"
    delivered = []
    monkeypatch.setattr(runtime.manager, "backend", FakeWindows("OpenAI Codex v1\n›"))
    monkeypatch.setattr(runtime.notifier, "send_card", lambda chat, panel, *, uuid, valid:
                        delivered.append(panel) if valid() else None)
    assert press(runtime, GROUP_A, panel, "重新识别")["toast"]["type"] == "success"
    runtime.flush()
    assert "可发送任务" in str(delivered[0])
    assert gateway.store.list_tasks() == []


@pytest.mark.parametrize("revoke", [False, True])
def test_group_release_confirmed_owned_task_only(groups, monkeypatch, revoke):
    client, runtime, gateway, _, _, _, _ = groups
    panel = open_group(runtime, GROUP_A, 830)
    status = press(runtime, GROUP_A, panel, "发送任务", form="test")["card"]["data"]
    gateway.local_tick()
    task = gateway.store.list_tasks()[0]
    panel = press(runtime, GROUP_A, status, "终端管理")["card"]["data"]
    assert "仍占用" in str(panel)
    confirmation = press(runtime, GROUP_A, panel, "强制释放占用")["card"]["data"]
    assert task["task_id"][:8] in str(confirmation)
    rejected = press(runtime, GROUP_A, confirmation, "确认强制释放", user="ou_other")
    assert rejected["toast"]["type"] == "error"
    assert press(runtime, GROUP_A, confirmation, "确认强制释放")["toast"]["type"] == "success"
    assert gateway.store.get_task(task["task_id"])["reserved"]
    if revoke:
        assert client.delete(f"{URL}/{GROUP_A}", headers=ADMIN).is_success
    monkeypatch.setattr(runtime.notifier, "send_card", lambda *a, **kw: None)
    runtime.flush()
    assert bool(gateway.store.get_task(task["task_id"])["reserved"]) == revoke
    assert bool(gateway.store._rows(
        "SELECT 1 FROM audit WHERE task_id=? AND action='reservation_force_released'",
        (task["task_id"],),
    )) != revoke


def test_group_cannot_release_other_channel_reservation(groups):
    _, runtime, gateway, _, _, _, _ = groups
    tid = gateway.store.list_terminals()[0]["terminal_id"]
    task, _ = gateway.store.create_task(
        TaskRequest(terminal_id=tid, agent="codex", instruction="x")
    )
    panel = open_group(runtime, GROUP_A, 833)
    assert task["task_id"][:8] not in str(panel)
    assert next(b for b in buttons(panel) if b["text"]["content"] == "强制释放占用")["disabled"]
    assert press(runtime, GROUP_A, panel, "强制释放占用")["toast"]["type"] == "error"
    assert gateway.store.get_task(task["task_id"])["reserved"]


def test_remote_private_terminal_control_negotiation_and_release(groups, monkeypatch):
    from terminal_agent.machine_fleet import TERMINAL_HEADER, DispatchBatch

    client, runtime, gateway, node, _, remote, tid = groups
    gateway.store.bind_feishu(*CHAT)
    fleet = runtime.chat.fleet
    key = ("dev-b", remote["project_id"], tid, "codex")
    old = node.snapshot([], terminal_controls=False)
    assert "block_reason" not in old.model_dump_json(exclude_defaults=True)
    gateway.exchange("dev-b", old)
    panel = fleet.select_terminal(runtime.settings, CHAT, *key)
    assert next(b for b in buttons(panel) if b["text"]["content"] == "重新识别")["disabled"]
    assert press(runtime, CHAT[2], panel, "重新识别")["toast"]["type"] == "error"
    delivered = []
    monkeypatch.setattr(runtime.notifier, "send_card", lambda chat, panel, *, uuid, valid:
                        delivered.append(panel) if valid() else None)
    with client.websocket_connect(SOCKET_PATH, headers={
        "X-TermLooper-Node": "dev-b", "Authorization": f"Bearer {NODE_TOKEN}",
        CONTROLS_HEADER: "1", TERMINAL_HEADER: "1",
    }) as socket, ThreadPoolExecutor(max_workers=1) as worker:
        assert (TERMINAL_HEADER.encode(), b"1") in socket.extra_headers

        def exchange(*reports, result=None):
            snapshot = node.snapshot(list(reports))
            snapshot.terminal_control = result
            socket.send_text(snapshot.model_dump_json(exclude_defaults=True))
            return DispatchBatch.model_validate_json(socket.receive_text())

        def process(task_id=None):
            pending = worker.submit(runtime._deliver_reply, *runtime.replies.get_nowait())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if request := exchange().terminal_control:
                    assert request.terminal_id == tid and request.release_task_id == task_id
                    assert not exchange().terminal_control
                    result = node.terminal_control(request, guard=lambda: True)
                    assert not result.error
                    batch = exchange(result=result)
                    pending.result(timeout=5)
                    return batch
                time.sleep(0.01)
            pytest.fail("No terminal control received")

        exchange()
        panel = fleet.select_terminal(runtime.settings, CHAT, *key)
        assert press(runtime, CHAT[2], panel, "重新识别")["toast"]["type"] == "success"
        process()
        assert "可发送任务" in str(delivered[-1])
        press(runtime, CHAT[2], delivered[-1], "发送任务", form="test")
        job, = exchange().tasks
        exchange(node.execute(job))
        panel = fleet.select_terminal(runtime.settings, CHAT, *key)
        confirmation = press(runtime, CHAT[2], panel, "强制释放占用")["card"]["data"]
        press(runtime, CHAT[2], confirmation, "确认强制释放")
        assert node.store.get_task(job.task_id)["reserved"]
        batch = process(job.task_id)
        assert not node.store.get_task(job.task_id)["reserved"]
        assert "占用已解除" in str(delivered[-1])
        exchange(node.execute(batch.tasks[0]))
        assert gateway.console_task(job.task_id)["status"] == "CANCELLED"


def test_group_workbench_limits_summary_to_current_group(groups):
    _, runtime, gateway, _, _, _, _ = groups
    panel = open_group(runtime, GROUP_A, 123)
    press(runtime, GROUP_A, panel, "发送任务", form="检查本机")
    with gateway.store.transaction():
        gateway.store.db.execute("UPDATE fleet_tasks SET status='COMPLETED',result='本群结果'")
    fleet = runtime.cards.chat.fleet
    for group, visible in [(GROUP_A, True), (GROUP_B, False)]:
        key = (CHAT[0], CHAT[1], group)
        board = fleet.group_panel(runtime.settings, key, fleet.group(key), "工作台")
        assert ("本群结果" in str(board)) == visible
        if visible:
            assert press(runtime, group, board, "查看结果")["toast"]["type"] == "success"
