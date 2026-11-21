"""Supervise the Feishu SDK child and dispatch only events from the current session."""

import json
import logging
import os
import subprocess
import sys
import threading
import time

import psutil

from .feishu import EventError, FeishuBusy
from .feishu_network import FAILURES, ROUTES, NetworkState
from .storage import Conflict, NotFound

log = logging.getLogger(__name__)


class FeishuWebsocket:
    def __init__(self, ingress, lock):
        self.ingress = ingress
        self.lock = lock
        self.process = None
        self.reader = None
        self.session = None
        self.state = "disabled"
        self.last_event = ""
        self.started = 0.0
        self.retry_at = 0.0
        self.failures = 0
        self.network = NetworkState()
        self.route = ""
        self.connected_at = 0.0
        self.network_failure = ""
        self.avoid = ""

    def status(self):
        with self.lock:
            settings = self.ingress.settings
            active = self.session is settings
            if not settings.enabled or settings.event_transport != "websocket":
                state = "disabled"
            elif not settings.app_id or not settings.app_secret:
                state = "missing_credentials"
            else:
                state = self.state if active else "connecting"
            result = {"state": state, "last_event": self.last_event if active else ""}
            if active and self.route:
                result["route"] = self.route
            if active and self.network_failure:
                result["network_failure"] = self.network_failure
            return result

    def _dispatch(self, process, settings, item):
        started = time.monotonic()
        with self.lock:
            if (
                self.process is not process
                or self.ingress.settings is not settings
                or not settings.enabled
            ):
                return False
            route = item.get("route")
            reason = item.get("network_failure")
            if route in ROUTES and reason in FAILURES:
                self.network_failure = reason
                log.warning(
                    "Feishu connection attempt failed bot=%s route=%s reason=%s",
                    getattr(settings, "bot_id", "default"), route, reason,
                )
                if reason == "closed" and started - self.connected_at < 30:
                    self.avoid = route
            if "dns" in item:
                self.network.remember_dns(*item["dns"])
            state = item.get("state")
            if state in ("connecting", "connected", "disconnected", "auth_error"):
                if state == "connecting" and self.state == "initializing":
                    self.started = time.monotonic()
                self.state = state
                if state == "connected":
                    self.failures = 0
                    self.connected_at = started
                    self.network_failure = self.avoid = ""
                    if route in ROUTES:
                        self.route = route
                        self.network.remember(route)
                return True
            if "event" not in item:
                return True
            result = "ok"
            payload = item["event"]
            event_header = payload.get("header") if isinstance(payload, dict) else None
            callback = (
                isinstance(event_header, dict)
                and event_header.get("event_type") == "card.action.trigger"
            )
            callback_response = None
            try:
                accepted = self.ingress.handle_websocket(item["event"])
                callback_response = accepted.get("callback_response")
                if accepted.get("pairing_rejected"):
                    self.last_event = "pairing_rejected"
                elif accepted.get("pairing_required"):
                    self.last_event = "pairing_required"
                elif accepted.get("handled"):
                    self.last_event = "handled"
                elif not accepted.get("ignored"):
                    self.last_event = "duplicate" if accepted["duplicate"] else "accepted"
            except EventError as exc:
                self.last_event = "unauthorized" if exc.status_code == 403 else "invalid"
            except FeishuBusy:
                self.last_event = "busy"
                result = "retry"
            except (Conflict, NotFound):
                self.last_event = "target_unavailable"
            except Exception as exc:
                self.last_event = "storage_error"
                result = "retry"
                log.warning("Feishu event processing failed error=%s", type(exc).__name__)
            if (callback or callback_response is not None) and result == "ok":
                callback_response = callback_response or {
                    "toast": {
                        "type": "error",
                        "content": "卡片操作未获授权或已失效，请重新打开终端控制台。",
                    }
                }
                result = json.dumps({"ok": True, "response": callback_response})
        # The SDK waits for this result before acknowledging the event.
        process.stdin.write(result + "\n")
        process.stdin.flush()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms >= 1000:
            log.warning(
                "Feishu event acknowledgement slow bot=%s card_callback=%s elapsed_ms=%s",
                getattr(settings, "bot_id", "default"), callback, elapsed_ms,
            )
        return True

    def _read(self, process, settings):
        try:
            for line in iter(lambda: process.stdout.readline(2_000_000), ""):
                item = json.loads(line)
                if not isinstance(item, dict) or not self._dispatch(process, settings, item):
                    break
        except (OSError, ValueError):
            pass

    def _stop(self):
        with self.lock:
            process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            # Windows virtual environments may launch the interpreter through a shim.
            try:
                for child in reversed(psutil.Process(process.pid).children(recursive=True)):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
            except psutil.NoSuchProcess:
                pass
            process.kill()
        process.wait(timeout=5)
        # Closing the pipes also wakes a child waiting for an event acknowledgement.
        process.stdin.close()
        self.reader.join(timeout=1)
        process.stdout.close()

    def tick(self):
        with self.lock:
            settings = self.ingress.settings
            enabled = (
                settings.enabled
                and settings.event_transport == "websocket"
                and settings.app_id
                and settings.app_secret
            )
            changed = settings is not self.session
            state = self.state
        now = time.monotonic()
        if changed or not enabled:
            self._stop()
            with self.lock:
                self.session = settings
                self.state, self.last_event = "connecting", ""
                self.retry_at, self.failures = 0, 0
                self.route = self.network_failure = self.avoid = ""
        if not enabled:
            return
        if self.process is not None:
            if (
                self.process.poll() is None
                and self.reader.is_alive()
                and (
                    state == "connected"
                    or now - self.started < (300 if state == "initializing" else 30)
                )
            ):
                return
            self._stop()
            self._schedule_retry(now)
        if now < self.retry_at:
            return
        process = None
        try:
            with self.lock:
                credentials = {
                    "app_id": settings.app_id, "app_secret": settings.app_secret,
                    **self.network.options(),
                }
                if self.avoid:
                    credentials["avoid"] = self.avoid
            process = subprocess.Popen(
                [sys.executable, "-m", "terminal_agent.feishu_ws_worker", str(os.getpid())],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            process.stdin.write(json.dumps(credentials) + "\n")
            process.stdin.flush()
            reader = threading.Thread(target=self._read, args=(process, settings), daemon=True)
            with self.lock:
                self.process, self.reader = process, reader
                # Importing the SDK eagerly loads thousands of API classes on Windows.
                # Concurrent bot imports can take minutes on a cold Windows filesystem.
                # Give that phase its own deadline before timing the network connection.
                self.state, self.started = "initializing", now
            reader.start()
        except OSError:
            if process is not None:
                process.kill()
                process.communicate(timeout=5)
            self._schedule_retry(now)

    def _schedule_retry(self, now):
        with self.lock:
            if self.state != "auth_error":
                self.state = "disconnected"
            self.failures += 1
            limit = 15 if self.network_failure and self.state != "auth_error" else 60
            retry_delay = min(limit, 2 ** min(self.failures, 6))
            self.retry_at = now + retry_delay
            log.warning(
                "Feishu long connection retry bot=%s state=%s attempt=%s delay_seconds=%s",
                getattr(self.ingress.settings, "bot_id", "default"),
                self.state, self.failures, retry_delay,
            )

    def close(self):
        self._stop()
