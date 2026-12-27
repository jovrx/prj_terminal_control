"""Private terminal cards. Callback work is local; capture and HTTP run in the outbox worker."""

import json
import logging
import re
import secrets
import time
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from .command_catalog import (
    CATEGORIES,
    DEVELOPMENT_RESET_COMMAND,
    input_kind,
    resets_context,
    shortcut_catalog,
)
from .feishu import FeishuAPIError, FeishuBusy
from .feishu_chat import AGENTS, Conversation
from .feishu_project_suggestions import FeishuProjectSuggestions
from .feishu_projects import FeishuProjectControls
from .feishu_resume import ResumeControls
from .feishu_terminal_controls import TerminalControls
from .models import TaskRequest
from .scrollshot import HistoryChanged, RestoreError
from .service import UNCERTAIN_TRACKING, raw_window
from .storage import FEISHU_CARD_NO_EXPIRY, Conflict, NotFound, accepts_follow_ups
from .text_normalizer import ResultPresentation, clean_result_text, present_result_text
from .windows import SCREENSHOT_FAILURE_MESSAGES, InputError, ScreenshotFailure

log = logging.getLogger(__name__)
PAGE_SIZE = 4
# Navigation and task cards remain usable; every action still checks current authority.
PERSISTENT_CARD_KINDS = {
    "list", "workspace", "result", "fixed_terminal", "project_unavailable",
    "group_console", "group_management",
    "group_setup",
}
CONFIRMATION_CARD_KINDS = {
    "release", "fleet_release", "clear_confirmation", "unbind_confirmation",
    "group_unbind_confirmation", "mobile_confirmation",
    "close_terminal_confirmation", "recover_close_confirmation", "fleet_stop_confirmation",
}
QUEUED_CARD_KINDS = {
    "create_terminal_request", "development_request", "project_request", "project_suggestion_scan",
    "fleet_project_suggestions", "fleet_project_suggestion_scan",
    "resume_form", "terminal_menu",
}
MENU_KEYS = {"up": "↑ 上移", "down": "↓ 下移", "enter": "确认", "esc": "取消"}
STATES = {
    "ready": "空闲",
    "running": "执行中",
    "busy": "执行中",
    "approval": "等待确认",
    "unknown": "待识别",
    "error": "异常",
}
TASK_STATES = {
    "RECEIVED": "已接收",
    "QUEUED": "排队中",
    "LOCATING": "正在定位终端",
    "STARTING_AGENT": "正在启动 Agent",
    "READY": "准备发送",
    "SENDING": "正在发送",
    "RUNNING": "执行中",
    "WAITING_RECOVERY": "等待自动恢复",
    "RECOVERING": "正在验证恢复",
    "COMMAND_SENT": "命令已发送",
    "COMPLETED": "已完成",
    "WAITING_APPROVAL": "等待人工确认",
    "FAILED": "执行失败",
    "TIMEOUT": "超时，结果待确认",
    "NEEDS_MANUAL_CHECK": "执行状态待确认",
    "CANCELLED": "已停止跟踪",
}
TASK_HINTS = {
    "RECEIVED": "任务已接收，请刷新状态查看进度。",
    "QUEUED": "任务正在排队，请等待执行。",
    "LOCATING": "正在定位目标终端，请稍候。",
    "STARTING_AGENT": "正在启动 Agent，请稍候。",
    "READY": "即将发送任务，请稍候。",
    "SENDING": "正在向终端发送，请勿重复提交。",
    "RUNNING": "终端正在执行，可刷新状态或查看截图。",
    "WAITING_APPROVAL": "请使用「终端按键」中的「操作终端菜单」，或在电脑上完成确认后刷新状态。",
    "WAITING_RECOVERY": "正在等待自动恢复，请稍候。",
    "RECOVERING": "正在验证恢复结果，请稍候。",
    "COMPLETED": "任务已完成，可继续填写下一项任务。",
    "COMMAND_SENT": "仅确认命令已发送，请查看截图核对执行结果。",
    "FAILED": "检测到执行异常，请查看截图和任务详情，检查失败原因后再决定后续操作。",
    "TIMEOUT": "跟踪已超时，终端可能仍在执行。请查看截图确认进度，避免重复提交。",
    "NEEDS_MANUAL_CHECK": "跟踪已停止，终端可能仍在执行。请查看截图并检查终端，避免重复提交。",
    "CANCELLED": "已停止跟踪；终端中的执行可能仍在继续，请查看截图确认。",
}


def plain(text):
    return {"tag": "plain_text", "content": str(text)}


def text_block(text, *, muted=False):
    content = plain(text)
    if muted:
        content.update(text_size="notation", text_color="grey")
    return {"tag": "div", "text": content}


def markdown_block(content):
    return {"tag": "markdown", "content": content}


def card(title, elements, color="blue"):
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "enable_forward": False, "width_mode": "default"},
        "header": {"title": plain(title), "template": color},
        "body": {
            "direction": "vertical",
            "padding": "12px",
            "vertical_spacing": "12px",
            "elements": elements,
        },
    }


def terminal_links(text):
    links = []
    for match in re.finditer(
        r"https?://[^\s<>\"'`\x00-\x1f，。；！？、]+", text, flags=re.IGNORECASE,
    ):
        url = match.group().rstrip(".,;!，。；！？、")
        # Keep balanced parentheses in paths while dropping surrounding prose punctuation.
        for left, right in (("(", ")"), ("[", "]"), ("{", "}")):
            while url.endswith(right) and url.count(right) > url.count(left):
                url = url[:-1]
        try:
            if urlsplit(url).hostname and url not in links:
                links.append(url)
        except ValueError:
            continue
    return links


def _markdown_code_block(text, language="text"):
    longest_fence = max((len(match.group()) for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest_fence + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _terminal_text_chunks(text, limit=4000):
    chunks = []
    start = 0
    while len(text) - start > limit:
        end = start + limit
        newline = text.rfind("\n", start + limit // 2, end)
        if newline != -1:
            end = newline + 1
        chunks.append(text[start:end])
        start = end
    chunks.append(text[start:])
    return chunks


def collapsed(title, elements, *, expanded=False):
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": plain(title),
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "vertical_spacing": "8px",
        "padding": "4px 0px",
        "elements": elements,
    }


def button(label, token, action, *, type="default", disabled=False, **values):
    return {
        "tag": "button",
        "text": plain(label),
        "type": type,
        "width": "fill",
        "size": "large",
        **({"disabled": True} if disabled else {}),
        "behaviors": [{"type": "callback", "value": {"action": action, "token": token, **values}}],
    }


def row(*elements):
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [element],
            }
            for element in elements
        ],
    }


def actions(*controls):
    rows, pending = [], []
    for control in controls:
        if len(control.get("text", {}).get("content", "")) > 16:
            if pending:
                rows.append(row(*pending))
                pending = []
            rows.append(row(control))
        else:
            pending.append(control)
            if len(pending) == 2:
                rows.append(row(*pending))
                pending = []
    if pending:
        rows.append(row(*pending))
    return rows


def form_button(label, token, operation="submit", suffix="", **values):
    return {
        "tag": "button",
        "name": f"{operation}_{token}{suffix}",
        "text": plain(label),
        "form_action_type": "submit",
        "type": "default",
        "width": "fill",
        "size": "large",
        **values,
    }


def instruction_input(label, placeholder, default=""):
    return {
        "tag": "input",
        "name": "instruction",
        "input_type": "multiline_text",
        "required": False,
        "max_length": 1000,
        "default_value": default,
        "label": plain(label),
        "placeholder": plain(placeholder),
        "rows": 3,
        "width": "fill",
    }


def task_entry(
    token, placeholder, *, default="", label="发送任务", operation="submit", disabled=False,
):
    return [
        instruction_input("任务内容", placeholder, default),
        form_button(label, token, operation, type="primary_filled", disabled=disabled),
    ]


NO_TASK = "当前没有任务占用。重新识别只刷新状态，不会中断终端执行。"


def release_controls(token, operation, disabled_reason):
    controls = [row(button(
        "强制释放占用", token, operation, type="danger", disabled=bool(disabled_reason),
    ))]
    if disabled_reason:
        controls.append(text_block(disabled_reason, muted=True))
    return controls


def terminal_workspace(summary, form_controls, controls):
    return card("终端操作", [
        *summary,
        {
            "tag": "form",
            "name": "task_form",
            "vertical_spacing": "8px",
            "elements": form_controls,
        },
        *controls,
    ])


def terminal_summary(project, terminal, agent):
    project = " ".join(project.split())
    project = project if len(project) <= 16 else project[:15] + "…"
    return f"{project} · {terminal}\n{AGENTS.get(agent, '未识别')}"


def terminal_preview(token, *, prefix="", enabled=True):
    return row(
        button("查看截图", token, prefix + "screenshot", disabled=not enabled),
        button("查看当前终端文字", token, prefix + "terminal_text", disabled=not enabled),
    )


def terminal_keys(token, agent, *, prefix="", enabled=True):
    menu = [button("操作终端菜单", token, prefix + "menu_open", disabled=bool(prefix))]
    if agent == "codex":
        menu.append(button("恢复 Codex 会话", token, prefix + "resume_open", disabled=bool(prefix)))
    return collapsed("终端按键", [
        row(*menu),
        text_block("直接操作终端，点击后立即执行。", muted=True),
        *actions(*(
            button(label, token, prefix + "key", key=key, disabled=not enabled)
            for key, label in (
                ("enter", "回车"), ("esc", "Esc"), ("ctrl_c", "Ctrl+C 中断"),
                ("up", "↑ 上一条历史"), ("down", "↓ 下一条历史"),
            )
        )),
    ])


def completed_result_card(image_key, new_task, text_result, *, history=None, extra=()):
    content = card("", [
        {
            "tag": "img", "img_key": image_key,
            "alt": plain("终端执行结果截图"), "preview": True,
            "scale_type": "fit_horizontal",
        },
        row(history, new_task) if history else row(new_task),
        *extra,
        row(text_result),
    ])
    content.pop("header")
    return content


def terminal_list_row(index, name, agent, state, control):
    return row(text_block(f"{index}. {name}\n{AGENTS.get(agent, '未识别')} · {state}"), control)


def terminal_list_card(elements, page, pages):
    title = "终端控制台" if pages == 1 else f"终端控制台 · {page + 1}/{pages}"
    return card(title, elements)


def shortcut_controls(token, catalog, category, menu, *, available, prefix=""):
    controls = [row(
        form_button(
            CATEGORIES["favorites"], token, prefix + "shortcut_menu", "_0",
            type="primary" if menu == "favorites" else "default",
        ),
        form_button(
            "更多命令", token, prefix + "shortcut_menu", "_1",
            type="primary" if menu == "more" else "default",
        ),
    )]
    if menu == "more":
        controls.extend(actions(*(
            form_button(
                CATEGORIES[key], token, prefix + "category", f"_{index}",
                type="primary" if key == category else "default",
            )
            for index, key in enumerate(catalog) if key != "favorites"
        )))
    if menu == "closed" or (menu == "more" and category == "favorites"):
        return controls

    shortcuts = catalog[category]
    if shortcuts:
        hint = "点击快捷项立即发送。" if prefix else "点击快捷项立即发送；清空会话命令需确认。"
    else:
        hint = {
            "favorites": "在后台共用快捷命令中勾选常用命令。",
            "native": "当前终端不支持此分类的快捷项。",
        }.get(category, "此分类暂无快捷项。")
    controls.append(text_block(hint, muted=True))
    controls.extend(actions(*(
        form_button(item["label"], token, prefix + "shortcut", f"_{index}", disabled=not available)
        for index, item in enumerate(shortcuts) if not item.get("more") and not item.get("reset")
    )))
    more = [(str(index), item["label"]) for index, item in enumerate(shortcuts) if item.get("more")]
    if more:
        label = {"favorites": "更多常用命令", "tasks": "更多任务"}.get(category, "更多命令")
        controls.append(row(
            select("more_command", label, more),
            form_button("发送所选内容", token, prefix + "more", disabled=not available),
        ))
    for index, item in enumerate(shortcuts):
        if item.get("reset"):
            controls.append(row(form_button(
                item["label"], token, prefix + "shortcut", f"_{index}",
                type="danger", disabled=not available,
            )))
    return controls


def select(name, label, options, initial=None):
    result = {
        "tag": "select_static",
        "name": name,
        "placeholder": plain(label),
        "width": "fill",
        "options": [{"text": plain(label), "value": value} for value, label in options],
    }
    if initial is not None:
        result["initial_option"] = initial
    return result


def response(message, content=None, *, error=False):
    result = {"toast": {"type": "error" if error else "success", "content": message}}
    if content is not None:
        result["card"] = {"type": "raw", "data": content}
    return result


def screenshot_error(exc, *, uploading):
    if isinstance(exc, (Conflict, RestoreError)):
        return str(exc)
    if isinstance(exc, NotFound):
        return "目标终端或任务已不可用，请重新打开终端控制台。"
    if isinstance(exc, InputError):
        return f"未能截取目标窗口。{exc}"
    if isinstance(exc, httpx.RequestError):
        return "连接飞书失败，截图未能发送。请稍后重试。"
    if isinstance(exc, FeishuAPIError):
        if uploading and exc.code == 99991672:
            return "飞书应用缺少上传图片权限，请检查应用配置。"
        return "飞书未能处理截图请求，请稍后重试。"
    return "截图暂不可用，请稍后重试。"


class FeishuCards:
    def __init__(self, chat, send, *, clock=time.time, console_settings=None):
        self.chat, self.store, self.send, self.clock = chat, chat.store, send, clock
        self.manager = None
        self.terminal_controls = TerminalControls(self)
        self.resume = ResumeControls(self)
        from .feishu_autonomous import FeishuAutonomousControls
        from .feishu_development import DevelopmentControls

        self.development = DevelopmentControls(self, console_settings)
        self.autonomous = FeishuAutonomousControls(self)
        self.projects = FeishuProjectControls(self)
        self.project_suggestions = FeishuProjectSuggestions(self)

    def _context(self, settings, user_id, chat_id, **values):
        token = secrets.token_hex(16)
        context = {"app_id": settings.app_id, "user_id": user_id, "chat_id": chat_id, **values}
        context["bound_project"] = self.store.feishu_project(settings.app_id)
        if context["bound_project"]:
            context.setdefault("suggested_project", context["bound_project"]["project_id"])
        now = self.clock()
        kind = context.get("kind")
        if kind in PERSISTENT_CARD_KINDS:
            expires = FEISHU_CARD_NO_EXPIRY
        elif kind in CONFIRMATION_CARD_KINDS:
            expires = now + 120
        elif kind in QUEUED_CARD_KINDS:
            expires = now + 600
        else:
            expires = now + 24 * 3600
        self.store.save_feishu_card(token, context, expires, now)
        return token

    def _bound(self, settings, user_id, chat_id):
        return self.store.feishu_bound(settings.app_id, user_id, chat_id)

    def _project_text(self, terminal):
        if terminal.get("project_id"):
            try:
                project = self.store.get_project(terminal["project_id"])
                return f"项目：{project['name']}\n项目目录：{project['directory']}"
            except NotFound:
                pass
        return "项目：未分组"

    def _terminal_project_text(self, terminal_id):
        return self._project_text(self.store.get_terminal(terminal_id))

    def _project_name(self, terminal):
        if terminal.get("project_id"):
            try:
                return self.store.get_project(terminal["project_id"])["name"]
            except NotFound:
                pass
        return "未分组"

    @staticmethod
    def _terminal_name(terminal):
        return terminal.get("display_name") or terminal["title"] or terminal["terminal_id"]

    def _summary(self, terminal, *, agent=None):
        return terminal_summary(
            self._project_name(terminal), self._terminal_name(terminal), agent or terminal["agent"],
        )

    def _management(self, target, token, *, can_release):
        controls = [text_block("终端与项目")]
        controls.extend(
            actions(
                button("重新识别", token, "rescan"),
                button("临时置顶", token, "topmost"),
                button("新建终端", token, "new_terminal"),
                button("并行开发", token, "new_parallel"),
                button("新建项目", token, "new_project"),
                button("分配项目", token, "open_assign_project"),
            )
        )
        if development_tools := self.development.tools_entry(target["terminal_id"], token):
            controls.append(development_tools)
        controls.append(text_block("谨慎操作"))
        # Closing protection and recovery must remain visible outside the collapsed area.
        if not self.store.closing_terminal(target["terminal_id"]):
            controls.extend(self.terminal_controls.close_controls(target, token))
        controls.extend(release_controls(token, "force_release", "" if can_release else NO_TASK))
        return collapsed("终端管理", controls)

    def _details(self, target, *, task=None):
        text = f"{self._project_text(target)}\n终端：{self._terminal_name(target)}"
        text += f"\n识别状态：{STATES.get(target['screen_state'], '待识别')}"
        if target.get("reason"):
            reason = {
                "verified agent input draft": "输入框已有文字；发送新命令或任务前会自动清空。",
                "Codex input is not empty or cursor unavailable": (
                    "Codex 输入框已有草稿或无法读取光标，请在电脑确认后重新识别。"
                ),
                "agent identity not established from UIA": (
                    "当前文字无法确认 Agent 类型，请重新识别。"
                ),
                "UIA window sampling failed": "窗口读取失败，请重新识别。",
            }.get(target["reason"], target["reason"])
            text += f"\n识别原因：{reason}"
        if blocked := self.chat.submit_block_reason(target, target["agent"]):
            text += f"\n发送限制：{blocked}"
        if target.get("display_name") and target.get("title"):
            text += f"\n窗口标题：{target['title']}"
        if task:
            text += f"\n任务：{task['task_id']}\n状态：{TASK_STATES.get(task['status'], '处理中')}"
            text += f"\n任务内容：{task['instruction']}"
            if task.get("summary"):
                text += f"\n执行说明：{task['summary']}"
            if task.get("error"):
                text += f"\n错误信息：{task['error']}"
            if task.get("source") == "task_pool":
                text += f"\n原项目：{task['pool_project_name'] or '未分组'}"
        return collapsed("任务详情" if task else "终端详情", [text_block(text)])

    def _listing(self, settings, user_id, chat_id, page=0, *, replace_fixed=False):
        rows = self.store.list_terminals()
        project = self.store.feishu_project(settings.app_id)
        if project:
            rows = [
                r for r in rows if r.get("project_id") == project["project_id"] and r["visible"]
            ]
        project_order = {p["project_id"]: i for i, p in enumerate(self.store.list_projects())}
        rows.sort(key=lambda r: project_order.get(r.get("project_id"), len(project_order)))
        session = self.chat.conversations.setdefault(
            (settings.app_id, user_id, chat_id), Conversation()
        )
        session.targets = tuple(item["terminal_id"] for item in rows)
        session.listed_at = self.chat.clock()
        session.terminal_id = session.agent = ""
        page = max(0, min(page, max(0, (len(rows) - 1) // PAGE_SIZE)))
        shown = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
        token = self._context(
            settings,
            user_id,
            chat_id,
            kind="list",
            targets={r["terminal_id"]: r["agent"] for r in shown},
            replace_fixed=replace_fixed,
            fixed_terminal=self.store.feishu_terminal(settings.app_id),
        )
        elements = (
            [text_block("选择新终端后，将替换此机器人的固定终端。")]
            if replace_fixed else []
        )
        if project:
            try:
                bound = self.store.get_project(project["project_id"])
                elements.insert(0, text_block(f"绑定项目：{bound['name']}\n{bound['directory']}"))
            except NotFound:
                return self._console(settings, user_id, chat_id)
        project_details = {}
        previous_project = object()
        for index, item in enumerate(shown, page * PAGE_SIZE + 1):
            if item.get("project_id") != previous_project:
                elements.append(text_block("📁 " + self._project_name(item)))
                previous_project = item.get("project_id")
            if item.get("project_id"):
                project_details[item["project_id"]] = self._project_text(item)
            name = self._terminal_name(item)
            label = (
                "已预留"
                if item.get("current_task_id")
                else STATES.get(item["screen_state"], "待识别")
            )
            elements.append(
                terminal_list_row(
                    index, name, item["agent"], label,
                    button(
                        "改用此终端" if replace_fixed else "选择此终端",
                        token, "select", terminal_id=item["terminal_id"],
                    ),
                )
            )
        if not shown:
            elements.append(text_block(
                "该项目当前没有可见终端，请打开或新建终端并分配到此项目。" if project
                else "当前没有可见终端，请在电脑上打开 Windows Terminal。"
            ))
        if not project or not rows:
            elements.extend(self.project_suggestions.elements(settings, user_id, chat_id))
        if project_details:
            elements.append(
                collapsed("项目目录", [text_block(value) for value in project_details.values()])
            )
        navigation = []
        if page:
            navigation.append(button("上一页", token, "list", page=page - 1))
        if (page + 1) * PAGE_SIZE < len(rows):
            navigation.append(button("下一页", token, "list", page=page + 1))
        if navigation:
            elements.append(row(*navigation))
        if replace_fixed:
            elements.append(row(button("返回固定终端", token, "console")))
        elements.extend(
            [
                row(button("新建终端", token, "new_terminal", type="primary_filled"),
                    button("研发工作台", token, "mobile_board")),
                row(button("并行开发", token, "new_parallel")),
                row(
                    button("最近任务", token, "tasks"),
                    button("刷新终端", token, "rescan", page=page),
                ),
                collapsed(
                    "项目管理",
                    [
                        row(
                            button("新建项目", token, "new_project"),
                            button("项目排序", token, "project_sorting"),
                        )
                    ],
                ),
            ]
        )
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        return terminal_list_card(elements, page, pages)

    def _project_listing(self, settings, user_id, chat_id, page=0):
        projects = self.store.list_projects()
        page = max(0, min(page, max(0, (len(projects) - 1) // PAGE_SIZE)))
        shown = projects[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
        token = self._context(
            settings, user_id, chat_id, kind="project_list",
            project_targets=[p["project_id"] for p in shown],
        )
        elements = [text_block("选择此机器人绑定的项目，进入终端时仅显示该项目下的终端。")]
        for project in shown:
            elements.extend([
                text_block(f"{project['name']}\n{project['directory']}"),
                row(button(
                    f"绑定项目：{project['name']}", token, "bind_project",
                    project_id=project["project_id"],
                )),
            ])
        if not shown:
            elements.append(text_block("尚未配置项目，请先新建项目。"))
        navigation = []
        if page:
            navigation.append(button("上一页", token, "project_bind_list", page=page - 1))
        if (page + 1) * PAGE_SIZE < len(projects):
            navigation.append(button("下一页", token, "project_bind_list", page=page + 1))
        if navigation:
            elements.append(row(*navigation))
        elements.append(row(button("新建项目", token, "new_project")))
        return card("绑定项目", elements)

    def _recent(self, settings, user_id, chat_id):
        tasks = self.store.recent_feishu_tasks(settings.app_id, user_id, chat_id)
        elements = []
        for task in tasks:
            terminal = self.store.get_terminal(task["terminal_id"])
            token = self._context(
                settings,
                user_id,
                chat_id,
                kind="result",
                task_id=task["task_id"],
                terminal_id=task["terminal_id"],
                agent=task["agent"],
            )
            elements.append(
                row(
                    text_block(
                        f"{self._project_name(terminal)} · {self._terminal_name(terminal)}\n"
                        f"{TASK_STATES.get(task['status'], '处理中')} · "
                        f"{task['task_id'][:12]}"
                    ),
                    button("查看任务", token, "status"),
                )
            )
        if not tasks:
            elements.append(text_block("此私聊还没有通过卡片提交的任务。"))
        token = self._context(settings, user_id, chat_id, kind="list", targets={})
        elements.append(row(button("刷新任务", token, "tasks"), button("选择终端", token, "list")))
        return card("最近任务", elements)

    def open(self, settings, user_id, chat_id, message_id):
        if not self._bound(settings, user_id, chat_id):
            return {"ignored": True}
        content = self._console(settings, user_id, chat_id)
        self.send(settings, message_id, {"card": content})
        self.project_suggestions.auto(settings, content)
        return {"handled": True}

    def _console(self, settings, user_id, chat_id):
        project = self.store.feishu_project(settings.app_id)
        if project:
            try:
                self.store.get_project(project["project_id"])
            except NotFound:
                token = self._context(settings, user_id, chat_id, kind="project_unavailable")
                return card("绑定项目不可用", [
                    text_block("绑定的项目已删除，请重新选择项目。"),
                    row(button("更换绑定项目", token, "change_project")),
                ], "orange")
            targets = [
                r for r in self.store.list_terminals()
                if r.get("project_id") == project["project_id"] and r["visible"]
            ]
            if len(targets) == 1:
                target = targets[0]
                session = self.chat.conversations.setdefault(
                    (settings.app_id, user_id, chat_id), Conversation()
                )
                session.terminal_id, session.agent = target["terminal_id"], target["agent"]
                return self._workspace(settings, user_id, chat_id, target)
            return self._listing(settings, user_id, chat_id)
        fixed = self.store.feishu_terminal(settings.app_id)
        if not fixed:
            return self._listing(settings, user_id, chat_id)
        try:
            target = self._target(fixed["terminal_id"], fixed["agent"])
        except Conflict:
            token = self._context(settings, user_id, chat_id, kind="fixed_terminal")
            terminal = self.store.get_terminal(fixed["terminal_id"])
            return card("固定终端不可用", [
                text_block(f"此机器人固定使用：{self._terminal_name(terminal)}"),
                text_block("终端已关闭、不可见或 Agent 身份已变化，请恢复原终端或手动更换。"),
                row(button("更换固定终端", token, "change_fixed")),
                row(button("重新检查", token, "console")),
            ], "orange")
        return self._workspace(settings, user_id, chat_id, target)

    def _matches_fixed(self, settings, context):
        project = self.store.feishu_project(settings.app_id)
        if project:
            if context.get("bound_project") != project:
                return False
            try:
                self.store.get_project(project["project_id"])
                target = self.store.get_terminal(context["terminal_id"])
            except (NotFound, KeyError):
                return False
            return target.get("project_id") == project["project_id"]
        if context.get("bound_project"):
            return False
        fixed = self.store.feishu_terminal(settings.app_id)
        return not fixed or all(context.get(key) == fixed[key] for key in ("terminal_id", "agent"))

    def _unbind_confirmation(self, settings, user_id, chat_id):
        project = self.store.feishu_project(settings.app_id)
        if project:
            token = self._context(settings, user_id, chat_id, kind="unbind_confirmation")
            try:
                name = self.store.get_project(project["project_id"])["name"]
            except NotFound:
                name = project["project_id"]
            return card("确认解绑项目", [
                text_block(f"当前绑定项目：{name}"),
                text_block("解绑后保留私聊授权、终端进程、已提交任务与结果通知。"),
                row(button("确认解绑", token, "unbind_project", type="danger"),
                    button("取消", token, "cancel_unbind")),
            ], "orange")
        fixed = self.store.feishu_terminal(settings.app_id)
        token = self._context(
            settings,
            user_id,
            chat_id,
            kind="unbind_confirmation",
            fixed_terminal=fixed,
        )
        if not fixed:
            return card(
                "尚未绑定终端",
                [
                    text_block("此机器人当前没有固定终端。可点击聊天底部「绑定终端」选择。"),
                    row(button("返回控制台", token, "console")),
                ],
            )
        try:
            name = self._terminal_name(self.store.get_terminal(fixed["terminal_id"]))
        except NotFound:
            name = fixed["terminal_id"]
        return card(
            "确认解绑终端",
            [
                text_block(f"当前固定终端：{name}\n终端 ID：{fixed['terminal_id']}"),
                text_block(
                    "仅解除此机器人的固定终端关系。终端继续运行，已提交任务与结果通知保留。"
                ),
                row(
                    button("确认解绑", token, "unbind_terminal", type="danger"),
                    button("取消", token, "cancel_unbind"),
                ),
            ],
            "orange",
        )

    def _target(self, terminal_id, agent):
        target = next(
            (r for r in self.store.list_terminals() if r["terminal_id"] == terminal_id), None
        )
        if not target or not target["visible"] or target["agent"] != agent:
            raise Conflict("终端已关闭或身份已变化，请重新选择终端。")
        return target

    def _release_allowed(self, settings, user_id, chat_id, task_id, terminal_id):
        if not task_id:
            return False
        task = self.store.get_task(task_id)
        return task["terminal_id"] == terminal_id and self._bound(settings, user_id, chat_id)

    def _can_follow_up(self, settings, user_id, chat_id, terminal, task):
        if (
            not accepts_follow_ups(task)
            or not terminal["present"]
            or not terminal["visible"]
            or terminal["agent"] != task["agent"]
            or self.store.closing_terminal(terminal["terminal_id"])
        ):
            return False
        route = self.store.feishu_task_route(task["task_id"])
        return bool(route) and (route["app_id"], route["user_id"], route["chat_id"]) == (
            settings.app_id, user_id, chat_id,
        )

    def _workspace(
        self,
        settings,
        user_id,
        chat_id,
        target,
        *,
        default="",
        task_id="",
        category="favorites",
        shortcut_menu="closed",
        submission_token="",
        catalog=None,
        pool_id=None,
    ):
        quick_tasks = [task.model_dump() for task in settings.quick_tasks]
        catalog = (
            catalog
            if catalog is not None
            else shortcut_catalog(target["agent"], quick_tasks, settings.shortcut_catalogs)
        )
        if category not in catalog:
            category = next(iter(catalog))
        pool_items = self.store.list_task_pool(terminal_id=target["terminal_id"])
        if pool_id and pool_id not in {item["pool_id"] for item in pool_items}:
            raise Conflict("任务池模板已失效，请刷新卡片重新选择。")
        fixed = self.store.feishu_terminal(settings.app_id)
        project = self.store.feishu_project(settings.app_id)
        is_fixed = fixed and all(target[key] == fixed[key] for key in ("terminal_id", "agent"))
        current_task_id = target.get("current_task_id")
        follow_up = (
            current_task_id
            and not pool_id
            and (not fixed or is_fixed)
            and (not project or target.get("project_id") == project["project_id"])
            and self._can_follow_up(
                settings, user_id, chat_id, target, self.store.get_task(current_task_id)
            )
        )
        token = self._context(
            settings,
            user_id,
            chat_id,
            kind="workspace",
            terminal_id=target["terminal_id"],
            agent=target["agent"],
            task_id=task_id,
            follow_up_task_id=current_task_id if follow_up else "",
            release_task_id=current_task_id,
            quick_tasks=quick_tasks,
            shortcut_catalog=catalog,
            shortcut_category=category,
            shortcut_menu=shortcut_menu,
            shortcut_options="index",
            draft=default,
            submission_token=submission_token or secrets.token_hex(16),
            task_pool_items={item["pool_id"]: item["project_id"] for item in pool_items},
            pool_id=pool_id,
            pool_terminal_project_id=target.get("project_id"),
            fixed_terminal=fixed,
        )
        blocked = (
            "此机器人已固定到其他终端。若要改用此终端，请先点击「固定到此机器人」。"
            if fixed and not is_fixed else self.chat.submit_block_reason(target, target["agent"])
        )
        if project and target.get("project_id") != project["project_id"]:
            blocked = "此终端不属于机器人绑定的项目，请重新打开「终端」。"
        available = not blocked
        admission = "可追加需求" if follow_up else "可发送任务" if available else "暂不可发送"
        elements = [text_block(f"{self._summary(target)} · {admission}")]
        if is_fixed:
            elements.append(text_block("此机器人的固定终端 · 重启服务后仍保留", muted=True))
        if project:
            elements.append(text_block("此机器人已绑定项目 · 重启服务后仍保留", muted=True))
        if blocked and not follow_up:
            elements.append(text_block(f"发送限制：{blocked}"))
        elements.append(text_block(
            "也可在机器人私聊直接发送图片，交给当前选中的空闲终端分析。", muted=True
        ))
        if not target.get("project_id"):
            elements.extend(self.project_suggestions.elements(
                settings, user_id, chat_id, target["terminal_id"]
            ))
        if task_id:
            task = self.store.get_task(task_id)
            elements.append(
                text_block(f"最近任务 · {TASK_STATES.get(task['status'], '处理中')}", muted=True)
            )
        # Keep the panel in the form to receive category drafts and the selected more option.
        if follow_up:
            form_controls = task_entry(
                token, "可现在提交追加需求，提交后立即排队", default=default,
                label="追加需求", operation="follow_up",
            )
        else:
            label = "发送命令" if input_kind(target["agent"], default) == "command" else "发送任务"
            form_controls = task_entry(
                token, "填写任务或原生命令；快捷项点击后立即发送", default=default,
                label=label, disabled=not available,
            )
        form_controls.extend(shortcut_controls(
            token, catalog, category, shortcut_menu, available=available,
        ))
        if pool_items or pool_id:
            form_controls.insert(
                0,
                row(
                    select(
                        "task_pool",
                        "从任务池选择",
                        [("manual", "手动输入")]
                        + [
                            (item["pool_id"], f"{item['project_name']} · {item['title']}")
                            for item in pool_items
                        ],
                        pool_id or (pool_items[0]["pool_id"] if pool_items else "manual"),
                    ),
                    form_button("填入任务池", token, "pool_task"),
                ),
            )
        if pool_id:
            chosen = next(item for item in pool_items if item["pool_id"] == pool_id)
            elements.append(
                text_block(f"已选任务池：{chosen['title']} · 正文可修改，提交成功后移除")
            )
        controls = [terminal_preview(token)]
        if development_entry := self.development.entry(target["terminal_id"], token):
            controls.append(development_entry)
        if autonomous_entry := self.autonomous.entry(target, token):
            controls.append(autonomous_entry)
        controls.append(terminal_keys(token, target["agent"]))
        if self.store.closing_terminal(target["terminal_id"]):
            controls.extend(self.terminal_controls.close_controls(target, token))
        controls.append(self._management(target, token, can_release=bool(current_task_id)))
        controls.append(
            self._details(target, task=self.store.get_task(task_id) if task_id else None)
        )
        if not is_fixed and not project:
            controls.append(row(button(
                "绑定此项目" if target.get("project_id") else "固定到此机器人",
                token, "pin_terminal",
            )))
        if fixed:
            controls.append(row(button("更换固定终端", token, "change_fixed")))
        controls.append(row(
            button("查看状态", token, "status"),
            button("最近任务", token, "tasks"),
        ))
        return terminal_workspace(elements, form_controls, controls)

    def _submit_task(
        self,
        settings,
        user_id,
        chat_id,
        context,
        token,
        event_id,
        instruction,
        *,
        reset_confirmed=False,
    ):
        submission = context.get("submission_token", token)
        with self.store.lock:
            existing = self.store.feishu_task(
                event_id, "card:" + submission, event_namespace=settings.app_id
            )
            if existing:
                return response(
                    "此卡片的任务已提交，请勿重复发送。",
                    self.result_card(settings, user_id, chat_id, existing),
                )
            if not self._matches_fixed(settings, context):
                raise Conflict("此机器人已更换固定终端，请重新打开控制台。")
            target = self._target(context["terminal_id"], context["agent"])
            pool_id = context.get("pool_id")
            if pool_id and context.get("pool_terminal_project_id") != target.get("project_id"):
                raise Conflict("终端项目已变化，请刷新卡片重新选择任务池。")
            if blocked := self.chat.submit_block_reason(target, context["agent"]):
                raise Conflict(blocked)
            if (
                not isinstance(instruction, str)
                or not instruction.strip()
                or len(instruction) > 1000
            ):
                raise Conflict("任务正文不能为空或超过 1000 字。")
            request = TaskRequest(
                agent=context["agent"], terminal_id=context["terminal_id"], instruction=instruction
            )
            if resets_context(instruction) and not reset_confirmed:
                confirmation = self._context(
                    settings,
                    user_id,
                    chat_id,
                    kind="clear_confirmation",
                    terminal_id=context["terminal_id"],
                    agent=context["agent"],
                    instruction=instruction,
                    submission_token=submission,
                    pool_id=pool_id,
                    pool_terminal_project_id=context.get("pool_terminal_project_id"),
                )
                confirm = button(
                    f"确认发送 {instruction.split()[0]}", confirmation, "confirm_clear"
                )
                confirm["type"] = "danger"
                return response(
                    "请确认新建会话",
                    card(
                        "确认清空当前会话",
                        [
                            text_block(
                                f"{self._project_text(target)}\n"
                                f"终端：{target['title'] or target['terminal_id']}\n"
                                f"命令：{instruction.strip()}"
                            ),
                            text_block(
                                "此命令会重置当前对话上下文并开始新会话。确认后才会发送到所选终端。"
                            ),
                            row(confirm, button("返回终端列表", confirmation, "list")),
                        ],
                        "orange",
                    ),
                )
            task, _ = self.store.create_task(
                request,
                event_id=event_id,
                message_id="card:" + submission,
                event_namespace=settings.app_id,
                feishu_origin={k: context[k] for k in ("app_id", "user_id", "chat_id")},
                pool_id=pool_id,
            )
        session = self.chat.conversations.setdefault(
            (settings.app_id, user_id, chat_id), Conversation()
        )
        session.last_task_id = task["task_id"]
        return response(
            "命令已提交" if task["input_kind"] == "command" else "任务已提交",
            self.result_card(settings, user_id, chat_id, task["task_id"]),
        )

    def handle_action(self, settings, header, event):
        result = self._handle_action(settings, header, event)
        if content := result.get("card", {}).get("data"):
            self.project_suggestions.auto(settings, content)
        return result

    def _handle_action(self, settings, header, event):
        operation, context = None, None
        try:
            user_id = event["operator"]["open_id"]
            chat_id = event["context"]["open_chat_id"]
            if not isinstance(user_id, str) or not isinstance(chat_id, str):
                raise ValueError("invalid actor")
            action = event["action"]
            if event.get("host") != "im_message" or action.get("tag") != "button":
                return response("请点击卡片按钮。", error=True)
            value = action.get("value") or {}
            if not isinstance(value, dict):
                raise ValueError("invalid action")
            form_action = re.fullmatch(
                r"(submit|follow_up|category|shortcut_menu|more|shortcut|pool_task|status|screenshot|"
                r"create_terminal|assign_project|"
                r"project_open|project_location|project_up|project_jump|project_page|"
                r"project_drive|project_create|project_create_folder|"
                r"project_sort_save|development_submit|development_next|development_repair|resume_submit|"
                r"autonomous_plan_submit|autonomous_manual_submit|fleet_autonomous_submit|"
                r"fleet_submit|fleet_group_submit|fleet_shortcut_menu|fleet_category|"
                r"fleet_shortcut|fleet_more)"
                r"_([0-9a-f]{32})(?:_(\d+))?",
                action.get("name") or "",
            )
            operation = form_action[1] if form_action else value.get("action")
            token = form_action[2] if form_action else value.get("token")
            if form_action and operation.startswith("fleet_") and form_action[3] is not None:
                value = {**value, "index": int(form_action[3])}
            if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
                raise ValueError("invalid token")
            context = self.store.feishu_card(token, self.clock())
            if operation == "group_initialize" and self.chat.fleet:
                message_id = event["context"]["open_message_id"]
                if not isinstance(message_id, str) or not 1 <= len(message_id) <= 200:
                    raise ValueError("invalid message id")
                return self.chat.fleet.group_initialize_action(
                    settings, (settings.app_id, user_id, chat_id), context, message_id,
                )
            if operation == "group_unbind_confirm" and self.chat.fleet:
                return self.chat.fleet.group_unbind_action(
                    settings, (settings.app_id, user_id, chat_id), context,
                )
            if operation == "group_console_open" and self.chat.fleet:
                return self.chat.fleet.group_console_action(
                    settings, (settings.app_id, user_id, chat_id), context, value, header,
                )
            if (
                isinstance(operation, str) and operation.startswith("group_bind_")
                and self.chat.fleet
            ):
                return self.chat.fleet.group_binding_action(
                    settings, (settings.app_id, user_id, chat_id), context, operation, value,
                    event["context"].get("open_message_id"),
                )
            if context and (context["app_id"], context["user_id"], context["chat_id"]) != (
                settings.app_id, user_id, chat_id,
            ):
                return response(
                    "此卡片不属于当前用户或会话，请重新发送「终端」打开自己的卡片。", error=True,
                )
            if context and context.get("group_route_id"):
                if (
                    isinstance(operation, str) and operation.startswith("fleet_")
                    and self.chat.fleet
                ):
                    with self.store.transaction():
                        return self.chat.fleet.action(
                            settings, context, operation, value, action.get("form_value") or {},
                            token, event_id=header.get("event_id"),
                        )
                return response("请重新打开项目群卡片。", error=True)
            if not self._bound(settings, user_id, chat_id):
                return response(
                    "此私聊未获授权或授权已撤销，请在本机重新生成绑定码完成授权。", error=True,
                )
            if not context:
                return response(
                    "卡片已过期或失效，请点击菜单「终端」或发送「终端」重新打开。", error=True,
                )
            if isinstance(operation, str) and operation.startswith("fleet_") and self.chat.fleet:
                return self.chat.fleet.action(
                    settings, context, operation, value, action.get("form_value") or {}, token,
                    event_id=header.get("event_id"),
                )
            if isinstance(operation, str) and operation.startswith("mobile_"):
                from .feishu_mobile import handle

                return handle(self, settings, context, token, operation, value)
            if isinstance(operation, str) and operation.startswith("autonomous_"):
                return self.autonomous.handle(
                    settings,
                    context,
                    token,
                    operation,
                    value,
                    action.get("form_value") or {},
                )
            if handled := self.development.handle(
                settings, header, event, context, token, operation
            ):
                return handled
            if handled := self.project_suggestions.handle(
                settings, header, event, context, token, operation
            ):
                return handled
            if handled := self.resume.handle(settings, header, event, context, token, operation):
                return handled
            if operation in {"menu_open", "menu_key", "menu_refresh"}:
                kinds = {"workspace", "result"} if operation == "menu_open" else {"terminal_menu"}
                if context["kind"] not in kinds:
                    raise ValueError("wrong menu context")
                if not self._matches_fixed(settings, context):
                    raise Conflict("机器人的终端或项目绑定已变化，请重新打开控制台。")
                key = value.get("key") if operation == "menu_key" else None
                if operation == "menu_key" and key not in MENU_KEYS:
                    raise ValueError("invalid menu key")
                request_id = header["event_id"]
                if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
                    raise ValueError("invalid event id")
                self.send(settings, event["context"]["open_message_id"], {
                    "terminal_menu": token, "key": key, "request_id": request_id,
                    "queued_at": self.clock(),
                })
                return response("正在获取终端画面。" if key is None else "已请求操作终端菜单。")
            if operation == "console":
                return response("控制台已刷新", self._console(settings, user_id, chat_id))
            if operation in {"change_project", "project_bind_list"}:
                page = value.get("page", 0)
                if not isinstance(page, int) or isinstance(page, bool):
                    raise ValueError("invalid page")
                return response(
                    "请选择绑定项目", self._project_listing(settings, user_id, chat_id, page)
                )
            if operation == "bind_project":
                project_id = value.get("project_id")
                if context.get("kind") != "project_list" or project_id not in context.get(
                    "project_targets", []
                ):
                    raise ValueError("project outside card")
                self.store.set_feishu_project(
                    settings.app_id, project_id, expected=context.get("bound_project")
                )
                for key in list(self.chat.conversations):
                    if key[0] == settings.app_id:
                        del self.chat.conversations[key]
                return response("已绑定项目", self._console(settings, user_id, chat_id))
            if operation == "unbind_project":
                if context.get("kind") != "unbind_confirmation":
                    raise ValueError("wrong unbind context")
                self.store.clear_feishu_project(
                    settings.app_id, expected=context.get("bound_project")
                )
                for key in list(self.chat.conversations):
                    if key[0] == settings.app_id:
                        del self.chat.conversations[key]
                return response("已解绑项目", self._console(settings, user_id, chat_id))
            if operation in {"unbind_terminal", "cancel_unbind"}:
                if context.get("kind") != "unbind_confirmation":
                    raise ValueError("wrong unbind context")
                if operation == "cancel_unbind":
                    self.store.db.execute(
                        "DELETE FROM feishu_card_contexts WHERE token=?", (token,)
                    )
                    return response("已取消解绑", self._console(settings, user_id, chat_id))
                self.store.clear_feishu_terminal(
                    settings.app_id,
                    expected=context.get("fixed_terminal"),
                )
                for key in list(self.chat.conversations):
                    if key[0] == settings.app_id:
                        del self.chat.conversations[key]
                return response("已解绑终端", self._console(settings, user_id, chat_id))
            if operation == "change_fixed":
                return response(
                    "请选择新的固定终端",
                    self._listing(settings, user_id, chat_id, replace_fixed=True),
                )
            if operation == "pin_terminal":
                if context.get("kind") != "workspace":
                    raise ValueError("wrong pin context")
                target = self._target(context["terminal_id"], context["agent"])
                if target.get("project_id"):
                    self.store.set_feishu_project(
                        settings.app_id, target["project_id"],
                        expected=context.get("bound_project"),
                    )
                    for key in list(self.chat.conversations):
                        if key[0] == settings.app_id:
                            del self.chat.conversations[key]
                    return response("已绑定项目", self._console(settings, user_id, chat_id))
                self.store.set_feishu_terminal(
                    settings.app_id,
                    target["terminal_id"],
                    target["agent"],
                    expected=context.get("fixed_terminal"),
                )
                return response(
                    "已固定到此机器人，可通过卡片随时更换",
                    self._workspace(settings, user_id, chat_id, target),
                )
            if handled := self.projects.handle(settings, header, event, context, token, operation):
                return handled
            if handled := self.terminal_controls.handle(
                settings, header, event, context, token, operation
            ):
                return handled
            if operation == "list":
                page = value.get("page", 0)
                if not isinstance(page, int) or isinstance(page, bool):
                    raise ValueError("invalid page")
                return response(
                    "终端列表已刷新",
                    self._listing(
                        settings,
                        user_id,
                        chat_id,
                        page,
                        replace_fixed=context.get("replace_fixed", False),
                    ),
                )
            if operation == "rescan":
                if context.get("kind") not in {"list", "workspace", "result"}:
                    raise ValueError("wrong rescan context")
                page = value.get("page", 0)
                if not isinstance(page, int) or isinstance(page, bool) or page < 0:
                    raise ValueError("invalid page")
                self.send(
                    settings,
                    event["context"]["open_message_id"],
                    {
                        "rescan": token,
                        "page": page,
                        "request_id": header["event_id"],
                        "queued_at": self.clock(),
                    },
                )
                return response("已请求重新识别，完成后发送最新状态。")
            if operation in {"key", "topmost"}:
                if context.get("kind") not in {"workspace", "result"}:
                    raise ValueError("wrong terminal action context")
                if not self._matches_fixed(settings, context):
                    raise Conflict("此机器人已更换固定终端，请重新打开控制台。")
                request_id = header["event_id"]
                if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
                    raise ValueError("invalid event id")
                payload = {
                    "terminal_key" if operation == "key" else "topmost": token,
                    "request_id": request_id,
                    "queued_at": self.clock(),
                }
                if operation == "key":
                    key = value.get("key")
                    if key not in {"up", "down", "esc", "enter", "ctrl_c"}:
                        raise ValueError("invalid terminal key")
                    payload["key"] = key
                self.send(settings, event["context"]["open_message_id"], payload)
                return response(
                    "已请求发送快捷键。"
                    if operation == "key"
                    else "已请求将窗口临时调到前台，完成后刷新终端卡片。"
                )
            if operation == "tasks":
                return response("任务列表已刷新", self._recent(settings, user_id, chat_id))
            if operation in {"force_release", "confirm_force_release"}:
                expected = {"workspace", "result"} if operation == "force_release" else {"release"}
                if context.get("kind") not in expected:
                    raise Conflict("此卡片无权释放该任务，请刷新终端状态。")
                terminal_id = context["terminal_id"]
                task_id = context.get("release_task_id")
                if not self._matches_fixed(settings, context):
                    raise Conflict("机器人的终端或项目绑定已变化，请重新打开控制台。")
                if context["kind"] == "workspace":
                    task_id = next(
                        (
                            terminal["current_task_id"]
                            for terminal in self.store.list_terminals(include_closed=True)
                            if terminal["terminal_id"] == terminal_id
                        ),
                        None,
                    )
                    if not task_id:
                        return response("当前终端没有任务占用。请查看截图确认窗口状态后刷新卡片。")
                    if task_id != context.get("release_task_id"):
                        raise Conflict("占用任务已变化，请刷新终端状态后重新确认。")
                if not self._release_allowed(settings, user_id, chat_id, task_id, terminal_id):
                    raise Conflict("此卡片无权释放该任务，请刷新终端状态。")
                task = self.store.get_task(task_id)
                if not task["reserved"]:
                    raise Conflict("此任务的占用已解除，请刷新终端状态。")
                if operation == "confirm_force_release":
                    self.send(
                        settings,
                        event["context"]["open_message_id"],
                        {"force_release": token},
                    )
                    return response("已请求强制释放，处理后将发送最新状态。")
                terminal = self.store.get_terminal(context["terminal_id"])
                confirmation = self._context(
                    settings,
                    user_id,
                    chat_id,
                    kind="release",
                    terminal_id=context["terminal_id"],
                    agent=context["agent"],
                    release_task_id=task["task_id"],
                )
                confirm = button("确认强制释放", confirmation, "confirm_force_release")
                confirm["type"] = "danger"
                return response(
                    "请确认要释放的占用任务",
                    card(
                        "确认强制释放",
                        [
                            text_block(
                                f"{self._project_text(terminal)}\n"
                                f"终端：{terminal['title'] or task['terminal_id']}\n"
                                f"任务：{task['task_id']}\n"
                                f"状态：{TASK_STATES.get(task['status'], '处理中')}"
                            ),
                            text_block(
                                "可释放来自其他机器人或渠道的任务占用。"
                                "将停止此任务的跟踪并解除窗口占用。不会中断终端中的执行，"
                                "也不会重发任务。终端仍忙时无法发送新任务。"
                            ),
                            row(confirm, button("返回终端列表", confirmation, "list")),
                        ],
                        "orange",
                    ),
                )
            if operation == "select":
                if context.get("kind") != "list":
                    raise ValueError("wrong selection context")
                terminal_id = value.get("terminal_id")
                agent = context.get("targets", {}).get(terminal_id)
                if agent is None:
                    raise ValueError("target outside card")
                target = self._target(terminal_id, agent)
                if self.store.feishu_project(settings.app_id) and not self._matches_fixed(
                    settings, {**context, "terminal_id": terminal_id, "agent": agent}
                ):
                    raise Conflict("终端所属项目已变化，请重新打开控制台。")
                if context.get("replace_fixed"):
                    self.store.set_feishu_terminal(
                        settings.app_id,
                        terminal_id,
                        agent,
                        expected=context.get("fixed_terminal"),
                    )
                key = (settings.app_id, user_id, chat_id)
                session = self.chat.conversations.setdefault(key, Conversation())
                session.terminal_id, session.agent = terminal_id, agent
                return response(
                    "已更换固定终端" if context.get("replace_fixed") else "已选择终端",
                    self._workspace(settings, user_id, chat_id, target),
                )
            if operation == "confirm_clear":
                if context.get("kind") != "clear_confirmation":
                    raise ValueError("wrong confirmation context")
                return self._submit_task(
                    settings,
                    user_id,
                    chat_id,
                    context,
                    token,
                    header["event_id"],
                    context["instruction"],
                    reset_confirmed=True,
                )
            if context.get("kind") not in {"workspace", "result"} and not (
                context.get("kind") == "history"
                and operation in {"history_screenshot", "screenshot"}
            ):
                raise ValueError("wrong card kind")
            if operation == "follow_up":
                return self._submit_follow_up(
                    settings, user_id, chat_id, context, token, header["event_id"],
                    (action.get("form_value") or {}).get("instruction"),
                )
            if operation == "submit":
                if context["kind"] != "workspace":
                    raise ValueError("wrong submit context")
                return self._submit_task(
                    settings,
                    user_id,
                    chat_id,
                    context,
                    token,
                    header["event_id"],
                    action.get("form_value", {}).get("instruction"),
                )
            if operation == "pool_task":
                if context["kind"] != "workspace":
                    raise ValueError("wrong pool context")
                fields = action.get("form_value") or {}
                pool_id = fields.get("task_pool")
                target = self._target(context["terminal_id"], context["agent"])
                if context.get("pool_terminal_project_id") != target.get("project_id"):
                    raise Conflict("终端项目已变化，请刷新卡片重新选择任务池。")
                if pool_id == "manual":
                    pool_id = None
                    default = fields.get("instruction", context.get("draft", ""))
                    if not isinstance(default, str) or len(default) > 1000:
                        raise ValueError("invalid draft")
                else:
                    if not isinstance(pool_id, str) or pool_id not in context.get(
                        "task_pool_items", {}
                    ):
                        raise ValueError("pool option outside card")
                    current = next(
                        (
                            item
                            for item in self.store.list_task_pool(terminal_id=target["terminal_id"])
                            if item["pool_id"] == pool_id
                        ),
                        None,
                    )
                    if not current or current["project_id"] != context["task_pool_items"][pool_id]:
                        raise Conflict("任务池模板已领取或项目已变化，请刷新卡片重新选择。")
                    default = current["instruction"]
                return response(
                    "已预填，正文可修改，请确认后发送" if pool_id else "已切换手动输入",
                    self._workspace(
                        settings,
                        user_id,
                        chat_id,
                        target,
                        default=default,
                        pool_id=pool_id,
                        category=context.get("shortcut_category", "favorites"),
                        shortcut_menu=context.get("shortcut_menu", "closed"),
                        task_id=context.get("task_id", ""),
                        submission_token=context.get("submission_token", token),
                        catalog=context.get("shortcut_catalog"),
                    ),
                )
            if operation in {"category", "shortcut_menu", "more", "shortcut"}:
                if context["kind"] != "workspace":
                    raise ValueError("wrong shortcut context")
                fields = action.get("form_value") or {}
                category = context["shortcut_category"]
                if operation == "shortcut_menu":
                    default = fields.get("instruction", context.get("draft", ""))
                    if not isinstance(default, str) or len(default) > 1000:
                        raise ValueError("invalid draft")
                    if not form_action or form_action[3] not in {"0", "1"}:
                        raise ValueError("shortcut menu outside card")
                    category = "favorites"
                    shortcut_menu = "favorites" if form_action[3] == "0" else "more"
                elif operation == "category":
                    categories = list(context["shortcut_catalog"])
                    default = fields.get("instruction", context.get("draft", ""))
                    if not isinstance(default, str) or len(default) > 1000:
                        raise ValueError("invalid draft")
                    if form_action and form_action[3] is not None:
                        index = int(form_action[3])
                        if not 0 <= index < len(categories):
                            raise ValueError("category outside card")
                        category = categories[index]
                    else:
                        category = fields.get("shortcut_category")
                    if not isinstance(category, str) or category not in categories:
                        raise ValueError("invalid category")
                    shortcut_menu = "favorites" if category == "favorites" else "more"
                else:
                    shortcuts = context["shortcut_catalog"][category]
                    if operation == "shortcut":
                        if not form_action or form_action[3] is None:
                            raise ValueError("invalid shortcut")
                        index = int(form_action[3])
                        if not 0 <= index < len(shortcuts) or shortcuts[index].get("more"):
                            raise ValueError("shortcut outside card")
                        default = shortcuts[index]["instruction"]
                    else:
                        option = fields.get("more_command")
                        allowed = {
                            (
                                item["instruction"]
                                if category == "native"
                                and context.get("shortcut_options") != "index"
                                else str(index)
                            ): item
                            for index, item in enumerate(shortcuts)
                            if item.get("more")
                        }
                        if not isinstance(option, str) or option not in allowed:
                            raise ValueError("option outside card")
                        default = allowed[option]["instruction"]
                    return self._submit_task(
                        settings,
                        user_id,
                        chat_id,
                        {**context, "pool_id": None},
                        token,
                        header["event_id"],
                        default,
                    )
                target = self._target(context["terminal_id"], context["agent"])
                return response(
                    "分类已切换，草稿已保留",
                    self._workspace(
                        settings,
                        user_id,
                        chat_id,
                        target,
                        default=default,
                        category=category,
                        shortcut_menu=shortcut_menu,
                        task_id=context.get("task_id", ""),
                        submission_token=context.get("submission_token", token),
                        catalog=context.get("shortcut_catalog"),
                        pool_id=context.get("pool_id"),
                    ),
                )
            if operation == "history_screenshot":
                if context.get("kind") not in {"workspace", "result", "history"}:
                    raise ValueError("wrong history context")
                request_id = header["event_id"]
                if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
                    raise ValueError("invalid event id")
                self.send(
                    settings,
                    event["context"]["open_message_id"],
                    {
                        "history_screenshot": token,
                        "request_id": request_id,
                        "queued_at": self.clock(),
                    },
                )
                return response(
                    "已请求更早3页，完成后回到底部并发送到此私聊。"
                    if context.get("history_cursor")
                    else "已请求最近3屏长截图，完成后回到底部并发送到此私聊。"
                )
            if operation == "terminal_text":
                self.send(
                    settings,
                    event["context"]["open_message_id"],
                    {"terminal_text": context, "request_id": header["event_id"]},
                )
                return response("已请求文字，稍后发送到此私聊。")
            if operation == "screenshot":
                self.send(
                    settings,
                    event["context"]["open_message_id"],
                    {"screenshot": context, "request_id": header["event_id"]},
                )
                return response("已请求截图，稍后发送到此私聊。")
            if operation == "status" and context.get("task_id") and context["kind"] == "result":
                draft = (action.get("form_value") or {}).get("instruction", "")
                if not isinstance(draft, str) or len(draft) > 1000:
                    raise ValueError("invalid draft")
                return response(
                    "状态已刷新",
                    self.result_card(
                        settings, user_id, chat_id, context["task_id"], draft=draft,
                        submission_token=context.get("submission_token", token),
                    ),
                )
            if operation == "new_task" and self.store.feishu_terminal(settings.app_id):
                return response("已打开终端", self._console(settings, user_id, chat_id))
            target = self._target(context["terminal_id"], context["agent"])
            if operation in {"preset", "new_task", "status"}:
                default = context.get("draft", "") if operation == "status" else ""
                if operation == "status" and context["kind"] == "workspace":
                    default = (action.get("form_value") or {}).get("instruction", default)
                    if not isinstance(default, str) or len(default) > 1000:
                        raise ValueError("invalid draft")
                if operation == "preset":
                    index = value.get("index")
                    tasks = context.get("quick_tasks", [])
                    if (
                        not isinstance(index, int)
                        or isinstance(index, bool)
                        or not 0 <= index < len(tasks)
                    ):
                        raise ValueError("invalid preset")
                    default = tasks[index]["instruction"]
                return response(
                    "请填写并确认任务" if default else "状态已刷新",
                    self._workspace(
                        settings,
                        user_id,
                        chat_id,
                        target,
                        default=default,
                        task_id=context.get("task_id", ""),
                        category=(
                            "favorites" if operation == "new_task"
                            else context.get("shortcut_category", "favorites")
                        ),
                        shortcut_menu=(
                            "closed" if operation == "new_task"
                            else context.get("shortcut_menu", "closed")
                        ),
                        submission_token=(
                            ""
                            if operation == "new_task"
                            else context.get("submission_token", token)
                        ),
                        catalog=None
                        if operation == "new_task"
                        else context.get("shortcut_catalog"),
                        pool_id=context.get("pool_id") if operation == "status" else None,
                    ),
                )
            raise ValueError("unknown action")
        except Conflict as exc:
            return response(str(exc), error=True)
        except (KeyError, TypeError, ValueError, NotFound, ValidationError) as exc:
            log.warning(
                "Feishu card callback rejected operation=%s kind=%s error_type=%s",
                operation,
                context.get("kind") if context else None,
                type(exc).__name__,
            )
            return response("卡片操作无效，请重新打开「终端」后重试。", error=True)

    def handle_menu(self, settings, header, event):
        event_key = event.get("event_key")
        if event_key not in {
            "terminal_console",
            "terminal_tasks",
            "terminal_bind",
            "terminal_unbind",
            "project_bind",
            "project_unbind",
            "terminal_parallel",
            "terminal_workbench",
        }:
            return {"ignored": True}
        try:
            user_id = event["operator"]["operator_id"]["open_id"]
            chat_id = self.store.feishu_private_chat(settings.app_id, user_id)
            if not chat_id:
                return {"ignored": True}
            claim = f"feishu-menu:{settings.app_id}:{user_id}:{event_key}:{header['event_id']}"
            if not self.store.claim_capture_request(claim, self.clock()):
                return {"handled": True, "duplicate": True}
            if event_key in {"terminal_bind", "project_bind"}:
                content = self._project_listing(settings, user_id, chat_id)
            elif event_key in {"terminal_unbind", "project_unbind"}:
                content = self._unbind_confirmation(settings, user_id, chat_id)
            elif event_key == "terminal_workbench":
                from .feishu_mobile import board

                content = board(self, settings, user_id, chat_id)
            elif event_key == "terminal_tasks":
                content = self._recent(settings, user_id, chat_id)
            elif event_key == "terminal_parallel":
                content = self.terminal_controls.create_form(
                    settings, user_id, chat_id, parallel=True
                )
            else:
                content = self._console(settings, user_id, chat_id)
            try:
                self.send(
                    settings,
                    "",
                    {
                        "chat_id": chat_id,
                        "card": content,
                        "uuid": header["event_id"],
                    },
                )
            except FeishuBusy:
                self.store.release_capture_request(claim)
                raise
            self.project_suggestions.auto(settings, content)
            return {"handled": True}
        except (KeyError, TypeError):
            return {"ignored": True}

    def _submit_follow_up(self, settings, user_id, chat_id, context, token, event_id, instruction):
        previous_id = context.get("follow_up_task_id")
        if not previous_id:
            raise Conflict("此卡片无法追加需求，请刷新任务状态。")
        submission = context.get("submission_token", token)
        with self.store.lock:
            if self.store.feishu_task(
                event_id, "follow_up:" + submission, event_namespace=settings.app_id
            ):
                return response("此需求已提交。")
            if not self._matches_fixed(settings, context):
                raise Conflict("终端或项目绑定已变化，请重新打开控制台。")
            self._target(context["terminal_id"], context["agent"])
            if (
                not isinstance(instruction, str)
                or not instruction.strip()
                or len(instruction) > 1000
            ):
                raise Conflict("需求正文不能为空或超过 1000 字。")
            request = TaskRequest(
                agent=context["agent"], terminal_id=context["terminal_id"], instruction=instruction
            )
            self.store.create_task(
                request,
                event_id=event_id,
                message_id="follow_up:" + submission,
                event_namespace=settings.app_id,
                feishu_origin={k: context[k] for k in ("app_id", "user_id", "chat_id")},
                follow_up_to=previous_id,
            )
        return response(
            "追加需求已提交，当前任务完成后将按顺序执行。",
            self.result_card(settings, user_id, chat_id, previous_id),
        )

    def result_card(
        self, settings, user_id, chat_id, task_id, image_key="", *,
        task_snapshot=None, image_upload_failed=False, delivery_retry=False,
        draft="", submission_token="",
    ):
        route = self.store.feishu_task_route(task_id)
        if not route or (route["app_id"], route["user_id"], route["chat_id"]) != (
            settings.app_id,
            user_id,
            chat_id,
        ):
            raise NotFound("task is outside this conversation")
        task = task_snapshot if task_snapshot is not None else self.store.get_task(task_id)
        image_key = image_key or route["image_key"]
        terminal = self.store.get_terminal(task["terminal_id"])
        follow_up = self._can_follow_up(settings, user_id, chat_id, terminal, task)
        token = self._context(
            settings,
            user_id,
            chat_id,
            kind="result",
            terminal_id=task["terminal_id"],
            agent=task["agent"],
            task_id=task_id,
            release_task_id=task_id,
            follow_up_task_id=task_id if follow_up else "",
            submission_token=submission_token or secrets.token_hex(16),
        )
        if (
            task["status"] == "COMPLETED"
            and task["development_workspace"]
            and task["instruction"] == DEVELOPMENT_RESET_COMMAND
            and self.store._rows(
                "SELECT 1 FROM development_operations o JOIN development_workspaces w "
                "ON o.workspace_id=w.workspace_id WHERE o.operation_id=? "
                "AND o.action IN ('next','reset') AND w.branch=? AND w.reset_required=0",
                (task_id, task["development_branch"]),
            )
        ):
            return card(
                "新会话已就绪",
                [
                    text_block(f"终端：{self._terminal_name(terminal)}"),
                    text_block(f"可以发送新需求。\n当前需求分支：{task['development_branch']}"),
                    row(button("发送新需求", token, "new_task", type="primary_filled")),
                ],
                "green",
            )
        if task["status"] == "COMPLETED" and image_key:
            merge_entry = self.development.result_entry(
                settings, user_id, chat_id, task["terminal_id"], task
            )
            return completed_result_card(
                image_key, button("新任务", token, "new_task", type="primary_filled"),
                button("查看任务结果", token, "terminal_text"),
                history=button("截取最近3屏", token, "history_screenshot"),
                extra=(merge_entry,) if merge_entry else (),
            )
        if task["status"] == "COMPLETED":
            controls = [
                button("继续任务", token, "new_task", type="primary_filled"),
                button("查看任务结果", token, "terminal_text"),
            ]
            if task["screenshot_status"] == "captured":
                notice = (
                    "截图上传失败，可点击「查看截图」重试。"
                    if image_upload_failed else "点击「查看截图」加载结果截图。"
                )
                controls.append(button("查看截图", token, "screenshot"))
            else:
                failure = ScreenshotFailure.__members__.get(task["screenshot_error"])
                notice = "结果截图不可用。"
                if task["screenshot_status"] == "pruned":
                    notice = "结果截图已按保留天数清理，可以查看任务文字。"
                elif failure is not None:
                    notice += SCREENSHOT_FAILURE_MESSAGES[failure]
                if terminal["present"]:
                    controls.append(button("截取当前终端", token, "history_screenshot"))
            return card("结果截图", [text_block(notice, muted=True), *actions(*controls)], "green")
        status = TASK_STATES.get(task["status"], "处理中")
        uncertain = task["summary"] == UNCERTAIN_TRACKING and task["status"] == "RUNNING"
        long_running = task.get("tracking_overdue") and task["status"] in {"SENDING", "RUNNING"}
        if long_running:
            status = "执行时间较长，继续跟踪"
        elif uncertain:
            status = "执行状态待确认（继续跟踪）"
        if task["duration_seconds"] is not None:
            status += f" · 已跟踪 {task['duration_seconds']:g} 秒"
        elements = [text_block(status)]
        elements.append(text_block(self._summary(terminal, agent=task["agent"]), muted=True))
        if task["status"] == "NEEDS_MANUAL_CHECK":
            reasons = {
                "service restarted": "服务重启后无法恢复可靠的跟踪信息。",
                "monitoring checkpoint missing": "服务重启后缺少跟踪记录，无法安全恢复监控。",
                "execution/completion cannot be reliably confirmed": (
                    "无法可靠确认终端是否正在执行或已经完成。"
                ),
                "cannot read target terminal": "无法读取目标终端画面。",
                "window enumeration unavailable": "暂时无法读取终端窗口列表。",
                "operation uncertain": "终端操作结果不确定，指令不会自动重发。",
                "project Agent Hook: interrupted": "Agent 报告本次执行被中断。",
            }
            reason = next(
                (message for prefix, message in reasons.items()
                 if task["summary"].startswith(prefix)),
                "未取得可靠的执行结果，需要人工检查终端。",
            )
            elements.append(text_block(f"原因：{reason}", muted=True))
        elif uncertain:
            elements.append(text_block(
                "暂时无法识别执行状态，终端可能仍在执行；监控会继续等待完成证据，请勿重复提交。",
                muted=True,
            ))
        if long_running:
            elements.append(text_block(
                "已超过设定的等待时间，仍在跟踪原任务；确认完成后会自动发送结果，请勿重复提交。",
                muted=True,
            ))
        if route["attempts"] and route["last_status"] != task["status"]:
            elements.append(
                text_block(
                    "上次通知发送失败，本次为重试通知。" if delivery_retry
                    else "飞书通知发送失败，正在自动重试；请以当前任务状态为准。",
                    muted=True,
                )
            )
        if task.get("source") == "task_pool":
            elements.append(text_block(f"来源：任务池 · {task['pool_title']}", muted=True))
        if follow_up:
            elements.append({
                "tag": "form",
                "name": "follow_up_form",
                "vertical_spacing": "8px",
                "elements": [
                    instruction_input("补充需求", "可现在提交追加需求，提交后立即排队", draft),
                    row(
                        form_button("追加需求", token, "follow_up", type="primary_filled"),
                        form_button("刷新状态", token, "status"),
                    ),
                ],
            })
        screenshot = []
        if image_key:
            screenshot.append(
                {
                    "tag": "img",
                    "img_key": image_key,
                    "alt": plain("终端执行结果截图"),
                    "preview": True,
                    "scale_type": "fit_horizontal",
                }
            )
        if task["input_kind"] == "command":
            if task["status"] == "COMPLETED":
                notice = "命令已完成，已确认终端稳定回到可输入状态。"
            elif task["status"] == "COMMAND_SENT":
                notice = "仅确认命令已发送，不代表命令执行成功。请查看截图核对；菜单需在终端操作。"
            elif task["status"] in {"FAILED", "TIMEOUT"}:
                notice = TASK_HINTS[task["status"]]
            elif task["status"] in {"NEEDS_MANUAL_CHECK", "CANCELLED"}:
                notice = "命令未确认完成，终端可能仍在执行。请查看截图并检查终端。"
            elif task["status"] == "WAITING_APPROVAL":
                notice = "命令正在等待确认，请在电脑上处理后刷新状态。"
            elif task["status"] != "RUNNING":
                notice = TASK_HINTS.get(task["status"], "请刷新状态查看进度。")
            else:
                notice = "正在跟踪命令响应，返回稳定输入状态后通知完成；菜单需在终端操作。"
            elements.append(text_block(notice, muted=True))
        elif not uncertain and not long_running:
            elements.append(
                text_block(TASK_HINTS.get(task["status"], "请刷新状态查看进度。"), muted=True)
            )
        if task["status"] in {
            "FAILED",
            "TIMEOUT",
            "WAITING_APPROVAL",
            "NEEDS_MANUAL_CHECK",
            "CANCELLED",
            "COMMAND_SENT",
        }:
            primary = button("查看截图", token, "screenshot", type="primary_filled")
            secondary = [] if follow_up else [button("刷新状态", token, "status")]
        else:
            primary = (
                None if follow_up else button("刷新状态", token, "status", type="primary_filled")
            )
            secondary = [button("查看截图", token, "screenshot")]
        if task["status"] == "FAILED" and task["result_summary"]:
            secondary.append(button("查看任务结果", token, "terminal_text"))
        elif task["status"] == "COMMAND_SENT":
            secondary.append(button("查看当前终端文字", token, "terminal_text"))
        if primary:
            elements.append(row(primary))
        elements.extend(actions(*secondary))
        if screenshot:
            elements.append(collapsed("结果截图 · 点击展开", screenshot))
        elements.append(terminal_keys(token, task["agent"]))
        if self.store.closing_terminal(terminal["terminal_id"]):
            elements.extend(self.terminal_controls.close_controls(terminal, token))
        elements.append(self._management(terminal, token, can_release=task["reserved"]))
        elements.append(self._details(terminal, task=task))
        elements.append(row(button("切换终端", token, "list"), button("最近任务", token, "tasks")))
        return card(
            "命令状态"
            if task["input_kind"] == "command"
            else "任务结果"
            if task["status"] == "COMPLETED"
            else "任务状态",
            elements,
            "green"
            if task["status"] == "COMPLETED"
            else "red"
            if task["status"] == "FAILED"
            else "orange"
            if task["status"] in {"TIMEOUT", "WAITING_APPROVAL", "NEEDS_MANUAL_CHECK"}
            else "blue",
        )

    def deliver_force_release(self, settings, payload, notifier, manager):
        # SDK callbacks only enqueue: wait for any in-flight input in this worker.
        with manager.lock, self.store.lock:
            context = self.store.feishu_card(payload["force_release"], self.clock())
            if (
                not context
                or context.get("kind") != "release"
                or not self._matches_fixed(settings, context)
                or context["app_id"] != settings.app_id
                or not self._bound(settings, context["user_id"], context["chat_id"])
                or not self._release_allowed(
                    settings,
                    context["user_id"],
                    context["chat_id"],
                    context.get("release_task_id"),
                    context["terminal_id"],
                )
            ):
                return
            manager.force_release(
                context["release_task_id"],
                context["terminal_id"],
                f"Feishu user confirmed force release; app={settings.app_id}; "
                f"user={context['user_id']}; chat={context['chat_id']}; "
                "tracking stopped; terminal not interrupted",
            )
            target = next(
                (
                    t
                    for t in self.store.list_terminals()
                    if t["terminal_id"] == context["terminal_id"]
                ),
                None,
            )
            content = (
                self._workspace(settings, context["user_id"], context["chat_id"], target)
                if target
                else self._listing(settings, context["user_id"], context["chat_id"])
            )
            content["body"]["elements"].insert(
                0,
                text_block(
                    f"任务 {context['release_task_id'][:12]} 的占用已解除。"
                    "终端执行未中断；能否发送以最新识别状态为准。"
                ),
            )
        notifier.send_card(context["chat_id"], content, uuid="release:" + payload["force_release"])

    def deliver_rescan(self, settings, payload, notifier, manager):
        now = self.clock()
        context = self.store.feishu_card(payload["rescan"], now)

        def authorized():
            return (
                context
                and context.get("kind") in {"list", "workspace", "result"}
                and context["app_id"] == settings.app_id
                and self.store.feishu_card(payload["rescan"], self.clock())
                and self._bound(settings, context["user_id"], context["chat_id"])
            )

        if not 0 <= now - payload["queued_at"] <= 120 or not authorized():
            return
        if not self.store.claim_capture_request(
            f"rescan:{settings.app_id}:{payload['request_id']}", now
        ):
            return
        try:
            manager.rescan(context.get("terminal_id"))
            if not authorized():
                return
            target = next(
                (
                    t
                    for t in self.store.list_terminals()
                    if t["terminal_id"] == context.get("terminal_id")
                ),
                None,
            )
            content = (
                self._workspace(
                    settings,
                    context["user_id"],
                    context["chat_id"],
                    target,
                    default=context.get("draft", ""),
                    category=context.get("shortcut_category", "favorites"),
                    shortcut_menu=context.get("shortcut_menu", "closed"),
                    submission_token=context.get("submission_token", ""),
                )
                if target
                else self._listing(
                    settings, context["user_id"], context["chat_id"], payload["page"],
                    replace_fixed=context.get("replace_fixed", False),
                )
            )
            notifier.send_card(context["chat_id"], content, uuid="rescan:" + payload["request_id"])
        except Conflict as exc:
            if authorized():
                notifier.send_text(
                    context["chat_id"], str(exc), uuid="rescan-error:" + payload["request_id"]
                )

    def deliver_terminal_key(self, settings, payload, notifier, manager):
        now = self.clock()
        context = self.store.feishu_card(payload["terminal_key"], now)

        def authorized():
            if not context or not 0 <= self.clock() - payload["queued_at"] <= 120:
                return False
            if context.get("group_route_id"):
                return self.group_terminal_allowed(settings, context, payload["terminal_key"])
            return (
                context.get("kind") in {"workspace", "result"}
                and context["app_id"] == settings.app_id
                and self.store.feishu_card(payload["terminal_key"], self.clock())
                and self._bound(settings, context["user_id"], context["chat_id"])
                and self._matches_fixed(settings, context)
            )

        if not authorized():
            return
        if not self.store.claim_capture_request(
            f"terminal-key:{settings.app_id}:{payload['request_id']}", now
        ):
            return
        try:
            manager.send_key(
                context["terminal_id"], context["agent"], payload["key"], guard=authorized
            )
            if not authorized():
                return
            # The key already succeeded. A later busy/unknown sample is not a key
            # failure, and a task form is unrelated to navigating terminal history.
            target = self.store.get_terminal(context["terminal_id"])
            label = {
                "up": "上一条历史", "down": "下一条历史", "esc": "Esc",
                "enter": "回车", "ctrl_c": "Ctrl+C 中断",
            }[payload["key"]]
            notifier.send_text(
                context["chat_id"],
                f"「{label}」已发送到终端「{self._terminal_name(target)}」。",
                uuid="terminal-key:" + payload["request_id"],
            )
        except Exception as exc:
            if authorized():
                notifier.send_text(
                    context["chat_id"], str(exc), uuid="terminal-key-error:" + payload["request_id"]
                )

    def deliver_terminal_menu(self, settings, payload, notifier, manager):
        now = self.clock()
        token, event_id = payload["terminal_menu"], payload["request_id"]
        context = self.store.feishu_card(token, now)

        def authorized():
            return (
                context
                and context["app_id"] == settings.app_id
                and 0 <= self.clock() - payload["queued_at"] <= 120
                and self.store.feishu_card(token, self.clock())
                and self._bound(settings, context["user_id"], context["chat_id"])
                and self._matches_fixed(settings, context)
            )

        if not authorized():
            return
        terminal_id, agent = context["terminal_id"], context["agent"]
        user, chat = context["user_id"], context["chat_id"]
        key = payload["key"]
        if not self.store.claim_capture_request(f"menu-event:{settings.app_id}:{event_id}", now):
            return
        key_sent = uploading = False
        try:
            with manager.lock:
                if not authorized():
                    return
                target = self.store.get_terminal(terminal_id)
                if (
                    not target["present"] or not target["visible"]
                    or target["agent"] not in {agent, "unknown"}
                ):
                    raise Conflict("终端已关闭或身份已变化，请重新选择终端。")
                if context["kind"] == "terminal_menu":
                    current_view = self.store.claim_capture_request(f"menu-view:{token}", now)
                    if key and not current_view:
                        raise Conflict("此画面已更新，请使用最新的终端菜单卡片。")
                if key:
                    digest = context.get("menu_digest")
                    if not digest:
                        raise Conflict("当前画面无法核验，请刷新终端菜单。")
                    manager.send_key(
                        terminal_id, agent, key, guard=authorized, expected_digest=digest,
                    )
                    key_sent = True
                with self.store.lock:
                    if terminal_id in self.store.capturing_windows:
                        raise Conflict("目标终端正在截图，请稍后刷新画面。")
                    self.store.capturing_windows.add(terminal_id)
                try:
                    from .console_input_probe import safe_screen, screen_digest

                    window = raw_window(target)
                    before = manager.backend.capture(window)
                    png = manager.backend.screenshot(window)
                    after = manager.backend.capture(window)
                    digest = None
                    if safe_screen(before) and before.text.strip() and safe_screen(after):
                        before_digest = screen_digest(before)
                        if before_digest == screen_digest(after):
                            digest = before_digest
                finally:
                    with self.store.lock:
                        self.store.capturing_windows.discard(terminal_id)
            if not authorized():
                return
            uploading = True
            image_key = notifier.upload_image(png)
            uploading = False
            if not authorized():
                return
            next_token = self._context(
                settings, user, chat, kind="terminal_menu", terminal_id=terminal_id, agent=agent,
                menu_digest=digest,
            )
            controls = (
                actions(*(
                    button(label, next_token, "menu_key", key=value)
                    for value, label in MENU_KEYS.items()
                ))
                if digest else [text_block("暂时无法核验终端画面。请刷新后再操作。")]
            )
            content = card("终端菜单", [
                text_block(self._summary(target)),
                {
                    "tag": "img", "img_key": image_key, "alt": plain("当前终端画面"),
                    "preview": True, "scale_type": "fit_horizontal",
                },
                *controls,
                row(button("刷新画面", next_token, "menu_refresh")),
            ])
            notifier.send_card(chat, content, uuid=f"menu:{event_id}")
        except (Conflict, NotFound, InputError, httpx.HTTPError, FeishuAPIError) as exc:
            if not authorized():
                return
            message = screenshot_error(exc, uploading=uploading)
            if key_sent:
                message = f"已发送「{MENU_KEYS[key]}」。{message}"
            notifier.send_text(chat, message, uuid=f"menu-error:{event_id}")

    def deliver_topmost(self, settings, payload, notifier, manager):
        now = self.clock()
        context = self.store.feishu_card(payload["topmost"], now)
        if (
            not context
            or context.get("kind") not in {"workspace", "result"}
            or context["app_id"] != settings.app_id
            or not self._bound(settings, context["user_id"], context["chat_id"])
            or not 0 <= now - payload["queued_at"] <= 120
        ):
            return
        if not self.store.claim_capture_request(
            f"topmost:{settings.app_id}:{payload['request_id']}", now
        ):
            return
        try:
            manager.bring_to_front(context["terminal_id"])
            if not self.store.feishu_card(payload["topmost"], self.clock()) or not self._bound(
                settings, context["user_id"], context["chat_id"]
            ):
                return
            target = self._target(context["terminal_id"], context["agent"])
            content = self._workspace(
                settings,
                context["user_id"],
                context["chat_id"],
                target,
                default=context.get("draft", ""),
                category=context.get("shortcut_category", "favorites"),
                shortcut_menu=context.get("shortcut_menu", "closed"),
                task_id=context.get("task_id", ""),
                submission_token=context.get("submission_token", ""),
                catalog=context.get("shortcut_catalog"),
            )
            content["body"]["elements"].insert(0, text_block("窗口已调到前台，不会保持始终置顶。"))
            notifier.send_card(context["chat_id"], content, uuid="topmost:" + payload["request_id"])
        except Exception as exc:
            if self._bound(settings, context["user_id"], context["chat_id"]):
                notifier.send_text(
                    context["chat_id"], str(exc), uuid="topmost-error:" + payload["request_id"]
                )

    def _screenshot_task_actions(self, settings, context):
        if not context.get("task_id"):
            return []
        token = self._context(
            settings, context["user_id"], context["chat_id"], kind="result",
            terminal_id=context["terminal_id"], agent=context["agent"], task_id=context["task_id"],
        )
        task = self.store.get_task(context["task_id"])
        controls = []
        if merge_entry := self.development.result_entry(
            settings, context["user_id"], context["chat_id"], context["terminal_id"], task
        ):
            controls.append(merge_entry)
        controls.append(button("新任务", token, "new_task", type="primary_filled"))
        return controls

    def _read_current_terminal_text(self, context, backend, *, command_response):
        terminal_id = context["terminal_id"]
        if command_response:
            target = self.store.get_terminal(terminal_id)
            if not target["present"] or not target["visible"]:
                raise Conflict("目标窗口已关闭或不可见。")
        else:
            target = self._target(terminal_id, context["agent"])
        # Coordinate with scroll capture so UIA does not read a temporary history page.
        with self.store.lock:
            if terminal_id in self.store.capturing_windows:
                raise Conflict("目标终端正在读取或截图，请稍后重试。")
            self.store.capturing_windows.add(terminal_id)
        try:
            screen = backend.capture(raw_window(target))
        finally:
            with self.store.lock:
                self.store.capturing_windows.discard(terminal_id)
        if not screen.readable or screen.tabs != 1 or screen.panes != 1:
            raise Conflict("当前无法可靠读取终端文字，请使用「查看截图」。")
        text = clean_result_text(screen.text)
        if not text.strip():
            raise Conflict("当前未读到终端文字，请使用「查看截图」。")
        return target, text

    def group_terminal_allowed(self, settings, context, token):
        return (
            settings.enabled and context["app_id"] == settings.app_id
            and context["kind"] == "fleet_workspace" and self.chat.fleet
            and self.store.feishu_card(token, self.clock()) == context
            and self.chat.fleet.local_terminal_allowed(context)
        )

    def deliver_terminal_text(self, settings, payload, notifier, backend):
        context = payload["terminal_text"]
        group_token = payload.get("group_terminal_token")

        def authorized():
            if group_token:
                return self.group_terminal_allowed(settings, context, group_token)
            return settings.enabled and context["app_id"] == settings.app_id and self._bound(
                settings, context["user_id"], context["chat_id"]
            )

        if not authorized():
            return
        try:
            task = None
            if task_id := context.get("task_id"):
                route = self.store.feishu_task_route(task_id)
                if not route or any(
                    route[key] != context[key] for key in ("app_id", "user_id", "chat_id")
                ):
                    return
                task = self.store.get_task(task_id)
                if task["terminal_id"] != context["terminal_id"]:
                    return
            command_response = (
                task is not None
                and task["status"] == "COMMAND_SENT"
                and task["input_kind"] == "command"
            )
            if task is not None and context["kind"] == "result" and not command_response:
                saved = self.store.task_result_text(task)
                if saved is None:
                    raise Conflict(
                        "此任务没有已保存的文字结果。"
                        "可查看任务截图，或打开终端控制台查看当前文字。"
                    )
                text = saved["text"]
                title = "任务文字结果"
                description = (
                    "历史记录仅保存了文字摘要。"
                    if saved["source"] == "legacy_summary"
                    else "从本轮任务结束时可读取的终端输出中提取。"
                )
                if saved["truncated"]:
                    description += "\n这条旧记录只保留了最后 12,000 个字符。"
                display = present_result_text(text, truncated=saved["truncated"])
            else:
                if group_token:
                    with self.store.lock:
                        if not authorized():
                            return
                        target, text = self._read_current_terminal_text(
                            context, backend, command_response=False,
                        )
                else:
                    target, text = self._read_current_terminal_text(
                        context, backend, command_response=command_response,
                    )
                title = "当前终端文字"
                description = (
                    f"{self._project_text(target)}\n"
                    f"终端：{self._terminal_name(target)} · "
                    f"Agent：{AGENTS.get(context.get('agent'), '未识别')}"
                )
                display = ResultPresentation(text)
            request_id = payload["request_id"]
            chunks = _terminal_text_chunks(display.text)
            for index, chunk in enumerate(chunks, 1):
                if not authorized():
                    return
                segment = f" · {index}/{len(chunks)}" if len(chunks) > 1 else ""
                elements = [text_block(description, muted=True)] if index == 1 else []
                lines = chunk.splitlines(keepends=True)
                block_lines = 16
                for start in range(0, len(lines), block_lines):
                    block = "".join(lines[start : start + block_lines])
                    elements.append(markdown_block(_markdown_code_block(block, display.language)))
                notifier.send_card(
                    context["chat_id"],
                    card(title + segment, elements, "green"),
                    uuid=f"terminal-text:{request_id}:{index}",
                    **({"valid": authorized} if group_token else {}),
                )
            links = terminal_links(text)
            if links and authorized():
                elements = [text_block("请确认地址后打开。", muted=True)]
                for index, url in enumerate(links[:10], 1):
                    control = button(f"打开链接 {index}", "", "")
                    control["behaviors"] = [{"type": "open_url", "default_url": url}]
                    elements.extend([text_block(urlsplit(url).netloc), row(control)])
                if len(links) > 10:
                    elements.append(text_block("仅列出前 10 个链接，其他地址可从上方文字复制。"))
                notifier.send_card(
                    context["chat_id"], card("终端中的链接", elements),
                    uuid="terminal-text-links:" + request_id,
                    **({"valid": authorized} if group_token else {}),
                )
        except Exception as exc:
            if not authorized():
                return
            notifier.send_text(
                context["chat_id"],
                str(exc) if isinstance(exc, Conflict)
                else "文字读取暂不可用，请使用「查看截图」或检查目标窗口。",
                uuid="terminal-text-error:" + payload["request_id"],
            )
            raise

    def deliver_screenshot(self, settings, payload, notifier, backend):
        context = payload["screenshot"]
        group_token = payload.get("group_terminal_token")

        def authorized():
            if group_token:
                return self.group_terminal_allowed(settings, context, group_token)
            return context["app_id"] == settings.app_id and self._bound(
                settings, context["user_id"], context["chat_id"],
            )

        if not authorized():
            return
        uploading = False
        try:
            task_id = context.get("task_id")
            saved_result = False
            command_response = False
            if task_id:
                route = self.store.feishu_task_route(task_id)
                if not route or any(
                    route[k] != context[k] for k in ("app_id", "user_id", "chat_id")
                ):
                    return
                task = self.store.get_task(task_id)
                saved_result = task["status"] == "COMPLETED"
                command_response = (
                    task["status"] == "COMMAND_SENT" and task["input_kind"] == "command"
                )
            snapshot = None
            snapshot_unavailable = False
            if saved_result:
                screenshot = self.store.task_screenshot(task_id)
            elif group_token:
                with self.store.lock:
                    if not authorized():
                        return
                    target = self._target(context["terminal_id"], context["agent"])
                    if context["terminal_id"] in self.store.capturing_windows:
                        raise Conflict("目标终端正在截图，请稍后重试。")
                    screenshot = backend.screenshot(raw_window(target))
            else:
                if command_response:
                    # Native input invalidates recognition; screenshot still validates the
                    # exact stored window lifetime in the backend, including after /clear.
                    target = self.store.get_terminal(context["terminal_id"])
                    if not target["present"] or not target["visible"]:
                        raise Conflict("目标窗口已关闭或不可见。")
                else:
                    target = self._target(context["terminal_id"], context["agent"])
                with self.store.lock:
                    if context["terminal_id"] in self.store.capturing_windows:
                        raise Conflict("目标终端正在截图，请稍后重试。")
                    self.store.capturing_windows.add(context["terminal_id"])
                try:
                    capture = getattr(backend, "history_screenshot", None)
                    if capture is not None:
                        try:
                            snapshot = capture(raw_window(target), pages=1)
                        except RestoreError:
                            raise
                        except InputError:
                            snapshot_unavailable = True
                    else:
                        snapshot_unavailable = True
                    screenshot = (
                        snapshot.png if snapshot else backend.screenshot(raw_window(target))
                    )
                finally:
                    with self.store.lock:
                        self.store.capturing_windows.discard(context["terminal_id"])
            if not authorized():
                return
            uploading = True
            key = notifier.upload_image(screenshot)
            uploading = False
            if not authorized():
                return
            controls = []
            if saved_result or (snapshot and snapshot.cursor and not snapshot.reached_top):
                controls = [
                    button(
                        "再往上查3页截图",
                        self._context(
                            settings,
                            context["user_id"],
                            context["chat_id"],
                            kind="history",
                            terminal_id=context["terminal_id"],
                            agent=context["agent"],
                            task_id=task_id or "",
                            history_pages=0 if saved_result else 1,
                            history_cursor=snapshot.cursor if snapshot else None,
                        ),
                        "history_screenshot",
                    )
                ]
            elif snapshot_unavailable:
                controls = [
                    button(
                        "查看截图",
                        self._context(
                            settings,
                            context["user_id"],
                            context["chat_id"],
                            kind="history",
                            terminal_id=context["terminal_id"],
                            agent=context["agent"],
                            task_id=task_id or "",
                        ),
                        "screenshot",
                    )
                ]
            controls.extend(self._screenshot_task_actions(settings, context))
            content = card(
                "终端截图",
                [
                    text_block(self._terminal_project_text(context["terminal_id"])),
                    text_block(
                        "已保存的任务结果；继续查阅将另起终端当前历史（含当前底部），单独累计。"
                        if saved_result
                        else "当前终端画面" if group_token else "当前终端画面 · 已查看 1 页"
                    ),
                    {
                        "tag": "img",
                        "img_key": key,
                        "alt": plain("终端截图"),
                        "preview": True,
                        "scale_type": "fit_horizontal",
                    },
                    *(
                        [text_block("当前无法校验历史位置，请重新查看截图后再向上查阅。")]
                        if snapshot_unavailable
                        else []
                    ),
                    *([text_block("已到历史顶部。")] if snapshot and snapshot.reached_top else []),
                    *controls,
                ],
            )
            notifier.send_card(
                context["chat_id"], content, uuid="screenshot:" + payload["request_id"],
                **({"valid": authorized} if group_token else {}),
            )
        except Exception as exc:
            if not authorized():
                return
            notifier.send_text(
                context["chat_id"],
                screenshot_error(exc, uploading=uploading),
                uuid="screenshot-error:" + payload["request_id"],
            )
            raise

    def deliver_history_screenshot(self, settings, payload, notifier, manager):
        # Only this worker touches UIA. SDK callbacks enqueue and immediately return.
        now = self.clock()
        context = self.store.feishu_card(payload["history_screenshot"], now)

        def authorized():
            if (
                not context
                or context.get("kind") not in {"workspace", "result", "history"}
                or context["app_id"] != settings.app_id
                or not self._bound(settings, context["user_id"], context["chat_id"])
            ):
                return False
            if context.get("task_id"):
                route = self.store.feishu_task_route(context["task_id"])
                if not route or any(
                    route[key] != context[key] for key in ("app_id", "user_id", "chat_id")
                ):
                    return False
            return True

        if not 0 <= now - payload["queued_at"] <= 120 or not authorized():
            return
        if not self.store.claim_capture_request(f"{settings.app_id}:{payload['request_id']}", now):
            return
        cursor = context.get("history_cursor")
        page_request = context.get("kind") == "history" or cursor is not None
        page_claim = f"history-page:{settings.app_id}:{payload['history_screenshot']}"
        if page_request and not self.store.claim_capture_request(page_claim, now):
            return
        delivery_id = payload["history_screenshot"] if page_request else payload["request_id"]
        delivered = False
        uploading = False

        def history_token(next_cursor=None, total=0):
            return self._context(
                settings,
                context["user_id"],
                context["chat_id"],
                kind="history",
                terminal_id=context["terminal_id"],
                agent=context["agent"],
                task_id=context.get("task_id", ""),
                history_cursor=next_cursor,
                history_pages=total,
            )

        try:
            options = {"cursor": cursor} if cursor else {}
            result = manager.history_screenshot(context["terminal_id"], context["agent"], **options)
            if not authorized():
                return
            uploading = True
            image_key = notifier.upload_image(result.png)
            uploading = False
            if not authorized():
                return
            total = context.get("history_pages", 0) + result.pages
            if result.pages == 1 and cursor is None:
                description = (
                    "仅取得 1 屏，未生成多屏长图，已回到底部。\n"
                    "Windows 当前没有提供更早的可滚动历史，也可能是当前历史不足一屏。"
                )
                if context["agent"] == "codex":
                    description += (
                        "\nCodex 全屏模式不保留终端滚动历史；请在后台 Codex 启动命令加入 "
                        "--no-alt-screen，再新建 Codex 终端。已有会话未保留的历史无法补截。"
                    )
            else:
                description = (
                    f"当前终端{'更早' if cursor else '最近'} {result.pages} 屏，"
                    "按从上到下排列，已回到底部。\n"
                    "这是当前窗口的历史画面，可能包含此前任务内容。"
                )
                if result.reached_top or (result.pages == 2 and not result.cursor):
                    description += "\n已到历史顶部。"
            description += f"\n累计已查看 {total} 页。"
            controls = (
                [
                    button(
                        "再往上查3页截图", history_token(result.cursor, total), "history_screenshot"
                    )
                ]
                if result.cursor and not result.reached_top
                else []
            )
            controls.extend(self._screenshot_task_actions(settings, context))
            content = card(
                "终端截图（仅1屏）" if result.pages == 1 and not cursor else "终端多屏长截图",
                [
                    text_block(self._terminal_project_text(context["terminal_id"])),
                    text_block(description),
                    {
                        "tag": "img",
                        "img_key": image_key,
                        "alt": plain("当前终端多屏长截图"),
                        "preview": True,
                        "scale_type": "fit_horizontal",
                    },
                    *controls,
                ],
            )
            notifier.send_card(
                context["chat_id"], content, uuid="history-screenshot:" + delivery_id
            )
            delivered = True
        except Exception as exc:
            if not authorized():
                return
            if isinstance(exc, HistoryChanged):
                notifier.send_card(
                    context["chat_id"],
                    card(
                        "请重新截图",
                        [
                            text_block(str(exc)),
                            button("查看截图", history_token(), "screenshot"),
                        ],
                    ),
                    uuid="history-screenshot-error:" + delivery_id,
                )
                delivered = True
                return
            notifier.send_text(
                context["chat_id"],
                screenshot_error(exc, uploading=uploading),
                uuid="history-screenshot-error:" + payload["request_id"],
            )
        finally:
            if page_request and not delivered:
                # Failed delivery must leave the button usable for a manual retry.
                # Stable delivery UUIDs cover an ambiguous send response.
                with self.store.transaction():
                    self.store.db.execute(
                        "DELETE FROM feishu_capture_requests WHERE request_id=?", (page_claim,)
                    )

    def flush_results(self, settings, notifier):
        if not settings.enabled or not settings.app_id or not settings.app_secret:
            return
        recovery_result = self.flush_recovery_events(settings, notifier)
        if recovery_result:
            return True
        for route in self.store.pending_feishu_results(
            settings.app_id,
            self.clock(),
            allowed_users=settings.allowed_users,
            allowed_chats=settings.allowed_chats,
        ):
            try:
                key = route["image_key"]
                image_upload_failed = False
                task = self.store.get_task(route["task_id"])
                if task["status"] not in TASK_STATES:
                    continue
                notification_status = task["status"]
                if task["status"] in {"SENDING", "RUNNING"}:
                    if not task.get("tracking_overdue") or route["overdue_notified"]:
                        continue
                    notification_status = "LONG_RUNNING"
                if (
                    task["status"] == "COMPLETED"
                    and task["screenshot_status"] == "captured"
                    and not key
                ):
                    screenshot = self.store.task_screenshot(task["task_id"])
                    try:
                        key = notifier.upload_image(screenshot)
                    except Exception:
                        image_upload_failed = True
                        log.warning("Feishu result image upload failed; delivering retry controls")
                    else:
                        self.store.feishu_result_image(task["task_id"], key)
                content = self.result_card(
                    settings,
                    route["user_id"],
                    route["chat_id"],
                    route["task_id"],
                    key,
                    task_snapshot=task,
                    image_upload_failed=image_upload_failed,
                    delivery_retry=True,
                )
                notifier.send_card(
                    route["chat_id"], content,
                    uuid=f"result:{route['task_id']}:{notification_status}",
                )
                self.store.feishu_result_attempt(route["task_id"], status=notification_status)
                return True
            except Exception:
                self.store.feishu_result_attempt(
                    route["task_id"],
                    next_attempt=self.clock() + min(300, 2 ** min(route["attempts"] + 1, 8)),
                )
                log.warning("Feishu result delivery queued for retry")
                return False
        return recovery_result

    def flush_recovery_events(self, settings, notifier):
        from .recovery import recovery_text

        # Only each conversation's oldest snapshot can send; a failed chat must not
        # block another chat's recovery notifications or task results.
        rows = self.store._rows(
            "SELECT n.* FROM recovery_notifications n "
            "WHERE n.app_id=? AND n.delivered_at IS NULL AND n.next_attempt<=? "
            "AND NOT EXISTS (SELECT 1 FROM recovery_notifications earlier "
            "WHERE earlier.app_id=n.app_id AND earlier.user_id=n.user_id "
            "AND earlier.chat_id=n.chat_id AND earlier.delivered_at IS NULL "
            "AND earlier.id<n.id) ORDER BY n.id LIMIT 12",
            (settings.app_id, self.clock()),
        )
        result = None
        for event in rows:
            route = self.store.feishu_task_route(event["task_id"])
            authorized = self._bound(settings, event["user_id"], event["chat_id"]) or (
                event["user_id"] in settings.allowed_users
                and (not settings.allowed_chats or event["chat_id"] in settings.allowed_chats)
            )
            if (
                not route
                or any(route[k] != event[k] for k in ("app_id", "user_id", "chat_id"))
                or not authorized
            ):
                self.store.db.execute(
                    "UPDATE recovery_notifications SET delivered_at='revoked' WHERE id=?",
                    (event["id"],),
                )
                continue
            try:
                notifier.send_text(
                    event["chat_id"],
                    recovery_text(json.loads(event["payload"])),
                    uuid=f"recovery:{event['id']}:{event['task_id']}",
                )
            except Exception:
                self.store.db.execute(
                    "UPDATE recovery_notifications SET attempts=attempts+1,next_attempt=? "
                    "WHERE id=?",
                    (self.clock() + min(300, 2 ** min(event["attempts"] + 1, 8)), event["id"]),
                )
                log.warning("Feishu recovery notification queued for retry")
                result = False
                continue
            from .models import now_iso

            self.store.db.execute(
                "UPDATE recovery_notifications SET delivered_at=? WHERE id=?",
                (now_iso(), event["id"]),
            )
            return True
        return result
