import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from terminal_agent.config import Settings


def controller(handler, factory=None, **settings):
    from terminal_agent.tray import TrayController

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return TrayController(
        Settings(api_token="private-token-" * 4, **settings),
        client=client,
        server_factory=factory or (lambda _: pytest.fail("must not start another service")),
    )


def running(request):
    assert request.url.path == "/api/status"
    assert request.headers["Authorization"].startswith("Bearer private-token")
    return httpx.Response(
        200, json={"last_tick_at": "now", "last_error": "", "feishu_connection": {}}
    )


def test_tray_attaches_existing_authenticated_service_without_owning_or_stopping_it():
    tray = controller(running)
    tray.connect()
    assert tray.snapshot().state == "running" and not tray.snapshot().owned
    assert tray.url == "http://127.0.0.1:8765/" and "private-token" not in repr(tray.snapshot())
    tray.close()
    assert tray.snapshot().state == "stopped"


def test_tray_receives_saved_appearance_from_service_and_updates_on_refresh():
    selected = {"theme": "termlooper"}

    def handler(request):
        response = running(request)
        return httpx.Response(200, json=response.json() | {"appearance": selected.copy()})

    tray = controller(handler)
    tray.connect()
    assert tray.theme() == "termlooper"
    selected["theme"] = "purple"
    tray.refresh()
    assert tray.theme() == "purple"
    tray.close()


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Win32 tray icons")
def test_native_tray_reloads_logo_when_taskbar_theme_changes_and_releases_previous(monkeypatch):
    import winreg
    from contextlib import nullcontext

    import win32gui

    from terminal_agent.tray import TrayStatus
    from terminal_agent.tray_windows import WindowsTray

    app_theme = ["termlooper"]
    taskbar_light = [0]

    def query_value(key, setting):
        assert setting == "SystemUsesLightTheme"
        return taskbar_light[0], winreg.REG_DWORD

    monkeypatch.setattr(winreg, "OpenKey", lambda *_: nullcontext())
    monkeypatch.setattr(winreg, "QueryValueEx", query_value)
    managed = SimpleNamespace(
        snapshot=lambda: TrayStatus("running", False), theme=lambda: app_theme[0]
    )
    icon = WindowsTray(managed)
    notifications = []
    released = []
    destroy = win32gui.DestroyIcon
    monkeypatch.setattr(win32gui, "Shell_NotifyIcon", lambda *args: notifications.append(args))

    def release(handle):
        released.append(handle)
        destroy(handle)

    monkeypatch.setattr(win32gui, "DestroyIcon", release)
    try:
        icon.show_icon(add=True)
        first = icon.icon
        assert icon.icon_theme == "dark"
        app_theme[0] = "purple"
        icon.show_icon()
        assert icon.icon == first and released == []
        taskbar_light[0] = 1
        icon.show_icon()
        assert icon.icon != first and released == [first]
        assert icon.icon_theme == "light"
        assert all("TermLooper" in args[1][-1] for args in notifications)
    finally:
        if icon.icon:
            destroy(icon.icon)


@pytest.mark.parametrize("response", [401, 403, 404, 500, "timeout", "wrong_service"])
def test_tray_refuses_duplicate_service_on_auth_errors_timeouts_or_wrong_server(response):
    def handler(request):
        if response == "timeout":
            raise httpx.ReadTimeout("sensitive detail", request=request)
        if response == "wrong_service":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(response)

    tray = controller(handler)
    tray.connect()
    assert tray.snapshot().state == "error"
    assert "sensitive detail" not in repr(tray.snapshot())
    tray.close()


def test_owned_service_starts_once_retries_safely_and_closes_gracefully():
    stop = threading.Event()
    started = threading.Event()
    created = []

    class Server:
        started = False
        should_exit = False

        def run(self):
            self.started = True
            started.set()
            while not self.should_exit:
                stop.wait(0.01)
            stop.set()

    def factory(settings):
        server = Server()
        created.append(server)
        return server

    def handler(request):
        if not started.is_set():
            raise httpx.ConnectError("connection refused", request=request)
        return running(request)

    tray = controller(handler, factory)
    tray.connect()
    assert started.wait(2)
    tray.connect()
    tray.refresh()
    assert len(created) == 1 and tray.snapshot().owned and tray.snapshot().state == "running"
    tray.close()
    assert created[0].should_exit and stop.is_set() and tray.snapshot().state == "stopped"
    tray.connect()
    assert len(created) == 1, "closing tray must never resurrect service"


def test_occupied_port_retry_and_crashed_service_do_not_claim_success():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    calls = []

    def factory(settings):
        calls.append(1)
        return SimpleNamespace(run=lambda: (_ for _ in ()).throw(SystemExit(1)), started=False)

    tray = controller(handler, factory)
    tray.connect()
    deadline = time.monotonic() + 2
    while tray.snapshot().state == "starting" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert tray.snapshot().state == "error"
    tray.connect()
    assert len(calls) == 2
    tray.close()


def test_tray_paths_and_ipv6_url_do_not_depend_on_shortcut_working_directory(tmp_path, monkeypatch):
    from terminal_agent.tray import prepare_settings

    project = tmp_path / "中文 project"
    project.mkdir()
    config = project / "config.local.toml"
    config.write_text('api_token="' + "t" * 40 + '"\nhost="::1"\nport=8999\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = prepare_settings(config)
    assert Path.cwd() == project
    assert Path(settings.database_path).resolve() == project / "data/terminal-agent.db"
    tray = controller(running, host=settings.host, port=settings.port)
    assert tray.url == "http://[::1]:8999/"
    tray.close()


def test_tray_cli_dispatches_without_starting_console_server(monkeypatch, tmp_path):
    from terminal_agent import __main__, tray

    received = []
    monkeypatch.setattr(tray, "run_tray", lambda config: received.append(config))
    config = tmp_path / "settings.toml"
    monkeypatch.setattr("sys.argv", ["terminal-agent", "tray", "--config", str(config)])
    __main__.main()
    assert received == [config]


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Win32 tray")
def test_native_tray_menu_opens_plain_url_and_external_exit_preserves_service():
    from terminal_agent.tray_windows import WindowsTray

    tray = controller(running)
    tray.connect()
    opened = []
    done = threading.Event()

    def open_browser(url):
        opened.append(url)
        done.set()

    icon = WindowsTray(
        tray,
        browser_open=open_browser,
        confirm=lambda text: pytest.fail("attached service is not stopped"),
    )
    assert "服务继续运行" in dict(icon.menu_items())[icon.EXIT]
    icon.command(icon.OPEN)
    assert done.wait(2) and opened == ["http://127.0.0.1:8765/"]
    icon.command(icon.EXIT)
    deadline = time.monotonic() + 2
    while tray.snapshot().state != "stopped" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert tray.snapshot().state == "stopped"


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Win32 tray")
def test_native_tray_singleton_and_explorer_recreation():
    import uuid

    from terminal_agent.tray_windows import TrayInstance, WindowsTray

    name = "Local\\TerminalAgentManager.TestTray." + uuid.uuid4().hex
    with TrayInstance(name) as first:
        assert first
        with TrayInstance(name) as second:
            assert not second
    with TrayInstance(name) as third:
        assert third
    icon = WindowsTray(controller(running))
    calls = []
    icon.show_icon = lambda add=False: calls.append(add)
    icon.message(0, icon.taskbar_created, 0, 0)
    assert calls == [True]
    icon.controller.close()


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Win32 tray")
def test_owned_exit_is_confirmed_and_shutdown_does_not_block_ui():
    from terminal_agent.tray import TrayStatus
    from terminal_agent.tray_windows import WindowsTray

    release = threading.Event()
    entered = threading.Event()
    state = TrayStatus("running", True)

    def close():
        entered.set()
        release.wait(2)

    managed = SimpleNamespace(snapshot=lambda: state, close=close)
    confirmations = []
    icon = WindowsTray(managed, confirm=lambda text: confirmations.append(text) or False)
    icon.command(icon.EXIT)
    assert not entered.is_set() and not icon.quitting
    icon.confirm = lambda text: confirmations.append(text) or True
    started = time.monotonic()
    icon.command(icon.EXIT)
    assert time.monotonic() - started < 0.2 and entered.wait(1)
    assert icon.quitting and "终端" in confirmations[-1]
    release.set()


def test_owned_real_http_server_closes_lifespan_resources_and_socket(tmp_path):
    import socket
    import sqlite3

    import uvicorn

    from terminal_agent.api import create_app
    from terminal_agent.tray import TrayController

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    settings = Settings(database_path=str(tmp_path / "owned.db"), api_token="x" * 40, port=port)
    apps = []

    def factory(config):
        app = create_app(config, background=False)
        apps.append(app)
        return uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
        )

    tray = TrayController(settings, server_factory=factory)
    try:
        tray.connect()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            tray.refresh()
            if tray.snapshot().state == "running":
                break
            time.sleep(0.02)
        assert tray.snapshot().state == "running" and tray.snapshot().owned
        tray.close()
        assert not tray.thread.is_alive()
        with pytest.raises(sqlite3.ProgrammingError):
            apps[0].state.store.db.execute("SELECT 1")
        with socket.socket() as check:
            assert check.connect_ex(("127.0.0.1", port)) != 0
    finally:
        tray.close()


def test_failed_start_releases_prepared_database_and_http_resources(tmp_path):
    import sqlite3

    from terminal_agent.api import create_app

    apps = []

    def factory(settings):
        settings.database_path = str(tmp_path / "failed.db")
        app = create_app(settings, background=False)
        apps.append(app)
        return SimpleNamespace(
            started=False,
            config=SimpleNamespace(app=app),
            run=lambda: (_ for _ in ()).throw(SystemExit(1)),
        )

    def absent(request):
        raise httpx.ConnectError("refused", request=request)

    tray = controller(absent, factory)
    try:
        tray.connect()
        tray.thread.join(2)
        assert tray.snapshot().state == "error"
        with pytest.raises(sqlite3.ProgrammingError):
            apps[0].state.store.db.execute("SELECT 1")
    finally:
        tray.close()
        for app in apps:
            app.state.notifier.close()
            app.state.store.close()


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Win32 tray cleanup")
def test_native_setup_failure_closes_controller_and_preserves_original_error(monkeypatch):
    import uuid
    from concurrent.futures import ThreadPoolExecutor

    import win32gui

    from terminal_agent import tray_windows
    from terminal_agent.tray import TrayStatus

    closed = []
    managed = SimpleNamespace(
        snapshot=lambda: TrayStatus("starting", False), close=lambda: closed.append(True)
    )
    name = "TrayFailureTest" + uuid.uuid4().hex
    monkeypatch.setattr(tray_windows, "WINDOW_CLASS", name)
    # Exercise native setup even when the user's real resident tray is running.
    instance = tray_windows.TrayInstance
    monkeypatch.setattr(tray_windows, "TrayInstance", lambda: instance("Local\\" + name))
    icon = tray_windows.WindowsTray(managed)
    icon.show_icon = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("simulated icon failure"))

    def check_cleanup():
        with pytest.raises(RuntimeError, match="simulated icon failure"):
            icon.run()
        assert closed == [True]
        assert not win32gui.IsWindow(icon.hwnd)

    # WM_DESTROY posts WM_QUIT. Keep it off the test runner's dialog message queue.
    with ThreadPoolExecutor(max_workers=1) as ui:
        ui.submit(check_cleanup).result()


def test_summary_updates_and_clears_on_disconnect_or_monitor_error():
    from terminal_agent.models import now_iso

    payload = dict(terminals=5, available=3, running=1, attention=0)
    response = {
        "last_tick_at": now_iso(),
        "last_error": "",
        "feishu_connection": {},
        "tray": payload,
    }

    def handle(request):
        assert request.url.params.get("tray") == "true"
        running(request)
        return httpx.Response(200 if response else 503, json=response)

    tray = controller(handle)
    tray.connect()
    assert tray.snapshot().counts.available == 3
    assert tray.snapshot().signal == "busy"
    payload["attention"] = 1
    tray.refresh()
    assert tray.snapshot().signal == "attention"
    response["last_tick_at"] = "2000-01-01T00:00:00Z"
    tray.refresh()
    assert tray.snapshot().counts is None and tray.snapshot().signal == "error"
    response["last_tick_at"] = now_iso()
    response["last_error"] = "private details"
    tray.refresh()
    assert tray.snapshot().counts is None and tray.snapshot().signal == "error"
    assert "private details" not in repr(tray.snapshot())
    response.clear()
    tray.refresh()
    assert tray.snapshot().counts is None and tray.snapshot().state == "error"
    tray.close()
    assert tray.snapshot().signal == "offline"
