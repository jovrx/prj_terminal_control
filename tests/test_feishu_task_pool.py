import json

import pytest

from .test_feishu_cards import cards_context as cards_context
from .test_feishu_cards import click, panel


def form_input(content):
    form = next(item for item in content["body"]["elements"] if item["tag"] == "form")
    return next(item for item in form["elements"] if item["tag"] == "input")


def pool_select(content):
    form = next(item for item in content["body"]["elements"] if item["tag"] == "form")
    row = next(
        item
        for item in form["elements"]
        if item["tag"] == "column_set"
        and item["columns"][0]["elements"][0].get("name") == "task_pool"
    )
    return row["columns"][0]["elements"][0]


def test_feishu_pool_filters_fills_editable_body_and_consumes_once(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project = store.create_project("Alpha", "C:/alpha", "c:/alpha")
    other = store.create_project("Beta", "C:/beta", "c:/beta")
    store.assign_project(target, project["project_id"])
    ungrouped = store.create_task_pool("无分组任务", "ungrouped")
    selected = store.create_task_pool("项目任务", "original", project["project_id"])
    store.create_task_pool("不可见任务", "hidden", other["project_id"])
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    options = pool_select(workspace)
    assert [item["value"] for item in options["options"]] == [
        "manual",
        selected["pool_id"],
        ungrouped["pool_id"],
    ]
    assert options["initial_option"] == selected["pool_id"]
    filled = click(
        cards, settings, workspace, "填入任务池", fields={"task_pool": selected["pool_id"]}
    )["card"]["data"]
    assert form_input(filled)["default_value"] == "original"
    filled_menu = click(cards, settings, filled, "更多命令")["card"]["data"]
    switched = click(
        cards, settings, filled_menu, "常用任务",
        form="edited", fields={"shortcut_category": "tasks"},
    )["card"]["data"]
    assert form_input(switched)["default_value"] == "edited"
    result = click(cards, settings, switched, "发送任务", form="edited final", event_id="pool-send")
    assert result["toast"]["type"] == "success"
    task = store.list_tasks()[0]
    assert task["instruction"] == "edited final"
    assert task["pool_id"] == selected["pool_id"]
    assert task["pool_project_name"] == "Alpha"
    assert "项目任务" in json.dumps(result["card"]["data"], ensure_ascii=False)
    assert selected["pool_id"] not in [item["pool_id"] for item in store.list_task_pool()]
    retry = click(cards, settings, filled, "发送任务", form="duplicate", event_id="pool-retry")
    assert retry["toast"]["type"] == "success"
    assert len(store.list_tasks()) == 1
    assert store.db.execute("SELECT COUNT(*) FROM task_pool_history").fetchone()[0] == 1


@pytest.mark.parametrize(
    "invalid", ["consumed", "project_changed", "unauthorized", "expired", "outside"]
)
def test_feishu_rejects_stale_or_unauthorized_pool_selections(cards_context, invalid):
    store, target, settings, cards, outgoing = cards_context
    project = store.create_project("Alpha", "C:/alpha", "c:/alpha")
    store.assign_project(target, project["project_id"])
    selected = store.create_task_pool("项目任务", "original", project["project_id"])
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    if invalid == "consumed":
        store.delete_task_pool(selected["pool_id"])
    elif invalid == "project_changed":
        store.assign_project(target, None)
    elif invalid == "expired":
        # Modern workspace cards persist. Reproduce an expired legacy context.
        store.db.execute("UPDATE feishu_card_contexts SET expires=1")
    result = click(
        cards,
        settings,
        workspace,
        "填入任务池",
        fields={"task_pool": "pool-forged" if invalid == "outside" else selected["pool_id"]},
        user="ou_other" if invalid == "unauthorized" else "ou_owner",
    )
    assert result["toast"]["type"] == "error"
    assert store.list_tasks() == []


def test_feishu_pool_changed_after_fill_rejects_submit_and_keeps_item(cards_context):
    store, target, settings, cards, outgoing = cards_context
    project = store.create_project("Alpha", "C:/alpha", "c:/alpha")
    store.assign_project(target, project["project_id"])
    selected = store.create_task_pool("项目任务", "original", project["project_id"])
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    filled = click(
        cards, settings, workspace, "填入任务池", fields={"task_pool": selected["pool_id"]}
    )["card"]["data"]
    store.assign_project(target, None)
    result = click(cards, settings, filled, "发送任务", form="final")
    assert result["toast"]["type"] == "error"
    assert len(store.list_task_pool()) == 1
    assert not store.list_tasks()


def test_feishu_shortcut_switches_selected_pool_task_back_to_manual(cards_context):
    store, _, settings, cards, outgoing = cards_context
    selected = store.create_task_pool("模板", "original")
    workspace = click(cards, settings, panel(cards, settings, outgoing), "选择此终端")["card"][
        "data"
    ]
    filled = click(
        cards, settings, workspace, "填入任务池", fields={"task_pool": selected["pool_id"]}
    )["card"]["data"]
    filled_menu = click(cards, settings, filled, "更多命令")["card"]["data"]
    category = click(
        cards, settings, filled_menu, "常用任务", fields={"shortcut_category": "tasks"}
    )["card"]["data"]
    result = click(cards, settings, category, "运行测试", form="original")
    assert result["toast"]["type"] == "success"
    assert store.list_tasks()[0]["source"] == "manual"
    assert "测试" in store.list_tasks()[0]["instruction"]
    assert len(store.list_task_pool()) == 1
