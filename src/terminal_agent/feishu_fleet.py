"""Project routing and execution cards for Feishu conversations."""

import logging
import re
import secrets

import httpx
from pydantic import ValidationError

from .acceptance import attempt_summary
from .command_catalog import input_kind, shortcut_catalog
from .feishu import GROUP_LOCATOR, FeishuAPIError, FeishuBusy
from .feishu_autonomous import FeishuAutonomousControls, autonomous_form_card, autonomous_menu
from .feishu_cards import (
    NO_TASK,
    TASK_HINTS,
    TASK_STATES,
    actions,
    button,
    card,
    collapsed,
    completed_result_card,
    plain,
    release_controls,
    response,
    row,
    shortcut_controls,
    task_entry,
    terminal_keys,
    terminal_list_card,
    terminal_list_row,
    terminal_preview,
    terminal_summary,
    terminal_workspace,
    text_block,
)
from .feishu_group_suggestions import RESULT as GROUP_SUGGESTION_RESULT
from .feishu_group_suggestions import GroupProjectSuggestions
from .feishu_groups import ProjectGroupInput, permits
from .fleet_autonomous import OWNER, TARGET
from .roadmap import MAX_STEPS
from .storage import Conflict, NotFound

PAGE_SIZE = 6
FLEET_TASK_STATES = {**TASK_STATES, "PENDING": "排队中", "REJECTED": "未受理"}
TASK = re.compile(r"多机任务\s*[:：]\s*(.*)", re.S)
STOP = re.compile(r"多机停止跟踪(?:\s+(.*))?", re.S)
GROUP_COMMANDS = {"终端", "项目", "自动开发", "任务状态", "菜单", "工作台"}
GROUP_SETUP = "初始化项目群"
GROUP_CONSOLE = "项目控制台"
GROUP_CONSOLE_REPLACEMENT = "待更新项目控制台"
GROUP_CONSOLE_ITEMS = ("终端", "任务状态", "自动开发")
GROUP_MANAGEMENT_ITEMS = ("绑定项目", "解绑项目")
GROUP_MENU_ENTRIES = ("终端", *GROUP_MANAGEMENT_ITEMS)
GROUP_BINDING_ACTIONS = {
    "group_bind_open": "group_bind_intro",
    "group_bind_page": "group_bind_projects",
    "group_bind_select": "group_bind_projects",
    "group_bind_confirm": "group_bind_confirmation",
}
log = logging.getLogger(__name__)


def group_mention(message, content):
    text, mentions = content.get("text"), message.get("mentions")
    if not isinstance(text, str) or not isinstance(mentions, list):
        return None, ""
    text = text.lstrip()
    mention = re.match(r"^(@_user_\d+)\s*", text)
    if mention:
        for item in mentions:
            if (isinstance(item, dict) and item.get("key") == mention[1]
                    and isinstance(item.get("id"), dict)):
                return item["id"].get("open_id"), text[mention.end():].strip()
    return None, ""


class FeishuFleetControls:
    def __init__(self, gateway, cards, *, private_enabled=True):
        self.gateway, self.cards, self.store = gateway, cards, gateway.store
        self.private_enabled = private_enabled
        self.project_suggestions = GroupProjectSuggestions(self)
        self.group_menu_updates = {}
        self.group_management_tokens = {}

    def group(self, key):
        return self.gateway.groups.get(key[0], key[2])

    def group_binding_state(self, app_id, chat_id):
        route = self.gateway.groups.get(app_id, chat_id)
        return (bool(route["operators"]), route["route_id"]) if route else (False, None)

    def group_binding_message(self, settings, key, message, content):
        mentioned, command = group_mention(message, content)
        if not isinstance(mentioned, str):
            return None
        if not self.gateway.groups.menu_setup(key[0], key[2])[1]:
            if command in {"初始化", "绑定项目", "菜单"}:
                return self.queue_group_setup(
                    settings, key[2], message["message_id"], mentioned=mentioned,
                )
            return None
        if command in GROUP_COMMANDS | {"绑定项目"}:
            return self.queue_group_binding(settings, key[2], message["message_id"], mentioned)
        return None

    def queue_group_setup(self, settings, chat_id, message_id, *, mentioned=None):
        if (
            not settings.project_group_admins or not settings.app_id or not settings.app_secret
            or not re.fullmatch(r"oc_[\w-]{1,197}", chat_id)
        ):
            return None
        announced, ready = self.gateway.groups.menu_setup(settings.app_id, chat_id)
        if ready or (announced and mentioned is None):
            return None
        self.cards.send(settings, message_id, {"group_setup": chat_id, "mentioned": mentioned})
        return {"handled": True}

    def deliver_group_setup(self, settings, message_id, content, notifier):
        chat_id, mentioned = content["group_setup"], content["mentioned"]
        app_id = settings.app_id
        groups = self.gateway.groups

        def valid():
            announced, ready = groups.menu_setup(app_id, chat_id)
            return (
                not self.group_binding_state(app_id, chat_id)[0]
                and not ready and (not announced or mentioned is not None)
            )

        if not valid() or (mentioned is not None and mentioned != notifier.bot_open_id()):
            return
        links = {
            entry: (groups.menu_card(app_id, chat_id, entry) or {}).get("message_app_link")
            for entry in GROUP_MENU_ENTRIES
        }
        if all(links.values()):
            try:
                if notifier.project_group_menu_ready(chat_id, links):
                    with self.store.transaction():
                        groups.record_menu_setup(app_id, chat_id, ready=True)
                    return
            except (httpx.HTTPError, RuntimeError):
                # A failed read still leaves admins an explicit way to retry setup.
                pass
        token = self.cards._context(settings, "", chat_id, kind="group_setup")
        panel = card(GROUP_SETUP, [
            text_block("请项目群绑定管理员先初始化群菜单，再从「项目管理」绑定项目。"),
            button("初始化群菜单", token, "group_initialize", type="primary"),
        ])
        suffix = message_id if mentioned else "first-message"
        published = notifier.publish_group_console(
            chat_id, panel, uuid=f"group-setup:{app_id}:{chat_id}:{suffix}", valid=valid,
        )
        if published.get("message_id"):
            with self.store.transaction():
                groups.save_menu_card(
                    app_id, chat_id, GROUP_SETUP, published["message_id"],
                    notifier.group_message_link(chat_id, published),
                )
                groups.record_menu_setup(app_id, chat_id)

    def group_initialize_action(self, settings, key, context, message_id):
        if (
            not context or context["kind"] != "group_setup"
            or (context["app_id"], context["chat_id"]) != (key[0], key[2])
        ):
            raise Conflict("请在本群打开初始化卡片。")
        self.check_group_admin(settings, key[1])
        with self.store.transaction():
            if self.gateway.groups.menu_setup(key[0], key[2])[1]:
                return response("群菜单已就绪，请从「项目管理 → 绑定项目」选择项目。")
            self.queue_group_console(settings, key, self.group(key), message_id, initialize=True)
        return response("正在创建群菜单。")

    def queue_group_binding(self, settings, chat_id, event_id, mentioned):
        if (
            not settings.project_group_admins or not settings.app_id or not settings.app_secret
            or not isinstance(chat_id, str) or not re.fullmatch(r"oc_[\w-]{1,197}", chat_id)
            or not isinstance(event_id, str) or not 1 <= len(event_id) <= 200
        ):
            return {"ignored": True}
        with self.store.transaction():
            bound, revision = self.group_binding_state(settings.app_id, chat_id)
            if bound:
                return {"ignored": True}
            claim = f"feishu-group-bind:{settings.app_id}:mention:{event_id}"
            if not self.store.claim_capture_request(claim, self.cards.clock()):
                return {"handled": True, "duplicate": True}
            self.cards.send(settings, event_id, {
                "group_binding": chat_id, "revision": revision, "mentioned": mentioned,
            })
        return {"handled": True}

    def deliver_group_binding(self, settings, event_id, content, notifier):
        chat_id, revision = content["group_binding"], content["revision"]

        def valid():
            return self.group_binding_state(settings.app_id, chat_id) == (False, revision)

        if not valid():
            return
        bot_open_id = notifier.bot_open_id()
        mentioned = content["mentioned"]
        if mentioned is not None and mentioned != bot_open_id:
            return
        token = self.cards._context(
            settings, "", chat_id, kind="group_bind_intro", revision=revision,
            bot_open_id=bot_open_id,
        )
        panel = card("绑定项目", [
            text_block("请项目群绑定管理员选择本群对应的机器和项目。"),
            button("绑定项目", token, "group_bind_open", type="primary"),
        ])
        notifier.reply(event_id, {"card": panel}, valid=valid)

    def group_binding_action(self, settings, key, context, operation, value, message_id):
        app_id, user_id, chat_id = key
        kind = GROUP_BINDING_ACTIONS.get(operation)
        if (
            not kind or not context or context["kind"] != kind
            or (context["app_id"], context["chat_id"]) != (app_id, chat_id)
            or (kind != "group_bind_intro" and context["user_id"] != user_id)
        ):
            raise Conflict("此绑定卡片已失效，请在本群重新发送「@机器人 绑定项目」。")
        self.check_group_admin(settings, user_id)
        binding = {field: context[field] for field in ("revision", "bot_open_id")}
        with self.store.transaction():
            if not self.gateway.groups.menu_setup(app_id, chat_id)[1]:
                raise Conflict("请先通过群内的初始化卡片创建菜单。")
            if self.group_binding_state(app_id, chat_id) != (False, binding["revision"]):
                raise Conflict("项目群绑定已变化，请查看本群最新的绑定状态。")
            if operation in {"group_bind_open", "group_bind_page"}:
                page = value.get("page", 0)
                if type(page) is not int:
                    raise ValueError("invalid page")
                return response("请选择项目", self.projects(settings, key, page, binding=binding))
            if operation == "group_bind_select":
                index = value.get("index")
                if type(index) is not int or not 0 <= index < len(context["targets"]):
                    raise ValueError("invalid project selection")
                machine_id, project_id = context["targets"][index]
            else:
                machine_id, project_id = context["machine_id"], context["project_id"]
            name, project, _ = self.gateway.target(machine_id, project_id)
            if not self.gateway.project_groups_supported(machine_id):
                raise Conflict("请先更新目标机器的执行节点。")
            label = f"{project.name} · {name}（{machine_id}）"
            group_name = f"{project.name} · {name}"
            if operation == "group_bind_select":
                token = self.cards._context(
                    settings, user_id, chat_id, kind="group_bind_confirmation",
                    machine_id=machine_id, project_id=project_id, **binding,
                )
                return response("请确认", card("确认绑定项目", [
                    text_block(label),
                    text_block(f"绑定后，群名将更新为「{group_name}」。"),
                    button("确认绑定", token, "group_bind_confirm", type="primary"),
                ]))
            if not isinstance(message_id, str) or not 1 <= len(message_id) <= 200:
                raise ValueError("invalid message id")
            target = ProjectGroupInput(
                machine_id=machine_id, project_id=project_id, operators={user_id},
            )
            self.gateway.groups.set(app_id, chat_id, binding["bot_open_id"], target)
            route = self.group(key)
            route_id = route["route_id"]
            try:
                rename_queued = self.cards.send(settings, message_id, {
                    "group_rename": group_name, "key": key, "route_id": route_id,
                })
            except FeishuBusy:
                rename_queued = False
        rename_status = (
            f"正在将群名更新为「{group_name}」。" if rename_queued
            else "本次未能安排自动改名，可在飞书群设置中修改群名。"
        )
        return response("项目群已绑定", card("项目群已绑定", [
            text_block(label),
            text_block(rename_status),
            text_block("点击下方「终端」打开新卡片，或在群里发送「终端」。"),
            self.group_shortcuts(settings, chat_id, route),
        ], "green"))

    def deliver_group_rename(self, message_id, content, notifier):
        key, route_id = content["key"], content["route_id"]
        group_name = content["group_rename"]

        def valid():
            return self.group_reply_allowed(key, route_id)

        if not valid():
            return
        try:
            if not notifier.rename_project_group(key[2], group_name, valid=valid):
                return
        except (httpx.HTTPError, RuntimeError) as exc:
            log.warning(
                "Feishu group rename failed error=%s code=%s request_id=%s",
                type(exc).__name__, getattr(exc, "code", None), getattr(exc, "request_id", ""),
            )
            text = "项目已绑定，群名更新失败。请检查飞书应用的「更新群信息」权限和群编辑权限。"
        else:
            text = f"群名已更新为「{group_name}」。"
        notifier.reply(message_id, text, valid=valid)

    def queue_group_console(self, settings, key, route, message_id, *, initialize=False):
        self.cards.send(settings, message_id, {
            "group_console": True, "key": key, "route_id": route["route_id"] if route else None,
            "initialize": initialize,
        })

    def deliver_group_console(self, settings, message_id, content, notifier):
        key, route_id = content["key"], content["route_id"]
        app_id, _, chat_id = key
        initialize = content["initialize"]
        groups = self.gateway.groups

        def valid():
            if not initialize:
                return self.group_reply_allowed(key, route_id)
            return (
                key[1] in settings.project_group_admins
                and self.group_binding_state(app_id, chat_id)[1] == route_id
            )

        if not valid() or (initialize and groups.menu_setup(app_id, chat_id)[1]):
            return
        links, installed = {}, False
        try:
            route = self.group(key)
            bot_open_id = route["bot_open_id"] if route else notifier.bot_open_id()
            links = self.group_menu_links(
                settings, key, message_id, notifier, valid, bot_open_id, initialize=initialize,
            )
            if all(links.values()):
                installed = notifier.install_group_menu(chat_id, links, valid=valid)
                if installed:
                    with self.store.transaction():
                        groups.record_menu_setup(app_id, chat_id, ready=True)
                    if initialize and (console := groups.menu_card(app_id, chat_id, GROUP_CONSOLE)):
                        notifier.update_group_console(
                            console["message_id"],
                            self.group_console_card(
                                settings, chat_id, bot_open_id, initialize=False,
                            ),
                            valid=valid,
                        )
        except (httpx.HTTPError, RuntimeError) as exc:
            log.warning(
                "Feishu group menu unavailable error=%s code=%s",
                type(exc).__name__, getattr(exc, "code", None),
            )
        if message_id:
            if installed:
                text = (
                    "群菜单已初始化。请打开「项目管理 → 绑定项目」选择机器和项目。"
                    if initialize else f"已设置群菜单「{GROUP_LOCATOR}」和「项目管理」。"
                )
            elif initialize:
                text = "群菜单未建成。请检查机器人管理群菜单的权限和菜单位置，再点击初始化重试。"
            else:
                text = "请使用群内「项目控制台」卡片。群菜单需要可用的菜单位置和管理权限。"
                if links.get("终端"):
                    text += f"\n{links['终端']}"
            notifier.reply(message_id, text, valid=valid)

    def group_menu_links(
        self, settings, key, message_id, notifier, valid, bot_open_id, *, initialize,
    ):
        app_id, _, chat_id = key
        groups = self.gateway.groups
        links = {}
        for entry in GROUP_MENU_ENTRIES:
            if existing := groups.menu_card(app_id, chat_id, entry):
                links[entry] = notifier.group_console_link(chat_id, existing)
        missing = [entry for entry in GROUP_MENU_ENTRIES if not links.get(entry)]
        if not missing:
            return links
        if not valid():
            return {}
        message = groups.menu_card(app_id, chat_id, GROUP_CONSOLE)
        if not message and not initialize:
            message = groups.menu_card(app_id, chat_id, "终端")
        if not message:
            panel = self.group_console_card(settings, chat_id, bot_open_id, initialize=initialize)
            if initialize:
                try:
                    if not notifier.update_group_console(message_id, panel, valid=valid):
                        return {}
                    setup = groups.menu_card(app_id, chat_id, GROUP_SETUP)
                    message = setup if setup and setup["message_id"] == message_id else {
                        "message_id": message_id,
                    }
                except FeishuAPIError as exc:
                    if exc.code != 230031:  # An older setup card is no longer editable.
                        raise
            if not message:
                message = notifier.publish_group_console(
                    chat_id, panel, uuid=f"group-menu:{app_id}:{chat_id}:console:{message_id}",
                    valid=valid,
                )
            if not message.get("message_id"):
                return {}
            with self.store.transaction():
                groups.save_menu_card(app_id, chat_id, GROUP_CONSOLE, message["message_id"])
        link = notifier.group_console_link(chat_id, message)
        if not link:
            return {}
        with self.store.transaction():
            groups.save_menu_card(app_id, chat_id, GROUP_CONSOLE, message["message_id"], link)
            for entry in missing:
                groups.save_menu_card(app_id, chat_id, entry, message["message_id"], link)
                links[entry] = link
        return links

    @staticmethod
    def shortcut_row(token):
        return row(
            button("终端", token, "group_console_open", entry="终端"),
            button("最近任务", token, "group_console_open", entry="任务状态"),
            button("自动开发", token, "group_console_open", entry="自动开发"),
        )

    def group_shortcuts(self, settings, chat_id, route, *, target=None):
        # Navigation is shared, but the new card belongs to the operator who clicked.
        token = self.cards._context(
            settings, "", chat_id, kind="group_shortcuts", route_id=route["route_id"],
            target={field: target[field] for field in TARGET} if target else None,
        )
        return self.shortcut_row(token)

    def group_console_card(self, settings, chat_id, bot_open_id, *, initialize):
        token = self.cards._context(settings, "", chat_id, kind="group_console")
        elements = [self.shortcut_row(token)]
        elements.extend(self.group_management_controls(settings, chat_id, bot_open_id))
        if initialize:
            token = self.cards._context(settings, "", chat_id, kind="group_setup")
            elements.append(button("初始化群菜单", token, "group_initialize"))
        return card(GROUP_CONSOLE, elements)

    def group_management_controls(self, settings, chat_id, bot_open_id):
        management = []
        for entry in GROUP_MANAGEMENT_ITEMS:
            key = (settings.app_id, chat_id, bot_open_id, entry)
            token = self.group_management_tokens.get(key)
            if not token or not self.store.feishu_card(token, self.cards.clock()):
                token = self.cards._context(
                    settings, "", chat_id, kind="group_management",
                    entry=entry, bot_open_id=bot_open_id,
                )
                self.group_management_tokens[key] = token
            management.append(button(entry, token, "group_console_open"))
        return [row(*management)]

    def shared_terminal_panel(self, settings, chat_id, route, inventory, can_scan):
        elements, terminals = [], []
        if isinstance(inventory, str):
            elements.append(text_block(inventory))
        else:
            name, project, terminals = inventory
            elements.append(text_block(f"绑定项目：{project.name}\n机器：{name}"))
            if not terminals:
                elements.append(text_block("请在目标机器的项目目录打开终端并启动 Agent。"))
        shown = terminals[:PAGE_SIZE]
        token = self.cards._context(
            settings, "", chat_id, kind="group_terminal_menu", route_id=route["route_id"],
            targets=[[t.terminal_id, t.agent] for t in shown],
        )

        def control(label, entry, **values):
            return button(label, token, "group_console_open", entry=entry, **values)

        for index, terminal in enumerate(shown):
            elements.append(terminal_list_row(
                index + 1, terminal.name, terminal.agent,
                "可发送任务" if terminal.ready else "暂不可发送",
                control("选择此终端", "select", index=index),
            ))
        elements.append(row(
            control("所有终端" if len(terminals) > PAGE_SIZE else "刷新终端", "终端"),
            control("检测项目归属", "scan", disabled=not can_scan),
        ))
        elements.extend(self.group_management_controls(settings, chat_id, route["bot_open_id"]))
        elements.append(self.shortcut_row(token))
        return card("终端控制台", elements)

    def refresh_group_menu(self, settings, notifier):
        groups = self.gateway.groups
        app_id, now = settings.app_id, self.cards.clock()
        for message in groups.ready_menu_cards(app_id, GROUP_CONSOLE):
            chat_id, message_id = message["chat_id"], message["message_id"]
            route = groups.get(app_id, chat_id)
            if not route:
                continue
            bound = bool(route["operators"])
            can_scan = False
            inventory = "本群尚未绑定项目。"
            if bound:
                machine_id, project_id = route["machine_id"], route["project_id"]
                try:
                    inventory = self.gateway.target(machine_id, project_id)
                    can_scan = self.gateway.project_assignment_supported(machine_id)
                except Conflict as exc:
                    inventory = str(exc)
            revision = route["route_id"]
            state = (message_id, revision, inventory, can_scan)
            update_key = (app_id, chat_id)
            cached = self.group_menu_updates.get(update_key)
            if cached and cached[0] == state and now < cached[1]:
                continue

            def valid(chat_id=chat_id, revision=revision):
                return self.group_binding_state(app_id, chat_id)[1] == revision

            with self.store.lock:
                if not valid():
                    continue
                panel = (
                    self.shared_terminal_panel(settings, chat_id, route, inventory, can_scan)
                    if bound else self.group_console_card(
                        settings, chat_id, route["bot_open_id"], initialize=False,
                    )
                )
            try:
                try:
                    updated = notifier.update_group_console(message_id, panel, valid=valid)
                except FeishuAPIError as exc:
                    if exc.code != 230031:
                        raise
                    updated = self.replace_group_console(
                        notifier, app_id, chat_id, message_id, panel, valid,
                    )
                self.group_menu_updates[update_key] = (state, now + (3600 if updated else 60))
            except (httpx.HTTPError, RuntimeError) as exc:
                self.group_menu_updates[update_key] = (state, now + 60)
                log.warning("Feishu group terminal panel update failed (%s)", type(exc).__name__)
            return

    def replace_group_console(self, notifier, app_id, chat_id, message_id, panel, valid):
        groups = self.gateway.groups
        previous = {
            entry: (groups.menu_card(app_id, chat_id, entry) or {}).get("message_app_link")
            for entry in GROUP_MENU_ENTRIES
        }
        if not valid() or not all(previous.values()):
            return False
        replacement = groups.menu_card(app_id, chat_id, GROUP_CONSOLE_REPLACEMENT)
        if not replacement:
            replacement = notifier.publish_group_console(
                chat_id, panel, uuid=f"group-menu:{app_id}:{chat_id}:replace:{message_id}",
                valid=valid,
            )
            if not replacement.get("message_id"):
                return False
            link = notifier.group_console_link(chat_id, replacement)
            if not link:
                return False
            with self.store.transaction():
                groups.save_menu_card(
                    app_id, chat_id, GROUP_CONSOLE_REPLACEMENT, replacement["message_id"], link,
                )
        else:
            link = replacement["message_app_link"]
        links = dict.fromkeys(GROUP_MENU_ENTRIES, link)
        if not notifier.install_group_menu(chat_id, links, valid=valid, previous_links=previous):
            return False
        with self.store.transaction():
            for entry in (GROUP_CONSOLE, *GROUP_MENU_ENTRIES):
                groups.save_menu_card(app_id, chat_id, entry, replacement["message_id"], link)
            groups.delete_menu_card(app_id, chat_id, GROUP_CONSOLE_REPLACEMENT)
        return True

    def group_console_action(self, settings, key, context, value, header):
        app_id, user_id, chat_id = key
        if (
            not context or context["kind"] not in {
                "group_console", "group_management", "group_terminal_menu", "group_shortcuts",
            }
            or (context["app_id"], context["chat_id"]) != (app_id, chat_id)
        ):
            raise Conflict("请在本群打开「项目控制台」。")
        management = context["kind"] == "group_management"
        terminal_menu = context["kind"] == "group_terminal_menu"
        entry = context["entry"] if management else value.get("entry")
        if not management and entry not in GROUP_CONSOLE_ITEMS and not (
            terminal_menu and entry in {"select", "scan"}
        ):
            raise ValueError("unknown group console entry")
        with self.store.transaction():
            route = self.group(key)
            if management:
                self.check_group_admin(settings, user_id)
            elif not route or not route["operators"]:
                raise Conflict("本群尚未绑定，请打开「项目管理 → 绑定项目」。")
            elif not permits(route, user_id):
                raise Conflict("请联系项目群管理员开通操作权限。")
            if (terminal_menu or context["kind"] == "group_shortcuts") and (
                context["route_id"] != route["route_id"]
            ):
                raise Conflict("项目群绑定已变化，请在群里重新发送「终端」。")
            event_id = header.get("event_id")
            if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
                raise ValueError("invalid event id")
            claim = f"feishu-group-console:{app_id}:{chat_id}:{event_id}"
            if self.store.claim_capture_request(claim, self.cards.clock()):
                revision = route["route_id"] if route else None
                if management:
                    panel = self.group_management_panel(settings, key, context, route, revision)
                elif entry == "select":
                    terminal_id, agent = self.choice(context, value)
                    panel = self.select_terminal(
                        settings, key, route["machine_id"], route["project_id"], terminal_id, agent,
                    )
                elif entry == "scan":
                    token = self.context(
                        settings, key, kind="fleet_project_suggestion_scan",
                        machine_id=route["machine_id"], project_id=route["project_id"],
                    )
                    self.project_suggestions.queue(settings, token, event_id)
                    return response("正在检测项目归属，完成后将在本群发送结果。")
                elif entry == "自动开发" and (target := context.get("target")):
                    if not permits(route, user_id, target):
                        raise Conflict("终端不属于当前绑定项目。")
                    panel = self.autonomous_panel(settings, key, target)
                else:
                    panel = self.group_panel(settings, key, route, entry)
                self.cards.send(settings, "", {
                    "group_panel": panel, "key": key, "route_id": revision,
                    "uuid": claim, "binding_admin": management,
                    "scan_project": not management and entry in {"终端", "select"},
                })
        return response("将在本群打开操作卡片。")

    @staticmethod
    def check_group_admin(settings, user_id):
        if user_id not in settings.project_group_admins:
            raise Conflict("请由项目群绑定管理员操作。")

    def group_management_panel(self, settings, key, context, route, revision):
        bound = bool(route and route["operators"])
        if context["entry"] == "绑定项目":
            if bound:
                raise Conflict("本群已绑定项目。更换项目请先解绑。")
            if not self.gateway.groups.menu_setup(key[0], key[2])[1]:
                raise Conflict("请先通过群内的初始化卡片创建菜单。")
            return self.projects(settings, key, binding={
                "revision": revision, "bot_open_id": context["bot_open_id"],
            })
        if not bound:
            raise Conflict("本群当前没有绑定项目。")
        token = self.cards._context(
            settings, *key[1:], kind="group_unbind_confirmation", revision=revision,
        )
        return card("确认解绑项目", [
            text_block("解绑后，本群的终端入口将停用，后续自动开发任务将停止派发。"),
            button("确认解绑", token, "group_unbind_confirm", type="danger"),
        ], "red")

    def group_unbind_action(self, settings, key, context):
        if (
            not context or context["kind"] != "group_unbind_confirmation"
            or (context["app_id"], context["user_id"], context["chat_id"]) != key
        ):
            raise Conflict("请在本群重新打开「解绑项目」。")
        app_id, user_id, chat_id = key
        self.check_group_admin(settings, user_id)
        with self.store.transaction():
            if self.group_binding_state(app_id, chat_id) != (True, context["revision"]):
                raise Conflict("项目群绑定已变化，请重新打开「解绑项目」。")
            self.gateway.groups.remove(app_id, chat_id)
            self.gateway.autonomous.revoke_group_runs(app_id, chat_id)
        return response("项目群已解绑", card("项目群已解绑", [
            text_block("可以从「项目管理 → 绑定项目」重新绑定。"),
        ], "green"))

    def group_panel_allowed(self, settings, content):
        key, revision = content["key"], content["route_id"]
        if content.get("binding_admin"):
            return (
                key[1] in settings.project_group_admins
                and self.group_binding_state(key[0], key[2])[1] == revision
            )
        return self.group_reply_allowed(key, revision)

    def group_panel(self, settings, key, route, entry):
        if entry == "自动开发":
            return self.autonomous_history(settings, key)
        if entry in {"任务状态", "工作台"}:
            return self.recent(settings, key, route["machine_id"], route["project_id"])
        return self.terminals(settings, key, route["machine_id"], route["project_id"], direct=True)

    def recent(self, settings, key, machine_id, project_id):
        tasks = self.store._rows(
            "SELECT task_id,status,terminal_name,project_name,machine_name,agent,"
            "substr(result,1,140) AS preview FROM fleet_tasks WHERE "
            "source='feishu' AND app_id=? AND user_id=? AND chat_id=? "
            "AND machine_id=? AND project_id=? AND group_scoped=? ORDER BY rowid DESC LIMIT 8",
            (*key, machine_id, project_id, bool(self.group(key))),
        )
        elements = []
        group = self.group(key)
        if group:
            elements.extend(self.run_rows(settings, key, group)[:3])
        for task in tasks:
            token = self.context(settings, key, kind="fleet_task_status", task_id=task["task_id"])
            elements.append(row(
                text_block(
                    f"{task['project_name']} · {task['machine_name']} · "
                    f"{task['terminal_name']} · {task['agent']}\n"
                    f"{FLEET_TASK_STATES.get(task['status'], '处理中')} · {task['task_id'][:12]}"
                ),
                button("查看任务", token, "fleet_task_status"),
            ))
            if group and task["status"] == "COMPLETED":
                if task["preview"]:
                    elements.append(text_block(task["preview"], muted=True))
                controls = [button("查看结果", token, "fleet_task_result")]
                if self.gateway.console_task(task["task_id"])["has_screenshot"]:
                    controls.append(button("查看截图", token, "fleet_task_image"))
                elements.append(row(*controls))
        if not elements:
            elements.append(text_block("此会话还没有该项目的任务。"))
        token = self.context(
            settings, key, kind="fleet_recent", machine_id=machine_id, project_id=project_id,
        )
        elements.append(row(
            button("刷新任务", token, "fleet_recent"),
            button("选择终端", token, "fleet_terminals", page=0),
        ))
        if route := self.group(key):
            elements.append(self.group_shortcuts(settings, key[2], route))
        return card("最近任务", elements)

    def task_status(self, settings, key, task_id, *, image_upload_failed=False):
        self.gateway.owned_task(key, task_id)
        task = self.gateway.console_task(task_id)
        token = self.context(settings, key, kind="fleet_task_status", task_id=task_id)
        if route := self.group(key):
            panel = self.group_task_status(task, token, image_upload_failed=image_upload_failed)
            panel["body"]["elements"].append(self.group_shortcuts(settings, key[2], route))
            return panel
        status = FLEET_TASK_STATES.get(task["status"], "处理中")
        elements = [
            text_block(f"{status} · {task_id[:12]}"),
            text_block(
                f"{task['project_name']} · {task['machine_name']} · {task['terminal_name']}",
                muted=True,
            ),
        ]
        if task["result"]:
            elements.append(text_block(task["result"]))
        elements.append(row(
            button("查看状态", token, "fleet_task_status"),
            button("新任务", token, "fleet_new_task", type="primary_filled"),
        ))
        elements.append(row(button("终端管理", token, "fleet_manage_terminal")))
        return card("任务状态", elements)

    def group_task_status(self, task, token, *, image_upload_failed=False):
        status = task["status"]
        new_task = button("新任务", token, "fleet_new_task", type="primary_filled")
        text_result = button("查看任务结果", token, "fleet_task_result")
        if status == "COMPLETED":
            if task["image_key"]:
                return completed_result_card(task["image_key"], new_task, text_result)
            notice = "结果截图不可用。"
            controls = [
                button("继续任务", token, "fleet_new_task", type="primary_filled"), text_result,
            ]
            if task["has_screenshot"]:
                notice = (
                    "截图上传失败，可点击「查看截图」重试。" if image_upload_failed
                    else "点击「查看截图」加载结果截图。"
                )
                controls.append(button("查看截图", token, "fleet_task_image"))
            return card("结果截图", [text_block(notice, muted=True), *actions(*controls)], "green")
        overdue = task["tracking_overdue"] and status in {"SENDING", "RUNNING"}
        label = "执行时间较长，继续跟踪" if overdue else FLEET_TASK_STATES[status]
        if overdue:
            hint = "已超过设定的等待时间，仍在跟踪原任务；确认完成后会自动发送结果，请勿重复提交。"
        elif status == "WAITING_APPROVAL":
            hint = "请在执行机器上处理确认后刷新状态。"
        else:
            hint = TASK_HINTS.get(status, "请查看任务结果后重新提交。")
        elements = [
            text_block(label),
            text_block(
                terminal_summary(task["project_name"], task["terminal_name"], task["agent"]),
                muted=True,
            ),
            text_block(hint, muted=True),
            row(button("刷新状态", token, "fleet_task_status", type="primary_filled")),
        ]
        if task["result"]:
            elements.append(row(text_result))
        if task["finished"]:
            elements.append(row(new_task))
        elements.append(row(button("终端管理", token, "fleet_manage_terminal")))
        return card("任务状态", elements)

    def group_task_result(self, settings, key, task_id, token):
        self.gateway.owned_task(key, task_id)
        task = self.gateway.console_task(task_id)
        return card("任务文字结果", [
            text_block(task["result"] or "此任务没有已保存的文字结果。"),
            row(button("返回任务", token, "fleet_task_status")),
            self.group_shortcuts(settings, key[2], self.group(key)),
        ], "green")

    def group_reply_allowed(self, key, route_id):
        route = self.group(key)
        return bool(route and route["route_id"] == route_id and permits(route, key[1]))

    def local_terminal_allowed(self, context):
        key = tuple(context[field] for field in OWNER)
        route = self.group(key)
        if (
            not route or route["route_id"] != context.get("group_route_id")
            or not permits(route, key[1], context) or route["machine_id"] != self.store.machine_id
        ):
            return False
        return any(
            terminal["terminal_id"] == context["terminal_id"] and terminal["visible"]
            and terminal["project_id"] == route["project_id"]
            and terminal["agent"] == context["agent"]
            for terminal in self.store.list_terminals()
        )

    def context(self, settings, key, **values):
        if route := self.group(key):
            values["group_route_id"] = route["route_id"]
        return self.cards._context(settings, *key[1:], **values)

    def guard(self, key):
        if not self.private_enabled or self.group(key):
            raise Conflict("此机器人未启用私聊多机管理。")
        if not self.store.feishu_bound(*key):
            raise Conflict("请先在此私聊绑定飞书机器人。")
        if self.store.feishu_project(key[0]) or self.store.feishu_terminal(key[0]):
            raise Conflict("机器人已固定项目或终端，请解除固定绑定后使用多机项目。")

    def message(self, settings, key, chat_type, message_id, text):
        if not self.private_enabled:
            return None
        task = TASK.fullmatch(text)
        stop = STOP.fullmatch(text)
        if text not in {"多机项目", "多机自动开发"} and not task and not stop:
            return None
        if chat_type != "p2p":
            return "请在已绑定的飞书私聊中使用多机项目。"
        try:
            self.guard(key)
            if text == "多机自动开发":
                return {"card": self.autonomous_history(settings, key)}
            if stop:
                task_id = (stop[1] or "").lower().strip()
                if not re.fullmatch(r"[a-f0-9]{8}(?:[a-f0-9]{24})?", task_id):
                    return "发送「多机停止跟踪 任务编号」，任务编号见任务回执。"
                return self.confirm_stop(settings, key, task_id)
            if not task:
                return {"card": self.projects(settings, key)}
            task_id, created = self.gateway.queue(key, message_id, task[1])
            if not created:
                return f"多机任务 {task_id[:8]} 已受理。"
            return (
                f"多机任务 {task_id[:8]} 已排队。\n"
                f"需要停止跟踪时，发送「多机停止跟踪 {task_id[:8]}」。"
            )
        except Conflict as exc:
            return str(exc)
        except ValidationError:
            return "请输入 1 至 1000 字的有效任务正文。"

    def group_message(self, settings, key, message, content, route):
        if not permits(route, key[1]):
            return {"ignored": True}
        mentioned, command = group_mention(message, content)
        text = content.get("text")
        if not message.get("mentions") and isinstance(text, str) and text.strip() == "终端":
            command = "终端"
        elif mentioned != route["bot_open_id"]:
            return {"ignored": True}
        task = re.fullmatch(r"任务\s*[:：]\s*(.*)", command, re.S)
        stop = re.fullmatch(r"停止跟踪\s+([a-fA-F0-9]{8}|[a-fA-F0-9]{32})", command)
        if command not in GROUP_COMMANDS and not task and not stop:
            return {"ignored": True}
        claim = f"feishu-group-message:{key[0]}:{message['message_id']}"
        with self.store.transaction():
            if not self.store.claim_capture_request(claim, self.cards.clock()):
                return {"handled": True, "duplicate": True}
            if command == "菜单":
                self.queue_group_console(settings, key, route, message["message_id"])
                return {"handled": True}
            try:
                if task:
                    if not self.gateway.selection(key):
                        raise Conflict("请先 @机器人 发送「终端」，选择执行终端。")
                    task_id, _ = self.gateway.queue(key, message["message_id"], task[1])
                    reply = f"任务已提交：{task_id}\n发送「任务状态」查询。"
                elif stop:
                    reply = self.confirm_stop(settings, key, stop[1].lower())
                else:
                    reply = {"card": self.group_panel(settings, key, route, command)}
            except Conflict as exc:
                reply = str(exc)
            except ValidationError:
                reply = "请输入 1 至 1000 字的有效任务正文。"
            self.cards.send(settings, message["message_id"], {
                "group_reply": reply, "key": key, "route_id": route["route_id"],
                "scan_project": command in {"终端", "项目"} and isinstance(reply, dict),
            })
        return {"handled": True}

    @staticmethod
    def page(items, page, *, size=PAGE_SIZE):
        last = max(0, (len(items) - 1) // size)
        page = min(max(page, 0), last)
        start = page * size
        return items[start:start + size], page, last

    @staticmethod
    def navigation(token, action, page, last):
        buttons = []
        if page:
            buttons.append(button("上一页", token, action, page=page - 1))
        if page < last:
            buttons.append(button("下一页", token, action, page=page + 1))
        return [row(*buttons)] if buttons else []

    def projects(self, settings, key, page=0, *, binding=None):
        projects = [
            (machine_id, snapshot.name, project)
            for machine_id, snapshot in self.gateway.inventory().items()
            if binding is None or (
                self.gateway.online(machine_id)
                and self.gateway.project_groups_supported(machine_id)
            )
            for project in snapshot.projects
        ]
        if binding is None:
            projects.sort(key=lambda p: (not self.gateway.online(p[0]), p[1], p[2].name, p[0]))
        else:
            projects.sort(key=lambda p: (
                p[2].last_used_at is None, -(p[2].last_used_at or 0), -(p[2].created_at or 0),
                p[1], p[2].name, p[0], p[2].project_id,
            ))
        shown, page, last = self.page(projects, page)
        targets = [[machine_id, project.project_id] for machine_id, _, project in shown]
        if binding is None:
            token = self.context(settings, key, kind="fleet_projects", targets=targets)
            page_action, select_action, title = "fleet_projects", "fleet_project", "多机项目"
        else:
            token = self.cards._context(
                settings, *key[1:], kind="group_bind_projects", targets=targets, **binding,
            )
            page_action, select_action, title = "group_bind_page", "group_bind_select", "选择群项目"
        elements = []
        for index, (machine_id, name, project) in enumerate(shown):
            label = f"{project.name} · {name}（{machine_id}）"
            if self.gateway.online(machine_id):
                elements.append(row(text_block(label), button(
                    "选择项目", token, select_action, index=index,
                )))
            else:
                elements.append(text_block(f"{label} · 离线"))
        if not elements:
            elements.append(text_block("暂无可见项目。请在执行机器上登记项目并连接网关。"))
        elements.extend(self.navigation(token, page_action, page, last))
        elements.append(button("刷新项目", token, page_action, page=page))
        return card(title, elements)

    def terminals(self, settings, key, machine_id, project_id, page=0, *, direct=False):
        name, project, terminals = self.gateway.target(machine_id, project_id)
        group = self.group(key)
        if group and not self.gateway.project_groups_supported(machine_id):
            raise Conflict("请更新目标机器的执行节点，再打开项目群终端。")
        if direct and len(terminals) == 1:
            terminal = terminals[0]
            return self.select_terminal(
                settings, key, machine_id, project_id, terminal.terminal_id, terminal.agent,
            )
        shown, page, last = self.page(terminals, page)
        token = self.context(
            settings, key, kind="fleet_terminals", machine_id=machine_id,
            project_id=project_id,
            targets=[[t.terminal_id, t.agent] for t in shown],
        )
        elements = [text_block(f"{'绑定项目' if group else '项目'}：{project.name}\n机器：{name}")]
        elements.append(text_block("📁 " + project.name))
        for index, terminal in enumerate(shown):
            elements.append(terminal_list_row(
                page * PAGE_SIZE + index + 1, terminal.name, terminal.agent,
                "可发送任务" if terminal.ready else "暂不可发送",
                button("选择此终端", token, "fleet_select", index=index),
            ))
        if not shown:
            elements.append(text_block(
                "请在目标机器的项目目录打开终端并启动 Agent。" if group
                else "请在目标机器打开终端，将它分配到此项目并启动 Agent。"
            ))
        elements.extend(self.navigation(token, "fleet_terminals", page, last))
        refresh = button("刷新终端", token, "fleet_terminals", page=page)
        if group:
            elements.append(row(refresh))
            elements.append(self.project_suggestions.control(token, machine_id))
            elements.append(self.group_shortcuts(settings, key[2], group))
        else:
            elements.append(row(button("最近任务", token, "fleet_recent"), refresh))
            elements.append(row(button("返回项目", token, "fleet_projects", page=0)))
        return terminal_list_card(elements, page, last + 1)

    def select_terminal(self, settings, key, machine_id, project_id, terminal_id, agent):
        self.gateway.select(key, machine_id, project_id, terminal_id, agent, require_ready=False)
        return self.workspace(settings, key, {
            "machine_id": machine_id, "project_id": project_id,
            "terminal_id": terminal_id, "agent": agent,
        })

    def release_reason(self, key, target, terminal):
        if terminal.block_reason is None:
            return "请升级目标执行节点并启用终端管理协议。"
        if not terminal.reservation:
            return NO_TASK
        try:
            task = self.gateway.owned_task(key, terminal.reservation)
            if (
                task["task_id"] == terminal.reservation
                and all(task[k] == target[k] for k in ("machine_id", "project_id", "terminal_id"))
                and bool(task["group_scoped"]) == bool(self.group(key))
            ):
                return ""
        except Conflict:
            pass
        return "只能释放本人在此会话提交的任务。其他占用请在原会话或执行机器处理。"

    def terminal_action(self, settings, key, context, operation, token, event_id):
        confirm = operation == "fleet_confirm_release"
        if context["kind"] != ("fleet_release" if confirm else "fleet_workspace"):
            raise Conflict("请重新打开终端并确认操作。")
        if not self.gateway.feishu_authorized(key, context):
            raise Conflict("项目授权已变化，请重新打开终端。")
        machine, project, terminal = self.gateway.target(
            context["machine_id"], context["project_id"], context["terminal_id"],
            require_ready=False,
        )
        if terminal.block_reason is None:
            raise Conflict("请升级目标执行节点并启用终端管理协议。")
        if operation != "fleet_rescan":
            if why := self.release_reason(key, context, terminal):
                raise Conflict(why)
            if context.get("release_task_id") != terminal.reservation:
                raise Conflict("占用任务已变化，请刷新后重新确认。")
            if not confirm:
                target = {field: context[field] for field in TARGET}
                confirmation = self.context(
                    settings, key, kind="fleet_release", release_task_id=terminal.reservation,
                    **target,
                )
                return response("请核对任务和终端", card("确认强制释放", [
                    text_block(f"机器：{machine}\n项目：{project.name}\n终端：{terminal.name}"
                               f"\n任务：{terminal.reservation}"),
                    text_block("停止跟踪并解除占用，不会中断终端执行。仍忙时不能发送新任务。"),
                    row(
                        button(
                            "确认强制释放", confirmation, "fleet_confirm_release", type="danger",
                        ),
                        button("返回终端", token, "fleet_workspace"),
                    ),
                ], "orange"))
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
            raise ValueError("invalid event id")
        self.cards.send(settings, "", {
            "fleet_terminal_control": token, "request_id": event_id,
            "queued_at": self.cards.clock(),
        })
        return response("已请求强制释放，稍后发送最新状态。" if confirm else "已请求重新识别。")

    def deliver_terminal_control(self, settings, payload, notifier):
        token = payload["fleet_terminal_control"]
        context = self.store.feishu_card(token, self.cards.clock())
        if not context or context["app_id"] != settings.app_id:
            return
        key = tuple(context[k] for k in OWNER)
        release = context["kind"] == "fleet_release"
        task_id = context.get("release_task_id") if release else None
        if not task_id and context["kind"] != "fleet_workspace":
            return

        def valid():
            if not self.store.feishu_card(token, self.cards.clock()):
                return False
            if route := context.get("group_route_id"):
                return self.group_reply_allowed(key, route) and self.gateway.feishu_authorized(
                    key, context,
                )
            return (
                self.private_enabled and not self.group(key) and self.gateway.feishu_authorized(key)
            )

        def authorized():
            if not valid() or not 0 <= self.cards.clock() - payload["queued_at"] <= 120:
                return False
            if release:
                try:
                    _, _, terminal = self.gateway.target(
                        context["machine_id"], context["project_id"], context["terminal_id"],
                        require_ready=False,
                    )
                except Conflict:
                    return False
                return terminal.reservation == task_id and not self.release_reason(
                    key, context, terminal,
                )
            return True

        claim = f"fleet-control:{settings.app_id}:{token if release else payload['request_id']}"
        if not valid() or not self.store.claim_capture_request(claim, self.cards.clock()):
            return
        try:
            result = self.gateway.request_terminal_control(key, context, task_id, guard=authorized)
            if result.error:
                raise Conflict(result.error)
            with self.store.lock:
                if not valid():
                    return
                panel = self.current_workspace(settings, key, context)
                if release:
                    panel["body"]["elements"].insert(0, text_block(
                        f"任务 {task_id[:8]} 的占用已解除，终端执行未中断。"
                    ))
        except Conflict as exc:
            panel = card("终端管理", [text_block(str(exc))], "orange")
        if valid():
            notifier.send_card(key[2], panel, uuid=claim, valid=valid)

    def current_workspace(self, settings, key, context):
        target = {field: context[field] for field in TARGET}
        _, _, current = self.gateway.target(
            target["machine_id"], target["project_id"], target["terminal_id"], require_ready=False,
        )
        target["agent"] = current.agent
        return self.workspace(
            settings, key, target, draft=context.get("draft", ""),
            submission=context.get("submission"),
        )

    def workspace(
        self, settings, key, target, *, draft="", category="favorites", menu="closed",
        submission=None, catalog=None,
    ):
        name, project, terminal = self.gateway.target(
            target["machine_id"], target["project_id"], target["terminal_id"], require_ready=False,
        )
        if terminal.agent != target["agent"]:
            raise Conflict("目标终端的 Agent 已变化，请重新选择。")
        if catalog is None:
            source = shortcut_catalog(
                terminal.agent, [task.model_dump() for task in settings.quick_tasks],
                settings.shortcut_catalogs,
            )
            catalog = {
                category: [
                    item for item in items
                    if input_kind(terminal.agent, item["instruction"]) == "task"
                ]
                for category, items in source.items()
            }
        disabled_reason = self.release_reason(key, target, terminal)
        token = self.context(
            settings, key, kind="fleet_workspace",
            release_task_id=None if disabled_reason else terminal.reservation,
            catalog=catalog, category=category, menu=menu,
            draft=draft, submission=submission or secrets.token_hex(16), **target,
        )
        admission = "可发送任务" if terminal.ready else "暂不可发送"
        group = self.group(key)
        local_group = bool(group and target["machine_id"] == self.store.machine_id)
        summary = [text_block(
            f"{terminal_summary(project.name, terminal.name, terminal.agent)} · {admission}"
        )]
        if not terminal.ready:
            reason = terminal.block_reason or "旧版节点未提供原因，请更新节点后重新识别。"
            if terminal.reservation and disabled_reason:
                reason = "其他任务仍占用此窗口。" + disabled_reason
            summary.append(text_block(f"发送限制：{reason}"))
        if group:
            summary.append(text_block(f"本群已绑定项目 · {name}", muted=True))
        if not local_group:
            summary.append(text_block(
                "实时截图、当前终端文字和按键可在目标机器的本机入口使用。", muted=True,
            ))
        form_controls = task_entry(
            token, "填写任务内容；快捷项点击后立即发送", default=draft,
            operation="fleet_submit", disabled=not terminal.ready,
        )
        form_controls.extend(shortcut_controls(
            token, catalog, category, menu, available=terminal.ready, prefix="fleet_",
        ))
        management = [row(
            button("切换终端", token, "fleet_terminals", page=0),
            button("重新识别", token, "fleet_rescan", disabled=terminal.block_reason is None),
        )]
        management.extend(release_controls(token, "fleet_release", disabled_reason))
        if group:
            management.append(self.project_suggestions.control(token, target["machine_id"]))
        else:
            management.append(row(button("切换项目", token, "fleet_projects", page=0)))
        controls = [
            terminal_preview(token, prefix="fleet_", enabled=local_group),
            terminal_keys(token, terminal.agent, prefix="fleet_", enabled=local_group),
            collapsed("终端管理", management),
            collapsed("终端详情", [text_block(
                f"项目：{project.name}\n机器：{name}\n终端：{terminal.name}\n状态：{admission}"
            )]),
        ]
        status = button("查看状态", token, "fleet_workspace")
        if group:
            controls.append(row(status))
            controls.append(self.group_shortcuts(settings, key[2], group, target=target))
        else:
            auto_token = self.context(settings, key, kind="fleet_autonomous_target", **target)
            controls.insert(1, row(button("自动开发", auto_token, "fleet_autonomous_open")))
            controls.append(row(status, button("最近任务", token, "fleet_recent")))
        return terminal_workspace(summary, form_controls, controls)

    def action(self, settings, context, operation, value, form_value, token, *, event_id=None):
        key = (settings.app_id, context["user_id"], context["chat_id"])
        group = context.get("group_route_id")
        if group:
            if not self.group_reply_allowed(key, group):
                raise Conflict("项目群绑定或操作权限已变化，请重新 @机器人 打开卡片。")
        else:
            self.guard(key)
        kind = context["kind"]
        if operation in {"fleet_rescan", "fleet_release", "fleet_confirm_release"}:
            return self.terminal_action(settings, key, context, operation, token, event_id)
        if group:
            suggestion = self.project_suggestions.action(
                settings, context, operation, value, token, event_id,
            )
            if suggestion is not None:
                return suggestion
        if kind == "fleet_workspace" or (group and kind == "fleet_group_task"):
            target = {field: context[field] for field in TARGET}
            submit = "fleet_group_submit" if kind == "fleet_group_task" else "fleet_submit"
            if operation == submit:
                return self.submit_workspace(
                    settings, key, context, target, token, form_value.get("instruction"),
                )
            if operation in {
                "fleet_shortcut_menu", "fleet_category", "fleet_shortcut", "fleet_more",
            }:
                return self.workspace_shortcut(
                    settings, key, context, target, token, operation, value, form_value,
                )
            if operation in {"fleet_screenshot", "fleet_terminal_text", "fleet_key"}:
                if kind != "fleet_workspace" or not self.local_terminal_allowed(context):
                    raise Conflict("此操作需要使用当前项目在本机的终端。")
                if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
                    raise ValueError("invalid event id")
                request_id = f"{settings.app_id}:{event_id}"
                payload = {"request_id": request_id, "queued_at": self.cards.clock()}
                if operation == "fleet_key":
                    if value.get("key") not in {"up", "down", "esc", "enter", "ctrl_c"}:
                        raise ValueError("invalid terminal key")
                    payload.update(terminal_key=token, key=value["key"])
                else:
                    payload.update(group_terminal_token=token)
                    payload[operation.removeprefix("fleet_")] = context
                self.cards.send(settings, "", payload)
                return response("已请求操作，结果将发送到本群。")
            if operation == "fleet_workspace":
                return response("状态已刷新", self.workspace(
                    settings, key, target, draft=context.get("draft", ""),
                    category=context.get("category", "favorites"),
                    menu=context.get("menu", "closed"),
                    submission=context.get("submission"), catalog=context.get("catalog"),
                ))
        if kind == "fleet_task_status":
            task_id = context["task_id"]
            if operation == "fleet_task_status":
                return response("状态已刷新", self.task_status(settings, key, task_id))
            if group and operation == "fleet_task_result":
                result = self.group_task_result(settings, key, task_id, token)
                return response("已打开任务文字结果", result)
            if group and operation == "fleet_task_image":
                self.gateway.owned_task(key, task_id)
                if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
                    raise ValueError("invalid event id")
                self.cards.send(settings, "", {
                    "group_task_image": token, "request_id": event_id,
                })
                return response("已请求截图，结果将发送到本群。")
            if operation in {"fleet_new_task", "fleet_manage_terminal"}:
                self.gateway.owned_task(key, task_id)
                task = self.gateway.console_task(task_id)
                if operation == "fleet_manage_terminal":
                    return response("已打开当前终端", self.current_workspace(settings, key, task))
                target = {field: task[field] for field in TARGET}
                return response("请填写任务", self.workspace(settings, key, target))
        if kind in {
            "fleet_workspace", "fleet_group_task", "fleet_recent", "fleet_terminals",
            GROUP_SUGGESTION_RESULT,
        }:
            machine_id, project_id = context["machine_id"], context["project_id"]
            if operation == "fleet_recent":
                recent = self.recent(settings, key, machine_id, project_id)
                return response("任务列表已刷新", recent)
            if operation == "fleet_terminals":
                return response("请选择终端", self.terminals(
                    settings, key, machine_id, project_id, int(value.get("page", 0)),
                ))
        if operation.startswith("fleet_autonomous_"):
            return self.autonomous_action(settings, key, context, operation, form_value, token)
        if operation == "fleet_stop" and kind == "fleet_stop_confirmation":
            return response(self.gateway.stop_tracking(key, context["task_id"]))
        if (
            not group and operation == "fleet_projects"
            and kind in {"fleet_projects", "fleet_terminals", "fleet_workspace"}
        ):
            return response("已刷新", self.projects(settings, key, int(value.get("page", 0))))
        if operation == "fleet_project" and kind == "fleet_projects":
            machine_id, project_id = self.choice(context, value)
            return response("请选择终端", self.terminals(settings, key, machine_id, project_id))
        if kind == "fleet_terminals":
            machine_id, project_id = context["machine_id"], context["project_id"]
            if operation == "fleet_select":
                terminal_id, agent = self.choice(context, value)
                return response("已选择终端", self.select_terminal(
                    settings, key, machine_id, project_id, terminal_id, agent,
                ))
        raise Conflict("请发送「多机项目」重新选择。")

    def submit_workspace(self, settings, key, context, target, token, instruction):
        if not isinstance(instruction, str) or not instruction.strip():
            raise Conflict("请输入任务内容。")
        prefix = "group-form" if context["kind"] == "fleet_group_task" else "fleet-form"
        submission = context.get("submission", token)
        task_id, _ = self.gateway.queue(key, f"{prefix}:{submission}", instruction, target=target)
        notice = "任务已提交" if self.group(key) else f"任务 {task_id[:8]} 已排队"
        return response(notice, self.task_status(settings, key, task_id))

    def workspace_shortcut(
        self, settings, key, context, target, token, operation, value, fields,
    ):
        catalog, category = context["catalog"], context["category"]
        if operation in {"fleet_shortcut_menu", "fleet_category"}:
            index = value.get("index")
            choices = (
                ("favorites", "more") if operation == "fleet_shortcut_menu" else tuple(catalog)
            )
            if type(index) is not int or not 0 <= index < len(choices):
                raise ValueError("shortcut category outside card")
            draft = fields.get("instruction", context["draft"])
            if not isinstance(draft, str) or len(draft) > 1000:
                raise ValueError("invalid draft")
            choice = choices[index]
            if operation == "fleet_shortcut_menu":
                menu, category = choice, "favorites"
            else:
                menu, category = ("favorites" if choice == "favorites" else "more"), choice
            return response("分类已切换，草稿已保留", self.workspace(
                settings, key, target, draft=draft, category=category, menu=menu,
                submission=context["submission"], catalog=catalog,
            ))
        shortcuts = catalog[category]
        is_more = operation == "fleet_more"
        index = fields.get("more_command") if is_more else value.get("index")
        if is_more and isinstance(index, str) and re.fullmatch(r"[0-9]{1,5}", index):
            index = int(index)
        if type(index) is not int or not 0 <= index < len(shortcuts):
            raise ValueError("shortcut outside card")
        item = shortcuts[index]
        if bool(item.get("more")) != is_more:
            raise ValueError("shortcut outside card")
        return self.submit_workspace(settings, key, context, target, token, item["instruction"])

    def run_rows(self, settings, key, route):
        scope = "AND machine_id=? AND project_id=? " if route else ""
        parameters = (*key, route["machine_id"], route["project_id"]) if route else key
        runs = self.store._rows(
            "SELECT run_id,machine_name,project_name,terminal_name,agent,status,"
            "(SELECT COUNT(*) FROM fleet_autonomous_steps s WHERE s.run_id=r.run_id "
            "AND step_no>=0 AND s.status='COMPLETED') AS done,"
            "(SELECT COUNT(*) FROM fleet_autonomous_steps s WHERE s.run_id=r.run_id "
            "AND step_no>=0) AS total FROM fleet_autonomous_runs r "
            "WHERE app_id=? AND user_id=? AND chat_id=? " + scope +
            "ORDER BY status IN ('COMPLETED','CANCELLED'),updated_at DESC LIMIT 5", parameters,
        )
        elements = []
        for run in runs:
            token = self.context(
                settings, key, kind="fleet_autonomous_status", run_id=run["run_id"],
            )
            label = f"{run['project_name']} · {run['machine_name']} · {run['terminal_name']}"
            elements.append(row(
                text_block(f"{label} · {run['agent']}\n"
                           f"{self.cards.autonomous._status_label(run['status'])} · "
                           f"{run['done']}/{run['total']} 版"),
                button("查看进度", token, "fleet_autonomous_refresh"),
            ))
        return elements

    def autonomous_history(self, settings, key):
        route = self.group(key)
        elements = self.run_rows(settings, key, route)
        if not elements:
            target = self.gateway.selection(key)
            if target and (not route or permits(route, key[1], target)):
                return self.autonomous_panel(settings, key, target)
            if route:
                return self.terminals(settings, key, route["machine_id"], route["project_id"])
            return card("多机自动开发", [text_block("发送「多机项目」并选择执行终端。")])
        return card("自动开发", elements)

    def autonomous_action(self, settings, key, context, operation, fields, token):
        action = operation.removeprefix("fleet_autonomous_")
        kind = context["kind"]
        service = self.gateway.autonomous
        if kind == "fleet_autonomous_status" and action in {"refresh", "pause", "resume", "cancel"}:
            run = service.control(key, context["run_id"], action)
            return response("计划已更新", self.autonomous_status(settings, key, run))
        if kind not in {"fleet_autonomous_target", "fleet_autonomous_form"}:
            raise Conflict("请重新打开多机自动开发卡片。")
        target = {field: context[field] for field in TARGET}
        if kind == "fleet_autonomous_target":
            if action == "open":
                return response("已打开自动开发", self.autonomous_panel(settings, key, target))
            if action in {"plan", "manual"}:
                return response("请填写计划", self.autonomous_form(settings, key, target, action))
            if action == "read":
                run = service.create(key, target, token, roadmap_mode="read")
                return response("正在读取远程路线图", self.autonomous_status(settings, key, run))
        if kind == "fleet_autonomous_form" and action == "submit":
            if context["mode"] == "plan":
                raw = fields.get("version_count")
                if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,3}", raw.strip()):
                    raise Conflict(f"版本数量必须是 1 到 {MAX_STEPS} 之间的整数。")
                count = int(raw)
                if not 1 <= count <= MAX_STEPS:
                    raise Conflict(f"版本数量必须是 1 到 {MAX_STEPS} 之间的整数。")
                run = service.create(key, target, token, roadmap_mode="plan", count=count)
            else:
                steps = FeishuAutonomousControls._parse_manual(fields.get("steps"))
                run = service.create(key, target, token, steps=steps)
            return response("计划已创建", self.autonomous_status(settings, key, run))
        raise Conflict("请重新打开多机自动开发卡片。")

    def autonomous_panel(self, settings, key, target):
        if run := self.gateway.autonomous.active(key, target):
            return self.autonomous_status(settings, key, run)
        name, project, terminal = self.gateway.target(
            target["machine_id"], target["project_id"], target["terminal_id"], require_ready=False,
        )
        token = self.context(
            settings, key, kind="fleet_autonomous_target", **target,
        )
        return autonomous_menu(
            token, project.name, f"{terminal.name} · {name}",
            read="fleet_autonomous_read", plan="fleet_autonomous_plan",
            manual="fleet_autonomous_manual",
        )

    def autonomous_form(self, settings, key, target, mode):
        token = self.context(
            settings, key, kind="fleet_autonomous_form", mode=mode, **target,
        )
        return autonomous_form_card(token, mode, "fleet_autonomous_submit")

    def autonomous_status(self, settings, key, run):
        token = self.context(
            settings, key, kind="fleet_autonomous_status", run_id=run["run_id"],
        )
        status = run["status"]
        label = {
            "PLANNING": "准备路线图中", "RUNNING": "执行中", "PAUSED": "已暂停",
            "WAITING_MANUAL": "等待人工处理", "FAILED": "失败，可恢复",
            "COMPLETED": "已完成", "CANCELLED": "已取消",
        }[status]
        completed = sum(step["status"] == "COMPLETED" for step in run["steps"])
        elements = [
            text_block(f"{run['project_name']} · {run['machine_name']} · {run['terminal_name']}"),
            text_block(f"{label} · 已完成 {completed}/{len(run['steps'])} 个版本" if run["steps"]
                       else label),
        ]
        if not self.gateway.online(run["machine_id"]):
            elements.append(text_block("执行节点离线。"))
        if run["last_error"]:
            elements.append(text_block(run["last_error"]))
        if summary := attempt_summary(run):
            elements.append(text_block(summary))
        steps = run["steps"]
        shown = steps[max(0, completed - 1):completed + 5]
        if shown:
            step_labels = {"PENDING": "待执行", "RUNNING": "已派发", "COMPLETED": "已完成"}
            elements.append(text_block("\n".join(
                f"{step['step_no'] + 1}. {step['title']} · "
                + (TASK_STATES.get(step["task_status"], step_labels[step["status"]])
                   if step["status"] == "RUNNING" else step_labels[step["status"]])
                for step in shown
            )))
        controls = [button("刷新进度", token, "fleet_autonomous_refresh")]
        if status in {"PLANNING", "RUNNING"}:
            controls.append(button("暂停后续版本", token, "fleet_autonomous_pause"))
        if status in {"PAUSED", "WAITING_MANUAL", "FAILED"}:
            controls.append(button("恢复计划", token, "fleet_autonomous_resume"))
        if status not in {"COMPLETED", "CANCELLED"}:
            controls.append(button("取消计划", token, "fleet_autonomous_cancel"))
            elements.append(text_block(
                "取消会撤回待派发版本并停止跟踪。已启动的 Agent 会继续运行。"
            ))
        elements.extend(row(*controls[i:i + 2]) for i in range(0, len(controls), 2))
        if route := self.group(key):
            elements.append(self.group_shortcuts(settings, key[2], route))
        return card("自动开发计划", elements, "green" if status == "COMPLETED" else "blue")

    def confirm_stop(self, settings, key, task_id):
        task = self.gateway.owned_task(key, task_id)
        if task["finished"]:
            return "此任务的跟踪已结束。"
        if task["stopping"]:
            return "已请求停止跟踪，正在等待执行节点确认。"
        token = self.context(
            settings, key, kind="fleet_stop_confirmation", task_id=task["task_id"],
        )
        return {"card": card("停止跟踪多机任务", [
            text_block(f"{task['task_id'][:8]} · {task['project_name']} · {task['machine_name']}"),
            text_block("仍在排队的任务将撤回。已启动的 Agent 会继续运行。"),
            button("确认停止跟踪", token, "fleet_stop"),
        ])}

    @staticmethod
    def choice(context, value):
        index = value.get("index")
        if type(index) is not int or not 0 <= index < len(context["targets"]):
            raise Conflict("选项已失效，请刷新项目列表。")
        return context["targets"][index]

    def flush(self, settings, notifier):
        self.flush_notice(settings, notifier)
        self.flush_image(settings, notifier)
        self.flush_autonomous_notice(settings, notifier)
        self.refresh_group_menu(settings, notifier)

    def flush_autonomous_notice(self, settings, notifier):
        service = self.gateway.autonomous
        if not (notice := service.pending_notice(settings.app_id)):
            return
        key = tuple(notice[field] for field in OWNER)
        try:
            if service.authorized(key, notice):
                run = service.detail(notice["run_id"], key)
                notifier.send_card(
                    notice["chat_id"], self.autonomous_status(settings, key, run),
                    uuid=f"fleet-autonomous:{run['run_id']}:{run['revision']}",
                )
        except Exception:
            service.finish_notice(notice, retry=True)
            log.warning("Feishu fleet development card delivery queued for retry")
        else:
            service.finish_notice(notice)

    def flush_notice(self, settings, notifier):
        if not (notice := self.gateway.pending_notice(settings.app_id)):
            return
        try:
            self._send_notice(settings, notifier, notice)
        except Exception as exc:
            self.gateway.notice_error(
                notice,
                permanent=isinstance(exc, FeishuAPIError) and not exc.retryable,
                retry_after=getattr(exc, "retry_after", 0),
            )
            log.warning(
                "Fleet notice failed task=%s error=%s", notice["task_id"], type(exc).__name__
            )
        else:
            self.gateway.notice_sent(notice)

    def _send_notice(self, settings, notifier, notice):
        key = (settings.app_id, notice["user_id"], notice["chat_id"])
        sequence = notice["notice_revision"]
        if self.gateway.feishu_authorized(key, notice, delivery=True):
            task_id, status = notice["task_id"], notice["status"]
            if notice["group_scoped"]:
                route = self.group(key)
                revision = route["route_id"] if route else ""

                def valid():
                    if not self.group_reply_allowed(key, revision) or not (
                        self.gateway.feishu_authorized(key, notice, delivery=True)
                    ):
                        return False
                    try:
                        current = self.gateway.console_task(task_id)
                    except NotFound:
                        return False
                    if current["notice_revision"] != sequence:
                        return False
                    return current["status"] == status and (
                        not notice["overdue"] or current["tracking_overdue"]
                    )

                notification = "LONG_RUNNING" if notice["overdue"] else status
                self.deliver_group_result(
                    settings,
                    notifier,
                    key,
                    task_id,
                    f"result:{task_id}:{notification}:{sequence}",
                    valid,
                )
            else:
                label = FLEET_TASK_STATES.get(status, status)
                text = (
                    f"多机任务 {task_id[:8]} · {notice['project_name']} · "
                    f"{notice['machine_name']} · {label}"
                )
                if notice["result"]:
                    text += "\n" + notice["result"]
                notifier.send_text(
                    notice["chat_id"], text, uuid=f"fleet:{task_id}:{status}:{sequence}"
                )
        elif notice["group_scoped"] and notice["status"] == "COMPLETED":
            self.gateway.finish_image(notice["task_id"])

    def deliver_group_result(self, settings, notifier, key, task_id, uuid, valid):
        if not valid():
            return
        task = self.gateway.console_task(task_id)
        upload_failed = False
        if task["status"] == "COMPLETED" and task["has_screenshot"] and not task["image_key"]:
            try:
                image_key = notifier.upload_image(self.gateway.console_screenshot(task_id))
            except Exception:
                upload_failed = True
                log.warning("Feishu group result image upload failed; delivering retry control")
            else:
                self.gateway.image_uploaded(task_id, image_key)
        with self.store.lock:
            if not valid():
                return
            panel = self.task_status(settings, key, task_id, image_upload_failed=upload_failed)
        has_image = task["has_screenshot"] and not upload_failed
        if has_image and notifier.deferring:
            notifier.send_card(
                key[2],
                panel,
                uuid=uuid,
                valid=valid,
                sent=lambda: self.gateway.finish_image(task_id),
            )
        else:
            notifier.send_card(key[2], panel, uuid=uuid, valid=valid)
            if has_image and valid():
                self.gateway.finish_image(task_id)

    def deliver_group_task_image(self, settings, payload, notifier):
        token = payload["group_task_image"]
        context = self.store.feishu_card(token, self.cards.clock())
        if not context or context["app_id"] != settings.app_id:
            return
        key = tuple(context[field] for field in OWNER)
        task_id = context["task_id"]

        def valid():
            if not self.group_reply_allowed(key, context["group_route_id"]):
                return False
            try:
                self.gateway.owned_task(key, task_id)
            except Conflict:
                return False
            return True

        uuid = f"group-result-image:{settings.app_id}:{payload['request_id']}"
        if valid() and self.store.claim_capture_request(uuid, self.cards.clock()):
            self.deliver_group_result(settings, notifier, key, task_id, uuid, valid)

    def flush_image(self, settings, notifier):
        image = self.gateway.pending_image(settings.app_id)
        if not image:
            return
        task_id, user_id, chat_id = image["task_id"], image["user_id"], image["chat_id"]
        key = (settings.app_id, user_id, chat_id)
        if not self.gateway.feishu_authorized(key, image, delivery=True):
            self.gateway.finish_image(task_id)
            return
        try:
            image_key = image["image_key"]
            if not image_key:
                image_key = notifier.upload_image(image["png"])
                self.gateway.image_uploaded(task_id, image_key)
            if self.gateway.feishu_authorized(key, image, delivery=True):
                caption = f"{task_id[:8]} · {image['project_name']} · {image['machine_name']}"
                title = "项目任务结果截图" if image["group_scoped"] else "多机任务结果截图"
                notifier.send_card(chat_id, card(title, [
                    text_block(caption),
                    {
                        "tag": "img", "img_key": image_key, "alt": plain("任务结果截图"),
                        "preview": True, "scale_type": "fit_horizontal",
                    },
                ]), uuid=f"fleet:{task_id}:screenshot")
        except Exception:
            self.gateway.retry_image(image)
            log.warning("Feishu fleet result image delivery queued for retry")
        else:
            self.gateway.finish_image(task_id)
