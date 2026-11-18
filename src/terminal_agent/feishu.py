import base64
import hashlib
import hmac
import json
import logging
import math
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from pydantic import ValidationError

from .config import FeishuSettings
from .models import TaskRequest
from .storage import Conflict

log = logging.getLogger(__name__)
API_ROOT = "https://open.feishu.cn/open-apis"


class FeishuBusy(Conflict):
    """The operation was not admitted; the caller must not report success."""


class FeishuAPIError(RuntimeError):
    def __init__(self, response):
        self.status_code = response.status_code
        try:
            data = response.json()
        except ValueError:
            data = {}
        code = data.get("code", data.get("StatusCode")) if isinstance(data, dict) else None
        self.code = code if type(code) is int else None
        request_id = response.headers.get("x-tt-logid", response.headers.get("x-request-id", ""))
        self.request_id = re.sub(r"[^A-Za-z0-9_-]", "", request_id)[:128]
        self.retryable = (
            self.status_code in {401, 429}
            or 500 <= self.status_code < 600
            or self.code in {99991400, 99991429, 230020, 99991663, 99991668}
        )
        retry_after = response.headers.get("retry-after", "0")
        try:
            self.retry_after = max(0, float(retry_after))
        except ValueError:
            try:
                self.retry_after = max(
                    0, parsedate_to_datetime(retry_after).timestamp() - time.time()
                )
            except (TypeError, ValueError, OverflowError):
                self.retry_after = 0
        if not math.isfinite(self.retry_after):
            self.retry_after = 0
        # Never include the response body, URL, credentials or task content.
        super().__init__(
            f"Feishu request failed (status={self.status_code}, code={self.code}, "
            f"request_id={self.request_id})"
        )


def retryable_failure(exc):
    return (
        isinstance(exc, FeishuAPIError)
        and exc.retryable
        or isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))
    )


class EventError(ValueError):
    def __init__(self, message, status_code=403):
        super().__init__(message)
        self.status_code = status_code


def parse_command(text: str) -> TaskRequest:
    text = re.sub(r"^(?:@_user_\d+\s*)+", "", text.strip())
    if text.startswith("{"):
        return TaskRequest.model_validate_json(text)
    fields, current = {}, None
    names = {"任务": "instruction", "agent": "agent", "terminal": "terminal_id"}
    for line in text.splitlines():
        match = re.fullmatch(r"\s*(任务|Agent|Terminal)\s*[:：]\s*(.*)", line, flags=re.I)
        if match:
            current = names[match[1].lower()]
            if current in fields:
                raise ValueError("duplicate command field")
            fields[current] = match[2].strip()
        elif current == "instruction":
            fields[current] += "\n" + line
        elif line.strip():
            raise ValueError("text outside task instruction")
    return TaskRequest.model_validate(fields)


class FeishuIngress:
    def __init__(self, settings: FeishuSettings, store, *, clock=time.time, chat=None, images=None):
        self.settings, self.store, self.clock = settings, store, clock
        self.chat = chat
        self.images = images

    def _verify(self, body, headers):
        settings = self.settings
        if not settings.encrypt_key or not settings.verification_token:
            raise EventError("Feishu event verification is not configured", 503)
        headers = {key.lower(): value for key, value in headers.items()}
        timestamp = headers.get("x-lark-request-timestamp", "")
        nonce = headers.get("x-lark-request-nonce", "")
        signature = headers.get("x-lark-signature", "")
        try:
            valid_time = abs(self.clock() - int(timestamp)) <= settings.signature_max_age_seconds
        except ValueError:
            valid_time = False
        if not valid_time or not nonce or len(nonce) > 256:
            raise EventError("invalid event timestamp or nonce")
        expected = hashlib.sha256(
            timestamp.encode() + nonce.encode() + settings.encrypt_key.encode() + body
        ).hexdigest()
        if not hmac.compare_digest(expected.encode(), signature.encode()):
            raise EventError("invalid Feishu event signature")

    def _decode(self, body):
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("object required")
            if "encrypt" in payload:
                encrypted = base64.b64decode(payload["encrypt"], validate=True)
                if len(encrypted) < 32 or len(encrypted) % 16:
                    raise ValueError("invalid ciphertext")
                key = hashlib.sha256(self.settings.encrypt_key.encode()).digest()
                decryptor = Cipher(algorithms.AES(key), modes.CBC(encrypted[:16])).decryptor()
                padded = decryptor.update(encrypted[16:]) + decryptor.finalize()
                unpadder = padding.PKCS7(128).unpadder()
                payload = json.loads(unpadder.update(padded) + unpadder.finalize())
            if not isinstance(payload, dict):
                raise ValueError("object required")
            return payload
        except (ValueError, TypeError, KeyError, UnicodeError) as exc:
            raise EventError("invalid event encoding", 400) from exc

    def handle(self, body: bytes, headers):
        if not self.settings.enabled:
            raise EventError("Feishu bot is disabled", 503)
        if self.settings.event_transport != "webhook":
            raise EventError("HTTP event reception is disabled", 503)
        if len(body) > 262144:
            raise EventError("event body too large", 413)
        self._verify(body, headers)
        payload = self._decode(body)
        header = payload.get("header", {})
        if not isinstance(header, dict):
            raise EventError("invalid event header", 400)
        token = (
            payload.get("token")
            if payload.get("type") == "url_verification"
            else header.get("token")
        )
        if not isinstance(token, str) or not hmac.compare_digest(
            token.encode(), self.settings.verification_token.encode()
        ):
            raise EventError("invalid verification token")
        if payload.get("type") == "url_verification":
            challenge = payload.get("challenge")
            if not isinstance(challenge, str) or not challenge or len(challenge) > 1024:
                raise EventError("invalid challenge", 400)
            return {"challenge": challenge}
        return self._accept_message(payload, header, self.chat)

    def handle_websocket(self, payload):
        """Called only for frames from the SDK's authenticated Feishu connection."""
        if (
            not self.settings.enabled
            or self.settings.event_transport != "websocket"
            or not self.settings.app_id
            or not self.settings.app_secret
        ):
            raise EventError("Feishu long connection is not configured", 503)
        if not isinstance(payload, dict) or not isinstance(payload.get("header"), dict):
            raise EventError("invalid event header", 400)
        return self._accept_message(payload, payload["header"], self.chat)

    def _accept_message(self, payload, header, chat=None):
        if self.settings.app_id and header.get("app_id") != self.settings.app_id:
            raise EventError("event belongs to another app")
        cards = getattr(chat, "cards", None)
        if cards and payload.get("schema") == "2.0":
            kind = header.get("event_type")
            if kind in {"card.action.trigger", "application.bot.menu_v6"}:
                if not isinstance(payload.get("event"), dict) or not isinstance(
                    header.get("event_id"), str
                ):
                    raise EventError("invalid card or menu event", 400)
                if kind == "card.action.trigger":
                    return {
                        "handled": True,
                        "callback_response": cards.handle_action(
                            self.settings, header, payload["event"]
                        ),
                    }
                return cards.handle_menu(self.settings, header, payload["event"])
        if payload.get("schema") != "2.0" or header.get("event_type") != "im.message.receive_v1":
            return {"ignored": True}
        try:
            event = payload["event"]
            sender, message = event["sender"], event["message"]
            kind = message.get("message_type")
            if sender.get("sender_type") != "user" or kind not in {"text", "image"}:
                return {"ignored": True}
            user_id, chat_id = sender["sender_id"]["open_id"], message["chat_id"]
            if chat is None:
                if user_id not in self.settings.allowed_users:
                    raise EventError("sender is not allowed")
                if self.settings.allowed_chats and chat_id not in self.settings.allowed_chats:
                    raise EventError("chat is not allowed")
            event_id, message_id = header["event_id"], message["message_id"]
            if not all(
                isinstance(value, str) and 0 < len(value) <= 200
                for value in (event_id, message_id, user_id, chat_id)
            ):
                raise EventError("invalid event identifiers", 400)
            content = json.loads(message["content"])
            if not isinstance(content, dict):
                raise ValueError("message content must be an object")
            if kind == "image":
                if self.images is None:
                    return {"ignored": True}
                return self.images.accept(
                    self.settings,
                    user_id,
                    chat_id,
                    message.get("chat_type"),
                    event_id,
                    message_id,
                    content.get("image_key"),
                )
            text = content["text"]
            if not isinstance(text, str):
                raise ValueError("text required")
            if chat is not None:
                handled = chat.handle(
                    self.settings,
                    user_id,
                    chat_id,
                    message.get("chat_type"),
                    event_id,
                    message_id,
                    text,
                )
                if handled is not None:
                    return handled
            request = parse_command(text)
        except EventError:
            raise
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise EventError("invalid task command; provide task, Agent and Terminal", 400) from exc
        task, created = self.store.create_task(
            request,
            event_id=event_id,
            message_id=message_id,
            event_namespace=self.settings.app_id,
            feishu_origin={"app_id": self.settings.app_id, "user_id": user_id, "chat_id": chat_id},
        )
        return {"task_id": task["task_id"], "duplicate": not created}


class Notifier:
    def __init__(self, settings: FeishuSettings, store, *, client=None, clock=time.time):
        self.settings, self.store, self.clock = settings, store, clock
        self.bot_id = getattr(settings, "bot_id", "default")
        self.client = client or httpx.Client(timeout=httpx.Timeout(8, connect=3), trust_env=False)
        self.owns_client = client is None
        self.token, self.token_expiry = "", 0
        self.stop = threading.Event()
        self.wait = self.stop.wait
        self.request_lock = threading.RLock()
        self.next_request = 0.0
        self.pending_messages = deque()
        self.deferring = False

    @property
    def configured(self):
        return self.settings.enabled and bool(
            self.settings.webhook_url
            or (self.settings.app_id and self.settings.app_secret and self.settings.receive_id)
        )

    def close(self):
        self.stop.set()
        if self.owns_client:
            self.client.close()

    @staticmethod
    def _check(response):
        if not response.is_success:
            raise FeishuAPIError(response)
        try:
            data = response.json()
        except ValueError:
            raise FeishuAPIError(response) from None
        if not isinstance(data, dict):
            raise FeishuAPIError(response)
        code = data.get("code", data.get("StatusCode"))
        if code != 0:
            raise FeishuAPIError(response)
        return data

    def _post(self, url, *, operation, authenticated=False, **kwargs):
        """Retry the HTTP request with the same UUID, never its originating UI action."""
        with self.request_lock:
            for attempt in range(3):
                if self.stop.is_set():
                    raise RuntimeError("Feishu delivery stopped")
                if authenticated:
                    self._ensure_token()
                    kwargs["headers"] = {"Authorization": f"Bearer {self.token}"}
                delay = self.next_request - time.monotonic()
                if delay > 0 and self.wait(delay):
                    raise RuntimeError("Feishu delivery stopped")
                self.next_request = time.monotonic() + 0.2
                started = time.monotonic()
                try:
                    response = self.client.post(url, **kwargs)
                    if authenticated:
                        return self._check_token_response(response)
                    return self._check(response)
                except Exception as exc:
                    log.warning(
                        "Feishu request failed bot=%s operation=%s status=%s code=%s request_id=%s "
                        "error=%s attempt=%s elapsed_ms=%s",
                        self.bot_id,
                        operation,
                        getattr(exc, "status_code", None),
                        getattr(exc, "code", None),
                        getattr(exc, "request_id", ""),
                        type(exc).__name__,
                        attempt + 1,
                        int((time.monotonic() - started) * 1000),
                    )
                    delay = max(2**attempt, getattr(exc, "retry_after", 0))
                    if retryable_failure(exc):
                        self.next_request = max(self.next_request, time.monotonic() + delay)
                    if not retryable_failure(exc) or attempt == 2 or delay > 30:
                        raise
                    if self.wait(delay):
                        raise RuntimeError("Feishu delivery stopped") from None

    @contextmanager
    def defer_messages(self):
        """Keep failed response messages separately from the operation that produced them."""
        self.deferring = True
        try:
            yield
        finally:
            self.deferring = False

    def _message(self, url, *, operation, **kwargs):
        item = {
            "settings": self.settings,
            "url": url,
            "operation": operation,
            "kwargs": deepcopy(kwargs),
            "attempts": 0,
            "next_attempt": 0,
        }
        if self.deferring:
            # Operation handlers may hold terminal or SQLite locks. Send only after
            # they return, so network latency cannot block other callbacks.
            self.pending_messages.append(item)
            return
        self._post(url, operation=operation, authenticated=True, **kwargs)

    def retry_messages(self):
        if not self.pending_messages:
            return None
        item = self.pending_messages[0]
        if item["settings"] is not self.settings or not self.settings.enabled:
            self.pending_messages.popleft()
            return None
        if self.clock() < item["next_attempt"]:
            return False
        try:
            self._post(
                item["url"], operation=item["operation"], authenticated=True, **item["kwargs"]
            )
        except Exception as exc:
            if retryable_failure(exc):
                item["attempts"] += 1
                item["next_attempt"] = self.clock() + max(
                    min(300, 2 ** min(item["attempts"] + 1, 8)),
                    getattr(exc, "retry_after", 0),
                )
                log.warning(
                    "Feishu response queued for retry bot=%s pending=%s",
                    self.bot_id,
                    len(self.pending_messages),
                )
            else:
                self.pending_messages.popleft()
            return False
        self.pending_messages.popleft()
        return not self.pending_messages

    @staticmethod
    def _text(payload):
        if payload.get("recovery_event"):
            from .recovery import recovery_text

            return recovery_text(payload)
        duration = payload["duration_seconds"] if payload["duration_seconds"] is not None else "-"
        return "\n".join(
            [
                "TermLooper 任务状态",
                f"任务 ID：{payload['task_id']}",
                f"Agent：{payload['agent']} | Terminal：{payload['terminal_id']}",
                f"状态：{payload['status']}",
                f"发送：{payload['sent_at'] or '-'}",
                f"开始：{payload['started_at'] or '-'}（{payload['time_basis'] or '-'}）",
                f"结束：{payload['completed_at'] or '-'}",
                f"总耗时（自发送）：{duration} 秒",
                f"摘要：{payload['summary'] or 'task accepted'}",
            ]
        )

    def _deliver(self, row):
        text = self._text(json.loads(row["payload"]))
        settings = self.settings
        if settings.webhook_url:
            body = {"msg_type": "text", "content": {"text": text}}
            if settings.webhook_secret:
                timestamp = str(int(self.clock()))
                signing_key = f"{timestamp}\n{settings.webhook_secret}".encode()
                body.update(
                    timestamp=timestamp,
                    sign=base64.b64encode(
                        hmac.new(signing_key, b"", hashlib.sha256).digest()
                    ).decode(),
                )
            self._post(settings.webhook_url, operation="webhook", json=body)
            return
        self._post(
            f"{API_ROOT}/im/v1/messages",
            operation="notification",
            authenticated=True,
            params={"receive_id_type": settings.receive_id_type},
            json={
                "receive_id": settings.receive_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "uuid": hashlib.sha256(f"{row['task_id']}:{row['id']}".encode()).hexdigest()[:32],
            },
        )

    def _ensure_token(self):
        settings = self.settings
        if not settings.enabled:
            raise RuntimeError("Feishu bot is disabled")
        if not self.token or self.clock() >= self.token_expiry:
            data = self._post(
                f"{API_ROOT}/auth/v3/tenant_access_token/internal",
                operation="tenant_token",
                json={"app_id": settings.app_id, "app_secret": settings.app_secret},
            )
            self.token = data["tenant_access_token"]
            self.token_expiry = self.clock() + max(1, data["expire"] - 60)

    def reply(self, message_id, text):
        mid = quote(message_id, safe="")
        is_card = isinstance(text, dict) and "card" in text
        kind = "interactive" if is_card else "text"
        content = text["card"] if is_card else {"text": text}
        self._message(
            f"{API_ROOT}/im/v1/messages/{mid}/reply",
            operation="reply_message",
            json={
                "msg_type": kind,
                "content": json.dumps(content, ensure_ascii=False),
                "uuid": hashlib.sha256(f"reply:{message_id}:{kind}".encode()).hexdigest()[:32],
            },
        )

    def upload_image(self, png):
        if not png or len(png) > 10_000_000:
            raise ValueError("invalid screenshot size")
        data = self._post(
            f"{API_ROOT}/im/v1/images",
            operation="upload_image",
            authenticated=True,
            data={"image_type": "message"},
            files={"image": ("terminal.png", png, "image/png")},
        )
        return data["data"]["image_key"]

    def download_image(self, message_id, image_key):
        from .feishu_images import MAX_IMAGE_BYTES

        mid, key = quote(message_id, safe=""), quote(image_key, safe="")
        with self.request_lock:
            for attempt in range(2):
                self._ensure_token()
                with self.client.stream(
                    "GET",
                    f"{API_ROOT}/im/v1/messages/{mid}/resources/{key}",
                    params={"type": "image"},
                    headers={"Authorization": f"Bearer {self.token}"},
                    follow_redirects=False,
                ) as response:
                    content_type = response.headers.get("content-type", "").split(";", 1)[0]
                    if (
                        not response.is_success
                        or content_type.strip().lower() == "application/json"
                    ):
                        response.read()
                        try:
                            self._check_token_response(response)
                        except FeishuAPIError as exc:
                            if attempt == 0 and (
                                exc.status_code == 401 or exc.code in {99991663, 99991668}
                            ):
                                continue
                            raise
                        raise FeishuAPIError(response)
                    if int(response.headers.get("content-length", "0")) > MAX_IMAGE_BYTES:
                        raise Conflict("图片超过 10 MB，请缩小后重新发送。")
                    data = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                            raise Conflict("图片超过 10 MB，请缩小后重新发送。")
                        data.extend(chunk)
                    return bytes(data)

    def _send(self, chat_id, kind, content, uuid):
        self._message(
            f"{API_ROOT}/im/v1/messages",
            operation="send_message",
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": kind,
                "content": json.dumps(content, ensure_ascii=False),
                "uuid": hashlib.sha256(uuid.encode()).hexdigest()[:32],
            },
        )

    def send_card(self, chat_id, content, *, uuid):
        self._send(chat_id, "interactive", content, uuid)

    def send_text(self, chat_id, text, *, uuid):
        self._send(chat_id, "text", {"text": text}, uuid)

    def _check_token_response(self, response):
        try:
            return self._check(response)
        except Exception:
            try:
                code = response.json().get("code")
            except (ValueError, AttributeError):
                code = None
            if response.status_code == 401 or code in {99991663, 99991668}:
                self.token, self.token_expiry = "", 0
            raise

    def flush(self, limit=20):
        if not self.configured:
            return  # Keep durable notifications for later configuration.
        for row in self.store.pending_notifications(self.clock(), limit=limit):
            if self.store._rows(
                "SELECT 1 FROM outbox WHERE task_id=? AND id<? AND delivered_at IS NULL "
                "AND json_extract(payload,'$.recovery_event') IS NOT NULL LIMIT 1",
                (row["task_id"], row["id"]),
            ):
                continue
            try:
                self._deliver(row)
            except Exception as exc:
                self.store.notification_result(
                    row["id"],
                    error=f"notification failed ({type(exc).__name__})",
                    retry_at=self.clock() + min(3600, 2 ** min(row["attempts"] + 1, 11)),
                )
                log.warning("Notification %s queued for retry", row["id"])
            else:
                self.store.notification_result(row["id"])
