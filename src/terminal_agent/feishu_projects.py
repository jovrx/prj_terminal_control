"""Feishu project forms. Filesystem access runs only in the reply worker."""

import os
import secrets
from pathlib import Path

from .projects import ProjectRequest, normalize_directory
from .storage import Conflict

DIRECTORIES_PER_PAGE = 10
CARD_DIRECTORY_LIMIT = 1000
PROJECT_OPERATIONS = {
    "project_open",
    "project_up",
    "project_jump",
    "project_page",
    "project_drive",
    "project_create",
    "project_cancel",
}


class FeishuProjectControls:
    def __init__(self, cards):
        self.cards, self.store = cards, cards.store

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import response

        if operation != "new_project" and operation not in PROJECT_OPERATIONS:
            return None
        if operation == "new_project":
            if context["kind"] not in {"list", "workspace", "result", "create_terminal_form"}:
                raise ValueError("wrong new-project context")
            flow = secrets.token_hex(16)
            values = {"operation": operation, "project_name": ""}
        else:
            if context["kind"] != "project_browser":
                raise ValueError("wrong project browser context")
            flow = context["project_flow"]
            if operation == "project_cancel":
                with self.store.lock:
                    self.store.db.execute(
                        "DELETE FROM feishu_card_contexts "
                        "WHERE json_extract(payload,'$.project_flow')=?",
                        (flow,),
                    )
                return response(
                    "已取消新建项目",
                    self.cards._listing(settings, context["user_id"], context["chat_id"]),
                )
            fields = event["action"].get("form_value") or {}
            name = fields.get("project_name", context["project_name"])
            name = ProjectRequest(name=name, directory=context["directory"]).name
            values = {"operation": operation, "project_name": name}
            if operation in {"project_jump", "project_create"}:
                directory = fields.get("directory", context["directory"])
                if not isinstance(directory, str) or not directory:
                    raise ValueError("invalid directory")
                if len(directory) > CARD_DIRECTORY_LIMIT:
                    raise Conflict("飞书目录路径最多支持1000个字符")
                values["directory"] = directory
            elif operation in {"project_open", "project_drive"}:
                field = "directory_choice" if operation == "project_open" else "drive"
                choice = fields.get(field)
                options = context["children"] if operation == "project_open" else context["drives"]
                if not isinstance(choice, str) or choice not in options:
                    raise Conflict("请先选择卡片中的目录或磁盘")
                values["directory"] = options[choice]
            else:
                values["directory"] = context["directory"]
                if operation == "project_page":
                    # Two form buttons encode direction; paths never come from the button name.
                    suffix = event["action"]["name"].rsplit("_", 1)[-1]
                    if suffix not in {"0", "1"}:
                        raise ValueError("invalid page direction")
                    values["page"] = max(0, context["page"] + (1 if suffix == "1" else -1))
        request_id = header["event_id"]
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
            raise ValueError("invalid event id")
        queued = self.cards._context(
            settings,
            context["user_id"],
            context["chat_id"],
            kind="project_request",
            source_token=token,
            project_flow=flow,
            **values,
        )
        self.cards.send(
            settings,
            event["context"]["open_message_id"],
            {"project_control": queued, "queued_at": self.cards.clock(), "request_id": request_id},
        )
        return response(
            "正在创建项目…" if operation == "project_create" else "正在读取托管机器目录…"
        )

    def _default_directory(self, context):
        previous = self.store.last_feishu_project_directory(
            context["app_id"], context["user_id"], context["chat_id"]
        )
        if previous:
            try:
                return normalize_directory(previous)[0], ""
            except ValueError:
                return str(Path.cwd().resolve()), "上次使用的目录已不可用，已回到服务工作目录。"
        return str(Path.cwd().resolve()), ""

    def browser(self, settings, context, directory, name="", page=0, notice=""):
        from .feishu_cards import (
            button,
            card,
            collapsed,
            form_button,
            plain,
            row,
            select,
            text_block,
        )

        directory = normalize_directory(directory)[0]
        if len(directory) > CARD_DIRECTORY_LIMIT:
            raise ValueError("飞书目录路径最多支持1000个字符")
        try:
            with os.scandir(directory) as entries:
                children = sorted(
                    (entry for entry in entries if entry.is_dir()),
                    key=lambda entry: (entry.name.casefold(), entry.name),
                )
        except OSError as exc:
            raise ValueError("目录无法读取，请检查托管机器上的访问权限") from exc
        page = max(0, min(page, max(0, (len(children) - 1) // DIRECTORIES_PER_PAGE)))
        shown = children[page * DIRECTORIES_PER_PAGE : (page + 1) * DIRECTORIES_PER_PAGE]
        choices = {str(i): child.path for i, child in enumerate(shown)}
        drives = os.listdrives() if hasattr(os, "listdrives") else [Path(directory).anchor]
        drive_options = {str(i): value for i, value in enumerate(drives)}
        token = self.cards._context(
            settings,
            context["user_id"],
            context["chat_id"],
            kind="project_browser",
            project_flow=context["project_flow"],
            directory=directory,
            project_name=name,
            page=page,
            children=choices,
            drives=drive_options,
        )
        fields = [
            {
                "tag": "input",
                "name": "project_name",
                "label": plain("项目名称（可选）"),
                "placeholder": plain("留空使用目录名"),
                "max_length": 100,
                "default_value": name,
            },
            {
                "tag": "input",
                "name": "directory",
                "label": plain("托管机器目录"),
                "placeholder": plain("输入已有目录的完整路径"),
                "max_length": CARD_DIRECTORY_LIMIT,
                "default_value": directory,
            },
            row(
                form_button("跳转目录", token, "project_jump"),
                form_button(
                    "上级目录",
                    token,
                    "project_up",
                    disabled=Path(directory).parent == Path(directory),
                ),
            ),
        ]
        if choices:
            fields.extend(
                [
                    select(
                        "directory_choice",
                        "选择子目录",
                        [(str(i), child.name[:100]) for i, child in enumerate(shown)],
                    ),
                    form_button("打开所选目录", token, "project_open"),
                ]
            )
        else:
            fields.append(text_block("没有子目录，可直接使用当前目录。"))
        navigation = []
        if page:
            navigation.append(form_button("上一页目录", token, "project_page", "_0"))
        if (page + 1) * DIRECTORIES_PER_PAGE < len(children):
            navigation.append(form_button("下一页目录", token, "project_page", "_1"))
        if navigation:
            fields.append(row(*navigation))
        if drive_options:
            fields.append(
                collapsed(
                    "切换磁盘",
                    [
                        select("drive", "选择磁盘", list(drive_options.items())),
                        form_button("打开磁盘", token, "project_drive"),
                    ],
                )
            )
        fields.append(form_button("创建项目", token, "project_create", type="primary_filled"))
        elements = [text_block("选择运行管理服务的机器上的已有目录。创建项目后可继续新建终端。")]
        if notice:
            elements.append(text_block(notice))
        if len(children) > DIRECTORIES_PER_PAGE:
            elements.append(text_block(f"子目录 · 第 {page + 1} 页，共 {len(children)} 个"))
        elements.extend(
            [
                {"tag": "form", "name": "project_form", "elements": fields},
                row(button("取消新建项目", token, "project_cancel")),
            ]
        )
        return card("新建项目", elements)

    def _authorized(self, settings, token, context):
        return (
            context["app_id"] == settings.app_id
            and self.store.feishu_card(token, self.cards.clock())
            and self.store.feishu_card(context["source_token"], self.cards.clock())
            and self.cards._bound(settings, context["user_id"], context["chat_id"])
        )

    def deliver(self, settings, payload, notifier):
        from .feishu_cards import button, card, row, text_block

        token = payload["project_control"]
        context = self.store.feishu_card(token, self.cards.clock())
        if (
            not context
            or context.get("kind") != "project_request"
            or not 0 <= self.cards.clock() - payload["queued_at"] <= 120
            or not self._authorized(settings, token, context)
        ):
            return
        operation = context["operation"]
        try:
            directory = context.get("directory", "")
            notice = ""
            if operation == "new_project":
                directory, notice = self._default_directory(context)
            elif operation == "project_up":
                directory = str(Path(directory).parent)
            if operation == "project_create":
                request = ProjectRequest(name=context["project_name"], directory=directory)
                directory, key = normalize_directory(request.directory)
                with self.store.lock:
                    if not self._authorized(settings, token, context):
                        return
                    project = self.store.create_feishu_project(
                        settings.app_id,
                        context["user_id"],
                        context["chat_id"],
                        context["project_flow"],
                        request.name or Path(directory).name or directory,
                        directory,
                        key,
                    )
                listing = self.cards._context(
                    settings,
                    context["user_id"],
                    context["chat_id"],
                    kind="list",
                    targets={},
                    suggested_project=project["project_id"],
                )
                content = card(
                    "项目已创建",
                    [
                        text_block(f"{project['name']}\n{project['directory']}"),
                        row(
                            button("新建终端", listing, "new_terminal"),
                            button("返回终端列表", listing, "list"),
                        ),
                    ],
                    "green",
                )
            else:
                content = self.browser(
                    settings,
                    context,
                    directory,
                    context["project_name"],
                    context.get("page", 0),
                    notice,
                )
        except (ValueError, OSError, Conflict) as exc:
            # Keep a working form and its draft available after a bad jump or failed creation.
            source = self.store.feishu_card(context["source_token"], self.cards.clock())
            fallback = source.get("directory") if source else None
            if not fallback:
                fallback = str(Path.cwd().resolve())
            try:
                content = self.browser(
                    settings, context, fallback, context["project_name"], notice=str(exc)
                )
            except (ValueError, OSError):
                content = self.browser(
                    settings,
                    context,
                    str(Path.cwd().resolve()),
                    context["project_name"],
                    notice=str(exc),
                )
        with self.store.lock:
            if not self._authorized(settings, token, context):
                return
        notifier.send_card(
            context["chat_id"], content, uuid="project:" + token + ":" + payload["request_id"]
        )
