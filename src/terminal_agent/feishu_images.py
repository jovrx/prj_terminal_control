"""Download private-chat images off the callback thread and submit a normal task."""

import hashlib
import io
import logging
import os
import re
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image, UnidentifiedImageError

from .feishu import EventError, FeishuAPIError, FeishuBusy
from .feishu_chat import Conversation
from .models import TaskRequest
from .storage import Conflict, NotFound

log = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 10_000_000
IMAGE_EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "GIF": ".gif"}


class FeishuImages:
    def __init__(self, chat, lock, database_path):
        self.chat, self.store, self.lock = chat, chat.store, lock
        self.directory = Path(database_path).resolve().parent / "attachments" / "feishu"

    def _authorized(self, settings, user_id, chat_id):
        return settings.enabled and self.store.feishu_bound(settings.app_id, user_id, chat_id)

    def _target(self, settings, user_id, chat_id):
        project = self.store.feishu_project(settings.app_id)
        fixed = self.store.feishu_terminal(settings.app_id)
        session = self.chat.conversations.get((settings.app_id, user_id, chat_id))
        selection = (session.terminal_id, session.agent) if session else ("", "")
        terminal_id, agent = (fixed["terminal_id"], fixed["agent"]) if fixed else selection
        if project:
            self.store.get_project(project["project_id"])
            if not terminal_id:
                targets = [
                    row
                    for row in self.store.list_terminals()
                    if row.get("project_id") == project["project_id"] and row["visible"]
                ]
                if len(targets) == 1:
                    terminal_id, agent = targets[0]["terminal_id"], targets[0]["agent"]
        if not terminal_id:
            raise Conflict("请先打开「终端」并选择接收图片的窗口，再重新发送图片。")
        row = self.chat._terminal(terminal_id)
        if not row or (project and row.get("project_id") != project["project_id"]):
            raise Conflict("终端或所属项目已变化，请重新选择终端后发送图片。")
        if reason := self.chat.submit_block_reason(row, agent):
            raise Conflict(reason)
        return {
            "terminal_id": terminal_id,
            "agent": agent,
            "project_id": row.get("project_id"),
            "bound_project": project,
            "fixed_terminal": fixed,
            "selection": selection,
        }

    def accept(self, settings, user_id, chat_id, chat_type, event_id, message_id, image_key):
        if not isinstance(image_key, str) or not re.fullmatch(
            r"img_[A-Za-z0-9_-]{1,500}", image_key
        ):
            raise EventError("invalid image key", 400)
        claim = (
            "feishu-image:" + hashlib.sha256(f"{settings.app_id}:{message_id}".encode()).hexdigest()
        )
        claimed = False
        try:
            with self.lock, self.store.lock:
                if chat_type != "p2p" or not self._authorized(settings, user_id, chat_id):
                    raise Conflict("请先完成机器人私聊绑定，再在私聊中选择终端并发送图片。")
                existing = self.store.feishu_task(
                    event_id, message_id, event_namespace=settings.app_id
                )
                if existing:
                    return {"handled": True, "task_id": existing, "duplicate": True}
                claimed = self.store.claim_capture_request(claim, time.time(), ttl_seconds=600)
                if not claimed:
                    return {"handled": True, "duplicate": True}
                target = self._target(settings, user_id, chat_id)
                self.chat.reply(
                    settings,
                    message_id,
                    {
                        "incoming_image": {
                            "user_id": user_id,
                            "chat_id": chat_id,
                            "event_id": event_id,
                            "message_id": message_id,
                            "image_key": image_key,
                            "target": target,
                            "claim": claim,
                            "issued_at": self.chat.clock(),
                        }
                    },
                )
                return {"handled": True, "image_queued": True}
        except FeishuBusy:
            if claimed:
                self.store.release_capture_request(claim)
            raise
        except (Conflict, NotFound) as exc:
            if claimed:
                self.store.release_capture_request(claim)
            self.chat.reply(settings, message_id, f"图片未提交：{exc}")
            return {"handled": True}

    def _check(self, settings, payload):
        user_id, chat_id = payload["user_id"], payload["chat_id"]
        if not self._authorized(settings, user_id, chat_id):
            raise Conflict("私聊授权已撤销，请重新绑定后发送图片。")
        if not 0 <= self.chat.clock() - payload["issued_at"] <= 120:
            raise Conflict("图片请求等待过久，请重新发送。")
        if self._target(settings, user_id, chat_id) != payload["target"]:
            raise Conflict("接收图片的终端或绑定项目已变化，请重新选择并发送图片。")

    def _save(self, settings, message_id, data):
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise Conflict("图片为空或超过 10 MB，请缩小后重新发送。")
        try:
            with Image.open(io.BytesIO(data)) as image:
                extension = IMAGE_EXTENSIONS.get(image.format)
                if not extension or image.width * image.height > 40_000_000:
                    raise Conflict("请发送不超过 4000 万像素的 PNG、JPEG、WebP 或 GIF 图片。")
                image.verify()
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            SyntaxError,
            Image.DecompressionBombError,
        ) as exc:
            raise Conflict("无法读取图片，请重新发送 PNG、JPEG、WebP 或 GIF 图片。") from exc
        owner = hashlib.sha256(settings.app_id.encode()).hexdigest()[:24]
        directory = self.directory / owner
        directory.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(message_id.encode()).hexdigest()
        path = directory / (name + extension)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return path

    def deliver(self, settings, payload, notifier):
        path, submitted = None, False
        try:
            with self.lock, self.store.lock:
                self._check(settings, payload)
                if self.store.feishu_task(
                    payload["event_id"], payload["message_id"], event_namespace=settings.app_id
                ):
                    return
            data = notifier.download_image(payload["message_id"], payload["image_key"])
            path = self._save(settings, payload["message_id"], data)
            tool = "view_image" if payload["target"]["agent"] == "codex" else "Read"
            instruction = (
                f"用户通过飞书发送了一张图片，请使用 {tool} 工具读取本地原图："
                f"\n{path.as_posix()}\n"
                "结合当前对话上下文处理这张图片；没有明确要求时，先描述图片内容、识别文字或报错，"
                "给出分析和建议。若无法读取原图，请明确说明，不要猜测图片内容。"
            )
            with self.lock, self.store.lock:
                self._check(settings, payload)
                request = TaskRequest(
                    terminal_id=payload["target"]["terminal_id"],
                    agent=payload["target"]["agent"],
                    instruction=instruction,
                )
                task, created = self.store.create_task(
                    request,
                    event_id=payload["event_id"],
                    message_id=payload["message_id"],
                    event_namespace=settings.app_id,
                    feishu_origin={
                        "app_id": settings.app_id,
                        "user_id": payload["user_id"],
                        "chat_id": payload["chat_id"],
                    },
                )
                submitted = True
                session = self.chat.conversations.setdefault(
                    (settings.app_id, payload["user_id"], payload["chat_id"]), Conversation()
                )
                session.last_task_id = task["task_id"]
            if created:
                notifier.reply(
                    payload["message_id"], f"图片任务已提交：{task['task_id']}\n发送「状态」查询。"
                )
        except (Conflict, NotFound) as exc:
            self._reply_error(settings, payload, notifier, str(exc))
        except (httpx.HTTPError, FeishuAPIError) as exc:
            log.warning("Feishu image download failed error=%s", type(exc).__name__)
            self._reply_error(
                settings,
                payload,
                notifier,
                "图片下载失败，请检查网络及机器人读取消息资源权限（im:resource），然后重新发送图片。",
            )
        except (OSError, ValueError) as exc:
            log.warning("Feishu image processing failed error=%s", type(exc).__name__)
            self._reply_error(
                settings, payload, notifier, "图片保存或处理失败，请检查本机数据目录后重新发送。"
            )
        finally:
            self.store.release_capture_request(payload["claim"])
            if path is not None and not submitted:
                path.unlink(missing_ok=True)

    def _reply_error(self, settings, payload, notifier, reason):
        if self._authorized(settings, payload["user_id"], payload["chat_id"]):
            notifier.reply(payload["message_id"], f"图片未提交：{reason}")
