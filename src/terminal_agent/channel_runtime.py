"""Authorized text console shared by DingTalk, QQ, WeChat and WeCom."""

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from dataclasses import asdict
from datetime import datetime

from fastapi import HTTPException
from pydantic import ValidationError

from .channel_models import IncomingMessage
from .channel_settings import CHANNEL_NAMES, ChannelSettings, decrypt, encrypt
from .channel_storage import ChannelStore
from .channel_transports import build_transport, make_client
from .models import STOPPED, RawWindow, TaskRequest
from .service import raw_window
from .storage import Conflict, NotFound
from .text_normalizer import clean_result_text
from .windows import same_window

HELP = (
    "终端控制命令：\n终端 / 选择 编号 / 任务：你的要求 / 状态 / 刷新\n"
    "截图 / 上 / 下 / ESC / 回车 / 置顶\n"
    "取消跟踪 / 强制释放 / 关闭终端（需确认）\n"
    "项目 / 新建终端 项目ID codex或claude或deepseek或shell [名称]\n"
    "重命名 名称 / 分配项目 项目ID（或 无）\n"
    "任务结果和截图会自动回传到提交任务的会话。"
)


class ChannelService:
    def __init__(self, store, manager):
        self.store, self.manager = store, manager
        self.db = ChannelStore(store)
        self.lock, self.delivery_lock = threading.RLock(), threading.Lock()
        self.client = make_client()
        rows = store._rows("SELECT encrypted FROM channel_settings WHERE singleton=1")
        saved = decrypt(rows[0]["encrypted"]) if rows else {}
        self.configs = {
            key: ChannelSettings.model_validate(saved.get(key, {}).get("config", {}))
            for key in CHANNEL_NAMES
        }
        self.generations = {
            key: saved.get(key, {}).get("generation", uuid.uuid4().hex) for key in CHANNEL_NAMES
        }
        self.transports = {
            key: build_transport(key, config, self.client) for key, config in self.configs.items()
        }
        self.pairings, self.connections = {}, {}
        self.states = {
            key: {
                "state": "disabled" if not config.enabled else "initializing",
                "last_event": "",
                "reply_failed": False,
            }
            for key, config in self.configs.items()
        }
        self.closed = False

    def public(self):
        with self.lock:
            return {key: value.public(key) for key, value in self.configs.items()}

    def status(self):
        with self.lock, self.store.lock:
            result = {}
            for key, state in self.states.items():
                count = self.store._rows(
                    "SELECT count(*) AS n FROM channel_bindings WHERE channel=? AND generation=?",
                    (key, self.generations[key]),
                )[0]["n"]
                pending = self.store._rows(
                    "SELECT count(*) AS n FROM channel_outbox "
                    "WHERE channel=? AND delivered IS NULL",
                    (key,),
                )[0]["n"]
                result[key] = state | {"paired_count": count, "pending_replies": pending}
            return result

    def update(self, channel, patch):
        old_connection = None
        with self.manager.lock, self.delivery_lock, self.lock, self.store.transaction():
            if self.store.active_tasks():
                raise Conflict("活动任务尚未结束，请等待完成或取消跟踪后再修改渠道配置")
            current = self.configs[channel]
            candidate = ChannelSettings.model_validate(current.model_dump() | patch)
            if channel == "wecom" and candidate.encrypt_key:
                from .channel_transports import WecomCrypto

                WecomCrypto(candidate.verification_token, candidate.encrypt_key, candidate.app_id)
                if candidate.agent_id and not candidate.agent_id.isdecimal():
                    raise ValueError("企业微信 Agent ID 应为数字")
            if candidate.enabled and not candidate.ready(channel):
                raise ValueError("请先填写此渠道的必需凭证，再启用接收")
            generation = self.generations[channel]
            identity_keys = {
                "app_id",
                "app_secret",
                "access_token",
                "verification_token",
                "encrypt_key",
                "agent_id",
                "bridge_url",
                "bridge_port",
            }
            reset = any(getattr(current, key) != getattr(candidate, key) for key in identity_keys)
            if reset:
                generation = uuid.uuid4().hex
            values = {
                key: {"config": config.model_dump(), "generation": self.generations[key]}
                for key, config in self.configs.items()
            }
            values[channel] = {"config": candidate.model_dump(), "generation": generation}
            try:
                blob = encrypt(values)
            except Exception:
                raise HTTPException(
                    503, "无法使用当前 Windows 用户加密渠道配置，原配置未修改"
                ) from None
            self.store.db.execute(
                "INSERT INTO channel_settings VALUES(1,?) "
                "ON CONFLICT(singleton) DO UPDATE SET encrypted=excluded.encrypted",
                (blob,),
            )
            if reset:
                self.db.revoke(channel)
            self.configs[channel], self.generations[channel] = candidate, generation
            self.pairings.pop(channel, None)
            old_connection = self.connections.pop(channel, None)
            old_transport = self.transports[channel]
            self.transports[channel] = build_transport(channel, candidate, self.client)
            self.states[channel] = {
                "state": "initializing" if candidate.enabled else "disabled",
                "last_event": "",
                "reply_failed": False,
            }
            self.store.audit(None, None, "channel_settings_updated", channel)
        if old_connection:
            old_connection.close()
        if hasattr(old_transport, "close"):
            old_transport.close()
        return self.public()

    def issue_pairing(self, channel):
        with self.lock:
            if not self.configs[channel].enabled:
                raise Conflict("请先配置并启用渠道")
            code = secrets.token_hex(6).upper()
            self.pairings[channel] = (code, time.time() + 600)
            return code

    def revoke(self, channel):
        with self.manager.lock, self.delivery_lock, self.lock, self.store.transaction():
            self.pairings.pop(channel, None)
            self.db.revoke(channel)
            self.store.audit(None, None, "channel_bindings_revoked", channel)

    def authorized(self, channel, route):
        config = self.configs[channel]
        return config.enabled and (
            (
                route["user_id"] in config.allowed_users
                and (not config.allowed_chats or route["chat_id"] in config.allowed_chats)
            )
            or (
                route["private"]
                and self.db.bound(
                    channel, self.generations[channel], route["user_id"], route["chat_id"]
                )
            )
        )

    def handle(self, channel, message, *, generation=None):
        if not isinstance(message, IncomingMessage) or not all(
            isinstance(v, str) and 0 < len(v) <= 512
            for v in (message.event_id, message.user_id, message.chat_id)
        ):
            return {"ignored": True}
        if not isinstance(message.text, str) or len(message.text) > 4096:
            return {"ignored": True}
        if message.text.strip().startswith("新建终端 "):
            return self.handle_launch(channel, message, generation)
        if message.text.strip() in {"上", "下", "ESC", "esc", "置顶"} or re.fullmatch(
            r"确认\s+[0-9a-fA-F]{6}", message.text.strip()
        ):
            return self.handle_effect(channel, message, generation)
        with self.manager.lock, self.lock, self.store.transaction():
            if not self.configs[channel].enabled or (
                generation is not None and generation != self.generations[channel]
            ):
                return {"ignored": True}
            generation = self.generations[channel]
            route, text = message.route(), message.text.strip()
            pairing = re.fullmatch(r"绑定\s+([0-9a-fA-F]{12})", text)
            if pairing and message.private:
                pending = self.pairings.get(channel)
                if (
                    pending
                    and time.time() < pending[1]
                    and hmac.compare_digest(pairing[1].upper(), pending[0])
                ):
                    self.db.bind(channel, generation, message)
                    self.pairings.pop(channel, None)
                    self.db.enqueue(channel, generation, route, "绑定成功。\n" + HELP)
                    return {"bound": True}
                return {"ignored": True}
            if not self.authorized(channel, route):
                return {"ignored": True}
            existing = self.store._rows(
                "SELECT result FROM channel_events WHERE channel=? AND generation=? AND event_id=?",
                (channel, generation, message.event_id),
            )
            if existing:
                return json.loads(existing[0]["result"]) | {"duplicate": True}
            session = self.db.session(channel, generation, message)
            try:
                reply, result, image = self.command(channel, message, session)
            except (Conflict, NotFound, ValueError, ValidationError) as exc:
                reply = (
                    str(exc)
                    if isinstance(exc, (Conflict, NotFound))
                    else "参数无效，请发送「帮助」查看用法。"
                )
                result, image = {"rejected": True}, None
            if reply or image:
                self.db.enqueue(
                    channel,
                    generation,
                    route,
                    reply,
                    image=image,
                    dedupe=f"reply:{channel}:{generation}:{message.event_id}",
                )
            self.db.save_session(channel, generation, message, session)
            self.store.db.execute(
                "INSERT INTO channel_events VALUES(?,?,?,?,?)",
                (channel, generation, message.event_id, json.dumps(result), time.time()),
            )
            self.states[channel]["last_event"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            # Task IDs also deduplicate receipts after this replay window expires.
            self.store.db.execute(
                "DELETE FROM channel_events WHERE created<?", (time.time() - 7 * 86400,)
            )
            return result

    def target(self, session):
        if not session.get("terminal_id") or time.time() - session.get("selected_at", 0) > 3600:
            raise Conflict("请先发送「终端」，再发送「选择 编号」。")
        target = next(
            (
                row
                for row in self.store.list_terminals()
                if row["terminal_id"] == session["terminal_id"]
            ),
            None,
        )
        if target is None:
            raise Conflict("终端已关闭，请重新选择。")
        if (
            not target["present"]
            or not target["visible"]
            or not same_window(RawWindow(**session["identity"]), raw_window(target))
        ):
            raise Conflict("终端已关闭或窗口身份已变化，请重新选择。")
        if self.store.closing_terminal(target["terminal_id"]):
            raise Conflict("终端正在关闭，请先在电脑上处理。")
        if target["agent"] != session["agent"]:
            raise Conflict("终端 Agent 已变化，请重新选择。")
        return target

    def command(self, channel, message, session):
        text, route = message.text.strip(), message.route()
        result, image = {"handled": True}, None
        if text in {"帮助", "help", "控制台"}:
            return HELP, result, image
        if text in {"终端", "终端列表", "terminals"}:
            rows = self.store.list_terminals()[:100]
            session.update(targets=[row["terminal_id"] for row in rows], listed_at=time.time())
            session.pop("terminal_id", None)
            lines = [
                f"{i}. {row.get('display_name') or row['title']} · {row['agent']} · "
                f"{row['screen_state']}{' · 占用' if row['current_task_id'] else ''}"
                for i, row in enumerate(rows, 1)
            ]
            return (
                "\n".join(lines + ["发送「选择 1」选中窗口。"]) if rows else "当前没有终端。",
                result,
                image,
            )
        match = re.fullmatch(r"选择\s*(\d{1,3})", text)
        if match:
            index = int(match[1]) - 1
            if time.time() - session.get("listed_at", 0) > 600 or not 0 <= index < len(
                session.get("targets", [])
            ):
                raise Conflict("列表已过期或编号无效，请重新发送「终端」。")
            target = self.store.get_terminal(session["targets"][index])
            session.update(
                terminal_id=target["terminal_id"],
                agent=target["agent"],
                identity=asdict(raw_window(target)),
                selected_at=time.time(),
            )
            return (
                f"已选中 {target.get('display_name') or target['title']}。发送「任务：你的要求」。",
                result,
                image,
            )
        if text in {"状态", "任务状态"}:
            rows = self.store._rows(
                "SELECT task_id FROM channel_task_routes WHERE channel=? "
                "AND generation=? AND json_extract(route,'$.user_id')=? "
                "AND json_extract(route,'$.chat_id')=? ORDER BY rowid DESC LIMIT 1",
                (channel, self.generations[channel], message.user_id, message.chat_id),
            )
            if not rows:
                return "此会话尚未提交任务。", result, image
            return self.result_text(self.store.get_task(rows[0]["task_id"])), result, image
        if text == "项目":
            return (
                "\n".join(
                    f"{p['name']} · {p['project_id']} · {p['directory']}"
                    for p in self.store.list_projects()
                )
                or "当前没有项目。",
                result,
                image,
            )
        target = self.target(session)
        target_id = target["terminal_id"]
        match = re.fullmatch(r"任务\s*[:：]\s*(.*)", text, re.S)
        if match:
            if target["current_task_id"] or target["screen_state"] != "ready":
                raise Conflict("终端忙碌、等待确认或仍被占用，请检查状态后再提交。")
            age = time.time() - datetime.fromisoformat(target["updated_at"]).timestamp()
            if (
                not 0 <= age <= 45
                or target["confidence"] < self.manager.settings.minimum_confidence
            ):
                raise Conflict("采样已过期或识别置信度不足，请发送「刷新」后重试。")
            request = TaskRequest(
                task_id=self.request_id(channel, message),
                terminal_id=target_id,
                agent=session["agent"],
                instruction=match[1],
            )
            task, created = self.store.create_task(request)
            self.store.db.execute(
                "INSERT OR IGNORE INTO channel_task_routes(task_id,channel,generation,route) "
                "VALUES(?,?,?,?)",
                (task["task_id"], channel, self.generations[channel], json.dumps(route)),
            )
            return (
                f"任务已提交：{task['task_id']}\n完成后自动回传结果。",
                {"task_id": task["task_id"], "duplicate": not created},
                image,
            )
        if text == "刷新":
            self.manager.rescan(target_id)
            return "已重新读取终端状态。发送「终端」查看列表。", result, image
        if text == "截图":
            image = self.manager.backend.screenshot(raw_window(target))
            return "", result, image
        if text == "置顶":
            self.manager.bring_to_front(target_id)
            return "已将终端窗口置于前台。", result, image
        if text in {"上", "下", "ESC", "esc"}:
            key = {"上": "up", "下": "down", "ESC": "esc", "esc": "esc"}[text]
            self.manager.send_key(
                target_id, session["agent"], key, guard=lambda: self.authorized(channel, route)
            )
            return "快捷键已发送。", result, image
        if text in {"回车", "关闭终端", "强制释放", "取消跟踪"}:
            code = secrets.token_hex(3).upper()
            session["pending"] = {
                "code": code,
                "command": text,
                "expires": time.time() + 60,
                "terminal_id": target_id,
                "task_id": target["current_task_id"],
            }
            detail = f"任务：{target['current_task_id']}。" if target["current_task_id"] else ""
            return f"{text}：{detail}请在 60 秒内发送「确认 {code}」。", result, image
        match = re.fullmatch(r"确认\s+([0-9a-fA-F]{6})", text)
        if match:
            pending = session.pop("pending", {})
            if (
                time.time() >= pending.get("expires", 0)
                or not hmac.compare_digest(match[1].upper(), pending.get("code", ""))
                or pending.get("terminal_id") != target_id
                or pending.get("task_id") != target["current_task_id"]
            ):
                raise Conflict("确认已过期或终端任务已变化，请重新发起操作。")
            operation = pending["command"]
            if operation == "回车":
                self.manager.send_key(
                    target_id,
                    session["agent"],
                    "enter",
                    guard=lambda: self.authorized(channel, route),
                )
            elif operation == "关闭终端":
                request = self.manager.close_terminal(
                    target_id,
                    self.request_id(channel, message),
                    session["identity"],
                    guard=lambda: self.authorized(channel, route),
                )
                status = request["status"]
                result["close_status"] = status
                if status == "rejected":
                    return request["error"], result | {"rejected": True}, image
                if status in {"pending", "uncertain"}:
                    return (
                        request["error"] or "关闭结果尚未确认，请在电脑上检查；不会自动重试。",
                        result | {"uncertain": True},
                        image,
                    )
                reply = "终端已关闭。" if status == "closed" else "已发送关闭请求，请等待窗口关闭。"
                return reply, result, image
            elif not pending["task_id"]:
                raise Conflict("当前终端没有任务占用。")
            elif operation == "取消跟踪":
                self.manager.cancel(pending["task_id"])
            else:
                self.manager.force_release(
                    pending["task_id"],
                    target_id,
                    f"channel={channel}; user={message.user_id}; chat={message.chat_id}",
                )
            return f"{operation}操作已处理。", result, image
        if text.startswith("重命名 "):
            name = text.removeprefix("重命名 ").strip()
            if not name or len(name) > 100:
                raise ValueError("终端名称无效")
            self.store.db.execute(
                "UPDATE terminals SET display_name=? WHERE terminal_id=?", (name, target_id)
            )
            self.store.audit(None, target_id, "terminal_renamed", f"channel={channel}")
            return "终端名称已更新。", result, image
        if text.startswith("分配项目 "):
            project = text.removeprefix("分配项目 ").strip()
            self.store.assign_project(target_id, None if project == "无" else project)
            return "项目归属已更新。", result, image
        return HELP, result, image

    def handle_effect(self, channel, message, expected_generation):
        with self.manager.lock, self.lock, self.store.lock:
            generation = self.generations[channel]
            if (
                expected_generation is not None and expected_generation != generation
            ) or not self.authorized(channel, message.route()):
                return {"ignored": True}
            parameters = (channel, generation, message.event_id)
            existing = self.store._rows(
                "SELECT result FROM channel_events WHERE channel=? AND generation=? AND event_id=?",
                parameters,
            )
            if existing:
                return json.loads(existing[0]["result"]) | {"duplicate": True}
            session = self.db.session(channel, generation, message)
            # Commit receipt and consume confirmation BEFORE touching the OS. A crash or an
            # ambiguous native helper failure must never make redelivery press Enter twice.
            with self.store.transaction():
                self.store.db.execute(
                    "INSERT INTO channel_events VALUES(?,?,?,?,?)",
                    (*parameters, json.dumps({"uncertain": True}), time.time()),
                )
                saved_session = {key: value for key, value in session.items() if key != "pending"}
                self.db.save_session(channel, generation, message, saved_session)
            try:
                reply, result, image = self.command(channel, message, session)
            except (Conflict, NotFound) as exc:
                reply, result, image = str(exc), {"rejected": True}, None
            except Exception:
                reply = "操作结果未确认，请在电脑上核对终端状态；此消息不会自动重试。"
                result, image = {"uncertain": True}, None
            with self.store.transaction():
                self.db.save_session(channel, generation, message, session)
                self.store.db.execute(
                    "UPDATE channel_events SET result=? "
                    "WHERE channel=? AND generation=? AND event_id=?",
                    (json.dumps(result), *parameters),
                )
                self.db.enqueue(
                    channel,
                    generation,
                    message.route(),
                    reply,
                    image=image,
                    dedupe=f"reply:{channel}:{generation}:{message.event_id}",
                )
            return result

    def handle_launch(self, channel, message, expected_generation):
        # create_terminal owns launch_lock -> manager.lock. Never call it while holding either
        # the channel or database lock: a concurrent web/Feishu launch uses that same order.
        with self.lock:
            generation = self.generations[channel]
            if (
                expected_generation is not None
                and generation != expected_generation
                or not self.authorized(channel, message.route())
            ):
                return {"ignored": True}
            request_id = self.request_id(channel, message)

        def guard():
            with self.lock:
                return self.generations[channel] == generation and self.authorized(
                    channel, message.route()
                )

        match = re.fullmatch(
            r"新建终端\s+(\S+)\s+(codex|claude|deepseek|shell)(?:\s+(.{1,100}))?",
            message.text.strip(),
        )
        try:
            if not match:
                raise ValueError("参数无效")
            launch = self.manager.create_terminal(
                match[1],
                request_id,
                match[3],
                agent=None if match[2] == "shell" else match[2],
                guard=guard,
            )
            reply = f"终端创建：{launch['status']}，发送「终端」刷新。"
        except (ValueError, Conflict, NotFound):
            reply = (
                "创建失败，请检查项目 ID 和 Agent 类型。"
                "用法：新建终端 项目ID codex或claude或deepseek或shell [名称]"
            )
        with self.lock, self.store.transaction():
            if guard():
                self.db.enqueue(
                    channel, generation, message.route(), reply, dedupe=f"launch:{request_id}"
                )
        return {"handled": True}

    def request_id(self, channel, message):
        return hashlib.sha256(
            json.dumps([channel, self.generations[channel], message.event_id]).encode()
        ).hexdigest()

    @staticmethod
    def result_text(task):
        summary = clean_result_text(
            task.get("result_summary") or task.get("summary") or task.get("error") or ""
        )
        return (
            f"任务：{task['task_id']}\n终端：{task['terminal_id']}\n状态：{task['status']}\n"
            f"{summary}"
        )[:6000]

    def collect_results(self):
        with self.lock, self.store.transaction():
            for row in self.store._rows("SELECT * FROM channel_task_routes"):
                channel, generation, route = (
                    row["channel"],
                    row["generation"],
                    json.loads(row["route"]),
                )
                if generation != self.generations[channel] or not self.authorized(channel, route):
                    continue
                task = self.store.get_task(row["task_id"])
                if task["status"] not in STOPPED and task["status"] not in {
                    "WAITING_APPROVAL",
                    "WAITING_RECOVERY",
                }:
                    continue
                text = self.result_text(task)
                snapshot = hashlib.sha256(text.encode()).hexdigest()
                if snapshot == row["last_snapshot"]:
                    continue
                self.db.enqueue(
                    channel,
                    generation,
                    route,
                    text,
                    kind="result",
                    dedupe=f"result:{row['task_id']}:{snapshot}",
                )
                try:
                    png = self.store.task_screenshot(row["task_id"])
                except NotFound:
                    png = None
                if png:
                    self.db.enqueue(
                        channel,
                        generation,
                        route,
                        "",
                        image=png,
                        kind="result",
                        dedupe=f"image:{row['task_id']}:{snapshot}",
                    )
                self.store.db.execute(
                    "UPDATE channel_task_routes SET last_snapshot=? WHERE task_id=?",
                    (snapshot, row["task_id"]),
                )

    def flush(self, *, now=None):
        now = time.time() if now is None else now
        with self.delivery_lock:
            for row in self.store._rows(
                "SELECT o.* FROM channel_outbox o WHERE o.delivered IS NULL "
                "AND o.next_attempt<=? AND NOT EXISTS ("
                "SELECT 1 FROM channel_outbox earlier WHERE earlier.channel=o.channel "
                "AND earlier.generation=o.generation AND earlier.route=o.route "
                "AND earlier.id<o.id AND earlier.delivered IS NULL) ORDER BY o.id LIMIT 12",
                (now,),
            ):
                channel, route = row["channel"], json.loads(row["route"])
                with self.lock:
                    valid = row["generation"] == self.generations[channel] and self.authorized(
                        channel, route
                    )
                    # Pairing acknowledgements use the newly persisted binding.
                    if not valid:
                        with self.store.transaction():
                            self.store.db.execute(
                                "UPDATE channel_outbox SET next_attempt=? WHERE id=?",
                                (now + 300, row["id"]),
                            )
                        continue
                    transport = self.transports[channel]
                try:
                    transport.send(route, row["text"], row["image"])
                except Exception:
                    with self.lock, self.store.transaction():
                        self.states[channel]["reply_failed"] = True
                        self.store.db.execute(
                            "UPDATE channel_outbox SET attempts=attempts+1,next_attempt=? "
                            "WHERE id=?",
                            (now + min(300, 5 * 2 ** min(row["attempts"], 6)), row["id"]),
                        )
                else:
                    with self.lock, self.store.transaction():
                        self.states[channel]["reply_failed"] = False
                        self.store.db.execute(
                            "UPDATE channel_outbox SET delivered=? WHERE id=?", (now, row["id"])
                        )
            with self.store.transaction():
                self.store.db.execute(
                    "DELETE FROM channel_outbox WHERE delivered<?", (now - 86400,)
                )

    def verify_onebot(self, body, signature):
        secret = self.configs["qq"].access_token
        return bool(secret) and hmac.compare_digest(
            "sha1=" + hmac.new(secret.encode(), body, hashlib.sha1).hexdigest(), signature
        )

    def tick(self):
        from .channel_connections import ChannelConnection

        with self.lock:
            if self.closed:
                return
            for channel, config in self.configs.items():
                if not config.enabled or channel in self.connections:
                    continue
                connection = ChannelConnection(self, channel, config, self.generations[channel])
                self.connections[channel] = connection
                connection.start()
        self.collect_results()
        self.flush()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            connections = list(self.connections.values())
        for connection in connections:
            connection.close()
        with self.delivery_lock:
            for transport in self.transports.values():
                if hasattr(transport, "close"):
                    transport.close()
            self.client.close()
