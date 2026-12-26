import ctypes
import json
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows tray UI")


@pytest.fixture(autouse=True)
def clear_prior_ui_shutdown():
    import win32con
    import win32gui

    # Earlier lifecycle tests destroy tray windows and post WM_QUIT on this test thread.
    while win32gui.PeekMessage(0, win32con.WM_QUIT, win32con.WM_QUIT, win32con.PM_REMOVE)[0]:
        pass
    yield
    while win32gui.PeekMessage(0, win32con.WM_QUIT, win32con.WM_QUIT, win32con.PM_REMOVE)[0]:
        pass


@pytest.mark.parametrize("accepted", [False, True])
def test_exit_dialog_cancels_by_default_and_returns_explicit_choice(accepted):
    from terminal_agent.tray_ui import show_dialog

    title = "Tray exit dialog test " + str(accepted)
    # A separate process drives the real modal loop without depending on Python's GIL.
    script = """
import json, sys, time, win32con, win32gui
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    hwnd = win32gui.FindWindow("#32770", sys.argv[1])
    if hwnd and win32gui.IsWindowVisible(hwnd):
        time.sleep(0.1)
        observed = [win32gui.GetWindowText(win32gui.GetDlgItem(hwnd, win32con.IDCANCEL)),
                    win32gui.SendMessage(hwnd, win32con.DM_GETDEFID, 0, 0) & 0xFFFF
                    == win32con.IDCANCEL]
        print(json.dumps(observed))
        win32gui.PostMessage(hwnd, win32con.WM_COMMAND if sys.argv[2] == "True"
                            else win32con.WM_CLOSE, win32con.IDOK, 0)
        break
    time.sleep(0.02)
"""
    worker = subprocess.Popen(
        [sys.executable, "-c", script, title, str(accepted)],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        assert show_dialog(0, title, "退出终端管理？", "任务监控将停止。", confirm=True) == accepted
        output, _ = worker.communicate(timeout=5)
        assert json.loads(output) == ["继续运行", True]
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)


def test_dpi_context_restores_the_calling_thread_even_after_failure():
    from terminal_agent.tray_ui import dpi_aware

    user32 = ctypes.WinDLL("user32")
    user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    before = user32.GetThreadDpiAwarenessContext()
    with pytest.raises(RuntimeError):
        with dpi_aware():
            assert (
                user32.GetAwarenessFromDpiAwarenessContext(user32.GetThreadDpiAwarenessContext())
                == 2
            )
            raise RuntimeError("simulate UI failure")
    assert user32.GetThreadDpiAwarenessContext() == before


@pytest.mark.parametrize(
    "theme", ["termlooper", "light", "dark", "blue", "purple", "sand", "system"]
)
def test_rounded_popup_draws_and_dismisses_without_running_a_command(caplog, theme):
    from types import SimpleNamespace

    from PySide6.QtGui import QGuiApplication

    from terminal_agent.tray import TrayStatus
    from terminal_agent.tray_windows import WindowsTray

    app = QGuiApplication.instance() or QGuiApplication([])
    controller = SimpleNamespace(snapshot=lambda: TrayStatus("running", True), theme=lambda: theme)
    icon = WindowsTray(controller)
    try:
        icon.popup()
        app.processEvents()
        assert icon.menu_popup is not None
        assert icon.menu_popup.isVisible()
        assert icon.menu_popup.width() == 304
        assert icon.menu_popup.height() >= 200
        icon.menu_popup.hide()
        app.processEvents()
        assert not icon.menu_popup.isVisible()
        assert "Tray message failed" not in caplog.text
    finally:
        if icon.menu_popup:
            icon.menu_popup.hide()


def test_popup_follows_taskbar_and_resizes_for_retry(monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest

    from terminal_agent import tray_windows
    from terminal_agent.tray import TrayStatus
    from terminal_agent.tray_ui import SIGNAL_COLORS

    app = QGuiApplication.instance() or QGuiApplication([])
    state = TrayStatus("running", False)
    theme = "light"
    monkeypatch.setattr(tray_windows, "taskbar_theme", lambda: theme)
    tray = tray_windows.WindowsTray(SimpleNamespace(snapshot=lambda: state, theme=lambda: "purple"))
    commands = []
    tray.command = commands.append
    tray.popup()
    popup = tray.menu_popup
    try:
        app.processEvents()
        root = popup.rootObject()
        assert root.property("dark") is False
        assert root.property("dot").name() == SIGNAL_COLORS["online"]
        height = popup.height()
        QTest.keyClick(popup, Qt.Key_Escape)
        assert not popup.isVisible() and not commands

        theme = "dark"
        state = TrayStatus("error", False)
        tray.popup()
        app.processEvents()
        assert root.property("dark")
        assert root.property("dot").name() == SIGNAL_COLORS["error"]
        assert popup.height() > height
        assert popup.screen().availableGeometry().contains(popup.geometry())
        center = QPoint(popup.width() // 2, popup.height() // 2)
        QTest.mouseClick(popup, Qt.LeftButton, pos=center)
        assert commands == [tray.RETRY] and not popup.isVisible()

        tray.popup()
        app.processEvents()
        QTest.keyClick(popup, Qt.Key_Down)
        QTest.keyClick(popup, Qt.Key_Down)
        QTest.keyClick(popup, Qt.Key_Return)
        assert commands == [tray.RETRY, tray.STATUS] and not popup.isVisible()
    finally:
        popup.hide()


def test_tray_menu_and_badge_reflect_status(monkeypatch):
    from types import SimpleNamespace

    import win32gui

    from terminal_agent.tray import TrayCounts, TrayStatus
    from terminal_agent.tray_windows import WindowsTray

    state = TrayStatus(
        "running", True, counts=TrayCounts(terminals=6, available=4, running=2, attention=0)
    )
    tray = WindowsTray(SimpleNamespace(snapshot=lambda: state))
    notes = []
    monkeypatch.setattr(win32gui, "Shell_NotifyIcon", lambda _, data: notes.append(data))
    try:
        tray.show_icon(add=True)
        assert "执行中 2" in notes[-1][-1]
        assert tray.RETRY not in dict(tray.menu_items())
        state = TrayStatus("error", True)
        tray.show_icon()
        assert notes[-1][-2] != notes[0][-2]
        assert "执行中" not in notes[-1][-1]
        assert tray.RETRY in dict(tray.menu_items())
    finally:
        if tray.icon:
            win32gui.DestroyIcon(tray.icon)


def test_double_click_cancels_panel_and_consumes_trailing_mouse_up():
    from types import SimpleNamespace

    import win32con

    from terminal_agent.tray_windows import WindowsTray

    actions = []
    tray = WindowsTray(None)
    tray.timer = SimpleNamespace(SetTimer=lambda *_: 1, KillTimer=lambda *_: True)
    tray.show_panel = lambda: actions.append("panel")
    tray.command = actions.append
    for event in (
        win32con.WM_LBUTTONDOWN,
        win32con.WM_LBUTTONUP,
        win32con.WM_LBUTTONDBLCLK,
        win32con.WM_LBUTTONUP,
    ):
        tray.message(0, tray.tray_message, 0, event)
    tray.message(0, win32con.WM_TIMER, tray.CLICK_TIMER, 0)
    assert actions == [tray.OPEN]
    tray.message(0, tray.tray_message, 0, win32con.WM_LBUTTONDOWN)
    tray.message(0, tray.tray_message, 0, win32con.WM_LBUTTONUP)
    tray.message(0, win32con.WM_TIMER, tray.CLICK_TIMER, 0)
    assert actions == [tray.OPEN, "panel"]


def test_panel_renders_live_data_actions_and_escape_in_own_ui_loop():
    # Keep the Qt application and native tray event loop isolated from other UI tests.
    script = """
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from terminal_agent.tray import TrayCounts, TrayStatus
from terminal_agent.tray_panel import TrayPanel
app = QGuiApplication([])
app.setQuitOnLastWindowClosed(False)
commands = []
panel = TrayPanel(commands.append)
counts = TrayCounts(terminals=3, available=1, running=1, attention=1)
state = TrayStatus('running', True, counts=counts)
anchor = app.primaryScreen().availableGeometry().bottomRight()
panel.present(state, 'termlooper', anchor)
QTest.qWait(180)
assert panel.isVisible() and not panel.grabWindow().isNull()
assert panel.screen().availableGeometry().contains(panel.geometry())
QTest.mouseClick(panel, Qt.LeftButton, pos=QPoint(130, 170))
assert commands == ['tasks'] and not panel.isVisible(), commands
panel.present(state, 'light', anchor)
panel.refresh(TrayStatus('error', False), 'light')
QTest.qWait(80)
assert panel.rootObject().property('stateData')['running'] == '—'
QTest.keyClick(panel, Qt.Key_Escape)
assert not panel.isVisible()
for action, point in [('open', (130, 225)), ('logs', (55, 270)), ('status', (275, 270))]:
    panel.present(state, 'termlooper', anchor)
    QTest.qWait(50)
    QTest.mouseClick(panel, Qt.LeftButton, pos=QPoint(*point))
    assert commands[-1] == action and not panel.isVisible(), commands
panel.present(TrayStatus('error', False), 'dark', anchor)
QTest.qWait(50)
QTest.mouseClick(panel, Qt.LeftButton, pos=QPoint(130, 170))
assert commands[-1] == 'retry' and not panel.isVisible()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        timeout=30,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
