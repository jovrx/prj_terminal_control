import copy
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import FeishuSettings, Settings, ShortcutCatalogs
from terminal_agent.feishu_settings import public_feishu
from terminal_agent.models import Agent, Observation, RawWindow, ScreenState

from .test_command_shortcuts import native_workspace, workspace
from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context
from .test_feishu_settings import AUTH, save
from .test_feishu_settings import configured_app as configured_app


def catalogs():
    return {
        agent: {category: [] for category in ("native", "tasks", "git")}
        for agent in ("codex", "claude")
    }


def test_legacy_settings_expose_every_editable_default_and_custom_task():
    settings = FeishuSettings(quick_tasks=[{"label": "自定义", "instruction": "自定义任务"}])
    effective = public_feishu(settings)["shortcut_catalogs"]
    for agent in ("codex", "claude"):
        assert set(effective[agent]) == {"native", "tasks", "git", "favorites", "category_order"}
        assert effective[agent]["category_order"] == ["favorites", "native", "tasks", "git"]
        assert any(item["label"] == "自定义" and item["instruction"] == "自定义任务"
                   and item["id"] for item in effective[agent]["tasks"])
        assert any(item["instruction"] == "/clear" for item in effective[agent]["native"])
        assert len(effective[agent]["git"]) == 4
    assert any(i["instruction"] == "/review" for i in effective["codex"]["native"])
    assert all(i["instruction"] != "/review" for i in effective["claude"]["native"])


def test_complete_shortcut_config_saves_restarts_and_preserves_empty_groups(configured_app):
    client, _, manager = configured_app
    configured = catalogs()
    configured["codex"]["native"] = [
        {"label": "自定义压缩名称", "instruction": "/compact 保留错误"}
    ]
    configured["codex"]["git"] = [{"label": "检查分支", "instruction": "请检查当前分支"}]
    configured["claude"]["tasks"] = [{"label": "仅测后端", "instruction": "只运行后端测试"}]
    result = save(client, {"shortcut_catalogs": configured})
    assert result.status_code == 200, result.text
    configured = ShortcutCatalogs.model_validate(configured).model_dump()
    assert result.json()["feishu"]["shortcut_catalogs"] == configured
    settings = Settings(
        database_path=manager.settings.database_path, api_token="settings-test-token"
    )
    with TestClient(create_app(settings, background=False)) as restarted:
        assert (
            restarted.get("/api/settings", headers=AUTH).json()["feishu"]["shortcut_catalogs"]
            == configured
        )


@pytest.mark.parametrize(
    "invalid",
    ["missing_agent", "missing_group", "unknown_group", "too_many", "empty_name", "too_long"],
)
def test_invalid_complete_catalog_does_not_replace_saved_configuration(configured_app, invalid):
    client, _, _ = configured_app
    good = catalogs()
    assert save(client, {"shortcut_catalogs": good}).status_code == 200
    saved = client.get("/api/settings", headers=AUTH).json()["feishu"]["shortcut_catalogs"]
    assert saved == ShortcutCatalogs.model_validate(good).model_dump()
    bad = copy.deepcopy(good)
    if invalid == "missing_agent":
        del bad["claude"]
    elif invalid == "missing_group":
        del bad["codex"]["git"]
    elif invalid == "unknown_group":
        bad["codex"]["other"] = []
    else:
        item = {"label": "有效名称", "instruction": "/status"}
        if invalid == "empty_name":
            item["label"] = " "
        if invalid == "too_long":
            item["instruction"] = "a" * 1001
        bad["codex"]["native"] = [item] * (13 if invalid == "too_many" else 1)
    assert save(client, {"shortcut_catalogs": bad}).status_code == 422
    assert client.get("/api/settings", headers=AUTH).json()["feishu"]["shortcut_catalogs"] == saved


def test_edited_shortcuts_use_names_and_content_and_pin_existing_card(cards_context):
    store, _, settings, cards, _ = cards_context
    values = catalogs()
    values["codex"]["native"] = [
        {"label": "压缩并保留排查记录", "instruction": "/compact 保留错误信息"}
    ]
    settings.shortcut_catalogs = ShortcutCatalogs.model_validate(values)
    old = native_workspace(cards_context)
    values["codex"]["native"][0]["instruction"] = "/status"
    settings.shortcut_catalogs = ShortcutCatalogs.model_validate(values)
    # Re-rendering the same workspace also preserves its pinned shortcuts.
    selected = click(cards, settings, old, "查看状态")["card"]["data"]
    assert not store.list_tasks()
    result = click(
        cards, settings, selected, "压缩并保留排查记录",
        form="/compact 用户草稿", event_id="edited-send",
    )
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "/compact 保留错误信息"


def test_more_shortcuts_use_short_option_ids_and_renamed_reset_still_confirms(cards_context):
    store, target, settings, cards, _ = cards_context
    values = catalogs()
    values["codex"]["native"] = [
        {"label": f"命令{i}", "instruction": "/compact " + str(i) * 500} for i in range(5)
    ]
    values["codex"]["git"] = [{"label": "重新开始", "instruction": "/new"}]
    settings.shortcut_catalogs = ShortcutCatalogs.model_validate(values)
    content = click(cards, settings, workspace(cards_context), "更多命令")["card"]["data"]
    content = click(cards, settings, content, "原生命令")["card"]["data"]
    form = next(e for e in content["body"]["elements"] if e["tag"] == "form")
    select = next(
        e
        for r in form["elements"]
        if r.get("tag") == "column_set"
        for c in r["columns"]
        for e in c["elements"]
        if e.get("name") == "more_command"
    )
    assert select["options"][0]["value"] == "4"
    result = click(cards, settings, content, "发送所选内容", fields={"more_command": "4"})
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == values["codex"]["native"][4]["instruction"]
    store.force_release(store.list_tasks()[0]["task_id"], target, "test fixture")
    fresh = click(cards, settings, workspace(cards_context), "更多命令")["card"]["data"]
    selected = click(cards, settings, fresh, "Git", fields={"shortcut_category": "git"})["card"][
        "data"
    ]
    confirmation = click(
        cards, settings, selected, "重新开始", event_id="renamed-reset"
    )["card"]["data"]
    assert "确认清空当前会话" in json.dumps(confirmation, ensure_ascii=False)
    assert len(store.list_tasks()) == 1


def test_old_literal_more_command_cards_still_work(cards_context):
    store, _, settings, cards, _ = cards_context
    content = native_workspace(cards_context)
    control = next(b for b in buttons(content) if b["text"]["content"] == "发送所选内容")
    control["text"]["content"] = "填入所选内容"
    token = control["name"].split("_")[1]
    context = store.feishu_card(token, cards.clock())
    del context["shortcut_options"]
    store.db.execute(
        "UPDATE feishu_card_contexts SET payload=? WHERE token=?", (json.dumps(context), token)
    )
    result = click(cards, settings, content, "填入所选内容", fields={"more_command": "/model"})
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["instruction"] == "/model"


def assign_project(store, terminal_id, name="服务项目"):
    project = store.create_project(name, "D:\\work\\service", "d:\\work\\service")
    store.assign_project(terminal_id, project["project_id"])
    return project


def test_project_visible_in_listing_workspace_result_recent_and_after_rename(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project = assign_project(store, target)
    listing = panel(cards, settings, outgoing)
    selected = click(cards, settings, listing, "选择此终端")["card"]["data"]
    for content in (listing, selected):
        text = json.dumps(content, ensure_ascii=False)
        assert "服务项目" in text and "项目目录" in text and "D:\\\\work\\\\service" in text
    result = click(cards, settings, selected, "发送任务", form="检查项目", event_id="project-task")[
        "card"
    ]["data"]
    recent = cards._recent(settings, "ou_owner", "oc_private")
    assert all("服务项目" in json.dumps(c, ensure_ascii=False) for c in (result, recent))
    store.update_project(project["project_id"], {"name": "改名后的项目"})
    refreshed = click(cards, settings, result, "刷新状态")["card"]["data"]
    assert "改名后的项目" in json.dumps(refreshed, ensure_ascii=False)


def test_unassigned_project_is_explicit_and_grouped_paging_keeps_targets(cards_context):
    store, target, settings, cards, outgoing = cards_context
    assert "未分组" in json.dumps(workspace(cards_context), ensure_ascii=False)
    windows = [RawWindow(10 + i, 20 + i, "WindowsTerminal.exe", 1, f"终端{i}") for i in range(6)]
    rows = store.sync_windows(windows)
    project = assign_project(store, target)
    for i, terminal in enumerate(rows):
        store.observation(
            terminal["terminal_id"], Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready")
        )
        if i % 2 == 0:
            store.assign_project(terminal["terminal_id"], project["project_id"])
    first = panel(cards, settings, outgoing)
    second = click(cards, settings, first, "下一页")["card"]["data"]
    for content in (first, second):
        for b in [b for b in buttons(content) if b["text"]["content"] == "选择此终端"]:
            value = b["behaviors"][0]["value"]
            context = store.feishu_card(value["token"], cards.clock())
            assert value["terminal_id"] in context["targets"]
    assert len([b for b in buttons(second) if b["text"]["content"] == "选择此终端"]) == 2
    session = cards.chat.conversations[(settings.app_id, "ou_owner", "oc_private")]
    grouped = [store.get_terminal(t)["project_id"] for t in session.targets]
    assert grouped == [project["project_id"]] * 3 + [None] * 3


def test_project_context_in_both_screenshot_cards_and_clear_confirmation(cards_context):
    from terminal_agent.scrollshot import CaptureResult

    store, target, settings, cards, outgoing = cards_context
    assign_project(store, target)
    content = workspace(cards_context)
    confirmation = click(cards, settings, content, "发送任务", form="/clear")["card"]["data"]
    assert "服务项目" in json.dumps(confirmation, ensure_ascii=False)
    sent = []
    notifier = SimpleNamespace(
        upload_image=lambda _: "image-test",
        send_card=lambda chat, card, **kw: sent.append(card),
        send_text=lambda *a, **kw: pytest.fail("unexpected screenshot failure"),
    )
    click(cards, settings, content, "查看截图", event_id="project-single")
    cards.deliver_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(
            history_screenshot=lambda *a, **kw: CaptureResult(
                b"image", 1, {"signature": "fixture", "offset_rows": 0}
            )
        ),
    )
    click(cards, settings, sent[-1], "再往上查3页截图", event_id="project-history")
    cards.deliver_history_screenshot(
        settings,
        outgoing[-1][2],
        notifier,
        SimpleNamespace(history_screenshot=lambda *a, **kw: CaptureResult(b"image", 3)),
    )
    assert len(sent) == 2
    assert all("服务项目" in json.dumps(card, ensure_ascii=False) for card in sent)
