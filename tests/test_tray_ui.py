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
def test_native_popup_draws_and_dismisses_without_running_a_command(caplog, monkeypatch, theme):
    import uuid
    from types import SimpleNamespace

    import win32api
    import win32gui

    from terminal_agent.tray import TrayStatus
    from terminal_agent.tray_windows import WindowsTray

    controller = SimpleNamespace(snapshot=lambda: TrayStatus("running", True), theme=lambda: theme)
    icon = WindowsTray(controller)
    # Windows only grants foreground activation after user input (absent in this test).
    monkeypatch.setattr(win32gui, "SetForegroundWindow", lambda _: None)
    name = "TrayMenuTest" + uuid.uuid4().hex
    window_class = win32gui.WNDCLASS()
    window_class.hInstance = win32api.GetModuleHandle(None)
    window_class.lpszClassName = name
    window_class.lpfnWndProc = icon.message
    win32gui.RegisterClass(window_class)
    icon.hwnd = win32gui.CreateWindow(name, name, 0, 0, 0, 0, 0, 0, 0, window_class.hInstance, None)
    script = """
import sys, time, win32con, win32gui
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    menu = win32gui.FindWindow("#32768", None)
    if menu:
        time.sleep(0.3)
        win32gui.PostMessage(int(sys.argv[1]), win32con.WM_CANCELMODE, 0, 0)
        break
    time.sleep(0.02)
"""
    worker = subprocess.Popen(
        [sys.executable, "-c", script, str(icon.hwnd)], creationflags=subprocess.CREATE_NO_WINDOW
    )
    try:
        icon.popup()
        worker.wait(timeout=5)
        assert icon.menu_style is None
        assert "Tray message failed" not in caplog.text
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)
        win32gui.DestroyWindow(icon.hwnd)
        win32gui.UnregisterClass(name, window_class.hInstance)
