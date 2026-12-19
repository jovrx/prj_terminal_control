"""Native Windows boundary. No keyboard operations occur on import or during discovery."""

import base64
import ctypes
import json
import logging
import secrets
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import asdict
from enum import IntEnum

from .models import RawWindow, Screen

TERMINAL_NAMES = {"windowsterminal.exe", "windowsterminalpreview.exe"}
INPUT_LOCK = threading.Lock()
WINDOW_TOKEN_PROPERTY = "TerminalAgentManager.WindowLifetime.v1"
log = logging.getLogger(__name__)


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


class ScreenshotFailure(IntEnum):
    PROBE_FAILED = 1
    TARGET_CHANGED = 2
    WINDOW_NOT_VISIBLE = 3
    UNSUPPORTED_SIZE = 4
    RENDER_FAILED = 5
    TIMED_OUT = 6
    INVALID_IMAGE = 7


SCREENSHOT_FAILURE_MESSAGES = {
    ScreenshotFailure.PROBE_FAILED: "截图进程执行失败，请重新打开终端控制台后重试。",
    ScreenshotFailure.TARGET_CHANGED: "目标窗口已变化，请重新选择终端后截图。",
    ScreenshotFailure.WINDOW_NOT_VISIBLE: "目标窗口已最小化或隐藏，请恢复窗口后重新截图。",
    ScreenshotFailure.UNSUPPORTED_SIZE: "窗口大小超出截图支持范围，请调整窗口大小后重试。",
    ScreenshotFailure.RENDER_FAILED: "Windows 未能渲染目标窗口，请将终端调到前台后重试。",
    ScreenshotFailure.TIMED_OUT: "窗口截图超时，请稍后重试。",
    ScreenshotFailure.INVALID_IMAGE: "截图无效或文件过大，请缩小终端窗口后重试。",
}


class ScreenshotProbeError(InputError):
    def __init__(self, failure: ScreenshotFailure):
        super().__init__(SCREENSHOT_FAILURE_MESSAGES[failure])
        self.failure = failure


class CloseUncertain(InputError):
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
    supports_parallel_capture = True

    def __init__(self, uia_timeout=10, paste_settle=0.5):
        self.uia_timeout = uia_timeout
        self.paste_settle = paste_settle

    def launch_terminal(self, directory, marker, command=None, *, dynamic_title=False):
        if sys.platform != "win32":
            raise RuntimeError("Windows is required for the native backend")
        startup = []
        if command is not None and (not command.strip() or any(ord(c) < 32 for c in command)):
            raise ValueError("Agent 启动命令必须是非空单行命令")
        if command is not None or dynamic_title:
            literal_directory = directory.replace("'", "''")
            script = f"Set-Location -LiteralPath '{literal_directory}' -ErrorAction Stop\n"
            if dynamic_title:
                literal_marker = marker.replace("'", "''")
                # The manager sets the real title only after matching this marker to the window.
                script += (
                    f"$launchMarker = '{literal_marker}'\n"
                    "[Console]::Title = $launchMarker\n"
                    "$titleDeadline = [DateTime]::UtcNow.AddSeconds(30)\n"
                    "while ([Console]::Title -eq $launchMarker -and "
                    "[DateTime]::UtcNow -lt $titleDeadline) { Start-Sleep -Milliseconds 100 }\n"
                )
            script += command or ""
            startup = [
                "-EncodedCommand",
                base64.b64encode(script.encode("utf-16-le")).decode("ascii"),
            ]
        subprocess.run(
            [
                "wt.exe",
                "-w",
                "new",
                "new-tab",
                "-d",
                directory.replace(";", r"\;"),  # WT parses argv for ';' even without a shell.
                "--title",
                marker,
                "--useApplicationTitle" if dynamic_title else "--suppressApplicationTitle",
                "powershell.exe",
                "-NoLogo",
                "-NoExit",
                *startup,
            ],
            check=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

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

    def window_gone(self, expected):
        import psutil
        import win32gui
        import win32process

        try:
            if not win32gui.IsWindow(expected.hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(expected.hwnd)
            return (
                pid != expected.pid
                or psutil.Process(pid).create_time() != expected.process_created
                or (0 < read_window_token(expected.hwnd) != expected.window_token)
            )
        except Exception:
            return False

    def close_terminal(self, window):
        with INPUT_LOCK:
            if not self.validate(window):
                raise InputError("关闭目标窗口身份已变化。")
            args = [
                sys.executable,
                "-m",
                "terminal_agent.close_probe",
                str(window.hwnd),
                str(window.pid),
                str(window.process_created),
                str(window.window_token),
                window.process_name,
                str(time.time() + 10),
            ]
            try:
                result = subprocess.run(
                    args,
                    capture_output=True,
                    timeout=10,
                    check=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                metadata = json.loads(result.stdout.splitlines()[-1])
                if metadata.get("requested") is not True:
                    raise CloseUncertain("关闭结果未确认。")
            except subprocess.TimeoutExpired as exc:
                raise CloseUncertain("关闭请求超时，结果未确认。") from exc
            except subprocess.CalledProcessError as exc:
                if b'"attempting":true' in (exc.stdout or b""):
                    raise CloseUncertain("关闭结果未确认。") from exc
                raise InputError("无法安全关闭目标窗口。") from exc
            except (ValueError, IndexError) as exc:
                raise CloseUncertain("关闭结果未确认。") from exc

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
        except subprocess.TimeoutExpired:
            return Screen(
                title=window.title,
                readable=False,
                capture_error=f"UIA capture timed out after {self.uia_timeout:g}s",
                capture_timed_out=True,
            )
        except (subprocess.SubprocessError, ValueError, TypeError):
            return Screen(title=window.title, readable=False, capture_error="UIA probe failed")

    def working_directory(self, window):
        result = self._console_probe(window)
        try:
            return result["directory"]
        except KeyError as exc:
            raise InputError("无法可靠读取此终端的当前目录。") from exc

    def set_terminal_title(self, window, title):
        title = " ".join(title.split())
        if not title or any(ord(character) < 32 or ord(character) == 127 for character in title):
            raise InputError("终端标题包含不支持的字符。")
        self._console_probe(window, title=title)

    def _console_probe(self, window, **options):
        if sys.platform != "win32" or not self.validate(window):
            raise InputError("无法确认终端窗口身份。")
        try:
            request = {"window": asdict(window), "timeout": self.uia_timeout, **options}
            result = subprocess.run(
                [sys.executable, "-m", "terminal_agent.directory_probe"],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.uia_timeout + 5,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=True,
            )
            response = json.loads(result.stdout)
            if not self.validate(window):
                raise InputError("终端窗口身份已变化。")
            return response
        except (subprocess.SubprocessError, ValueError) as exc:
            raise InputError("无法可靠操作此终端的控制台。") from exc

    def screenshot(self, window) -> bytes:
        if not self.validate(window):
            raise ScreenshotProbeError(ScreenshotFailure.TARGET_CHANGED)
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "terminal_agent.screenshot_probe",
                    str(window.hwnd),
                    str(window.pid),
                    str(window.process_created),
                    str(window.window_token),
                    window.process_name,
                ],
                capture_output=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            log.warning(
                "Window screenshot probe failed hwnd=%s exit_code=%s", window.hwnd, exc.returncode
            )
            try:
                failure = ScreenshotFailure(exc.returncode)
            except ValueError:
                failure = ScreenshotFailure.PROBE_FAILED
            raise ScreenshotProbeError(failure) from exc
        except subprocess.TimeoutExpired as exc:
            raise ScreenshotProbeError(ScreenshotFailure.TIMED_OUT) from exc
        if not self.validate(window):
            raise ScreenshotProbeError(ScreenshotFailure.TARGET_CHANGED)
        if not result.stdout.startswith(b"\x89PNG\r\n\x1a\n") or len(result.stdout) > 20_000_000:
            raise ScreenshotProbeError(ScreenshotFailure.INVALID_IMAGE)
        return result.stdout

    def bring_to_front(self, window):
        import win32con
        import win32gui

        with INPUT_LOCK:
            if not self.validate(window):
                raise InputError("foreground target identity changed")
            try:
                # Clear any persistent flag left by an older card before activation.
                win32gui.SetWindowPos(
                    window.hwnd,
                    win32con.HWND_NOTOPMOST,
                    0,
                    0,
                    0,
                    0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
                )
            except Exception as exc:
                raise InputError("无法将终端调到前台。") from exc
            self._activate_window(window)
            self._foreground_guard(window)
            if win32gui.GetWindowLong(window.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST:
                raise InputError("窗口仍处于始终置顶状态，请在电脑上取消置顶后重试。")

    def _foreground_guard(self, window):
        import win32gui

        if not self.validate(window) or win32gui.GetForegroundWindow() != window.hwnd:
            raise InputError("foreground target identity could not be verified")

    def history_screenshot(self, window, *, cursor=None, pages=3):
        from .scrollshot import MAX_BYTES, CaptureResult, HistoryChanged, RestoreError

        if not self.validate(window):
            raise InputError("history screenshot target identity changed")
        args = [
            sys.executable,
            "-m",
            "terminal_agent.scrollshot_probe",
            str(window.hwnd),
            str(window.pid),
            str(window.process_created),
            str(window.window_token),
            window.process_name,
        ]
        if cursor is not None:
            args += ["--cursor", json.dumps(cursor)]
        if pages != 3:
            args += ["--pages", str(pages)]
        with INPUT_LOCK:
            output = b""
            try:
                result = subprocess.run(
                    args,
                    capture_output=True,
                    timeout=30,
                    check=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                output = result.stdout
                _, header, png = output.split(b"\n", 2)
                metadata = json.loads(header)
                if (
                    metadata.get("error") == "history_changed"
                    and metadata.get("restored") is True
                    and self.validate(window)
                ):
                    raise HistoryChanged()
                if (
                    metadata.get("restored") is not True
                    or type(metadata.get("pages")) is not int
                    or not 1 <= metadata["pages"] <= pages
                    or not png.startswith(b"\x89PNG\r\n\x1a\n")
                    or len(png) > MAX_BYTES
                    or not self.validate(window)
                ):
                    raise InputError("invalid history screenshot")
                return CaptureResult(
                    png,
                    metadata["pages"],
                    metadata.get("cursor"),
                    metadata.get("reached_top", False),
                )
            except HistoryChanged:
                raise  # The helper's finally already verified restoration.
            except Exception as exc:
                # A killed/hung helper may never reach its finally. Restore independently.
                output = getattr(exc, "stdout", None) or output
                try:
                    element_id = json.loads(output.split(b"\n", 1)[0])["element_id"]
                    if (
                        not isinstance(element_id, list)
                        or not element_id
                        or not all(type(n) is int for n in element_id)
                    ):
                        raise ValueError("invalid pane identity")
                except (KeyError, TypeError, ValueError):
                    # The helper only scrolls after flushing this identity header.
                    raise InputError("多屏截图尚未开始，无法读取目标终端，请稍后重试。") from exc
                try:
                    if not self.validate(window):
                        raise InputError("window identity changed")
                    restored = subprocess.run(
                        args + ["--restore", "--element-id", json.dumps(element_id)],
                        capture_output=True,
                        timeout=10,
                        check=True,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    if json.loads(restored.stdout).get("restored") is not True:
                        raise InputError("bottom not verified")
                except Exception as restore_exc:
                    raise RestoreError("截图中断且无法确认恢复，请手动回到底部。") from restore_exc
                raise InputError("多屏截图失败，已回到底部，请稍后重试。") from exc

    @staticmethod
    def _attach_thread_input(caller, foreground, attach):
        operation = ctypes.WinDLL("user32", use_last_error=True).AttachThreadInput
        operation.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
        operation.restype = wintypes.BOOL
        return bool(operation(caller, foreground, attach))

    def _activate_window(self, window):
        import win32api
        import win32con
        import win32gui
        import win32process

        if not self.validate(window):
            raise InputError("target identity changed before window activation")
        if win32gui.GetForegroundWindow() == window.hwnd:
            return
        if win32gui.IsIconic(window.hwnd):
            win32gui.ShowWindow(window.hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(window.hwnd)
        except Exception:
            # PyWin32 can raise with error=0; the observed foreground is authoritative.
            pass
        if win32gui.GetForegroundWindow() == window.hwnd:
            self._foreground_guard(window)
            return

        # A background worker has no foreground input queue. Link it briefly for
        # activation only, then detach before reading UIA, clipboard or sending keys.
        foreground = win32gui.GetForegroundWindow()
        caller = win32api.GetCurrentThreadId()
        foreground_thread = (
            win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        )
        linked = False
        if foreground_thread and foreground_thread != caller:
            linked = self._attach_thread_input(caller, foreground_thread, True)
        if linked:
            try:
                if not self.validate(window):
                    raise InputError("target identity changed during window activation")
                try:
                    win32gui.BringWindowToTop(window.hwnd)
                    win32gui.SetForegroundWindow(window.hwnd)
                except Exception:
                    pass
            finally:
                if not self._attach_thread_input(caller, foreground_thread, False):
                    raise InputError("could not detach foreground input queue; input aborted")

        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            if not self.validate(window):
                raise InputError("target identity changed during window activation")
            if win32gui.GetForegroundWindow() == window.hwnd:
                return
            time.sleep(0.02)
        raise InputError(
            "Windows refused foreground activation; task text was not pasted; "
            "activate the target manually and verify both programs use the same privilege level"
        )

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

    def send(self, window, text, guard, *, detector_rules=None):
        if not self.validate(window):
            raise InputError("target identity no longer matches")
        from .console_input_probe import safe_screen, screen_digest, validate_text

        validate_text(text)  # Validate without side effects; never silently alter controls.
        with INPUT_LOCK:
            screen = self.capture(window)
            if not window.visible or not safe_screen(screen) or not guard(screen):
                raise InputError("终端已不适合接收此输入，未发送后台命令。")
            request = {
                "window": asdict(window),
                "text": text,
                "expected_digest": screen_digest(screen),
                "uia_timeout": self.uia_timeout,
                "settle": self.paste_settle,
                "detector_rules": detector_rules or {},
            }
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "terminal_agent.console_input_probe"],
                    input=json.dumps(request, ensure_ascii=True),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=2 * self.uia_timeout + self.paste_settle + 15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise InputError(
                    "后台发送中断，输入可能已写入或提交，请手动检查；不会自动重试。"
                ) from exc
            try:
                if len(result.stdout) > 10000:
                    raise ValueError("oversized response")
                reply = json.loads(result.stdout.splitlines()[-1])
                if not isinstance(reply, dict):
                    raise ValueError("invalid response")
            except (IndexError, TypeError, ValueError) as exc:
                raise InputError("无法确认后台发送结果，请手动检查；不会自动重试。") from exc
            if (
                result.returncode
                or reply.get("ok") is not True
                or reply.get("submitted") is not True
            ):
                reason = reply.get("reason")
                raise InputError(
                    reason[:500]
                    if isinstance(reason, str) and reason
                    else "后台发送未确认，请手动检查；不会自动重试。"
                )
            if not self.validate(window):
                raise InputError("后台输入已尝试提交，但窗口身份已变化；不会自动重试。")

    def send_key(self, window, key, *, expected_agent=None, expected_digest=None):
        from .console_input_probe import safe_screen, screen_digest

        if key not in {"up", "down", "esc", "enter", "ctrl_c"}:
            raise InputError("不支持的终端快捷键。")
        if not self.validate(window):
            raise InputError("target identity no longer matches")
        screen = self.capture(window)
        if not safe_screen(screen):
            raise InputError("终端当前不可接收快捷键。")
        current_digest = screen_digest(screen)
        if expected_digest and current_digest != expected_digest:
            raise InputError("终端画面已变化，请刷新菜单后重试。")
        if key == "enter" and not expected_digest:
            from .detector import Detector

            observation = Detector().detect(screen)
            if (
                observation.agent not in {"codex", "claude", "deepseek"}
                or (expected_agent is not None and observation.agent != expected_agent)
                or observation.confidence < 0.9
            ):
                raise InputError("无法确认当前 Agent 输入区，未发送回车，请刷新状态。")
        request = {
            "window": asdict(window),
            "key": key,
            "expected_digest": current_digest,
            "uia_timeout": self.uia_timeout,
            "settle": self.paste_settle,
        }
        try:
            result = subprocess.run(
                [sys.executable, "-m", "terminal_agent.console_input_probe"],
                input=json.dumps(request, ensure_ascii=True),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=2 * self.uia_timeout + 15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise InputError("后台快捷键发送中断，请手动检查；不会自动重试。") from exc
        try:
            if len(result.stdout) > 10000:
                raise ValueError("oversized response")
            reply = json.loads(result.stdout.splitlines()[-1])
            if not isinstance(reply, dict):
                raise ValueError("invalid response")
        except (IndexError, TypeError, ValueError) as exc:
            raise InputError("无法确认后台快捷键结果，请手动检查；不会自动重试。") from exc
        if result.returncode or reply.get("ok") is not True or reply.get("submitted") is not True:
            reason = reply.get("reason")
            raise InputError(
                reason[:500]
                if isinstance(reason, str) and reason
                else "后台快捷键未确认，请手动检查；不会自动重试。"
            )
        if not self.validate(window):
            raise InputError("后台快捷键已尝试发送，但窗口身份已变化；不会自动重试。")

    def send_foreground(self, window, text, guard):
        """Legacy explicit sender; the default background path never falls back here."""
        # Identity check precedes imports, clipboard access, focus, and all key events.
        if not self.validate(window):
            raise InputError("target identity no longer matches")
        import pythoncom
        import win32clipboard
        import win32con

        with INPUT_LOCK:
            saved_clipboard, sequence = None, None
            initialized = False
            stage = "OLE initialization"
            try:
                pythoncom.OleInitialize()
                initialized = True
                if not window.visible:
                    raise InputError("target window is not visible")
                stage = "window activation"
                self._activate_window(window)
                self._foreground_guard(window)
                # Re-read after focus: a different tab or partial user input must abort.
                stage = "focused terminal verification"
                focused_screen = self.capture(window)
                if not input_screen_safe(focused_screen) or not guard(focused_screen):
                    raise InputError("target is no longer ready for this input")
                self._foreground_guard(window)
                if any(
                    ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000
                    for key in (0x10, 0x11, 0x12, 0x5B, 0x5C)
                ):
                    raise InputError("user modifier keys are held down")
                stage = "clipboard snapshot"
                saved_clipboard = pythoncom.OleGetClipboard()
                stage = "clipboard update"
                win32clipboard.OpenClipboard(window.hwnd)
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
                finally:
                    win32clipboard.CloseClipboard()
                sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
                self._foreground_guard(window)
                stage = "paste"
                self._keys([0x11, 0x10, 0x56])  # WT Ctrl+Shift+V, one Unicode paste.
                time.sleep(self.paste_settle)
                self._foreground_guard(window)
                if sequence != ctypes.windll.user32.GetClipboardSequenceNumber():
                    raise InputError("clipboard changed while pasting; submission aborted")
                # A multiline-paste dialog/search box can live inside the same HWND.
                # Enter must never approve that dialog or go into a different focused control.
                stage = "post-paste terminal verification"
                if not input_screen_safe(self.capture(window)):
                    raise InputError("terminal input focus changed after paste; Enter aborted")
                self._foreground_guard(window)
                stage = "Enter submission"
                self._keys([0x0D])
                self._foreground_guard(window)
            except InputError:
                raise
            except Exception as exc:
                code = getattr(exc, "hresult", None)
                detail = type(exc).__name__ + (f", HRESULT={code}" if code is not None else "")
                raise InputError(
                    f"native input failed at {stage} ({detail}); do not retry blindly"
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
                except Exception as exc:
                    # Cleanup must not mask a guard failure or a confirmed Enter.
                    log.warning("Clipboard restore failed (%s)", type(exc).__name__)
                finally:
                    saved_clipboard = None
                    if initialized:
                        ctypes.windll.ole32.OleUninitialize()
