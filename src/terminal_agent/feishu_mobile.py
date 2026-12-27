"""Private Feishu workbench. Resolve visibility again on every callback."""

from .storage import Conflict
from .workbench import plans

TEMPLATE = "需求：\n范围与限制：\n验收标准：\n测试要求："


def _visible(cards, key):
    store = cards.store
    project = store.feishu_project(key[0])
    fixed = store.feishu_terminal(key[0])
    terminals = {
        t["terminal_id"]: t
        for t in store.list_terminals()
        if t["visible"]
        and (not project or t["project_id"] == project["project_id"])
        and (not fixed or (t["terminal_id"], t["agent"]) == (fixed["terminal_id"], fixed["agent"]))
    }
    local = [
        r
        for r in plans(store, key)
        if (not project or r["project_id"] == project["project_id"])
        and (not fixed or (r["terminal_id"], r["agent"]) == (fixed["terminal_id"], fixed["agent"]))
    ]
    approvals = store._rows(
        """
        SELECT t.task_id,t.terminal_id,t.agent FROM tasks t WHERE t.reserved=1
        AND t.status='WAITING_APPROVAL' AND t.task_id IN (
            SELECT task_id FROM feishu_task_routes WHERE app_id=? AND user_id=? AND chat_id=?
            UNION SELECT s.task_id FROM autonomous_steps s JOIN feishu_autonomous_routes f
            USING(run_id) WHERE f.app_id=? AND f.user_id=? AND f.chat_id=?
        )
    """,
        (*key, *key),
    )
    pending = {
        a["terminal_id"]
        for a in approvals
        if a["terminal_id"] in terminals
        and terminals[a["terminal_id"]]["current_task_id"] == a["task_id"]
    }
    fleet = cards.chat.fleet
    remote = []
    remote_pending = []
    if fleet and fleet.private_enabled and not (fixed or project or fleet.group(key)):
        remote = store._rows(
            """
            SELECT r.run_id,r.project_name,r.terminal_name,r.machine_name,r.agent,r.status,
                   COUNT(s.step_no) AS total,COALESCE(SUM(s.status='COMPLETED'),0) AS done
            FROM fleet_autonomous_runs r LEFT JOIN fleet_autonomous_steps s
                ON r.run_id=s.run_id AND s.step_no>=0
            WHERE r.app_id=? AND r.user_id=? AND r.chat_id=?
                  AND r.status NOT IN ('CANCELLED','COMPLETED')
            GROUP BY r.run_id ORDER BY r.updated_at DESC
        """,
            key,
        )
        remote_pending = store._rows(
            """
            SELECT task_id,project_name,terminal_name,machine_name FROM fleet_tasks
            WHERE app_id=? AND user_id=? AND chat_id=? AND group_scoped=0 AND finished=0
            AND status='WAITING_APPROVAL'
        """,
            key,
        )
    return terminals, local, pending, remote, remote_pending


def _running(local, remote):
    return {
        "local": sorted(r["run_id"] for r in local if r["status"] == "RUNNING"),
        "remote": sorted(r["run_id"] for r in remote if r["status"] in {"RUNNING", "PLANNING"}),
    }


def board(cards, settings, user, chat, page=0):
    from .feishu_cards import button, card, row, text_block

    key = (settings.app_id, user, chat)
    terminals, local, pending, remote, waiting = _visible(cards, key)
    targets = _running(local, remote)
    count = sum(map(len, targets.values()))
    token = cards._context(settings, user, chat, kind="mobile", targets_snapshot=targets)
    controls = [
        text_block(f"本私聊 · 待审批 {len(pending) + len(waiting)} · 运行中计划 {count}"),
        row(button("选择终端", token, "console"), button("最近任务", token, "tasks")),
    ]
    if count:
        controls.append(row(button("暂停全部计划", token, "mobile_pause")))
    lines = []
    for task in waiting:
        lines.append(
            (
                f"待审批 · {task['machine_name']} · {task['project_name']} · "
                f"{task['terminal_name']}",
                None,
            )
        )
    for tid, t in sorted(terminals.items(), key=lambda pair: pair[0] not in pending):
        name = cards._terminal_name(t)
        label = "待审批" if tid in pending else t["agent"]
        text = f"{label} · {cards.store.machine_name} · {cards._project_name(t)} · {name}"
        lines.append((text, t))
    for run in local + remote:
        name = (
            run["terminal_name"]
            if "terminal_name" in run
            else cards._terminal_name(cards.store.get_terminal(run["terminal_id"]))
        )
        state = cards.autonomous._status_label(run["status"])
        lines.append(
            (
                f"{run['project_name']} · {run.get('machine_name', cards.store.machine_name)} · "
                f"{name} · {run['agent']}\n{state} · {run['done']}/{run['total']} 版",
                None,
            )
        )
    page = min(max(0, page), max(0, (len(lines) - 1) // 6))
    for text, target in lines[page * 6 : page * 6 + 6]:
        controls.append(text_block(text))
        if target:
            ref = cards._context(
                settings,
                user,
                chat,
                kind="mobile_target",
                terminal_id=target["terminal_id"],
                agent=target["agent"],
                project_id=target["project_id"],
            )
            controls.append(
                row(
                    button("定位终端", ref, "mobile_open"),
                    button("需求模板", ref, "mobile_template"),
                )
            )
    nav = [button("刷新看板", token, "mobile_board", page=page)]
    if page:
        nav.insert(0, button("上一页", token, "mobile_board", page=page - 1))
    if (page + 1) * 6 < len(lines):
        nav.append(button("下一页", token, "mobile_board", page=page + 1))
    controls.extend(
        [
            row(*nav),
            text_block("常用指令：终端、工作台、待审批、多机项目、多机自动开发", muted=True),
        ]
    )
    return card("研发工作台", controls)


def handle(cards, settings, context, token, operation, value):
    from .feishu_cards import button, card, response, row, text_block

    user, chat = context["user_id"], context["chat_id"]
    key = (settings.app_id, user, chat)
    kind = context["kind"]
    if operation == "mobile_board" and kind in {"mobile", "list", "mobile_confirmation"}:
        page = value.get("page", 0)
        if type(page) is not int:
            raise ValueError("Invalid page")
        return response("已刷新", board(cards, settings, user, chat, page))
    if kind == "mobile_target" and operation in {"mobile_open", "mobile_template"}:
        target = cards._target(context["terminal_id"], context["agent"])
        if (
            not cards._matches_fixed(settings, context)
            or target["project_id"] != context["project_id"]
        ):
            raise Conflict("目标已变化，请刷新看板。")
        draft = TEMPLATE if operation == "mobile_template" else ""
        return response("已定位终端", cards._workspace(settings, user, chat, target, default=draft))
    if (operation, kind) not in {
        ("mobile_pause", "mobile"),
        ("mobile_confirm", "mobile_confirmation"),
    }:
        raise Conflict("请重新打开工作台。")
    with cards.autonomous.manager.lock, cards.store.transaction():
        if not cards.store.feishu_bound(*key) or not cards.store.feishu_card(token, cards.clock()):
            raise Conflict("授权或确认已失效。")
        _, local, _, remote, _ = _visible(cards, key)
        targets = _running(local, remote)
        count = sum(map(len, targets.values()))
        if not count or targets != context["targets_snapshot"]:
            raise Conflict("可管理计划已变化，请刷新后重试。")
        if operation == "mobile_pause":
            confirm = cards._context(
                settings, user, chat, kind="mobile_confirmation", targets_snapshot=targets
            )
            return response(
                "请确认范围",
                card(
                    "暂停全部计划",
                    [
                        text_block(
                            f"仅暂停本私聊的 {count} 个运行中计划的后续派发，不终止当前任务。"
                        ),
                        row(
                            button("确认暂停", confirm, "mobile_confirm"),
                            button("返回", confirm, "mobile_board"),
                        ),
                    ],
                    "orange",
                ),
            )
        cards.store.db.execute("DELETE FROM feishu_card_contexts WHERE token=?", (token,))
        for run_id in targets["local"]:
            cards.manager.autonomous.pause(run_id)
        for run_id in targets["remote"]:
            cards.chat.fleet.gateway.autonomous.control(key, run_id, "pause")
    return response(f"已暂停 {count} 个计划", board(cards, settings, user, chat))
