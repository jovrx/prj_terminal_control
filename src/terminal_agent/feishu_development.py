"""Feishu controls for managed development; Git work runs in the reply worker."""

import hashlib

from .command_catalog import DEVELOPMENT_RESET_COMMAND
from .development import Development
from .models import STOPPED
from .storage import Conflict, NotFound

LABELS = {
    "pending": "待准备",
    "preparing": "准备中",
    "ready": "检查通过，待确认",
    "conflict": "有冲突",
    "failed": "检查或集成失败",
    "merged": "已合入",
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
        from .feishu_cards import button, card, form_button, plain, row, text_block

        w = self.development.for_terminal(terminal_id)
        if not w:
            raise Conflict("此终端没有系统管理的开发工作区。")
        token = self.cards._context(
            settings,
            user,
            chat,
            kind="development",
            terminal_id=terminal_id,
            workspace_id=w["workspace_id"],
            branch=w["branch"],
            fixed_terminal=self.store.feishu_terminal(settings.app_id),
        )
        if not self._authorized(settings, self.store.feishu_card(token, self.cards.clock())):
            raise Conflict("项目或固定终端已变化，请重新打开终端列表。")
        elements = [text_block(notice)] if notice else []
        elements.extend(
            [
                text_block(
                    f"工作区：{w['path']}\n当前需求分支：{w['branch']}\n合入目标：{w['target']}"
                ),
                text_block(
                    "提交会包含当前工作区所有未忽略的改动。新需求从最新本地主分支开始；"
                    "依赖待合并需求的开发请等它合入后再开始。"
                ),
                {
                    "tag": "form",
                    "name": "development_form",
                    "elements": [
                        {
                            "tag": "input",
                            "name": "development_title",
                            "max_length": 200,
                            "required": False,
                            "label": plain("需求名称 / 提交说明"),
                            "placeholder": plain("例如：增加导出功能"),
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
                elements.append(text_block("当前分支的新会话尚未建立，请点击「重建新会话」。"))
        requests = self.development.requests(w["workspace_id"])
        requests.sort(key=lambda r: r["status"] == "merged")
        pages = max(1, (len(requests) + 4) // 5)
        page = min(page, pages - 1)
        if requests:
            elements.append(text_block(f"合并申请：第 {page + 1}/{pages} 页（待合并优先）"))
        for r in requests[page * 5 : (page + 1) * 5]:
            action_token = self.cards._context(
                settings,
                user,
                chat,
                kind="development",
                terminal_id=terminal_id,
                workspace_id=w["workspace_id"],
                branch=w["branch"],
                request_id=r["request_id"],
                expected_result_sha=r["result_sha"],
                expected_target_sha=r["target_sha"],
                fixed_terminal=self.store.feishu_terminal(settings.app_id),
            )
            elements.append(
                text_block(
                    f"{r['title']} · {LABELS[r['status']]}\n"
                    f"分支：{r['branch']}\n提交：{r['source_sha'][:12]}"
                    + (f"\n集成目录：{r['integration_path']}" if r["integration_path"] else "")
                    + (f"\n检查/详情：\n{r['detail'][-2400:]}" if r["detail"] else "")
                )
            )
            if r["status"] != "merged":
                buttons = [button("重新准备合并", action_token, "development_prepare")]
                if r["status"] == "ready":
                    buttons.append(button("确认合入", action_token, "development_confirm"))
                if r["integration_path"]:
                    buttons.append(button("修复后重新检查", action_token, "development_recheck"))
                elements.append(row(*buttons))
        navigation = []
        if page:
            navigation.append(button("上一页", token, "development_page", page=page - 1))
        if page + 1 < pages:
            navigation.append(button("下一页", token, "development_page", page=page + 1))
        if navigation:
            elements.append(row(*navigation))
        elements.append(
            text_block(
                "冲突时在集成目录解决冲突、git add 并提交，再点「修复后重新检查」。"
                "主分支变化时点「重新准备合并」。主目录未提交改动会自动备份，合入后恢复；"
                "恢复冲突时保留备份并在详情提示。默认检查为 Git 差异空白检查；"
                "业务测试通过后台 development_check_commands 配置。",
                muted=True,
            )
        )
        elements.append(
            row(button("刷新开发状态", token, "development"), button("返回终端列表", token, "list"))
        )
        return card("Worktree 开发与合并", elements)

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
        self.cards.send(
            settings,
            event["context"]["open_message_id"],
            {
                "development_control": queued,
                "queued_at": self.cards.clock(),
            },
        )
        return response("开发操作已排队，处理后会发送结果。")

    def deliver(self, settings, payload, notifier, manager):
        from .feishu_cards import card, text_block

        token = payload["development_control"]
        context = self.store.feishu_card(token, self.cards.clock())
        if not context or context.get("kind") != "development_request":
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
            content = card("开发操作未完成", [text_block(str(exc))])
        if self._authorized(settings, context):
            notifier.send_card(
                context["chat_id"], content, uuid="development:" + context["operation_id"]
            )
