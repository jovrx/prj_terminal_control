"""Feishu controls for managed development; Git work runs in the reply worker."""

import hashlib
import os
from datetime import datetime
from urllib.parse import urlencode, urlsplit, urlunsplit

import psutil

from .command_catalog import DEVELOPMENT_RESET_COMMAND
from .development import Development
from .development_history import MERGE_ACTIONS, project_merges, record, stop_queued
from .models import STOPPED
from .storage import Conflict, NotFound

LABELS = {
    "queued": "已排队",
    "submitting": "正在提交需求分支",
    "committed": "正在提交需求分支",
    "pending": "待准备",
    "starting_prepare": "正在试合并",
    "preparing": "正在试合并",
    "integrated": "正在试合并",
    "repairing": "Agent 正在修复冲突",
    "rechecking": "正在运行检查",
    "checking": "正在运行检查",
    "ready": "待确认合入",
    "confirming": "正在确认合入",
    "conflict": "合并冲突",
    "failed": "检查或试合并失败",
    "interrupted": "操作中断",
    "merged": "已合入",
}
RUNNING = {
    "queued", "submitting", "committed", "starting_prepare", "preparing",
    "integrated", "repairing", "rechecking", "checking", "confirming",
}
RETRY_LABELS = {
    "prepare": "重新准备合并",
    "repair": "一键修复冲突",
    "recheck": "修复后重新检查",
    "confirm": "确认合入",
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
    def __init__(self, cards, console_settings=None):
        self.cards, self.store = cards, cards.store
        self.console_settings = console_settings
        self.development = Development(self.store)

    def entry(self, terminal_id, token):
        from .feishu_cards import button, row

        if self.development.for_terminal(terminal_id):
            return row(button("开发与合并", token, "development"))
        return None

    def tools_entry(self, terminal_id, token):
        from .feishu_cards import button, row

        if self.development.for_terminal(terminal_id):
            return row(button("需求与会话", token, "development_tools"))
        return None

    def result_entry(self, settings, user, chat, terminal_id, task):
        workspace = self.development.for_terminal(terminal_id)
        if (
            not workspace
            or task.get("development_workspace") != workspace["workspace_id"]
            or task.get("development_branch") != workspace["branch"]
        ):
            return None
        from .feishu_cards import button, row

        try:
            _, _, _, token = self._workspace_context(settings, user, chat, terminal_id)
        except Conflict:
            return None
        return row(button("提交合并申请", token, "development_submit_open", type="primary"))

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

    def _workspace_context(self, settings, user, chat, terminal_id, *, prefill=True):
        workspace = self.development.for_terminal(terminal_id)
        if not workspace:
            raise Conflict("此终端没有系统管理的开发工作区。")
        name = self.cards._terminal_name(self.store.get_terminal(terminal_id))
        default_title = ""
        if prefill:
            default_title = self._default_title(workspace, name, settings.app_id, user, chat)
        token = self._token(
            settings, user, chat, terminal_id, workspace, default_title=default_title
        )
        if not self._authorized(settings, self.store.feishu_card(token, self.cards.clock())):
            raise Conflict("项目或固定终端已变化，请重新打开终端列表。")
        return workspace, name, default_title, token

    def _token(self, settings, user, chat, terminal_id, workspace, **values):
        return self.cards._context(
            settings, user, chat, kind="development", terminal_id=terminal_id,
            workspace_id=workspace["workspace_id"], branch=workspace["branch"],
            fixed_terminal=self.store.feishu_terminal(settings.app_id), **values,
        )

    @staticmethod
    def _title_form(default_title, control):
        from .feishu_cards import plain, row

        return {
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
                row(control),
            ],
        }

    def tools(self, settings, user, chat, terminal_id):
        from .feishu_cards import button, card, form_button, row, text_block

        w, name, _, token = self._workspace_context(
            settings, user, chat, terminal_id, prefill=False
        )
        elements = [text_block(f"终端：{name}")]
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
        else:
            elements.extend([
                text_block("从最新本地主分支开始；有依赖时，等依赖的需求合入后再开始。"),
                self._title_form("", form_button("开始新需求", token, "development_next")),
            ])
        elements.append(row(button("返回终端", token, "development_terminal")))
        return card("需求与会话", elements)

    def panel(self, settings, user, chat, terminal_id, *, page=0, focus=None, submit=False):
        from .feishu_cards import button, card, collapsed, form_button, row, text_block

        w, name, default_title, token = self._workspace_context(settings, user, chat, terminal_id)
        entries = project_merges(self.store, w["project_id"], workspace_id=w["workspace_id"])
        entries.sort(key=lambda entry: entry["status"] == "merged")
        if focus:
            index = next((i for i, entry in enumerate(entries) if entry["id"] == focus), None)
            if index is not None:
                page = index // 5
        pages = max(1, (len(entries) + 4) // 5)
        page = min(page, pages - 1)
        visible = entries[page * 5 : (page + 1) * 5]
        current = None
        if not submit:
            current = next(
                (entry for entry in visible if entry["id"] == focus), None
            ) or next(
                (entry for entry in visible if entry["branch"] == w["branch"]), None
            )

        elements = [text_block(f"终端：{name}", muted=True)]
        if current:
            detail = project_merges(self.store, w["project_id"], current["id"])
            elements.extend(self._request_elements(settings, user, chat, terminal_id, w, detail))
            if current["status"] not in RUNNING:
                elements.append(row(button("提交需求更新", token, "development_submit_open")))
        else:
            elements.extend([
                text_block(f"合入目标 · {w['target']}"),
                self._title_form(
                    default_title, form_button("提交并申请合并", token, "development_submit")
                ),
                text_block("提交工作区改动后，系统会自动试合并并运行检查。", muted=True),
            ])

        others = [entry for entry in visible if current is None or entry["id"] != current["id"]]
        completed = []
        for entry in others:
            link = self._request_link(token, entry)
            if entry["status"] == "merged" and not entry["attention"]:
                completed.append(link)
            else:
                elements.append(link)
        if completed:
            elements.append(collapsed("已合入历史", completed))
        navigation = []
        if page:
            navigation.append(button("上一页", token, "development_page", page=page - 1))
        if page + 1 < pages:
            navigation.append(button("下一页", token, "development_page", page=page + 1))
        if navigation:
            elements.append(row(*navigation))
        elements.append(collapsed(
            "工作区详情",
            [text_block(f"工作区：{w['path']}\n当前分支：{w['branch']}")],
        ))
        elements.append(row(
            button("刷新", token, "development_page", page=page, focus=current and current["id"]),
            button("返回终端", token, "development_terminal"),
        ))
        return card("开发与合并", elements)

    @staticmethod
    def _request_link(token, entry):
        from .feishu_cards import button, row

        label = "需要处理" if entry["attention"] else LABELS[entry["status"]]
        return row(button(
            f"{entry['title']} · {label}", token, "development_show", focus=entry["id"]
        ))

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

    def _request_elements(self, settings, user, chat, terminal_id, w, entry):
        from .feishu_cards import button, collapsed, form_button, plain, row, text_block

        status = entry["status"]
        attention = entry["attention"]
        path = entry["integration_path"]
        label = "需要处理" if attention and status != "merged" else LABELS[status]
        elements = [text_block(f"{entry['title']} · {label}")]
        target = entry["target"]
        if status == "merged":
            updated_at = entry["updated_at"]
            at = datetime.fromisoformat(updated_at).astimezone() if updated_at else None
            timestamp = f" · {at:%Y-%m-%d %H:%M}" if at else ""
            elements.append(text_block(f"合入目标 · {target}{timestamp}", muted=True))
        elif status == "ready" and not attention:
            elements.append(text_block(f"检查通过，等待合入 {target}。"))
        else:
            elements.append(text_block(f"合入目标 · {target}", muted=True))

        action = None
        if attention:
            elements.append(text_block(attention["message"]))
            action = attention["next_action"]
        elif status == "ready":
            action = "confirm"
        elif status == "conflict":
            action = "recheck"
        elif status in {"pending", "failed", "interrupted"}:
            if not entry["request_id"]:
                action = "submit"
            elif path and entry["result_sha"]:
                elements.append(text_block("请查看检查输出，修复后重新检查。"))
                action = "recheck"
            else:
                action = "prepare"
        can_repair = status == "conflict" and path and action in {"repair", "recheck"}
        if path and action in {"repair", "recheck"}:
            elements.append(text_block(f"集成目录：{path}"))

        details = [text_block(f"分支：{entry['branch']} → {target}")]
        if entry["source_sha"]:
            details.append(text_block(f"需求提交：{entry['source_sha']}"))
        if entry["result_sha"]:
            details.append(text_block(f"集成提交：{entry['result_sha']}"))
        if path and action not in {"repair", "recheck"}:
            details.append(text_block(f"集成目录：{path}"))
        latest_event = entry["events"][-1] if entry["events"] else None
        if latest_event and entry["last_action"] == "repair" and status in {"ready", "failed"}:
            summary = next((
                e["detail"] for e in reversed(entry["events"])
                if e["operation_id"] == latest_event["operation_id"] and e["stage"] == "rechecking"
            ), "")
            if summary:
                elements.append(text_block(f"修复摘要\n{summary}"))
        logs = entry["detail"]
        if latest_event and (not logs or attention and status != "merged"):
            logs = latest_event["detail"] or logs
        if logs:
            details.append(text_block("检查与操作记录\n" + logs[-2400:]))

        if action == "submit":
            token = self._token(settings, user, chat, terminal_id, w)
            elements.append(
                row(button("返回提交需求", token, "development_submit_open", type="primary"))
            )
        elif action:
            token = self._token(
                settings, user, chat, terminal_id, w, request_id=entry["request_id"],
                expected_result_sha=entry["result_sha"], expected_target_sha=entry["target_sha"],
                expected_attempt=entry["attempt"],
            )
            if can_repair:
                elements.append(
                    row(button("一键修复冲突", token, "development_repair", type="primary"))
                )
                if action == "repair":
                    elements.append({
                        "tag": "form",
                        "name": "repair_form",
                        "elements": [
                            {
                                "tag": "input", "name": "repair_guidance", "max_length": 1000,
                                "required": True, "label": plain("补充合并要求"),
                            },
                            row(form_button("补充要求并重试", token, "development_repair")),
                        ],
                    })
                details.append(row(button("修复后重新检查", token, "development_recheck")))
            else:
                button_label = RETRY_LABELS[action]
                if action == "prepare" and status == "pending":
                    button_label = "准备合并"
                elements.append(
                    row(button(button_label, token, f"development_{action}", type="primary"))
                )
            if action in {"repair", "recheck"} or (action == "confirm" and not attention):
                details.append(row(button("重新准备合并", token, "development_prepare")))
        if status == "merged" and not attention and entry["branch"] == w["branch"]:
            token = self._token(settings, user, chat, terminal_id, w)
            elements.append(
                row(button("新需求", token, "development_tools", type="primary_filled"))
            )
        elements.append(collapsed("合并详情", details))
        return elements

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import button, card, response, row, text_block

        if operation in {"development", "development_tools", "development_terminal",
                         "development_page", "development_show", "development_submit_open"}:
            is_entry = operation in {"development", "development_tools"}
            if not is_entry and (
                context["kind"] != "development" or not self._authorized(settings, context)
            ):
                raise Conflict("开发卡片已过期，请重新打开。")
            args = (settings, context["user_id"], context["chat_id"], context["terminal_id"])
            if operation == "development_tools":
                content = self.tools(*args)
            elif operation == "development_terminal":
                target = self.store.get_terminal(context["terminal_id"])
                content = self.cards._workspace(*args[:3], target)
            else:
                values = event["action"].get("value") or {}
                page = values.get("page", 0)
                focus = values.get("focus")
                if type(page) is not int or page < 0:
                    raise ValueError("invalid development navigation")
                if focus is not None and not isinstance(focus, str):
                    raise ValueError("invalid selected merge")
                content = self.panel(
                    *args, page=page, focus=focus, submit=operation == "development_submit_open"
                )
            return {"card": {"type": "raw", "data": content}}
        if not operation or not operation.startswith("development_"):
            return None
        action = operation.removeprefix("development_")
        if context["kind"] != "development" or action not in MERGE_ACTIONS | {"next", "reset"}:
            raise ValueError("invalid development action")
        if not self._authorized(settings, context):
            raise Conflict("项目、固定终端或授权已变化，请重新打开卡片。")
        if action in MERGE_ACTIONS - {"submit"} and not context.get("request_id"):
            raise ValueError("missing merge request")
        fields = event["action"].get("form_value") or {}
        if not isinstance(fields, dict):
            raise ValueError("invalid form values")
        guidance = fields.get("repair_guidance", "") if action == "repair" else ""
        if not isinstance(guidance, str) or len(guidance) > 1000 or any(
            ord(c) < 32 and c not in "\r\n\t" for c in guidance
        ):
            raise ValueError("补充合并要求最多 1000 字。")
        title = fields.get("development_title", "").strip()
        if len(title) > 200 or any(ord(c) < 32 for c in title):
            raise ValueError("需求名称最多 200 字，不能含控制字符")
        default_title = context.get("default_title", "")
        if action == "submit" and not title:
            title = default_title
        elif action == "next" and title == default_title:
            title = ""
        operation_key = f"{token}:{action}"
        if action == "repair" and guidance.strip():
            operation_key += ":" + guidance.strip()
        operation_id = hashlib.sha256(operation_key.encode()).hexdigest()[:32]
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
            expected_attempt=context.get("expected_attempt"),
            repair_guidance=guidance.strip(),
            operation=action,
            operation_id=operation_id,
            title=title,
            source_token=token,
        )
        payload = {"development_control": queued, "queued_at": self.cards.clock()}
        message_id = event["context"]["open_message_id"]
        if action in MERGE_ACTIONS:
            payload["merge_operation_id"] = operation_id
            if action == "repair":
                payload["repair_merge"] = True
            with self.store.transaction():
                if action == "repair" and self.store._rows(
                    "SELECT 1 FROM development_operations WHERE request_id=? AND action='repair'"
                    " AND status IN ('queued','running')",
                    (context["request_id"],),
                ):
                    return response("冲突修复已受理，处理后会发送结果。")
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
            if inserted and self.console_settings:
                w = self.development.workspace(context["workspace_id"])
                entry_id = context.get("request_id") or operation_id
                content = card("合并进度", [
                    text_block("已排队，处理后会发送结果。"),
                    text_block(f"合入目标 · {w['target']}", muted=True),
                    progress_link(self.console_settings(), w["project_id"], entry_id),
                    row(button("返回开发与合并", token, "development")),
                ])
                return response("合并操作已排队", content)
        else:
            self.cards.send(settings, message_id, payload)
        return response("开发操作已排队，处理后会发送结果。")

    def deliver(self, settings, payload, notifier, manager, *, active=lambda: True):
        from .feishu_cards import card, text_block

        token = payload["development_control"]
        progress_id = payload.get("merge_operation_id")
        context = self.store.feishu_card(token, self.cards.clock())
        if not context or context.get("kind") != "development_request":
            stop_queued(self.store, progress_id, "开发操作已过期，请刷新飞书卡片后重试。")
            return

        def authorized():
            return (
                active()
                and self.store.feishu_card(token, self.cards.clock())
                and self.store.feishu_card(context["source_token"], self.cards.clock())
                and self._authorized(settings, context)
            )

        def guard():
            return 0 <= self.cards.clock() - payload["queued_at"] <= 120 and authorized()

        try:
            if not guard():
                stop_queued(self.store, progress_id, "开发操作已过期或授权已变化。")
                return
            manager.development_action(
                context["workspace_id"],
                context["operation"],
                context["operation_id"],
                expected_branch=context["branch"],
                title=context["title"],
                guard=authorized if context["operation"] == "repair" else guard,
                request_id=context.get("request_id"),
                expected_result_sha=context.get("expected_result_sha"),
                expected_target_sha=context.get("expected_target_sha"),
                feishu_origin={key: context[key] for key in ("app_id", "user_id", "chat_id")},
                **(
                    {"expected_attempt": context.get("expected_attempt"),
                     "repair_guidance": context.get("repair_guidance", "")}
                    if context["operation"] == "repair" else {}
                ),
            )
            content = None
        except (Conflict, NotFound, OSError, ValueError) as exc:
            stop_queued(self.store, progress_id, str(exc))
            content = card("开发操作未完成", [text_block(str(exc))])
        if not active() or not self._authorized(settings, context):
            return

        args = (settings, context["user_id"], context["chat_id"], context["terminal_id"])
        if progress_id:
            from .feishu_cards import button, row

            w = self.development.workspace(context["workspace_id"])
            entry = project_merges(self.store, w["project_id"], progress_id)
            if entry:
                elements = self._request_elements(*args, w, entry)
                token = self._token(*args, w)
                elements.extend([
                    progress_link(manager.settings, w["project_id"], entry["id"]),
                    row(button("返回开发与合并", token, "development")),
                ])
                content = card("合并进度", elements)
        if content is None:
            content = self.tools(*args)
        notifier.send_card(
            context["chat_id"], content, uuid="development:" + context["operation_id"]
        )
