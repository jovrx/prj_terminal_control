"""Win32 notification icon and menus; service/network work stays off the UI thread."""

import ctypes
import logging
import os
import threading
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path

log = logging.getLogger(__name__)
TRAY_MUTEX = "Local\\TerminalAgentManager.ResidentTray"
WINDOW_CLASS = "TerminalAgentManager.ResidentTrayWindow"
WINDOW_TITLE = "Terminal Agent Manager Tray"


def show_error(message):
    import win32con
    import win32gui

    win32gui.MessageBox(0, message, "终端管理", win32con.MB_OK | win32con.MB_ICONERROR)


class TrayInstance:
    def __init__(self, name=TRAY_MUTEX):
        self.name, self.handle = name, None

    def __enter__(self):
        import win32api
        import win32event

        self.handle = win32event.CreateMutex(None, False, self.name)
        if win32api.GetLastError() == 183:
            self.handle.Close()
            self.handle = None
            return False
        return True

    def __exit__(self, *_):
        if self.handle:
            self.handle.Close()
            self.handle = None


class WindowsTray:
    OPEN, STATUS, RETRY, LOGS, EXIT = range(1001, 1006)

    def __init__(self, controller, *, browser_open=webbrowser.open, confirm=None):
        import win32gui

        self.controller, self.browser_open = controller, browser_open
        self.confirm = confirm or self._confirm
        self.hwnd, self.icon = 0, None
        self.quitting = False
        self.network_worker = None
        self.close_worker = None
        self.last_refresh = 0
        self.taskbar_created = win32gui.RegisterWindowMessage("TaskbarCreated")
        self.tray_message = 0x0400 + 20
        self.timer = ctypes.WinDLL("user32", use_last_error=True)
        self.timer.SetTimer.argtypes = (
            wintypes.HWND,
            ctypes.c_size_t,
            wintypes.UINT,
            ctypes.c_void_p,
        )
        self.timer.SetTimer.restype = ctypes.c_size_t
        self.timer.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)

    def menu_items(self):
        state = self.controller.snapshot()
        label = {
            "starting": "正在启动/连接",
            "running": "运行中（托盘托管）" if state.owned else "运行中（连接已有服务）",
            "error": "服务连接异常",
            "stopping": "正在退出，请稍候",
            "stopped": "已停止",
        }[state.state]
        exit_label = (
            "退出程序（停止管理服务）"
            if state.owned
            else "退出托盘（服务继续运行）"
            if state.state == "running"
            else "退出托盘"
        )
        return [
            (self.OPEN, "打开管理界面"),
            (self.STATUS, label),
            (self.RETRY, "重试连接 / 启动服务"),
            (self.LOGS, "打开日志目录"),
            (self.EXIT, exit_label),
        ]

    @staticmethod
    def _background(operation):
        def guarded():
            try:
                operation()
            except Exception as exc:
                log.error("Tray action failed (%s)", type(exc).__name__)
                show_error("操作失败，请检查默认浏览器或 logs 目录。")

        thread = threading.Thread(target=guarded, daemon=True)
        thread.start()
        return thread

    def _network(self, operation):
        if not self.quitting and not (self.network_worker and self.network_worker.is_alive()):
            self.network_worker = self._background(operation)

    def command(self, command):
        if self.quitting:
            return
        if command == self.OPEN:

            def open_browser():
                if self.browser_open(self.controller.url) is False:
                    raise RuntimeError("browser rejected URL")

            self._background(open_browser)
        elif command == self.LOGS:
            self._background(lambda: os.startfile(str(Path("logs").resolve())))
        elif command == self.RETRY:
            self._network(self.controller.connect)
        elif command == self.STATUS:
            import win32con
            import win32gui

            state = self.controller.snapshot()
            win32gui.MessageBox(
                self.hwnd,
                dict(self.menu_items())[self.STATUS] + "\n" + state.detail,
                "终端管理状态",
                win32con.MB_OK | win32con.MB_ICONINFORMATION,
            )
        elif command == self.EXIT:
            state = self.controller.snapshot()
            if (state.owned or state.state == "starting") and not self.confirm(
                "退出将停止此托盘启动的管理服务、任务监控和飞书连接。\n"
                "终端窗口及其中进程继续运行，未完成任务可能需要重新检查。是否退出？"
            ):
                return
            self.quitting = True
            self.close_worker = self._background(self.controller.close)

    def _confirm(self, message):
        import win32con
        import win32gui

        return (
            win32gui.MessageBox(
                self.hwnd,
                message,
                "退出终端管理",
                win32con.MB_YESNO | win32con.MB_ICONQUESTION | win32con.MB_DEFBUTTON2,
            )
            == win32con.IDYES
        )

    def show_icon(self, add=False):
        import win32gui

        tooltip = "终端管理 · " + dict(self.menu_items())[self.STATUS]
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        win32gui.Shell_NotifyIcon(
            win32gui.NIM_ADD if add else win32gui.NIM_MODIFY,
            (self.hwnd, 1, flags, self.tray_message, self.icon, tooltip[:127]),
        )

    def popup(self):
        import win32con
        import win32gui

        menu = win32gui.CreatePopupMenu()
        try:
            for command, label in self.menu_items():
                flags = win32con.MF_STRING | (win32con.MF_GRAYED if self.quitting else 0)
                win32gui.AppendMenu(menu, flags, command, label)
            win32gui.SetForegroundWindow(self.hwnd)
            x, y = win32gui.GetCursorPos()
            selected = win32gui.TrackPopupMenu(
                menu,
                win32con.TPM_LEFTALIGN | win32con.TPM_RIGHTBUTTON | win32con.TPM_RETURNCMD,
                x,
                y,
                0,
                self.hwnd,
                None,
            )
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
            if selected:
                self.command(selected)
        finally:
            win32gui.DestroyMenu(menu)

    def message(self, hwnd, message, wparam, lparam):
        import win32con
        import win32gui

        try:
            if message == self.taskbar_created:
                self.show_icon(add=True)
                return 0
            if message == self.tray_message:
                if lparam == win32con.WM_LBUTTONDBLCLK:
                    self.command(self.OPEN)
                elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                    self.popup()
                return 0
            if message == win32con.WM_COMMAND:
                self.command(wparam & 0xFFFF)
                return 0
            if message == win32con.WM_TIMER:
                if self.quitting and self.controller.snapshot().state == "stopped":
                    win32gui.DestroyWindow(hwnd)
                else:
                    self.show_icon()
                    if time.monotonic() - self.last_refresh >= 3:
                        self.last_refresh = time.monotonic()
                        self._network(self.controller.refresh)
                return 0
            if message == win32con.WM_CLOSE:
                self.command(self.EXIT)
                return 0
            if message == win32con.WM_DESTROY:
                win32gui.PostQuitMessage(0)
                return 0
        except Exception as exc:
            log.error("Tray message failed (%s)", type(exc).__name__)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def run(self):
        import win32api
        import win32con
        import win32gui

        with TrayInstance() as acquired:
            if not acquired:
                try:
                    self.browser_open(self.controller.url)
                finally:
                    self.controller.close()
                return
            instance = win32api.GetModuleHandle(None)
            window_class = win32gui.WNDCLASS()
            window_class.hInstance = instance
            window_class.lpszClassName = WINDOW_CLASS
            window_class.lpfnWndProc = self.message
            win32gui.RegisterClass(window_class)
            try:
                self.hwnd = win32gui.CreateWindow(
                    WINDOW_CLASS, WINDOW_TITLE, 0, 0, 0, 0, 0, 0, 0, instance, None
                )
                self.icon = win32gui.LoadImage(
                    0,
                    str(Path(__file__).parent / "assets/tray.ico"),
                    win32con.IMAGE_ICON,
                    0,
                    0,
                    win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
                )
                self.show_icon(add=True)
                if not self.timer.SetTimer(self.hwnd, 1, 1000, None):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._network(self.controller.connect)
                win32gui.PumpMessages()
            finally:
                cleanup = [
                    self.controller.close,
                    lambda: self.timer.KillTimer(self.hwnd, 1),
                    lambda: win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 1)),
                    lambda: (
                        win32gui.DestroyWindow(self.hwnd) if win32gui.IsWindow(self.hwnd) else None
                    ),
                ]
                if self.icon:
                    cleanup.append(lambda: win32gui.DestroyIcon(self.icon))
                cleanup.append(lambda: win32gui.UnregisterClass(WINDOW_CLASS, instance))
                # Explorer can remove the icon before us. Each release must still run,
                # and a missing notification icon must not replace a startup error.
                for release in cleanup:
                    try:
                        release()
                    except Exception as exc:
                        log.warning("Tray cleanup failed (%s)", type(exc).__name__)
