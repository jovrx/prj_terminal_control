"""Feishu terminal lifecycle forms; native work only runs in the reply worker."""

from dataclasses import asdict
from pathlib import Path

from .projects import TerminalLaunchRequest
from .service import raw_window
from .storage import Conflict, NotFound
from .windows import same_window

PROJECTS_PER_PAGE = 10


class TerminalControls:
    def __init__(self, cards):
        self.cards, self.store = cards, cards.store

    def assignment_form(self, settings, user, chat, target, page=0):
        from .feishu_cards import actions, button, card, form_button, select, text_block

        projects = self.store.list_projects()
        page = max(0, min(page, max(0, (len(projects) - 1) // PROJECTS_PER_PAGE)))
        shown = projects[page * PROJECTS_PER_PAGE : (page + 1) * PROJECTS_PER_PAGE]
        options = [(p["project_id"], f"{p['name']} · {p['directory']}"[:100]) for p in shown]
        options.append(("__ungrouped__", "未分组"))
        token = self.cards._context(
            settings,
            user,
            chat,
            kind="assign_project_form",
            terminal_id=target["terminal_id"],
            identity=asdict(raw_window(target)),
            original_project_id=target.get("project_id"),
            projects=[p[0] for p in options],
        )
        initial = target.get("project_id") or "__ungrouped__"
        elements = [
            text_block(
                f"{self.cards._project_text(target)}\n"
                f"终端：{target.get('display_name') or target['title']}\n"
                "仅修改项目归属，不改变窗口工作目录或当前任务。"
            ),
            {
                "tag": "form",
                "name": "assign_project_form",
                "elements": [
                    select(
                        "project_id",
                        "所属项目",
                        options,
                        initial if initial in dict(options) else None,
                    ),
                    form_button("保存项目归属", token, "assign_project", type="primary_filled"),
                ],
            },
        ]
        navigation = []
        if page:
            navigation.append(button("上一页项目", token, "assign_project_page", page=page - 1))
        if (page + 1) * PROJECTS_PER_PAGE < len(projects):
            navigation.append(button("下一页项目", token, "assign_project_page", page=page + 1))
        navigation.append(button("取消分配", token, "cancel_assign_project"))
        elements.extend(actions(*navigation))
        return card(f"分配项目 · 第 {page + 1} 页", elements)

    def _assignment_target(self, context):
        from .models import RawWindow

        target = self.store.get_terminal(context["terminal_id"])
        if not target["present"] or not same_window(
            RawWindow(**context["identity"]), raw_window(target)
        ):
            raise Conflict("终端已关闭或窗口身份已变化，请重新选择。")
        if self.store.closing_terminal(target["terminal_id"]):
            raise Conflict("终端正在关闭，请刷新后再分配。")
        if target.get("project_id") != context["original_project_id"]:
            raise Conflict("终端项目归属已变化，请刷新后重新分配。")
        return target

    def create_form(self, settings, user, chat, page=0, *, initial_project=None, parallel=False):
        from .feishu_cards import actions, button, card, form_button, plain, select, text_block

        projects = self.store.list_projects()
        bound = self.store.feishu_project(settings.app_id)
        if parallel and bound:
            projects = [p for p in projects if p["project_id"] == bound["project_id"]]
            initial_project = bound["project_id"]
        if initial_project:
            for index, project in enumerate(projects):
                if project["project_id"] == initial_project:
                    page = index // PROJECTS_PER_PAGE
                    break
        page = max(0, min(page, max(0, (len(projects) - 1) // PROJECTS_PER_PAGE)))
        shown = projects[page * PROJECTS_PER_PAGE : (page + 1) * PROJECTS_PER_PAGE]
        directory = str(Path.cwd().resolve())
        options = {p["project_id"]: {"name": p["name"], "directory": p["directory"]} for p in shown}
        if not parallel:
            options["__ungrouped__"] = {"name": "未分组", "directory": directory}
        token = self.cards._context(
            settings, user, chat, kind="create_terminal_form", projects=options, parallel=parallel
        )
        if parallel and not projects:
            return card(
                "Worktree 并行开发",
                [
                    text_block("请先配置一个 Git 项目，再启动并行开发。"),
                    *actions(
                        button("新建项目", token, "new_project"),
                        button("返回终端列表", token, "list"),
                    ),
                ],
            )
        fields = [
            select(
                "project_id",
                "所属项目",
                [(k, f"{p['name']} · {p['directory']}"[:100]) for k, p in options.items()],
                initial_project
                if initial_project in options
                else (next(iter(options)) if parallel else "__ungrouped__"),
            ),
            select(
                "agent",
                "Agent 类型",
                [("codex", "Codex"), ("claude", "Claude")]
                + ([] if parallel else [("shell", "仅打开终端（不启动 Agent）")]),
                "codex",
            ),
            {
                "tag": "input",
                "name": "terminal_name",
                "required": False,
                "max_length": 100,
                "label": plain("终端名称（可选）"),
                "placeholder": plain("例如：开发、测试或调试"),
            },
            form_button(
                "启动并行开发" if parallel else "创建终端",
                token,
                "create_terminal",
                type="primary_filled",
            ),
        ]
        elements = [
            text_block(
                "在所选项目目录新开独立终端，检查 Git 和 Superpowers 后启动 Agent。"
                "初始化完成后等待你输入需求，再在主仓库的 .worktrees/ 下隔离开发；"
                "此时不会创建空 worktree。"
                if parallel
                else f"按项目目录新开 PowerShell 并启动所选 Agent。\n未分组目录：{directory}"
            ),
            {"tag": "form", "name": "create_terminal_form", "elements": fields},
        ]
        navigation = []
        if page:
            navigation.append(button("上一页项目", token, "create_terminal_page", page=page - 1))
        if (page + 1) * PROJECTS_PER_PAGE < len(projects):
            navigation.append(button("下一页项目", token, "create_terminal_page", page=page + 1))
        navigation.append(button("新建项目", token, "new_project"))
        navigation.append(button("返回终端列表", token, "list"))
        elements.extend(actions(*navigation))
        title = "Worktree 并行开发" if parallel else "新建终端"
        return card(f"{title} · 项目第 {page + 1} 页", elements)

    def close_controls(self, terminal, token):
        from .feishu_cards import button, row, text_block

        if self.store.closing_terminal(terminal["terminal_id"]):
            return [
                text_block(
                    "此窗口已有关闭请求，暂不能发送任务。"
                    "若已在电脑上取消关闭，可等待30秒后解除关闭保护。"
                ),
                row(button("解除关闭保护", token, "recover_close")),
            ]
        control = button("关闭终端", token, "close_terminal")
        control["type"] = "danger"
        return [row(control)]

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import button, card, response, row, text_block

        user, chat = context["user_id"], context["chat_id"]
        if context.get("parallel") and context.get("bound_project") != self.store.feishu_project(
            settings.app_id
        ):
            raise Conflict("机器人绑定项目已变化，请重新打开并行开发表单。")
        if operation == "open_assign_project":
            if context["kind"] not in {"workspace", "result"}:
                raise ValueError("wrong assignment context")
            target = self.store.get_terminal(context["terminal_id"])
            if not target["present"] or self.store.closing_terminal(target["terminal_id"]):
                raise Conflict("终端已关闭或正在关闭，请刷新。")
            return response("请选择所属项目", self.assignment_form(settings, user, chat, target))
        if operation in {"assign_project", "assign_project_page", "cancel_assign_project"}:
            if context["kind"] != "assign_project_form":
                raise ValueError("wrong assignment form")
            with self.store.lock:
                if not self.store.feishu_card(token, self.cards.clock()) or not self.cards._bound(
                    settings, user, chat
                ):
                    raise Conflict("卡片已过期或授权已撤销，请重新打开。")
                target = self._assignment_target(context)
                if operation == "assign_project_page":
                    page = event["action"]["value"].get("page")
                    if type(page) is not int or page < 0:
                        raise ValueError("invalid project page")
                    updated = self.assignment_form(settings, user, chat, target, page)
                    self.store.db.execute(
                        "DELETE FROM feishu_card_contexts WHERE token=?", (token,)
                    )
                    return response("项目选项已更新", updated)
                if operation == "assign_project":
                    project = (event["action"].get("form_value") or {}).get("project_id")
                    if not isinstance(project, str) or project not in context["projects"]:
                        raise ValueError("project outside form")
                    target = self.store.assign_project(
                        target["terminal_id"], None if project == "__ungrouped__" else project
                    )
                self.store.db.execute("DELETE FROM feishu_card_contexts WHERE token=?", (token,))
                target = next(
                    t
                    for t in self.store.list_terminals()
                    if t["terminal_id"] == target["terminal_id"]
                )
            return response(
                "项目归属已保存" if operation == "assign_project" else "已取消分配",
                self.cards._workspace(settings, user, chat, target),
            )
        if operation == "recover_close":
            if context["kind"] not in {"workspace", "result"}:
                raise ValueError("wrong recovery context")
            requests = self.store._rows(
                "SELECT * FROM terminal_close_requests WHERE terminal_id=? "
                "AND status IN ('pending','requested','uncertain') ORDER BY created_at DESC",
                (context["terminal_id"],),
            )
            if not requests:
                raise Conflict("没有待解除的关闭保护，请刷新。")
            import json

            request = requests[0]
            confirmation = self.cards._context(
                settings,
                user,
                chat,
                kind="recover_close_confirmation",
                terminal_id=context["terminal_id"],
                request_id=request["request_id"],
                identity=json.loads(request["identity"]),
                issued_at=self.cards.clock(),
            )
            return response(
                "请先在电脑上取消关闭提示",
                card(
                    "确认保留终端",
                    [
                        text_block(
                            f"{self.cards._terminal_project_text(context['terminal_id'])}\n"
                            f"终端 ID：{context['terminal_id']}"
                        ),
                        text_block(
                            "请确认已在电脑上取消关闭提示，决定保留这个窗口。"
                            "确认后会重新检查空闲状态并解除关闭保护；不会重发关闭请求。"
                        ),
                        row(
                            button("确认保留并解除保护", confirmation, "confirm_recover_close"),
                            button("返回终端列表", confirmation, "list"),
                        ),
                    ],
                    "orange",
                ),
            )
        if operation == "confirm_recover_close":
            if context["kind"] != "recover_close_confirmation":
                raise ValueError("wrong recovery confirmation")
            self._queue(settings, event, token)
            return response("已请求重新检查并解除关闭保护。")
        if operation in {"new_terminal", "new_parallel"}:
            if context["kind"] not in {"list", "workspace", "result"}:
                raise ValueError("wrong new-terminal context")
            return response(
                "请选择所属项目",
                self.create_form(
                    settings,
                    user,
                    chat,
                    initial_project=context.get("suggested_project"),
                    parallel=operation == "new_parallel",
                ),
            )
        if operation == "create_terminal_page":
            if context["kind"] != "create_terminal_form":
                raise ValueError("wrong project selector context")
            page = event["action"]["value"].get("page")
            if type(page) is not int or page < 0:
                raise ValueError("invalid project page")
            return response(
                "项目选项已更新",
                self.create_form(
                    settings, user, chat, page, parallel=context.get("parallel", False)
                ),
            )
        if operation == "create_terminal":
            if context["kind"] != "create_terminal_form":
                raise ValueError("wrong creation context")
            fields = event["action"].get("form_value") or {}
            project = fields.get("project_id")
            if not isinstance(project, str) or project not in context["projects"]:
                raise ValueError("project outside form")
            parallel = context.get("parallel", False)
            agent = fields.get("agent", "codex" if parallel else "shell")
            if parallel and agent not in {"codex", "claude"}:
                raise ValueError("parallel development requires an agent")
            request = TerminalLaunchRequest(
                request_id=token,
                display_name=fields.get("terminal_name") or None,
                agent=None if agent == "shell" else agent,
            )
            selected = context["projects"][project]
            queued = self.cards._context(
                settings,
                user,
                chat,
                kind="create_terminal_request",
                request_id=token,
                project_id=None if project == "__ungrouped__" else project,
                project_name=selected["name"],
                directory=selected["directory"],
                display_name=request.display_name,
                agent=request.agent,
                parallel=parallel,
            )
            self._queue(settings, event, queued)
            return response("已请求新建终端，处理后会发送创建状态。")
        if operation == "close_terminal":
            if context["kind"] not in {"workspace", "result"}:
                raise ValueError("wrong close context")
            target = self.store.get_terminal(context["terminal_id"])
            if not target["present"]:
                raise Conflict("终端已关闭，请刷新列表。")
            if self.store._rows(
                "SELECT 1 FROM tasks WHERE terminal_id=? AND reserved=1", (target["terminal_id"],)
            ):
                raise Conflict("终端仍有任务占用，请先处理任务后再关闭。")
            if self.store.closing_terminal(target["terminal_id"]):
                raise Conflict("已有关闭请求，请刷新检查。")
            confirmation = self.cards._context(
                settings,
                user,
                chat,
                kind="close_terminal_confirmation",
                terminal_id=target["terminal_id"],
                identity=asdict(raw_window(target)),
                issued_at=self.cards.clock(),
            )
            confirm = button("确认关闭终端", confirmation, "confirm_close_terminal")
            confirm["type"] = "danger"
            return response(
                "请确认要关闭的终端",
                card(
                    "确认关闭终端",
                    [
                        text_block(
                            f"{self.cards._project_text(target)}\n"
                            f"终端：{target.get('display_name') or target['title']}\n"
                            f"终端 ID：{target['terminal_id']}"
                        ),
                        text_block(
                            "将关闭这个命令窗口，当前会话及窗口内运行的进程可能中断，未保存内容可能丢失。\n"
                            "不会删除项目目录、文件或历史任务记录。系统若另有关闭提示，需要在电脑上处理。"
                        ),
                        row(confirm, button("取消关闭", confirmation, "cancel_close_terminal")),
                    ],
                    "orange",
                ),
            )
        if operation in {"confirm_close_terminal", "cancel_close_terminal"}:
            if context["kind"] != "close_terminal_confirmation":
                raise ValueError("wrong confirmation context")
            if operation == "cancel_close_terminal":
                with self.store.lock:
                    self.store.db.execute(
                        "DELETE FROM feishu_card_contexts WHERE token=?", (token,)
                    )
                target = self.store.get_terminal(context["terminal_id"])
                return response("已取消关闭", self.cards._workspace(settings, user, chat, target))
            if not 0 <= self.cards.clock() - context["issued_at"] <= 120:
                raise Conflict("关闭确认已过期，请重新选择终端并确认。")
            self._queue(settings, event, token)
            return response("已请求关闭终端，处理后会发送状态。")
        return None

    def _queue(self, settings, event, token):
        self.cards.send(
            settings,
            event["context"]["open_message_id"],
            {"terminal_control": token, "queued_at": self.cards.clock()},
        )

    def deliver(self, settings, payload, notifier, manager):
        from .feishu_cards import button, card, row, text_block

        context = self.store.feishu_card(payload["terminal_control"], self.cards.clock())

        def authorized():
            return (
                context
                and context["app_id"] == settings.app_id
                and self.cards._bound(settings, context["user_id"], context["chat_id"])
                and self.store.feishu_card(payload["terminal_control"], self.cards.clock())
                and (
                    not context.get("parallel")
                    or context.get("bound_project") == self.store.feishu_project(settings.app_id)
                )
            )

        if not authorized():
            return
        token = payload["terminal_control"]

        def guard():
            now = self.cards.clock()
            return (
                authorized()
                and 0 <= now - payload["queued_at"] <= 120
                and (
                    context["kind"]
                    not in {"close_terminal_confirmation", "recover_close_confirmation"}
                    or 0 <= now - context["issued_at"] <= 120
                )
            )

        try:
            if not 0 <= self.cards.clock() - payload["queued_at"] <= 120:
                raise Conflict("终端操作排队已过期，请刷新后重新操作。")
            if context["kind"] == "create_terminal_request":
                result = manager.create_terminal(
                    context["project_id"],
                    context["request_id"],
                    context["display_name"],
                    directory=context["directory"],
                    expected_directory=context["directory"],
                    guard=guard,
                    agent=context.get("agent"),
                    **({"parallel": True} if context.get("parallel") else {}),
                )
                description = {
                    "pending": "已请求新建终端，请稍后刷新列表。",
                    "opened": "新终端已打开并关联。",
                    "unassociated": "窗口可能已打开但尚未关联，请刷新或在电脑上检查，勿重复创建。",
                    "failed": "新建终端失败，请确认目录存在且 Windows Terminal 可用。",
                }[result["status"]]
                title = "新建终端状态"
                text = (
                    f"项目：{context['project_name']}\n工作目录：{result['directory']}\n"
                    f"Agent：{(result.get('agent') or '').title() or '仅打开终端'}\n"
                    f"终端：{result['display_name']}\n{description}"
                )
                if result.get("agent"):
                    text += "\n新窗口按后台配置启动 Agent；是否就绪以终端后续识别为准。"
                if context.get("parallel"):
                    title = "Worktree 并行开发启动状态"
                    text += (
                        "\n已附带 Superpowers 初始化指令：确认就绪后等待你输入需求。"
                        "\n开发工作区：Git 主仓库的 .worktrees/<任务名>/。"
                        "\n请刷新并选择新终端发送需求，是否启用成功以 Agent 回复为准。"
                    )
            elif context["kind"] == "close_terminal_confirmation":
                if not 0 <= self.cards.clock() - context["issued_at"] <= 120:
                    raise Conflict("关闭确认已过期，请重新选择终端并确认。")
                result = manager.close_terminal(
                    context["terminal_id"], token, context["identity"], guard=guard
                )
                title = "关闭终端状态"
                description = {
                    "pending": "关闭请求已记录，结果尚未确认，请在电脑上检查。",
                    "requested": "已请求关闭终端；请刷新列表确认。"
                    "若窗口仍在或出现关闭提示，请在电脑上处理。",
                    "closed": "已确认终端窗口关闭。",
                    "uncertain": "关闭结果尚未确认，请在电脑上检查；不会自动重试。",
                    "rejected": result["error"],
                    "cancelled": "关闭已取消并解除保护，请刷新终端卡片。",
                }[result["status"]]
                text = (
                    f"{self.cards._terminal_project_text(context['terminal_id'])}\n"
                    f"终端 ID：{context['terminal_id']}\n{description}"
                )
            elif context["kind"] == "recover_close_confirmation":
                manager.recover_close(
                    context["terminal_id"], context["request_id"], context["identity"], guard=guard
                )
                title, text = (
                    "关闭保护已解除",
                    "已重新确认终端空闲并解除关闭保护。请刷新终端卡片后继续使用。",
                )
            else:
                return
            if not authorized():
                return
            listing = self.cards._context(
                settings, context["user_id"], context["chat_id"], kind="list", targets={}
            )
            notifier.send_card(
                context["chat_id"],
                card(title, [text_block(text), row(button("刷新终端", listing, "list"))]),
                uuid="terminal-control:"
                + (
                    context["request_id"] if context["kind"] == "create_terminal_request" else token
                ),
            )
        except (Conflict, NotFound, ValueError) as exc:
            if authorized():
                notifier.send_text(
                    context["chat_id"],
                    str(exc)
                    if isinstance(exc, Conflict)
                    else "终端操作未完成：项目目录或窗口状态已变化，请刷新并核对。",
                    uuid="terminal-control-error:" + token,
                )
