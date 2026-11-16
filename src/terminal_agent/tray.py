"""Resident tray lifecycle; existing services are attached, never stopped."""

import argparse
import logging
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import httpx

from .appearance import Appearance
from .config import load_settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TrayStatus:
    state: str
    owned: bool
    detail: str = ""


def make_server(settings):
    import uvicorn

    from .api import create_app

    return uvicorn.Server(
        uvicorn.Config(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            log_config=None,
            access_log=False,
        )
    )


class TrayController:
    def __init__(self, settings, *, client=None, server_factory=make_server):
        self.settings = settings
        host = f"[{settings.host}]" if ":" in settings.host else settings.host
        self.url = f"http://{host}:{settings.port}/"
        # Windows can take more than two seconds to report loopback ECONNREFUSED.
        # Keep a true connection timeout distinct from an absent local service.
        self.client = client or httpx.Client(timeout=httpx.Timeout(2, connect=5), trust_env=False)
        self.server_factory = server_factory
        self.lock = threading.RLock()
        self.operation = threading.Lock()
        self.server = None
        self.thread = None
        self.closing = False
        self._status = TrayStatus("starting", False)
        self._theme = "termlooper"

    def snapshot(self):
        with self.lock:
            return self._status

    def _set(self, state, owned=None, detail=""):
        with self.lock:
            self._status = TrayStatus(state, self._status.owned if owned is None else owned, detail)

    def _probe(self):
        response = self.client.get(
            self.url + "api/status",
            headers={"Authorization": f"Bearer {self.settings.api_token}"},
        )
        response.raise_for_status()
        status = response.json()
        if (
            not isinstance(status, dict)
            or not {"last_tick_at", "last_error", "feishu_connection"} <= status.keys()
        ):
            raise ValueError("unexpected service")
        appearance = Appearance.model_validate(status.get("appearance", {}))
        with self.lock:
            self._theme = appearance.theme
        return status

    def theme(self):
        with self.lock:
            return self._theme

    def connect(self):
        with self.operation:
            if self.closing:
                return
            try:
                self._probe()
            except httpx.ConnectError:
                if self.thread and self.thread.is_alive():
                    return
                self._set("starting", False)
                try:
                    self.server = self.server_factory(self.settings)
                    self.thread = threading.Thread(target=self._serve, name="tray-service")
                    self._set("starting", True)
                    self.thread.start()
                except Exception as exc:
                    log.error("Tray service creation failed (%s)", type(exc).__name__)
                    self._set("error", False, "无法启动服务，请查看日志并重试。")
                return
            except (httpx.HTTPError, ValueError):
                self._set("error", detail="无法验证管理服务，请核对地址、API token 或日志。")
                return
            self._set("running", bool(self.thread and self.thread.is_alive()))

    def _serve(self):
        try:
            self.server.run()
        except BaseException as exc:
            # Uvicorn uses SystemExit on startup/bind failure. It must not kill the tray.
            log.error("Tray service exited (%s)", type(exc).__name__)
        finally:
            if not self.server.started:
                # A failed lifespan entry never reaches create_app's shutdown block.
                app = getattr(getattr(self.server, "config", None), "app", None)
                if app is not None:
                    app.state.notifier.close()
                    app.state.store.close()
            if not self.closing:
                self._set("error", False, "服务已停止或启动失败，请查看日志并重试。")

    def refresh(self):
        with self.operation:
            if self.closing:
                return
            try:
                status = self._probe()
                self._set(
                    "running",
                    bool(self.thread and self.thread.is_alive()),
                    "监控有错误，请打开管理界面查看。" if status["last_error"] else "",
                )
            except (httpx.HTTPError, ValueError):
                starting = self.thread and self.thread.is_alive() and not self.server.started
                self._set(
                    "starting" if starting else "error",
                    detail="等待服务启动。" if starting else "服务连接不可用，可重试连接。",
                )

    def close(self):
        with self.operation:
            self.closing = True
            self._set("stopping")
        if self.thread and self.thread.is_alive():
            # Do not interrupt Uvicorn before startup completes: its lifespan owns resources.
            while self.thread.is_alive() and not self.server.started:
                self.thread.join(0.05)
            self.server.should_exit = True
            self.thread.join()
        self.client.close()
        self._set("stopped", False)


def prepare_settings(config_path):
    config_path = Path(config_path or "config.local.toml").resolve()
    settings = load_settings(config_path)
    if len(settings.api_token) < 32:
        raise ValueError("请在配置或环境变量中设置至少32位的 API token。")
    os.chdir(config_path.parent)
    return settings


def run_tray(config_path=None):
    if sys.platform != "win32":
        raise RuntimeError("托盘模式仅支持 Windows。")
    from .__main__ import configure_logging
    from .tray_windows import WindowsTray, show_error

    try:
        settings = prepare_settings(config_path)
        configure_logging(console=False)
        WindowsTray(TrayController(settings)).run()
    except Exception as exc:
        # No config/exception repr: validation errors can include credentials.
        log.error("Tray startup failed (%s)", type(exc).__name__)
        show_error("托盘启动失败，请检查 config.local.toml、安装依赖和 logs 目录。")


def main():
    parser = argparse.ArgumentParser(description="TermLooper tray")
    parser.add_argument("--config", type=Path)
    run_tray(parser.parse_args().config)


if __name__ == "__main__":
    main()
