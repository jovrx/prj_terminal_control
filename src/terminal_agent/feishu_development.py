"""Feishu controls for managed development; Git work runs in the reply worker."""

import hashlib
import os
from urllib.parse import urlencode, urlsplit, urlunsplit

import psutil

from .command_catalog import DEVELOPMENT_RESET_COMMAND
from .development import Development
from .development_history import MERGE_ACTIONS, record, stop_queued
from .models import STOPPED
from .storage import Conflict, NotFound

LABELS = {
    "pending": "待准备",
    "preparing": "准备中",
    "ready": "待确认",
    "conflict": "合并冲突",
    "failed": "准备失败",
    "merged": "已合入",
}


def progress_link(settings, project_id, entry_id):
    from .feishu_cards import plain

    host = settings.host if settings.host not in {"0.0.0.0", "::"} else "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    base = urlsplit(str(settings.console_url or f"http://{host}:{settings.port}/"))
    query = urlencode({"mergeProject": project_id, "merge": entry_id})
    url = urlunsplit((base.scheme, base.netloc, base.path or "/", query, "terminals"))
    return {
        "tag": "button",
        "text": plain("查看合并进度"),
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


class DevelopmentControls:
    def __init__(self, cards):
        self.cards, self.store = cards, cards.store
        self.development = Development(self.store)

    def entry(self, terminal_id, token):
        from .feishu_cards import button, row

        if self.development.for_terminal(terminal_id):
            return row(button("开发与合并", token, "development"))
        return None

    def _authorized(self, settings, context):
        try:
            return self._authorization_matches(settings, context)
        except NotFound:
            return False

    def _authorization_matches(self, settings, context):
        bound = self.store.feishu_project(settings.app_id)
        fixed = self.store.feishu_terminal(settings.app_id)
        workspace = self.development.workspace(context["workspace_id"])
        linked = self.development.for_terminal(context["terminal_id"])
        terminal = self.store.get_terminal(context["terminal_id"])
        project = self.store.get_project(workspace["project_id"])
        return (
            context["app_id"] == settings.app_id
            and self.cards._bound(settings, context["user_id"], context["chat_id"])
            and context.get("bound_project") == bound
            and context.get("fixed_terminal") == fixed
            and (not bound or bound["project_id"] == workspace["project_id"])
            and terminal.get("project_id") == workspace["project_id"]
            and (
                not workspace["project_directory"]
                or project["directory"] == workspace["project_directory"]
            )
            and (not fixed or fixed["terminal_id"] == context["terminal_id"])
            and linked
            and linked["workspace_id"] == workspace["workspace_id"]
        )

    def panel(self, settings, user, chat, terminal_id, notice="", page=0):
        from .feishu_cards import button, card, collapsed, form_button, plain, row, text_block

        w = self.development.for_terminal(terminal_id)
        if not w:
            raise Conflict("此终端没有系统管理的开发工作区。")
        name = self.cards._terminal_name(self.store.get_terminal(terminal_id))
        default_title = self._default_title(w, name, settings.app_id, user, chat)
        token = self.cards._context(
            settings,
            user,
            chat,
            kind="development",
            terminal_id=terminal_id,
            workspace_id=w["workspace_id"],
            branch=w["branch"],
            default_title=default_title,
            fixed_terminal=self.store.feishu_terminal(settings.app_id),
        )
        if not self._authorized(settings, self.store.feishu_card(token, self.cards.clock())):
            raise Conflict("项目或固定终端已变化，请重新打开终端列表。")
        elements = [text_block(notice)] if notice else []
        elements.extend(
            [
                text_block(f"终端：{name}"),
                text_block(f"合入目标 · {w['target']}", muted=True),
                {
                    "tag": "form",
                    "name": "development_form",
                    "elements": [
                        {
                            "tag": "input",
                            "name": "development_title",
                            "max_length": 200,
                            "required": False,
                            "label": plain("需求名称（选填）"),
                            "default_value": default_title,
                        },
                        row(
                            form_button("提交并申请合并", token, "development_submit"),
                            form_button("开始新需求", token, "development_next"),
                        ),
                    ],
                },
            ]
        )
        if w["reset_required"]:
            reset_tasks = self.store._rows(
                "SELECT status FROM tasks WHERE terminal_id=? AND reserved=1 "
                "AND trim(instruction)=?",
                (terminal_id, DEVELOPMENT_RESET_COMMAND),
            )
            if reset_tasks and reset_tasks[0]["status"] not in STOPPED:
                elements.append(text_block("正在重建新会话，请稍候。"))
            else:
                elements.append(row(button("重建新会话", token, "development_reset")))
        requests = self.development.requests(w["workspace_id"])
        requests.sort(key=lambda r: r["status"] == "merged")
        pages = max(1, (len(requests) + 4) // 5)
        page = min(page, pages - 1)
        if requests:
            heading = f"合并申请 · {page + 1}/{pages} 页" if pages > 1 else "合并申请"
            elements.append(text_block(heading))
        for r in requests[page * 5 : (page + 1) * 5]:
            elements.extend(self._merge_request(settings, user, chat, terminal_id, w, r))
        navigation = []
        if page:
            navigation.append(button("上一页", token, "development_page", page=page - 1))
        if page + 1 < pages:
            navigation.append(button("下一页", token, "development_page", page=page + 1))
        if navigation:
            elements.append(row(*navigation))
        elements.append(
            collapsed(
                "工作区详情",
                [
                    text_block(f"工作区：{w['path']}\n当前分支：{w['branch']}"),
                    text_block(
                        "提交包含工作区所有未忽略的改动。新需求从最新本地主分支开始。"
                        "如有依赖，等依赖的需求合入后再开始。\n"
                        "主分支更新后，可在申请详情里重新准备合并。"
                        "主目录未提交的改动会自动备份，合入后恢复。\n"
                        "默认检查 Git 差异中的空白错误。"
                        "可配置 development_check_commands 运行测试。"
                    ),
                ],
            )
        )
        elements.append(
            row(button("刷新", token, "development"), button("返回终端列表", token, "list"))
        )
        return card("开发与合并", elements)

    def _default_title(self, workspace, terminal_name, app_id, user_id, chat_id):
        if workspace["title"]:
            return workspace["title"]
        tasks = self.store._rows(
            "SELECT t.pool_title,t.instruction FROM tasks t "
            "JOIN feishu_task_routes r ON r.task_id=t.task_id "
            "WHERE t.development_workspace=? AND t.development_branch=? AND t.input_kind='task' "
            "AND r.app_id=? AND r.user_id=? AND r.chat_id=? "
            "ORDER BY t.created_at,t.rowid LIMIT 1",
            (workspace["workspace_id"], workspace["branch"], app_id, user_id, chat_id),
        )
        if tasks:
            task = tasks[0]
            first_line = (task["pool_title"] or task["instruction"]).strip().partition("\n")[0]
            title = "".join(c if ord(c) >= 32 else " " for c in first_line).strip()
            if title:
                return title if len(title) <= 60 else title[:59] + "…"
        name = "".join(c if ord(c) >= 32 else " " for c in terminal_name).strip()
        return f"{name[:100]} · 需求 {workspace['generation']}"

    def _merge_request(self, settings, user, chat, terminal_id, w, request):
        from .feishu_cards import button, collapsed, row, text_block

        status = request["status"]
        path = request["integration_path"]
        details = [text_block(f"分支：{request['branch']}\n提交：{request['source_sha'][:12]}")]
        if path:
            details.append(text_block(f"集成目录：{path}"))
        if request["detail"]:
            details.append(text_block("检查与操作记录\n" + request["detail"][-2400:]))

        actions = []
        primary = None
        if status != "merged":
            action_token = self.cards._context(
                settings,
                user,
                chat,
                kind="development",
                terminal_id=terminal_id,
                workspace_id=w["workspace_id"],
                branch=w["branch"],
                request_id=request["request_id"],
                expected_result_sha=request["result_sha"],
                expected_target_sha=request["target_sha"],
                fixed_terminal=self.store.feishu_terminal(settings.app_id),
            )
            if status == "ready":
                actions.append(button("确认合入", action_token, "development_confirm"))
            prepare_label = "准备合并" if status == "pending" else "重新准备合并"
            actions.append(button(prepare_label, action_token, "development_prepare"))
            if path:
                recheck = button("修复后重新检查", action_token, "development_recheck")
                if status == "conflict" or (status == "failed" and request["result_sha"]):
                    actions.insert(0, recheck)
                else:
                    actions.append(recheck)
            if status != "preparing":
                primary = actions.pop(0)
            if actions:
                details.append(row(*actions))

        elements = [collapsed(f"{request['title']} · {LABELS[status]}", details)]
        if status == "conflict" and path:
            elements.append(text_block("展开上方详情查看集成目录，解决冲突并提交后重新检查。"))
        if request.get("stash_state") == "conflict":
            elements.append(text_block("主目录改动恢复失败，备份已保留。请展开详情处理。"))
        if primary:
            elements.append(row(primary | {"type": "primary"}))
        return elements

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import response

        if operation == "development":
            return response(
                "开发状态已刷新",
                self.panel(
                    settings, context["user_id"], context["chat_id"], context["terminal_id"]
                ),
            )
        if operation == "development_page":
            if context["kind"] != "development" or not self._authorized(settings, context):
                raise Conflict("开发卡片已过期，请重新打开。")
            page = event["action"]["value"].get("page")
            if type(page) is not int or page < 0:
                raise ValueError("invalid development page")
            return response(
                "合并申请已翻页",
                self.panel(
                    settings,
                    context["user_id"],
                    context["chat_id"],
                    context["terminal_id"],
                    page=page,
                ),
            )
        if not operation or not operation.startswith("development_"):
            return None
        action = operation.removeprefix("development_")
        if context["kind"] != "development" or action not in {
            "submit",
            "next",
            "prepare",
            "confirm",
            "recheck",
            "reset",
        }:
            raise ValueError("invalid development action")
        if not self._authorized(settings, context):
            raise Conflict("项目、固定终端或授权已变化，请重新打开卡片。")
        if action in {"prepare", "confirm", "recheck"} and not context.get("request_id"):
            raise ValueError("missing merge request")
        fields = event["action"].get("form_value") or {}
        title = fields.get("development_title", "").strip()
        if len(title) > 200 or any(ord(c) < 32 for c in title):
            raise ValueError("需求名称最多 200 字，不能含控制字符")
        default_title = context.get("default_title", "")
        if action == "submit" and not title:
            title = default_title
        elif action == "next" and title == default_title:
            title = ""
        operation_id = hashlib.sha256(f"{token}:{action}".encode()).hexdigest()[:32]
        queued = self.cards._context(
            settings,
            context["user_id"],
            context["chat_id"],
            kind="development_request",
            workspace_id=context["workspace_id"],
            terminal_id=context["terminal_id"],
            branch=context["branch"],
            fixed_terminal=context.get("fixed_terminal"),
            request_id=context.get("request_id"),
            expected_result_sha=context.get("expected_result_sha"),
            expected_target_sha=context.get("expected_target_sha"),
            operation=action,
            operation_id=operation_id,
            title=title,
            source_token=token,
        )
        payload = {"development_control": queued, "queued_at": self.cards.clock()}
        message_id = event["context"]["open_message_id"]
        if action in MERGE_ACTIONS:
            payload["merge_operation_id"] = operation_id
            with self.store.transaction():
                inserted = self.store.db.execute(
                    "INSERT INTO development_operations(operation_id,workspace_id,action,status,"
                    "owner_pid,owner_created,request_id,branch,title) "
                    "VALUES(?,?,?,'queued',?,?,?,?,?) ON CONFLICT(operation_id) DO NOTHING",
                    (operation_id, context["workspace_id"], action, os.getpid(),
                     psutil.Process().create_time(), context.get("request_id"), context["branch"],
                     title or "并行开发需求"),
                ).rowcount
                if inserted:
                    record(self.store, operation_id, "queued")
                    if self.cards.send(settings, message_id, payload) is False:
                        raise Conflict("飞书配置已变化，请重新打开卡片后重试。")
        else:
            self.cards.send(settings, message_id, payload)
        return response("开发操作已排队，处理后会发送结果。")

    def deliver(self, settings, payload, notifier, manager):
        from .feishu_cards import card, text_block

        token = payload["development_control"]
        progress_id = payload.get("merge_operation_id")
        context = self.store.feishu_card(token, self.cards.clock())
        if not context or context.get("kind") != "development_request":
            stop_queued(self.store, progress_id, "开发操作已过期，请刷新飞书卡片后重试。")
            return

        def guard():
            return (
                0 <= self.cards.clock() - payload["queued_at"] <= 120
                and self.store.feishu_card(token, self.cards.clock())
                and self.store.feishu_card(context["source_token"], self.cards.clock())
                and self._authorized(settings, context)
            )

        try:
            if not guard():
                stop_queued(self.store, progress_id, "开发操作已过期或授权已变化。")
                return
            result = manager.development_action(
                context["workspace_id"],
                context["operation"],
                context["operation_id"],
                expected_branch=context["branch"],
                title=context["title"],
                guard=guard,
                request_id=context.get("request_id"),
                expected_result_sha=context.get("expected_result_sha"),
                expected_target_sha=context.get("expected_target_sha"),
                feishu_origin={key: context[key] for key in ("app_id", "user_id", "chat_id")},
            )
            notice = ""
            if result.get("status"):
                notice = "合并状态：" + LABELS[result["status"]]
            content = self.panel(
                settings, context["user_id"], context["chat_id"], context["terminal_id"], notice
            )
        except (Conflict, NotFound, OSError, ValueError) as exc:
            stop_queued(self.store, progress_id, str(exc))
            content = card("开发操作未完成", [text_block(str(exc))])
        if self._authorized(settings, context):
            if progress_id:
                workspace = self.development.workspace(context["workspace_id"])
                operation = self.store._rows(
                    "SELECT request_id FROM development_operations WHERE operation_id=?",
                    (progress_id,),
                )[0]
                content["body"]["elements"].insert(
                    1, progress_link(
                        manager.settings, workspace["project_id"],
                        operation["request_id"] or progress_id,
                    ),
                )
            notifier.send_card(
                context["chat_id"], content, uuid="development:" + context["operation_id"]
            )
