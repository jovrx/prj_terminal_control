"""Native Windows boundary. No keyboard operations occur on import or during discovery."""

import ctypes
import json
import secrets
import subprocess
import sys
import threading
import time
from ctypes import wintypes

from .models import RawWindow, Screen

TERMINAL_NAMES = {"windowsterminal.exe", "windowsterminalpreview.exe"}
INPUT_LOCK = threading.Lock()
WINDOW_TOKEN_PROPERTY = "TerminalAgentManager.WindowLifetime.v1"


def _property_api():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetPropW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    user32.GetPropW.restype = wintypes.HANDLE
    user32.SetPropW.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE)
    user32.SetPropW.restype = wintypes.BOOL
    return user32


def read_window_token(hwnd):
    return int(_property_api().GetPropW(hwnd, WINDOW_TOKEN_PROPERTY) or 0)


def ensure_window_token(hwnd):
    token = read_window_token(hwnd)
    if not token:
        token = secrets.randbits(63) or 1
        if not _property_api().SetPropW(hwnd, WINDOW_TOKEN_PROPERTY, token):
            raise ctypes.WinError(ctypes.get_last_error())
    return token


class InputError(Exception):
    pass


def same_window(expected: RawWindow, actual: RawWindow) -> bool:
    return (
        expected.hwnd == actual.hwnd
        and expected.pid == actual.pid
        and expected.process_created == actual.process_created
        and actual.process_name.lower() in TERMINAL_NAMES
        and expected.process_name.lower() == actual.process_name.lower()
        and expected.window_token == actual.window_token
    )


def input_screen_safe(screen):
    return (
        screen.readable
        and screen.tabs == 1
        and screen.panes == 1
        and screen.focused
        and not screen.blocked
    )


class WindowsBackend:
    def __init__(self, uia_timeout=5, paste_settle=0.5):
        self.uia_timeout = uia_timeout
        self.paste_settle = paste_settle

    @staticmethod
    def _window(hwnd):
        import psutil
        import win32gui
        import win32process

        if not win32gui.IsWindow(hwnd):
            raise InputError("window no longer exists")
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        process = psutil.Process(pid)
        return RawWindow(
            hwnd,
            pid,
            process.name(),
            process.create_time(),
            win32gui.GetWindowText(hwnd),
            bool(win32gui.IsWindowVisible(hwnd)),
            read_window_token(hwnd),
        )

    def enumerate(self) -> list[RawWindow]:
        if sys.platform != "win32":
            raise RuntimeError("Windows is required for the native backend")
        import psutil
        import win32gui

        result = []

        def visit(hwnd, _):
            try:
                window = self._window(hwnd)
                if (
                    window.process_name.lower() in TERMINAL_NAMES
                    and win32gui.GetClassName(hwnd) == "CASCADIA_HOSTING_WINDOW_CLASS"
                ):
                    if not window.window_token:
                        # Window properties survive controller restart and are removed by
                        # Windows when this HWND is destroyed, unlike the WT process PID.
                        ensure_window_token(hwnd)
                        window = self._window(hwnd)
                    result.append(window)
            except (psutil.Error, InputError, OSError):
                pass  # An individual window may close during EnumWindows.
            return True

        win32gui.EnumWindows(visit, None)
        return result

    def validate(self, expected):
        try:
            return expected.window_token > 0 and same_window(expected, self._window(expected.hwnd))
        except Exception:
            return False

    def capture(self, window) -> Screen:
        if not self.validate(window):
            raise InputError("window identity changed")
        # UIA providers can hang; a subprocess bounds the call and releases COM on exit.
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "terminal_agent.uia_probe",
                    str(window.hwnd),
                    str(window.pid),
                    str(window.process_created),
                    str(window.window_token),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.uia_timeout,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=True,
            )
            screen = Screen(**json.loads(result.stdout))
            if not self.validate(window):
                raise InputError("window changed during UIA capture")
            return screen
        except (subprocess.SubprocessError, ValueError, TypeError):
            return Screen(title=window.title, readable=False)

    def _foreground_guard(self, window):
        import win32gui

        if not self.validate(window) or win32gui.GetForegroundWindow() != window.hwnd:
            raise InputError("foreground target identity could not be verified")

    @staticmethod
    def _keys(keys):
        # SendInput reports the number of events actually inserted, unlike keybd_event.
        class Keyboard(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class Mouse(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class Data(ctypes.Union):
            _fields_ = [("ki", Keyboard), ("mi", Mouse)]

        class Input(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("data", Data)]

        events = [Input(type=1, data=Data(ki=Keyboard(wVk=key))) for key in keys]
        events += [
            Input(type=1, data=Data(ki=Keyboard(wVk=key, dwFlags=2))) for key in reversed(keys)
        ]
        array = (Input * len(events))(*events)
        send_input = ctypes.windll.user32.SendInput
        send_input.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)
        send_input.restype = wintypes.UINT
        if send_input(len(array), array, ctypes.sizeof(Input)) != len(array):
            # Best effort key-up after a partial insertion; never retry the text.
            releases = (Input * len(keys))(
                *[
                    Input(type=1, data=Data(ki=Keyboard(wVk=key, dwFlags=2)))
                    for key in reversed(keys)
                ]
            )
            send_input(len(releases), releases, ctypes.sizeof(Input))
            raise InputError("SendInput was rejected or only partially inserted")

    def send(self, window, text, guard):
        # Identity check precedes imports, clipboard access, focus, and all key events.
        if not self.validate(window):
            raise InputError("target identity no longer matches")
        import pythoncom
        import win32clipboard
        import win32con
        import win32gui

        with INPUT_LOCK:
            pythoncom.CoInitialize()
            saved_clipboard, sequence = None, None
            try:
                if not window.visible:
                    raise InputError("target window is not visible")
                win32gui.ShowWindow(window.hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(window.hwnd)
                self._foreground_guard(window)
                # Re-read after focus: a different tab or partial user input must abort.
                focused_screen = self.capture(window)
                if not input_screen_safe(focused_screen) or not guard(focused_screen):
                    raise InputError("target is no longer ready for this input")
                self._foreground_guard(window)
                if any(
                    ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000
                    for key in (0x10, 0x11, 0x12, 0x5B, 0x5C)
                ):
                    raise InputError("user modifier keys are held down")
                saved_clipboard = pythoncom.OleGetClipboard()
                win32clipboard.OpenClipboard(window.hwnd)
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
                finally:
                    win32clipboard.CloseClipboard()
                sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
                self._foreground_guard(window)
                self._keys([0x11, 0x10, 0x56])  # WT Ctrl+Shift+V, one Unicode paste.
                time.sleep(self.paste_settle)
                self._foreground_guard(window)
                if sequence != ctypes.windll.user32.GetClipboardSequenceNumber():
                    raise InputError("clipboard changed while pasting; submission aborted")
                # A multiline-paste dialog/search box can live inside the same HWND.
                # Enter must never approve that dialog or go into a different focused control.
                if not input_screen_safe(self.capture(window)):
                    raise InputError("terminal input focus changed after paste; Enter aborted")
                self._foreground_guard(window)
                self._keys([0x0D])
                self._foreground_guard(window)
            except InputError:
                raise
            except Exception as exc:
                raise InputError(
                    f"native input failed ({type(exc).__name__}); do not retry blindly"
                ) from exc
            finally:
                try:
                    # Do not overwrite something the user copied while we were pasting.
                    if (
                        saved_clipboard is not None
                        and sequence is not None
                        and (sequence == ctypes.windll.user32.GetClipboardSequenceNumber())
                    ):
                        pythoncom.OleSetClipboard(saved_clipboard)
                        pythoncom.OleFlushClipboard()
                finally:
                    pythoncom.CoUninitialize()
