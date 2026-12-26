"""One isolated conversation and outbox per bot; terminals and shortcuts are shared."""

import logging
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from queue import Empty, Full, Queue
from types import SimpleNamespace

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from .config import Settings
from .development_history import stop_queued
from .feishu import FeishuBusy, FeishuIngress, Notifier
from .feishu_cards import FeishuCards
from .feishu_chat import FeishuChat
from .feishu_fleet import FeishuFleetControls
from .feishu_images import FeishuImages
from .feishu_network import NetworkState
from .feishu_settings import persist_fleet
from .feishu_ws import FeishuWebsocket
from .scheduler import run_worker
from .storage import Conflict, NotFound

log = logging.getLogger(__name__)
SHARED = {"quick_tasks", "shortcut_catalogs"}
METADATA = {"name", *SHARED}
CREDENTIALS = {"app_id", "app_secret", "verification_token", "encrypt_key", "event_transport"}


class FeishuRuntime:
    def __init__(self, settings, store, manager, lock, websocket_factory):
        self.store, self.manager = store, manager
        self.notifier = Notifier(settings, store)
        self.replies = Queue(maxsize=100)
        self.repairs = Queue(maxsize=10)
        self.queue_lock = threading.RLock()
        self.delivery_lock = threading.RLock()
        self.pending_reads = set()
        self.stop = threading.Event()
        self.worker = None
        self.repair_worker = None
        self.reply_failed = False
        self.chat = FeishuChat(
            store, self.enqueue_reply, lambda: manager.settings.minimum_confidence
        )
        self.cards = FeishuCards(
            self.chat, self.enqueue_reply, console_settings=lambda: manager.settings
        )
        self.cards.manager = manager
        self.chat.cards = self.cards
        self.images = FeishuImages(self.chat, lock, manager.settings.database_path)
        self.ingress = FeishuIngress(settings, store, chat=self.chat, images=self.images)
        self.websocket = websocket_factory(self.ingress, lock)

    @property
    def settings(self):
        return self.ingress.settings

    def enqueue_reply(self, settings, message_id, content):
        if settings is not self.settings or not settings.enabled:
            return False
        key = self._read_key(content)
        with self.queue_lock:
            if key and key in self.pending_reads:
                return
            try:
                if (
                    self.replies.qsize() + len(self.notifier.pending_messages)
                    >= self.replies.maxsize
                ):
                    raise Full
                repair = isinstance(content, dict) and content.get("repair_merge")
                queue = self.repairs if repair else self.replies
                queue.put_nowait((settings, message_id, content))
            except Full:
                self.reply_failed = True
                log.warning("Feishu queue full pending=%s", self.replies.qsize())
                raise FeishuBusy("请求较多，队列已满，本次操作未受理，请稍后重试。") from None
            if key:
                self.pending_reads.add(key)
        return True

    @staticmethod
    def _read_key(content):
        if isinstance(content, dict):
            if "group_setup" in content:
                return "group_setup", content["group_setup"]
            if content.get("group_console") and content.get("initialize"):
                return "group_initialize", content["key"][2]
            for operation in ("rescan", "screenshot", "history_screenshot", "terminal_text"):
                if operation in content:
                    target = content[operation]
                    if isinstance(target, dict):
                        target = tuple(target.get(key) for key in (
                            "app_id", "user_id", "chat_id", "terminal_id", "agent", "task_id",
                        ))
                    return operation, target, content.get("page", 0)
        return None

    def clear_replies(self):
        abandoned = []
        with self.queue_lock:
            for queue in (self.replies, self.repairs):
                while not queue.empty():
                    _, _, content = queue.get_nowait()
                    if isinstance(content, dict) and content.get("merge_operation_id"):
                        abandoned.append(content["merge_operation_id"])
            self.pending_reads.clear()
            self.notifier.pending_messages.clear()
        for operation_id in abandoned:
            stop_queued(self.store, operation_id, "飞书配置已变化，请刷新卡片后重试。")

    def replace(self, settings):
        self.clear_replies()
        self.ingress.settings = self.notifier.settings = settings
        self.notifier.token, self.notifier.token_expiry = "", 0
        self.chat.pairing = None
        self.chat.conversations.clear()
        self.chat.seen.clear()
        self.reply_failed = False

    def flush(self, *, global_notifications=False):
        with self.delivery_lock:
            self._flush(global_notifications=global_notifications)

    def _flush(self, *, global_notifications=False):
        if not self.settings.enabled:
            return
        retried = self.notifier.retry_messages()
        if retried is not None:
            self.reply_failed = not retried
        if self.notifier.pending_messages:
            return
        reply_error = False
        item = None
        with self.queue_lock:
            try:
                item = self.replies.get_nowait()
            except Empty:
                pass
        if item is not None:
            config, message_id, content = item
            started = time.monotonic()
            try:
                if config is self.settings:
                    with self.notifier.defer_messages():
                        self._deliver_reply(config, message_id, content)
                    self.reply_failed = bool(self.notifier.pending_messages)
            except Exception as exc:
                reply_error = True
                self.reply_failed = True
                log.warning(
                    "Feishu conversation reply failed error=%s pending=%s elapsed_ms=%s",
                    type(exc).__name__,
                    self.replies.qsize(),
                    int((time.monotonic() - started) * 1000),
                )
            finally:
                with self.queue_lock:
                    self.pending_reads.discard(self._read_key(content))
        # Preserve send order while a response message waits for network recovery.
        if self.notifier.pending_messages:
            delivered = self.notifier.retry_messages()
            self.reply_failed = reply_error or not delivered
            reply_error = reply_error or delivered is False
            if self.notifier.pending_messages:
                return
        if global_notifications:
            self.notifier.flush(limit=1)
        delivered = self.cards.flush_results(self.settings, self.notifier)
        if delivered is not None:
            self.reply_failed = reply_error or not delivered
        autonomous_delivered = self.cards.autonomous.flush(self.settings, self.notifier)
        if autonomous_delivered is not None:
            self.reply_failed = reply_error or not autonomous_delivered
        if self.chat.fleet:
            self.chat.fleet.flush(self.settings, self.notifier)

    def _deliver_reply(self, config, message_id, content):
        if isinstance(content, dict) and "group_binding" in content:
            self.chat.fleet.deliver_group_binding(config, message_id, content, self.notifier)
        elif isinstance(content, dict) and "group_setup" in content:
            self.chat.fleet.deliver_group_setup(config, message_id, content, self.notifier)
        elif isinstance(content, dict) and "group_console" in content:
            self.chat.fleet.deliver_group_console(config, message_id, content, self.notifier)
        elif isinstance(content, dict) and "group_rename" in content:
            self.chat.fleet.deliver_group_rename(message_id, content, self.notifier)
        elif isinstance(content, dict) and "group_panel" in content:
            self.notifier.send_card(
                content["key"][2], content["group_panel"], uuid=content["uuid"],
                valid=lambda: self.chat.fleet.group_panel_allowed(config, content),
            )
        elif isinstance(content, dict) and "group_reply" in content:
            self.notifier.reply(
                message_id, content["group_reply"],
                valid=lambda: self.chat.fleet.group_reply_allowed(
                    content["key"], content["route_id"],
                ),
            )
        elif isinstance(content, dict) and "incoming_image" in content:
            self.images.deliver(config, content["incoming_image"], self.notifier)
        elif isinstance(content, dict) and "project_suggestions" in content:
            self.cards.project_suggestions.deliver(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "group_project_suggestions" in content:
            self.chat.fleet.project_suggestions.deliver(config, content, self.notifier)
        elif isinstance(content, dict) and "fleet_terminal_control" in content:
            self.chat.fleet.deliver_terminal_control(config, content, self.notifier)
        elif isinstance(content, dict) and "group_task_image" in content:
            self.chat.fleet.deliver_group_task_image(config, content, self.notifier)
        elif isinstance(content, dict) and "project_control" in content:
            self.cards.projects.deliver(config, content, self.notifier)
        elif isinstance(content, dict) and "force_release" in content:
            self.cards.deliver_force_release(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "development_control" in content:
            self.cards.development.deliver(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "terminal_control" in content:
            self.cards.terminal_controls.deliver(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "history_screenshot" in content:
            self.cards.deliver_history_screenshot(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "terminal_key" in content:
            self.cards.deliver_terminal_key(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "terminal_menu" in content:
            self.cards.deliver_terminal_menu(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "resume" in content:
            self.cards.resume.deliver(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "topmost" in content:
            self.cards.deliver_topmost(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "rescan" in content:
            self.cards.deliver_rescan(config, content, self.notifier, self.manager)
        elif isinstance(content, dict) and "screenshot" in content:
            self.cards.deliver_screenshot(config, content, self.notifier, self.manager.backend)
        elif isinstance(content, dict) and "terminal_text" in content:
            self.cards.deliver_terminal_text(config, content, self.notifier, self.manager.backend)
        elif isinstance(content, dict) and "chat_id" in content:
            self.notifier.send_card(content["chat_id"], content["card"], uuid=content["uuid"])
        else:
            self.notifier.reply(message_id, content)
        if isinstance(content, dict) and content.get("scan_project"):
            self.chat.fleet.project_suggestions.auto(config, content["key"], content["route_id"])

    def start_delivery(self, *, global_notifications=False):
        if self.worker is not None or self.stop.is_set():
            return
        self.worker = threading.Thread(
            target=run_worker,
            args=(
                lambda: self.flush(global_notifications=global_notifications),
                lambda: 0.2,
                self.stop,
            ),
            name="feishu-delivery",
            daemon=True,
        )
        self.worker.start()
        self.repair_worker = threading.Thread(
            target=run_worker, args=(self._deliver_repair, lambda: 0.2, self.stop),
            name="feishu-merge-repair", daemon=True,
        )
        self.repair_worker.start()

    def _deliver_repair(self):
        with self.queue_lock:
            try:
                config, _, payload = self.repairs.get_nowait()
            except Empty:
                return

        def active():
            return config is self.settings and not self.stop.is_set()

        def send_card(chat_id, card, *, uuid):
            with self.delivery_lock:
                if active():
                    with self.notifier.defer_messages():
                        self.notifier.send_card(chat_id, card, uuid=uuid)

        self.cards.development.deliver(
            config, payload, SimpleNamespace(send_card=send_card), self.manager, active=active,
        )

    def close(self):
        self.stop.set()
        self.notifier.stop.set()
        if self.worker is not None:
            self.worker.join()
        if self.repair_worker is not None:
            self.repair_worker.join()
        self.websocket.close()
        self.notifier.close()


class FeishuFleet:
    def __init__(
        self, settings, store, manager, websocket_factory, *, gateway=None, project_gateway=None,
    ):
        self.settings, self.store, self.manager = settings, store, manager
        self.lock, self.notification_lock = threading.RLock(), threading.RLock()
        self.websocket_factory = websocket_factory
        self.gateway = gateway
        self.project_gateway = project_gateway or gateway
        self.network = NetworkState()
        self.runtimes = {bot_id: self._runtime(config) for bot_id, config in self.configs().items()}
        self.retired = []

    def configs(self):
        return {
            "default": self.settings.feishu,
            **{bot.bot_id: bot for bot in self.settings.feishu_bots},
        }

    def _runtime(self, config):
        runtime = FeishuRuntime(config, self.store, self.manager, self.lock, self.websocket_factory)
        if self.project_gateway:
            runtime.chat.fleet = FeishuFleetControls(
                self.project_gateway, runtime.cards,
                private_enabled=self.gateway is not None and config is self.settings.feishu,
            )
        if isinstance(runtime.websocket, FeishuWebsocket):
            runtime.websocket.network = self.network
        return runtime

    def get(self, bot_id):
        runtime = self.runtimes.get(bot_id)
        if runtime is None:
            raise NotFound("飞书机器人不存在")
        return runtime

    def project_groups(self, bot_id):
        with self.lock:
            app_id = self.get(bot_id).settings.app_id
            gateway = self.project_gateway
            projects = [
                {
                    "machine_id": machine_id, "machine_name": snapshot.name,
                    "project_id": project.project_id, "project_name": project.name,
                    "online": gateway.online(machine_id),
                    "supported": gateway.project_groups_supported(machine_id),
                }
                for machine_id, snapshot in gateway.inventory().items()
                for project in snapshot.projects
            ]
            projects.sort(key=lambda project: (project["machine_name"], project["project_name"]))
            return {"groups": gateway.groups.list(app_id), "projects": projects}

    def set_project_group(self, bot_id, chat_id, target):
        gateway = self.project_gateway
        with self.lock:
            runtime = self.get(bot_id)
            config = runtime.settings
            if not config.enabled or not config.app_id or not config.app_secret:
                raise Conflict("请先启用应用机器人并配置 App ID 和 App Secret。")
            current = gateway.groups.get(config.app_id, chat_id)
        if current:
            bot_open_id = current["bot_open_id"]
        else:
            with runtime.delivery_lock:
                if runtime.settings is not config:
                    raise Conflict("机器人配置已变化，请刷新后重试。")
                try:
                    bot_open_id = runtime.notifier.bot_open_id()
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    raise Conflict("无法读取机器人 Open ID，请核对应用凭证和飞书连接。") from exc
        with self.delivery_guard(), self.store.transaction():
            if self.get(bot_id).settings is not config:
                raise Conflict("机器人配置已变化，请刷新后重试。")
            current = gateway.groups.get(config.app_id, chat_id)
            if not current or not current["operators"] or (
                current["machine_id"], current["project_id"],
            ) != (
                target.machine_id, target.project_id,
            ):
                gateway.target(target.machine_id, target.project_id)
                if not gateway.project_groups_supported(target.machine_id):
                    raise Conflict("请先更新目标机器的执行节点。")
            gateway.groups.set(config.app_id, chat_id, bot_open_id, target)
            gateway.autonomous.revoke_group_runs(config.app_id, chat_id)

    def remove_project_group(self, bot_id, chat_id):
        with self.delivery_guard(), self.store.transaction():
            app_id = self.get(bot_id).settings.app_id
            self.project_gateway.groups.remove(app_id, chat_id)
            self.project_gateway.autonomous.revoke_group_runs(app_id, chat_id)

    def guard(self):
        if self.store.active_tasks():
            raise Conflict("活动任务尚未结束，请等待完成或取消跟踪后再修改飞书配置")

    @contextmanager
    def delivery_guard(self):
        # Never wait for a slow delivery while holding the callback or SQLite lock.
        with self.notification_lock, ExitStack() as stack:
            with self.lock:
                runtimes = list(self.runtimes.values())
            for runtime in runtimes:
                stack.enter_context(runtime.delivery_lock)
            with self.lock, self.store.lock:
                yield

    def change(self, *, bot_id=None, patch=None, create=False, delete=False, shared=False):
        # Match delivery's lock order; persist before touching working connections.
        with self.delivery_guard():
            changes = patch.model_dump(exclude_unset=True, exclude_none=True) if patch else {}
            if create or delete or not changes or not changes.keys() <= SHARED:
                self.guard()
            values = self.settings.model_dump()
            if create:
                values["feishu_bots"].append(
                    {
                        "bot_id": uuid.uuid4().hex,
                        **patch.model_dump(exclude_unset=True, exclude_none=True),
                    }
                )
            elif delete:
                self.get(bot_id)
                if bot_id == "default":
                    raise Conflict("默认机器人不能删除，可将其停用")
                values["feishu_bots"] = [
                    bot for bot in values["feishu_bots"] if bot["bot_id"] != bot_id
                ]
            else:
                # The legacy singleton route may still edit the common commands.
                common = {key: changes.pop(key) for key in list(changes) if key in SHARED}
                if common:
                    values["feishu"].update(common)
                if not shared:
                    self.get(bot_id)
                    target = (
                        values["feishu"]
                        if bot_id == "default"
                        else next(bot for bot in values["feishu_bots"] if bot["bot_id"] == bot_id)
                    )
                    target.update(changes)
            for bot in values["feishu_bots"]:
                bot.update({key: values["feishu"][key] for key in SHARED})
            try:
                candidate = Settings.model_validate(values)
            except ValidationError as exc:
                raise HTTPException(
                    422, exc.errors(include_input=False, include_context=False, include_url=False)
                ) from None
            new_configs = {
                "default": candidate.feishu,
                **{bot.bot_id: bot for bot in candidate.feishu_bots},
            }
            revoked = [
                runtime.settings.app_id
                for current_id, runtime in self.runtimes.items()
                if current_id not in new_configs
                or any(
                    getattr(runtime.settings, key) != getattr(new_configs[current_id], key)
                    for key in CREDENTIALS
                )
            ]
            allocated = {}
            try:
                for current_id, config in new_configs.items():
                    if current_id not in self.runtimes:
                        allocated[current_id] = self._runtime(config)
                with self.store.transaction():
                    persist_fleet(candidate, self.store, revoke_app_ids=revoked)
                    if self.project_gateway:
                        for current_id, runtime in self.runtimes.items():
                            new = new_configs.get(current_id)
                            app_id = runtime.settings.app_id
                            if new is None or new.app_id != app_id:
                                routes = self.project_gateway.groups.list(app_id)
                                self.project_gateway.groups.remove_app(app_id)
                                for route in routes:
                                    self.project_gateway.autonomous.revoke_group_runs(
                                        app_id, route["chat_id"],
                                    )
            except BaseException:
                for runtime in allocated.values():
                    runtime.notifier.close()
                raise
            for current_id, runtime in list(self.runtimes.items()):
                old, new = runtime.settings, new_configs.get(current_id)
                if new is None:
                    runtime.replace(old.model_copy(update={"enabled": False}))
                    self.retired.append(runtime)
                    del self.runtimes[current_id]
                elif old.model_dump(exclude=METADATA) == new.model_dump(exclude=METADATA):
                    for key in METADATA:
                        setattr(old, key, getattr(new, key))
                    new_configs[current_id] = old
                else:
                    runtime.replace(new)
            self.settings.feishu = new_configs["default"]
            self.settings.feishu_bots = [new_configs[bot.bot_id] for bot in candidate.feishu_bots]
            for current_id in new_configs:
                if current_id not in self.runtimes:
                    self.runtimes[current_id] = allocated[current_id]

    def pairing(self, bot_id, *, revoke=False):
        with self.delivery_guard():
            self.guard()
            runtime = self.get(bot_id)
            if revoke:
                runtime.chat.revoke(runtime.settings)
                runtime.clear_replies()
                runtime.chat.seen.clear()
            else:
                if not runtime.settings.enabled:
                    raise Conflict("请先启用机器人")
                return runtime.chat.issue_code(runtime.settings)

    def flush_notifications(self):
        with self.lock:
            runtimes = list(self.runtimes.items())
        for bot_id, runtime in runtimes:
            runtime.flush(global_notifications=bot_id == "default")

    def dispatch_notifications(self):
        with self.lock:
            for bot_id, runtime in self.runtimes.items():
                if runtime.settings.enabled:
                    runtime.start_delivery(global_notifications=bot_id == "default")

    def tick(self):
        with self.lock:
            runtimes, retired = list(self.runtimes.values()), self.retired
            self.retired = []
        # Child shutdown can wait for a reader needing self.lock.
        for runtime in retired:
            runtime.close()
        for runtime in runtimes:
            runtime.websocket.tick()

    def status(self):
        with self.lock:
            return [
                {
                    "bot_id": bot_id,
                    "name": runtime.settings.name,
                    "enabled": runtime.settings.enabled,
                    **runtime.websocket.status(),
                    "paired_count": self.store.feishu_binding_count(runtime.settings.app_id),
                    "reply_failed": runtime.reply_failed,
                    "pending_replies": runtime.replies.qsize()
                    + len(runtime.notifier.pending_messages),
                }
                for bot_id, runtime in self.runtimes.items()
            ]

    def close(self):
        runtimes = [*self.runtimes.values(), *self.retired]
        for runtime in runtimes:
            runtime.stop.set()
            runtime.notifier.stop.set()
        for runtime in runtimes:
            runtime.close()
