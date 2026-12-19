from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_agent.storage import Conflict, Store

from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context


def field(content, name):
    def walk(value):
        if isinstance(value, dict):
            if value.get("name") == name:
                yield value
            for item in value.values():
                yield from walk(item)
        elif isinstance(value, list):
            for item in value:
                yield from walk(item)

    return next(walk(content))


def delivered(context, payload=None):
    _, _, settings, cards, outgoing = context
    sent = []
    notifier = SimpleNamespace(send_card=lambda chat, content, **kw: sent.append(content))
    cards.projects.deliver(settings, payload or outgoing[-1][2], notifier)
    return sent


def open_browser(context, monkeypatch, directory):
    monkeypatch.chdir(directory)
    _, _, settings, cards, outgoing = context
    content = panel(cards, settings, outgoing)
    before = len(outgoing)
    result = click(cards, settings, content, "新建项目")
    assert "card" not in result, "directory I/O runs in the worker"
    assert len(outgoing) == before + 1
    return delivered(context)[-1]


def use(context, content, label, **fields):
    _, _, settings, cards, _ = context
    result = click(cards, settings, content, label, fields=fields)
    assert result["toast"]["type"] == "success", result
    return delivered(context)[-1]


def test_project_sorting_card_updates_web_order_and_rejects_stale_forms(cards_context, tmp_path):
    store, target, settings, cards, outgoing = cards_context
    first = store.create_project("first", str(tmp_path), str(tmp_path))
    second = store.create_project("second", str(tmp_path / "second"), str(tmp_path / "second"))
    store.assign_project(target, first["project_id"])
    content = panel(cards, settings, outgoing)
    listing = click(cards, settings, content, "项目排序")["card"]["data"]
    edit = click(cards, settings, listing, "设置排序")["card"]["data"]
    result = click(cards, settings, edit, "保存排序", fields={"sort_order": "10"})
    assert result["toast"]["type"] == "success"
    assert [p["project_id"] for p in store.list_projects()] == [
        second["project_id"],
        first["project_id"],
    ]
    assert (
        click(cards, settings, edit, "保存排序", fields={"sort_order": "-10"})["toast"]["type"]
        == "error"
    )
    assert store.get_project(first["project_id"])["sort_order"] == 10
    assert click(cards, settings, content, "项目排序", user="ou_other")["toast"]["type"] == "error"


def test_create_project_browses_host_directory_and_remembers_after_restart(
    cards_context, tmp_path, monkeypatch
):
    store, _, _, _, _ = cards_context
    child = tmp_path / "中文项目 with spaces"
    child.mkdir()
    (tmp_path / "a-file.txt").write_text("file", encoding="utf-8")
    content = open_browser(cards_context, monkeypatch, tmp_path)
    assert "a-file.txt" not in str(content)
    content = use(cards_context, content, child.name, project_name="开发项目")
    assert field(content, "project_name")["default_value"] == "开发项目"
    assert Path(field(content, "directory")["default_value"]) == child
    assert not store.list_projects()
    result = use(cards_context, content, "创建项目")
    assert "开发项目" in str(result)
    assert "新建终端" in [b["text"]["content"] for b in buttons(result)]
    assert len(store.list_projects()) == 1
    assert store.list_projects()[0]["directory"] == str(child.resolve())
    _, _, settings, cards, _ = cards_context
    terminal_form = click(cards, settings, result, "新建终端")["card"]["data"]
    assert (
        field(terminal_form, "project_id")["initial_option"]
        == store.list_projects()[0]["project_id"]
    )
    with_restart = Store(tmp_path / "cards.db")
    try:
        assert with_restart.last_feishu_project_directory(
            "cli_test", "ou_owner", "oc_private"
        ) == str(child.resolve())
        assert (
            with_restart.last_feishu_project_directory("cli_test", "ou_other", "oc_other") is None
        )
    finally:
        with_restart.close()
    reopened = open_browser(cards_context, monkeypatch, tmp_path)
    assert Path(field(reopened, "directory")["default_value"]) == child.parent


def test_common_location_opens_with_one_click_and_create_uses_preview(
    cards_context, tmp_path, monkeypatch
):
    store, _, _, _, _ = cards_context
    workspace = tmp_path / "work"
    known = workspace / "已登记项目"
    target = workspace / "待登记项目"
    known.mkdir(parents=True)
    target.mkdir()
    store.create_project("已登记项目", str(known), str(known))
    content = open_browser(cards_context, monkeypatch, tmp_path)
    location = next(b for b in buttons(content) if b["text"]["content"] == str(workspace))
    assert location["name"].startswith("project_location_")

    browsed = use(cards_context, content, str(workspace))
    selected = use(cards_context, browsed, target.name)
    form = field(selected, "project_form")
    more = next(e for e in form["elements"] if e["tag"] == "collapsible_panel")
    assert more["header"]["title"]["content"] == "更多位置"
    assert more["expanded"] is False
    assert field(more, "directory")["default_value"] == str(target)
    visible_text = [e["text"]["content"] for e in form["elements"] if e["tag"] == "div"]
    assert f"当前目录\n{target}" in visible_text
    result = use(cards_context, selected, "创建项目", directory=str(tmp_path))
    assert result["header"]["title"]["content"] == "项目已创建"
    project = next(p for p in store.list_projects() if p["directory"] == str(target.resolve()))
    assert project["name"] == target.name


@pytest.mark.parametrize("name", ["", "展示名称"])
def test_new_folder_is_created_under_selected_parent_once(
    cards_context, tmp_path, monkeypatch, name
):
    store, _, _, _, _ = cards_context
    parent = tmp_path / "work"
    parent.mkdir()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    parent_card = use(cards_context, content, parent.name)
    child = parent / "新项目 with spaces"
    fields = {"folder_name": child.name, "project_name": name, "directory": str(tmp_path)}
    result = use(cards_context, parent_card, "新建目录并创建项目", **fields)
    assert result["header"]["title"]["content"] == "项目已创建"
    assert child.is_dir() and not (tmp_path / child.name).exists()
    assert [b["text"]["content"] for b in buttons(result)] == ["新建终端", "返回终端列表"]
    (child / "keep.txt").touch()

    replay = use(cards_context, parent_card, "新建目录并创建项目", folder_name="不应创建")
    assert replay["header"]["title"]["content"] == "项目已创建"
    assert not (parent / "不应创建").exists()
    assert (child / "keep.txt").is_file()
    (project,) = store.list_projects()
    assert project["name"] == (name or child.name)
    assert project["directory"] == str(child.resolve())
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") == str(child)


@pytest.mark.parametrize("folder", ["", "../sibling", "a/b", "a\\b", "C:child", "NUL.txt", "end."])
def test_invalid_new_folder_names_do_not_enqueue(cards_context, tmp_path, monkeypatch, folder):
    store, _, settings, cards, outgoing = cards_context
    content = open_browser(cards_context, monkeypatch, tmp_path)
    before = len(outgoing)
    response = click(
        cards, settings, content, "新建目录并创建项目", fields={"folder_name": folder}
    )
    assert response["toast"]["type"] == "error"
    assert len(outgoing) == before
    assert not store.list_projects()


def test_existing_folder_is_preserved_and_can_be_selected(cards_context, tmp_path, monkeypatch):
    store, _, _, _, _ = cards_context
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "keep.txt").touch()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    failed = use(
        cards_context, content, "新建目录并创建项目", folder_name=existing.name, project_name="项目"
    )
    assert "同名文件或目录已存在" in str(failed)
    assert field(failed, "folder_name")["default_value"] == existing.name
    assert field(failed, "project_name")["default_value"] == "项目"
    assert (existing / "keep.txt").is_file()
    assert not store.list_projects()

    selected = use(cards_context, failed, existing.name)
    created = use(cards_context, selected, "创建项目")
    assert created["header"]["title"]["content"] == "项目已创建"


def test_failed_project_registration_removes_new_empty_folder(cards_context, tmp_path, monkeypatch):
    store, _, _, _, _ = cards_context
    store.db.execute(
        "CREATE TRIGGER fail_directory_memory BEFORE INSERT ON feishu_project_directories "
        "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
    )
    content = open_browser(cards_context, monkeypatch, tmp_path)
    failed = use(cards_context, content, "新建目录并创建项目", folder_name="new")
    assert "项目登记失败" in str(failed)
    assert not (tmp_path / "new").exists()
    assert not store.list_projects()
    assert field(failed, "folder_name")["default_value"] == "new"


def test_directory_paging_parent_and_jump_preserve_name_without_remembering(
    cards_context, tmp_path, monkeypatch
):
    store, _, _, _, _ = cards_context
    for i in range(13):
        (tmp_path / f"folder-{i:02d}").mkdir()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    page = use(cards_context, content, "下一页目录", project_name="保留草稿")
    choices = [
        b["text"]["content"] for b in buttons(page) if b.get("name", "").startswith("project_open_")
    ]
    assert choices == ["folder-10", "folder-11", "folder-12"]
    assert field(page, "project_name")["default_value"] == "保留草稿"
    previous = use(cards_context, page, "上一页目录")
    assert "folder-00" in [b["text"]["content"] for b in buttons(previous)]
    child = use(cards_context, page, "folder-12")
    assert Path(field(child, "directory")["default_value"]) == tmp_path / "folder-12"
    assert field(child, "project_name")["default_value"] == "保留草稿"
    parent = use(cards_context, child, "上级目录")
    assert Path(field(parent, "directory")["default_value"]) == tmp_path
    jumped = use(cards_context, parent, "跳转目录", directory=str(tmp_path / "folder-01"))
    assert Path(field(jumped, "directory")["default_value"]) == tmp_path / "folder-01"
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") is None


def test_drive_selection_uses_host_drives_and_rejects_forged_options(
    cards_context, tmp_path, monkeypatch
):
    from terminal_agent import feishu_projects

    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.setattr(feishu_projects.os, "listdrives", lambda: [str(drive)], raising=False)
    content = open_browser(cards_context, monkeypatch, tmp_path)
    assert field(content, "drive")["options"] == [
        {"text": {"tag": "plain_text", "content": str(drive)}, "value": "0"}
    ]
    _, _, settings, cards, outgoing = cards_context
    before = len(outgoing)
    result = click(cards, settings, content, "打开磁盘", fields={"drive": str(tmp_path)})
    assert result["toast"]["type"] == "error" and len(outgoing) == before
    selected = use(cards_context, content, "打开磁盘", drive="0", project_name="磁盘项目")
    assert Path(field(selected, "directory")["default_value"]) == drive
    assert field(selected, "project_name")["default_value"] == "磁盘项目"


@pytest.mark.parametrize("path_kind", ["missing", "file", "relative"])
def test_bad_paths_keep_draft_and_do_not_create_or_change_default(
    cards_context, tmp_path, monkeypatch, path_kind
):
    store, _, _, _, _ = cards_context
    file = tmp_path / "file.txt"
    file.touch()
    bad = {"missing": str(tmp_path / "missing"), "file": str(file), "relative": "relative/path"}[
        path_kind
    ]
    content = open_browser(cards_context, monkeypatch, tmp_path)
    failed = use(cards_context, content, "跳转目录", directory=bad, project_name="不能丢掉")
    assert failed["header"]["title"]["content"] == "新建项目"
    assert field(failed, "project_name")["default_value"] == "不能丢掉"
    assert not store.list_projects()
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") is None


def test_missing_remembered_directory_falls_back_without_overwriting_memory(
    cards_context, tmp_path, monkeypatch
):
    store, _, _, _, _ = cards_context
    old = tmp_path / "missing-parent" / "old"
    old.mkdir(parents=True)
    store.create_feishu_project(
        "cli_test", "ou_owner", "oc_private", "previous", "旧项目", str(old), str(old)
    )
    old.rmdir()
    old.parent.rmdir()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    assert Path(field(content, "directory")["default_value"]) == tmp_path
    assert "上次使用的上级目录已不可用" in str(content)
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") == str(old)


def test_repeated_flow_creates_once_and_does_not_overwrite_last_directory(
    cards_context, tmp_path, monkeypatch
):
    store, _, _, _, _ = cards_context
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    first_card = use(cards_context, content, "one")
    second_card = use(cards_context, content, "two")
    first = use(cards_context, first_card, "创建项目", project_name="第一次")
    second = use(cards_context, second_card, "创建项目", project_name="篡改")
    assert "第一次" in str(first) and "第一次" in str(second)
    assert len(store.list_projects()) == 1
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") == str(one)
    # Durable submission IDs also work from a newly opened Store after a service restart.
    flow = store._rows("SELECT submission FROM feishu_project_creations")[0]["submission"]
    other = Store(tmp_path / "cards.db")
    try:
        previous = other.create_feishu_project(
            "cli_test", "ou_owner", "oc_private", flow, "不会修改", str(two), str(two)
        )
        assert previous["name"] == "第一次"
    finally:
        other.close()


def test_duplicate_directory_keeps_browser_and_does_not_update_memory(
    cards_context, tmp_path, monkeypatch
):
    store, _, _, _, _ = cards_context
    existing = tmp_path / "existing"
    existing.mkdir()
    store.create_project("已有项目", str(existing.resolve()), str(existing.resolve()).lower())
    content = open_browser(cards_context, monkeypatch, tmp_path)
    selected = use(cards_context, content, "existing")
    failed = use(cards_context, selected, "创建项目", project_name="重复")
    assert "该目录已配置项目" in str(failed)
    assert field(failed, "project_name")["default_value"] == "重复"
    assert len(store.list_projects()) == 1
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") is None


@pytest.mark.parametrize("change", ["cancel", "revoke", "expire", "queue_expire"])
@pytest.mark.parametrize("create_folder", [False, True])
def test_cancel_revocation_and_expiry_stop_queued_creation(
    cards_context, tmp_path, monkeypatch, change, create_folder
):
    store, _, settings, cards, outgoing = cards_context
    content = open_browser(cards_context, monkeypatch, tmp_path)
    label = "新建目录并创建项目" if create_folder else "创建项目"
    fields = {"folder_name": "cancelled"} if create_folder else {"directory": str(tmp_path)}
    assert click(cards, settings, content, label, fields=fields)["toast"]["type"] == "success"
    queued = outgoing[-1][2]
    if change == "cancel":
        result = click(cards, settings, content, "取消新建项目")
        assert result["toast"]["type"] == "success"
        assert click(cards, settings, content, "创建项目")["toast"]["type"] == "error"
    elif change == "revoke":
        store.revoke_feishu_bindings(settings.app_id)
    elif change == "expire":
        store.db.execute("UPDATE feishu_card_contexts SET expires=0")
    else:
        queued["queued_at"] -= 121
    assert delivered(cards_context, queued) == []
    assert not (tmp_path / "cancelled").exists()
    assert not store.list_projects()
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") is None


def test_revoked_while_reading_directory_cannot_commit_project(
    cards_context, tmp_path, monkeypatch
):
    from terminal_agent import feishu_projects

    store, _, settings, cards, outgoing = cards_context
    content = open_browser(cards_context, monkeypatch, tmp_path)
    click(cards, settings, content, "创建项目", fields={"directory": str(tmp_path)})
    original = feishu_projects.normalize_directory

    def revoke_after_read(value):
        result = original(value)
        store.revoke_feishu_bindings(settings.app_id)
        return result

    monkeypatch.setattr(feishu_projects, "normalize_directory", revoke_after_read)
    assert delivered(cards_context, outgoing[-1][2]) == []
    assert not store.list_projects()


def test_callback_never_reads_filesystem_and_checks_bound_user(cards_context, monkeypatch):
    from terminal_agent import feishu_projects

    _, _, settings, cards, outgoing = cards_context
    content = panel(cards, settings, outgoing)
    monkeypatch.setattr(
        feishu_projects,
        "normalize_directory",
        lambda *args: pytest.fail("filesystem access in callback"),
    )
    monkeypatch.setattr(
        feishu_projects.os, "scandir", lambda *args: pytest.fail("filesystem access in callback")
    )
    assert click(cards, settings, content, "新建项目", user="ou_other")["toast"]["type"] == "error"
    assert click(cards, settings, content, "新建项目")["toast"]["type"] == "success"


def test_unreadable_directory_returns_usable_browser(cards_context, tmp_path, monkeypatch):
    from terminal_agent import feishu_projects

    blocked = tmp_path / "blocked"
    blocked.mkdir()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    original = feishu_projects.os.scandir

    def scandir(value):
        if Path(value) == blocked:
            raise PermissionError("blocked")
        return original(value)

    monkeypatch.setattr(feishu_projects.os, "scandir", scandir)
    failed = use(cards_context, content, "跳转目录", directory=str(blocked), project_name="保留")
    assert field(failed, "project_name")["default_value"] == "保留"
    assert "目录无法读取" in str(failed)
    assert Path(field(failed, "directory")["default_value"]) == tmp_path


def test_creation_and_memory_roll_back_together(cards_context, tmp_path):
    import sqlite3

    store, _, _, _, _ = cards_context
    store.db.execute(
        "CREATE TRIGGER fail_directory_memory BEFORE INSERT ON feishu_project_directories "
        "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="simulated write failure"):
        store.create_feishu_project(
            "cli_test", "ou_owner", "oc_private", "atomic", "回滚", str(tmp_path), str(tmp_path)
        )
    assert not store.list_projects()
    assert store._rows("SELECT * FROM feishu_project_creations") == []
    assert store.last_feishu_project_directory("cli_test", "ou_owner", "oc_private") is None


def test_deleted_project_submission_cannot_recreate_or_cross_conversations(cards_context, tmp_path):
    store, _, _, _, _ = cards_context
    project = store.create_feishu_project(
        "cli_test", "ou_owner", "oc_private", "old-request", "一次", str(tmp_path), str(tmp_path)
    )
    with pytest.raises(Conflict, match="其他会话"):
        store.create_feishu_project(
            "cli_test", "ou_other", "oc_other", "old-request", "其他", str(tmp_path), str(tmp_path)
        )
    store.delete_project(project["project_id"])
    with pytest.raises(Conflict, match="已删除"):
        store.create_feishu_project(
            "cli_test",
            "ou_owner",
            "oc_private",
            "old-request",
            "重建",
            str(tmp_path),
            str(tmp_path),
        )
    assert not store.list_projects()


def test_project_name_validation_and_forged_child_do_not_enqueue(
    cards_context, tmp_path, monkeypatch
):
    _, _, settings, cards, outgoing = cards_context
    (tmp_path / "child").mkdir()
    content = open_browser(cards_context, monkeypatch, tmp_path)
    before = len(outgoing)
    for name in ["name\nnewline", "x" * 101, 123, None]:
        result = click(cards, settings, content, "创建项目", fields={"project_name": name})
        assert result["toast"]["type"] == "error"
    child = next(b for b in buttons(content) if b["text"]["content"] == "child")
    child["name"] = child["name"].rsplit("_", 1)[0] + "_99"
    result = click(cards, settings, content, "child")
    assert result["toast"]["type"] == "error"
    assert len(outgoing) == before


def test_directory_name_default_and_new_project_entry_points(cards_context, tmp_path, monkeypatch):
    _, _, settings, cards, outgoing = cards_context
    listing = panel(cards, settings, outgoing)
    workspace = click(cards, settings, listing, "选择此终端")["card"]["data"]
    terminal_form = click(cards, settings, listing, "新建终端")["card"]["data"]
    for content in (workspace, terminal_form):
        assert "新建项目" in [b["text"]["content"] for b in buttons(content)]
        assert click(cards, settings, content, "新建项目")["toast"]["type"] == "success"
    content = open_browser(cards_context, monkeypatch, tmp_path)
    result = use(cards_context, content, "创建项目", project_name="  ", directory=str(tmp_path))
    assert result["header"]["title"]["content"] == "项目已创建"
    store = cards_context[0]
    assert store.list_projects()[0]["name"] == tmp_path.name


def test_api_reply_worker_routes_directory_browsing_and_project_creation(
    cards_context, tmp_path, monkeypatch
):
    import threading
    import uuid
    from queue import Queue

    from fastapi.testclient import TestClient

    from terminal_agent import api, instance
    from terminal_agent.config import Settings
    from terminal_agent.service import Manager

    from .helpers import FakeWindows

    store, _, feishu, _, _ = cards_context
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "接线项目"
    target.mkdir()
    settings = Settings(api_token="test-local-token", feishu=feishu)
    operations = {}
    ready = threading.Event()
    ingress = []

    def record_worker(operation, interval, stop):
        operations[operation.__name__] = operation
        if operation.__name__ == "flush_notifications":
            ready.set()

    def websocket(handler, lock):
        ingress.append(handler)
        return SimpleNamespace(tick=lambda: None, close=lambda: None)

    monkeypatch.setattr(api, "run_worker", record_worker)
    monkeypatch.setattr(api, "FeishuWebsocket", websocket)
    monkeypatch.setattr(instance, "MUTEX_NAME", "Local\\ProjectWorkerTest." + uuid.uuid4().hex)
    app = api.create_app(settings, store=store, manager=Manager(settings, store, FakeWindows()))
    replies, sent = [], []
    delivered = Queue()

    def reply(message, content):
        replies.append(content)
        delivered.put("reply")

    def send_card(chat, content, **kwargs):
        sent.append(content)
        delivered.put("card")

    monkeypatch.setattr(
        app.state.notifier, "reply", reply
    )
    monkeypatch.setattr(
        app.state.notifier, "send_card", send_card
    )
    with TestClient(app):
        assert ready.wait(3)
        cards = ingress[0].chat.cards
        cards.open(settings.feishu, "ou_owner", "oc_private", "om_open")
        operations["flush_notifications"]()
        assert delivered.get(timeout=3) == "reply"
        listing = replies[-1]["card"]
        assert click(cards, settings.feishu, listing, "新建项目")["toast"]["type"] == "success"
        operations["flush_notifications"]()
        assert delivered.get(timeout=3) == "card"
        assert field(sent[-1], "directory")["default_value"] == str(tmp_path)
        assert click(cards, settings.feishu, sent[-1], target.name)["toast"]["type"] == "success"
        operations["flush_notifications"]()
        assert delivered.get(timeout=3) == "card"
        assert field(sent[-1], "directory")["default_value"] == str(target)
        result = click(
            cards,
            settings.feishu,
            sent[-1],
            "新建目录并创建项目",
            fields={"folder_name": "worker-project", "project_name": "后台接线"},
        )
        assert result["toast"]["type"] == "success"
        operations["flush_notifications"]()
        assert delivered.get(timeout=3) == "card"
        assert sent[-1]["header"]["title"]["content"] == "项目已创建"
        assert store.list_projects()[0]["name"] == "后台接线"
        assert store.list_projects()[0]["directory"] == str(target / "worker-project")
        assert (target / "worker-project").is_dir()


def test_directory_input_respects_feishu_card_limit(cards_context, tmp_path, monkeypatch):
    content = open_browser(cards_context, monkeypatch, tmp_path)
    assert field(content, "directory")["max_length"] <= 1000
    _, _, settings, cards, outgoing = cards_context
    before = len(outgoing)
    response = click(cards, settings, content, "跳转目录", fields={"directory": "C:/" + "x" * 1000})
    assert response["toast"]["type"] == "error"
    assert len(outgoing) == before
