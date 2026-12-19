"""Feishu project forms. Filesystem access runs only in the reply worker."""

import os
import re
import secrets
import sqlite3
from collections import Counter
from pathlib import Path

from .projects import ProjectPatch, ProjectRequest, normalize_directory
from .storage import Conflict

DIRECTORIES_PER_PAGE = 10
COMMON_LOCATIONS_LIMIT = 4
CARD_DIRECTORY_LIMIT = 1000
FOLDER_NAME_LIMIT = 100
INVALID_FOLDER_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_DEVICE_NAME = re.compile(
    r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I
)
PROJECT_OPERATIONS = {
    "project_open",
    "project_location",
    "project_up",
    "project_jump",
    "project_page",
    "project_drive",
    "project_create",
    "project_create_folder",
    "project_cancel",
}


def validate_folder_name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > FOLDER_NAME_LIMIT:
        raise Conflict("请输入 1 至 100 个字符的文件夹名称。")
    if value.endswith((" ", ".")) or INVALID_FOLDER_CHARACTERS.search(value):
        raise Conflict("请输入单个文件夹名。名称不能包含路径符号，也不能以空格或句点结尾。")
    if WINDOWS_DEVICE_NAME.fullmatch(value.split(".", 1)[0].rstrip()):
        raise Conflict("这是 Windows 保留名称，请换一个文件夹名。")
    return value


class FeishuProjectControls:
    def __init__(self, cards):
        self.cards, self.store = cards, cards.store

    def handle(self, settings, header, event, context, token, operation):
        from .feishu_cards import response

        if operation in {
            "project_sorting",
            "project_sort_page",
            "project_sort_edit",
            "project_sort_save",
        }:
            return self.handle_sort(settings, event, context, token, operation)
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
            action_name = event["action"].get("name") or ""
            directory = context["directory"]
            if operation == "project_jump" or (
                operation == "project_create" and "locations" not in context
            ):
                # Previously sent cards can still create from their editable directory.
                directory = fields.get("directory", directory)
            values = {"operation": operation, "project_name": name, "directory": directory}
            if operation in {"project_jump", "project_create"}:
                if not isinstance(directory, str) or not directory:
                    raise ValueError("invalid directory")
                if len(directory) > CARD_DIRECTORY_LIMIT:
                    raise Conflict("飞书目录路径最多支持1000个字符")
            elif operation == "project_create_folder":
                values["folder_name"] = validate_folder_name(fields.get("folder_name"))
            elif operation in {"project_open", "project_location", "project_drive"}:
                if operation == "project_drive":
                    choice, options = fields.get("drive"), context["drives"]
                else:
                    prefix = f"{operation}_{token}_"
                    choice = action_name.removeprefix(prefix)
                    if operation == "project_open" and choice == action_name:
                        choice = fields.get("directory_choice")  # Previously sent dropdowns.
                    option_key = "children" if operation == "project_open" else "locations"
                    options = context.get(option_key, {})
                if not isinstance(choice, str) or choice not in options:
                    raise Conflict("请选择卡片中的位置、目录或磁盘")
                values["directory"] = options[choice]
            elif operation == "project_page":
                suffix = action_name.rsplit("_", 1)[-1]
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
        if operation in {"project_create", "project_create_folder"}:
            return response("正在创建项目…")
        return response("正在读取托管机器目录…")

    def sorting(self, settings, user, chat, page=0):
        from .feishu_cards import actions, button, card, row, text_block

        projects = self.store.list_projects()
        page = min(page, max(0, (len(projects) - 1) // 10))
        shown = projects[page * 10 : (page + 1) * 10]
        token = self.cards._context(
            settings,
            user,
            chat,
            kind="project_sorting",
            projects=[p["project_id"] for p in shown],
        )
        elements = [text_block("排序值越小越靠前，相同值按创建顺序。Web 与飞书共用此排序。")]
        for project in shown:
            elements.append(
                row(
                    text_block(f"{project['name']} · 排序 {project['sort_order']}"),
                    button(
                        "设置排序", token, "project_sort_edit", project_id=project["project_id"]
                    ),
                )
            )
        if not shown:
            elements.append(text_block("暂无项目，请先新建项目。"))
        controls = []
        if page:
            controls.append(button("上一页项目", token, "project_sort_page", page=page - 1))
        if (page + 1) * 10 < len(projects):
            controls.append(button("下一页项目", token, "project_sort_page", page=page + 1))
        controls.append(button("返回终端列表", token, "list"))
        elements.extend(actions(*controls))
        return card(f"项目排序 · 第 {page + 1} 页", elements)

    def handle_sort(self, settings, event, context, token, operation):
        from .feishu_cards import button, card, form_button, plain, response, row, text_block

        user, chat = context["user_id"], context["chat_id"]
        if operation == "project_sorting":
            if context["kind"] not in {"list", "project_sorting", "project_sort_form"}:
                raise ValueError("wrong project sorting context")
            return response("请选择要排序的项目", self.sorting(settings, user, chat))
        if operation == "project_sort_page":
            page = event["action"]["value"].get("page")
            if context["kind"] != "project_sorting" or type(page) is not int or page < 0:
                raise ValueError("invalid project sorting page")
            return response("项目列表已更新", self.sorting(settings, user, chat, page))
        if operation == "project_sort_edit":
            project_id = event["action"]["value"].get("project_id")
            if context["kind"] != "project_sorting" or project_id not in context["projects"]:
                raise Conflict("请选择卡片中的项目。")
            project = self.store.get_project(project_id)
            edit_token = self.cards._context(
                settings,
                user,
                chat,
                kind="project_sort_form",
                project_id=project_id,
                sort_order=project["sort_order"],
            )
            return response(
                "请输入排序值",
                card(
                    "设置项目排序",
                    [
                        text_block(project["name"]),
                        {
                            "tag": "form",
                            "name": "project_sort_form",
                            "elements": [
                                {
                                    "tag": "input",
                                    "name": "sort_order",
                                    "required": True,
                                    "label": plain("排序值（越小越靠前）"),
                                    "max_length": 11,
                                    "default_value": str(project["sort_order"]),
                                },
                                form_button(
                                    "保存排序",
                                    edit_token,
                                    "project_sort_save",
                                    type="primary_filled",
                                ),
                            ],
                        },
                        row(button("返回项目排序", edit_token, "project_sorting")),
                    ],
                ),
            )
        if context["kind"] != "project_sort_form":
            raise ValueError("wrong project sorting form")
        value = (event["action"].get("form_value") or {}).get("sort_order")
        if not isinstance(value, str) or not re.fullmatch(r"-?\d{1,10}", value.strip()):
            raise Conflict("排序值必须是整数。")
        patch = ProjectPatch(sort_order=int(value.strip()))
        with self.store.lock:
            current = self.store.get_project(context["project_id"])
            if (
                not self.store.feishu_card(token, self.cards.clock())
                or current["sort_order"] != context["sort_order"]
            ):
                raise Conflict("项目排序已变化，请刷新卡片后重试。")
            self.store.update_project(current["project_id"], {"sort_order": patch.sort_order})
            self.store.db.execute("DELETE FROM feishu_card_contexts WHERE token=?", (token,))
        return response("排序已保存", self.sorting(settings, user, chat))

    def _default_directory(self, context):
        previous = self.store.last_feishu_project_directory(
            context["app_id"], context["user_id"], context["chat_id"]
        )
        if previous:
            try:
                return normalize_directory(str(Path(previous).parent))[0], ""
            except ValueError:
                return str(Path.cwd().resolve()), "上次使用的上级目录已不可用，已回到服务工作目录。"
        return str(Path.cwd().resolve()), ""

    def _common_locations(self, directory):
        parents = Counter(
            Path(project["directory"]).parent for project in self.store.list_projects()
        )
        current = Path(directory)
        return [str(path) for path, _ in parents.most_common() if path != current and path.name][
            :COMMON_LOCATIONS_LIMIT
        ]

    def browser(self, settings, context, directory, name="", page=0, notice="", folder=""):
        from .feishu_cards import (
            actions,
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
        locations = {str(i): path for i, path in enumerate(self._common_locations(directory))}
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
            locations=locations,
            drives=drive_options,
        )
        fields = []
        if locations:
            fields.append(text_block("常用位置"))
            location_buttons = [
                form_button(path[-100:], token, "project_location", f"_{i}")
                for i, path in locations.items()
            ]
            fields.extend(actions(*location_buttons))
        fields.append(text_block(f"当前目录\n{directory}"))
        if shown:
            heading = "点选子目录"
            if len(children) > DIRECTORIES_PER_PAGE:
                heading += f" · 第 {page + 1} 页"
            fields.append(text_block(heading))
            child_buttons = [
                form_button(child.name[:100], token, "project_open", f"_{i}")
                for i, child in enumerate(shown)
            ]
            fields.extend(actions(*child_buttons))
        navigation = [
            form_button(
                "上级目录", token, "project_up", disabled=Path(directory).parent == Path(directory)
            )
        ]
        if page:
            navigation.append(form_button("上一页目录", token, "project_page", "_0"))
        if (page + 1) * DIRECTORIES_PER_PAGE < len(children):
            navigation.append(form_button("下一页目录", token, "project_page", "_1"))
        fields.extend(actions(*navigation))

        more = [
            {
                "tag": "input",
                "name": "directory",
                "label": plain("完整路径"),
                "placeholder": plain("输入托管机器上的已有目录"),
                "max_length": CARD_DIRECTORY_LIMIT,
                "default_value": directory,
            },
            form_button("跳转目录", token, "project_jump"),
        ]
        if drive_options:
            more.extend(
                [
                    select("drive", "选择磁盘", list(drive_options.items())),
                    form_button("打开磁盘", token, "project_drive"),
                ]
            )
        fields.extend(
            [
                collapsed("更多位置", more),
                {
                    "tag": "input",
                    "name": "project_name",
                    "label": plain("项目名称（可选）"),
                    "placeholder": plain("留空使用文件夹名"),
                    "max_length": 100,
                    "default_value": name,
                },
                form_button("创建项目", token, "project_create", type="primary_filled"),
                collapsed(
                    "新建目录",
                    [
                        {
                            "tag": "input",
                            "name": "folder_name",
                            "label": plain("新文件夹名称"),
                            "placeholder": plain("在当前目录下创建，例如 my_app"),
                            "max_length": FOLDER_NAME_LIMIT,
                            "default_value": folder,
                        },
                        form_button(
                            "新建目录并创建项目", token, "project_create_folder", type="primary"
                        ),
                    ],
                    expanded=bool(folder),
                ),
            ]
        )
        elements = [text_block(notice)] if notice else []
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

    def _create_project(self, settings, token, context):
        scope = (settings.app_id, context["user_id"], context["chat_id"], context["project_flow"])
        directory, key = normalize_directory(context["directory"])
        name = context["project_name"]
        folder = context.get("folder_name")
        if not folder:
            with self.store.lock:
                if not self._authorized(settings, token, context):
                    return None
                return self.store.create_feishu_project(
                    *scope, name or Path(directory).name or directory, directory, key
                )

        if Path(directory) != Path(context["directory"]):
            raise Conflict("上级目录已变化，请重新选择后再创建。")
        child = Path(directory) / folder
        if len(str(child)) > CARD_DIRECTORY_LIMIT:
            raise Conflict("新目录的完整路径超过 1000 个字符。")
        with self.store.lock:
            if not self._authorized(settings, token, context):
                return None
            if project := self.store.feishu_project_creation(*scope):
                return project
            try:
                child.mkdir()
            except FileExistsError as exc:
                raise Conflict("同名文件或目录已存在。请换个名称，或点选已有目录。") from exc
            except OSError as exc:
                raise Conflict("无法新建目录，请检查当前目录是否可写。") from exc

            created = False
            try:
                directory, key = normalize_directory(str(child))
                if Path(directory) != child:
                    raise Conflict("新目录位置已变化，请重新选择后再创建。")
                if not self._authorized(settings, token, context):
                    return None
                project = self.store.create_feishu_project(*scope, name or folder, directory, key)
                created = project["directory_key"] == key
                return project
            finally:
                if not created:
                    try:
                        child.rmdir()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise Conflict(f"项目未登记，且无法清理目录，请检查 {child}。") from exc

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
            if operation in {"project_create", "project_create_folder"}:
                project = self._create_project(settings, token, context)
                if project is None:
                    return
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
        except (ValueError, OSError, Conflict, sqlite3.Error) as exc:
            # Keep a working form and its draft available after a bad jump or failed creation.
            source = self.store.feishu_card(context["source_token"], self.cards.clock())
            fallback = source.get("directory") if source else None
            if not fallback:
                fallback = str(Path.cwd().resolve())
            notice = "项目登记失败，请稍后重试。" if isinstance(exc, sqlite3.Error) else str(exc)
            folder = context.get("folder_name", "")
            try:
                content = self.browser(
                    settings,
                    context,
                    fallback,
                    context["project_name"],
                    notice=notice,
                    folder=folder,
                )
            except (ValueError, OSError):
                content = self.browser(
                    settings,
                    context,
                    str(Path.cwd().resolve()),
                    context["project_name"],
                    notice=notice,
                    folder=folder,
                )
        with self.store.lock:
            if not self._authorized(settings, token, context):
                return
        notifier.send_card(
            context["chat_id"], content, uuid="project:" + token + ":" + payload["request_id"]
        )
