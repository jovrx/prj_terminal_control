"""Win32 notification icon and menus; service/network work stays off the UI thread."""

import ctypes
import logging
import os
import threading
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path

from .appearance import resolved_theme, taskbar_theme, tray_palette
from .tray_ui import dpi_aware, show_dialog, status_icon

log = logging.getLogger(__name__)
TRAY_MUTEX = "Local\\TerminalAgentManager.ResidentTray"
WINDOW_CLASS = "TerminalAgentManager.ResidentTrayWindow"
WINDOW_TITLE = "TermLooper Tray"


def show_error(message, *, theme="termlooper"):
    show_dialog(0, "TermLooper", "操作未完成", message, palette=tray_palette(theme))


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
    OPEN, STATUS, RETRY, LOGS, EXIT, TASKS = range(1001, 1007)
    CLICK_TIMER = 2

    def __init__(self, controller, *, browser_open=webbrowser.open, confirm=None):
        import win32gui

        self.controller, self.browser_open = controller, browser_open
        self.confirm = confirm or self._confirm
        self.hwnd, self.icon = 0, None
        self.icon_theme = self.icon_signal = None
        self.quitting = False
        self.network_worker = None
        self.close_worker = None
        self.last_refresh = 0
        self.menu_style = None
        self.menu_popup = None
        self.app = self.panel = self.click_anchor = None
        self.click_pending = self.double_clicked = False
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

    def menu_items(self, state=None):
        state = state or self.controller.snapshot()
        exit_label = (
            "退出程序\t停止管理服务"
            if state.owned
            else "退出托盘\t服务继续运行"
            if state.state == "running"
            else "退出托盘"
        )
        items = [(self.OPEN, "打开控制台"), (self.STATUS, f"服务状态\t{state.label}")]
        if state.state in ("error", "stopped"):
            items.append((self.RETRY, "重新连接或启动服务"))
        return [*items, (self.LOGS, "打开日志文件夹"), (self.EXIT, exit_label)]

    def theme(self):
        return resolved_theme(getattr(self.controller, "theme", lambda: "termlooper")())

    def _background(self, operation):
        def guarded():
            try:
                operation()
            except Exception as exc:
                log.error("Tray action failed (%s)", type(exc).__name__)
                show_error("操作失败，请检查默认浏览器或 logs 目录。", theme=self.theme())

        thread = threading.Thread(target=guarded, daemon=True)
        thread.start()
        return thread

    def _network(self, operation):
        if not self.quitting and not (self.network_worker and self.network_worker.is_alive()):
            self.network_worker = self._background(operation)

    def command(self, command):
        if self.quitting:
            return
        if command in (self.OPEN, self.TASKS):
            url = self.controller.url + ("#tasks" if command == self.TASKS else "")

            def open_browser():
                if self.browser_open(url) is False:
                    raise RuntimeError("browser rejected URL")

            self._background(open_browser)
        elif command == self.LOGS:
            self._background(lambda: os.startfile(str(Path("logs").resolve())))
        elif command == self.RETRY:
            self._network(self.controller.connect)
        elif command == self.STATUS:
            state = self.controller.snapshot()
            show_dialog(
                self.hwnd,
                "TermLooper 状态",
                state.label + (" · 托盘托管" if state.owned else " · 已连接现有服务")
                if state.state == "running"
                else state.label,
                state.detail
                or {
                    "running": "管理服务已连接。打开控制台可查看终端、任务和飞书连接。",
                    "starting": "正在启动或连接本地管理服务，请稍候。",
                    "stopping": "正在关闭管理服务，请稍候。",
                }.get(state.state, "请重试连接，或打开日志文件夹查看详情。"),
                palette=tray_palette(self.theme()),
            )
        elif command == self.EXIT:
            state = self.controller.snapshot()
            if (state.owned or state.state == "starting") and not self.confirm(
                "退出后，管理服务、任务监控和飞书连接将停止。\n终端窗口和进程会继续运行，请稍后检查未完成的任务。"
            ):
                return
            self._cancel_click()
            self.quitting = True
            self.close_worker = self._background(self.controller.close)

    def show_panel(self):
        from .tray_panel import TrayPanel

        if self.panel is None:
            actions = {
                "open": self.OPEN,
                "tasks": self.TASKS,
                "logs": self.LOGS,
                "status": self.STATUS,
                "retry": self.RETRY,
            }
            self.panel = TrayPanel(lambda action: self.command(actions[action]))
        self.panel.present(self.controller.snapshot(), taskbar_theme(), self.click_anchor)
        self._network(self.controller.refresh)

    def _cancel_click(self):
        if self.click_pending:
            self.timer.KillTimer(self.hwnd, self.CLICK_TIMER)
            self.click_pending = False
        if self.panel:
            self.panel.hide()
        if self.menu_popup:
            self.menu_popup.hide()
        self.menu_style = None

    def _confirm(self, message):
        return show_dialog(
            self.hwnd,
            "退出 TermLooper",
            "要退出 TermLooper 吗？",
            message,
            confirm=True,
            palette=tray_palette(self.theme()),
        )

    def show_icon(self, add=False):
        import win32gui

        state = self.controller.snapshot()
        selected_theme = taskbar_theme()
        previous = None
        if (self.icon_theme, self.icon_signal) != (selected_theme, state.signal):
            icon = status_icon(selected_theme, state.signal)
            previous, self.icon = self.icon, icon
            self.icon_theme, self.icon_signal = selected_theme, state.signal
        tooltip = state.tooltip
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        try:
            win32gui.Shell_NotifyIcon(
                win32gui.NIM_ADD if add else win32gui.NIM_MODIFY,
                (self.hwnd, 1, flags, self.tray_message, self.icon, tooltip[:127]),
            )
        finally:
            if previous:
                win32gui.DestroyIcon(previous)

    def popup(self):
        from PySide6.QtGui import QCursor

        from .tray_menu import TrayMenuPopup

        state = self.controller.snapshot()
        if self.menu_popup is None:
            self.menu_popup = TrayMenuPopup(self.command)
        self.menu_style = self.menu_popup
        self.menu_popup.present(
            self.menu_items(state),
            taskbar_theme(),
            state.signal,
            QCursor.pos(),
        )

    def message(self, hwnd, message, wparam, lparam):
        import win32con
        import win32gui

        try:
            if message == win32con.WM_MEASUREITEM and self.menu_style:
                return self.menu_style.measure(lparam)
            if message == win32con.WM_DRAWITEM and self.menu_style:
                return self.menu_style.draw(lparam)
            if message == self.taskbar_created:
                self.show_icon(add=True)
                return 0
            if message == self.tray_message:
                if self.quitting:
                    return 0
                if lparam == win32con.WM_LBUTTONDOWN:
                    self.double_clicked = False
                elif lparam == win32con.WM_LBUTTONDBLCLK:
                    self._cancel_click()
                    self.double_clicked = True
                    self.command(self.OPEN)
                elif lparam == win32con.WM_LBUTTONUP:
                    if self.double_clicked:
                        self.double_clicked = False
                        return 0
                    # Wait for Windows' double-click interval; do not flash the panel first.
                    from PySide6.QtGui import QCursor

                    self.click_anchor = QCursor.pos() if self.app else None
                    self.click_pending = bool(
                        self.timer.SetTimer(
                            hwnd, self.CLICK_TIMER, win32gui.GetDoubleClickTime(), None
                        )
                    )
                    if not self.click_pending:
                        self.show_panel()
                elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                    self._cancel_click()
                    self.popup()
                return 0
            if message == win32con.WM_COMMAND:
                self.command(wparam & 0xFFFF)
                return 0
            if message == win32con.WM_TIMER:
                if wparam == self.CLICK_TIMER:
                    if self.click_pending and not self.quitting:
                        self._cancel_click()
                        self.show_panel()
                    return 0
                if self.quitting and self.controller.snapshot().state == "stopped":
                    win32gui.DestroyWindow(hwnd)
                else:
                    self.show_icon()
                    if self.menu_popup and self.menu_popup.isVisible():
                        self.menu_popup.set_theme(self.icon_theme)
                    if self.panel and self.panel.isVisible():
                        self.panel.refresh(self.controller.snapshot(), self.icon_theme)
                    if time.monotonic() - self.last_refresh >= 3:
                        self.last_refresh = time.monotonic()
                        self._network(self.controller.refresh)
                return 0
            if message == win32con.WM_CLOSE:
                self.command(self.EXIT)
                return 0
            if message == win32con.WM_DESTROY:
                if self.app:
                    self.app.quit()
                else:
                    win32gui.PostQuitMessage(0)
                return 0
        except Exception as exc:
            log.error("Tray message failed (%s)", type(exc).__name__)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def run(self):
        import win32api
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
                with dpi_aware():
                    self.hwnd = win32gui.CreateWindow(
                        WINDOW_CLASS, WINDOW_TITLE, 0, 0, 0, 0, 0, 0, 0, instance, None
                    )
                self.show_icon(add=True)
                if not self.timer.SetTimer(self.hwnd, 1, 1000, None):
                    raise ctypes.WinError(ctypes.get_last_error())
                # Qt dispatches both native HWND messages and Quick events on this thread.
                from PySide6.QtGui import QGuiApplication

                with dpi_aware():
                    self.app = QGuiApplication.instance() or QGuiApplication(["TermLooper"])
                    self.app.setQuitOnLastWindowClosed(False)
                    self._network(self.controller.connect)
                    self.app.exec()
            finally:
                cleanup = [
                    self._cancel_click,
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
