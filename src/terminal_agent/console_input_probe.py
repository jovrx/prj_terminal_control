"""Write to one verified console input queue without activating any window."""

import ctypes
import hashlib
import json
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass

import psutil

from .deepseek import INPUT_PREFIX, terminal_input
from .detector import Detector
from .models import Agent, RawWindow, ScreenState
from .windows import InputError, WindowsBackend


@dataclass(frozen=True)
class KeyInput:
    char: int
    vk: int = 0
    control: int = 0
    down: bool = True


@dataclass(frozen=True)
class ConsoleTarget:
    pid: int
    created: float
    hwnd: int


KEY_CODES = {"up": 0x26, "down": 0x28, "esc": 0x1B, "enter": 0x0D, "ctrl_c": 0x43}


def key_records(key):
    try:
        vk = KEY_CODES[key]
    except (KeyError, TypeError) as exc:
        raise InputError("不支持的终端快捷键。") from exc
    char = 3 if key == "ctrl_c" else 13 if key == "enter" else 0
    control = 0x8 if key == "ctrl_c" else 0  # LEFT_CTRL_PRESSED
    return [KeyInput(char, vk, control), KeyInput(char, vk, control, down=False)]


def validate_text(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 32000:
        raise InputError("后台输入必须是非空文本，且不能超过32000字。")
    if any((ord(char) < 32 and char not in "\r\n\t") or ord(char) == 127 for char in text):
        raise InputError("后台输入包含不支持的控制字符。")


def input_records(text, *, vt_input=False):
    validate_text(text)
    if "\t" in text and not vt_input:
        raise InputError("此终端的后台输入暂不支持制表符，请将 Tab 改为空格后重试。")
    if vt_input and any(ord(char) > 0xFFFF for char in text):
        # Conhost's raw ReadFile path can return lone surrogate replacements even
        # when WriteConsoleInputW accepts the entire pair. Never send altered text.
        raise InputError("此终端的后台输入暂不支持部分表情字符，请删除后重试；未写入内容。")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if vt_input:
        text = "\x1b[200~" + text + "\x1b[201~"  # Claude/VT readers receive one paste.
    result = []
    for char in text:
        if char == "\n" and not vt_input:
            result.append(KeyInput(13, 13, 16))  # Shift+Enter inserts an Agent line break.
            continue
        encoded = char.encode("utf-16-le")
        # Only key-down records: interleaving surrogate key-ups loses emoji in
        # crossterm's Windows decoder. These queue records do not hold physical keys.
        result.extend(
            KeyInput(int.from_bytes(encoded[index : index + 2], "little"))
            for index in range(0, len(encoded), 2)
        )
    return result


def discover_console(window, api):
    matches = {}
    try:
        for pid, created in api.candidates(window.pid):
            try:
                if not api.attach(pid) or api.created(pid) != created:
                    continue
                hwnd = api.console_window()
                if hwnd and api.owner(hwnd) == window.hwnd:
                    matches.setdefault(hwnd, ConsoleTarget(pid, created, hwnd))
            except (OSError, psutil.Error):
                continue  # A child may exit during discovery; never guess by title.
            finally:
                api.detach()
    finally:
        api.detach()
    if len(matches) != 1:
        raise InputError("无法唯一确定此窗口的控制台，未发送输入；请检查权限和标签/窗格。")
    return next(iter(matches.values()))


def safe_screen(screen):
    return screen.readable and screen.tabs == 1 and screen.panes == 1 and not screen.blocked


def screen_digest(screen):
    # A selection or unavailable caret can make the same visible Codex text
    # unsafe. Preserve the parent's cursor evidence while ignoring focus changes.
    signature = json.dumps(
        {"text": screen.text, "cursor_offset": screen.cursor_offset}, sort_keys=True
    )
    return hashlib.sha256(signature.encode()).hexdigest()


def inject(
    window,
    text,
    expected_digest,
    settle,
    backend,
    api,
    *,
    sleep=time.sleep,
    emit=None,
    detector_rules=None,
):
    validate_text(text)
    handle = None
    try:
        if not backend.validate(window):
            raise InputError("后台输入目标窗口身份已变化，未发送输入。")
        target = discover_console(window, api)
        if not api.attach(target.pid):
            raise InputError("无法连接目标控制台，未发送输入。")

        def same_target():
            try:
                return (
                    backend.validate(window)
                    and api.created(target.pid) == target.created
                    and api.console_window() == target.hwnd
                    and api.owner(target.hwnd) == window.hwnd
                )
            except (OSError, psutil.Error):
                return False

        if not same_target():
            raise InputError("后台输入目标控制台身份已变化，未发送输入。")
        handle = api.open_input()
        mode = api.input_mode(handle)
        screen = backend.capture(window)
        if (
            not safe_screen(screen)
            or screen_digest(screen) != expected_digest
            or not same_target()
            or api.input_mode(handle) != mode
        ):
            raise InputError("终端状态或输入内容已变化，未发送后台输入。")
        detector = Detector(detector_rules)
        observation = detector.detect(screen)
        if observation.agent == Agent.DEEPSEEK and (
            text.startswith(INPUT_PREFIX) or any(char in text for char in "\r\n\t")
        ):
            text = terminal_input(text)
        events = input_records(text, vt_input=bool(mode & 0x200))
        draft = detector.draft(screen, include_placeholder=True)
        if not draft and observation.state != ScreenState.READY:
            raise InputError("无法核验当前输入框，未清除或写入内容。")
        if draft:
            agent, value = draft
            # Bounded deletion on both sides works with a caret at any position,
            # including wrapped/multiline input, without relying on CLI Ctrl+A/U bindings.
            clear = []
            for vk, char in ((8, 8), (0x2E, 0)):
                for _ in value:
                    clear.extend((KeyInput(char, vk), KeyInput(char, vk, down=False)))
            if emit:
                emit({"phase": "clear_attempt"})
            if api.write(handle, clear) != len(clear):
                raise InputError("输入框仅部分清除，未写入新内容，请手动检查；不会自动重试。")
            sleep(settle)
            cleared = backend.capture(window)
            observation = detector.detect(cleared)
            if (
                not safe_screen(cleared)
                or cleared.cursor_offset is None
                or observation.agent != agent
                or observation.state != ScreenState.READY
                or observation.confidence < 0.9
                or not same_target()
                or api.input_mode(handle) != mode
            ):
                raise InputError("无法确认输入框已清空，未写入新内容或回车，请手动检查。")
            screen = cleared
        if emit:
            emit({"phase": "text_attempt"})
        if api.write(handle, events) != len(events):
            raise InputError("后台输入只写入了部分内容，未提交回车，请手动检查；不会自动重试。")
        sleep(settle)
        after = backend.capture(window)
        if (
            not safe_screen(after)
            or (screen.cursor_offset is not None and after.cursor_offset is None)
            or not same_target()
            or api.input_mode(handle) != mode
        ):
            raise InputError("输入后终端状态已变化，未提交回车，请手动检查；不会自动重试。")
        if emit:
            emit({"phase": "enter_attempt"})
        enter = [KeyInput(13, 13), KeyInput(13, 13, down=False)]
        if api.write(handle, enter) != len(enter):
            raise InputError("无法确认后台回车是否提交，请手动检查；不会自动重试。")
    finally:
        try:
            if handle is not None:
                api.close(handle)
        finally:
            api.detach()


def inject_key(window, key, expected_digest, backend, api, *, sleep=time.sleep):
    events = key_records(key)
    handle = None
    try:
        if not backend.validate(window):
            raise InputError("后台按键目标窗口身份已变化，未发送按键。")
        target = discover_console(window, api)
        if not api.attach(target.pid):
            raise InputError("无法连接目标控制台，未发送按键。")

        def same_target():
            try:
                return (
                    backend.validate(window)
                    and api.created(target.pid) == target.created
                    and api.console_window() == target.hwnd
                    and api.owner(target.hwnd) == window.hwnd
                )
            except (OSError, psutil.Error):
                return False

        if not same_target():
            raise InputError("后台按键目标控制台身份已变化，未发送按键。")
        handle = api.open_input()
        mode = api.input_mode(handle)
        screen = backend.capture(window)
        if (
            not safe_screen(screen)
            or screen_digest(screen) != expected_digest
            or not same_target()
            or api.input_mode(handle) != mode
        ):
            raise InputError("终端状态或输入内容已变化，未发送按键。")
        if api.write(handle, events) != len(events):
            raise InputError("后台按键只写入了部分内容，请手动检查；不会自动重试。")
        sleep(0)
        after = backend.capture(window)
        if not safe_screen(after) or not same_target() or api.input_mode(handle) != mode:
            raise InputError("按键后终端状态已变化，请手动检查；不会自动重试。")
    finally:
        try:
            if handle is not None:
                api.close(handle)
        finally:
            api.detach()


class ConsoleApi:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel.GetConsoleWindow.restype = wintypes.HWND
        self.kernel.AttachConsole.argtypes = (wintypes.DWORD,)
        self.kernel.CreateFileW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        self.kernel.CreateFileW.restype = wintypes.HANDLE
        self.kernel.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.user.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
        self.user.GetWindow.restype = wintypes.HWND

    def candidates(self, pid):
        return [(child.pid, child.create_time()) for child in psutil.Process(pid).children()]

    def created(self, pid):
        return psutil.Process(pid).create_time()

    def detach(self):
        self.kernel.FreeConsole()

    def attach(self, pid):
        self.detach()
        return bool(self.kernel.AttachConsole(pid))

    def console_window(self):
        return self.kernel.GetConsoleWindow()

    def owner(self, hwnd):
        return self.user.GetWindow(hwnd, 4)  # GW_OWNER links a ConPTY console to its WT HWND.

    def open_input(self):
        handle = self.kernel.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def input_mode(self, handle):
        mode = wintypes.DWORD()
        if not self.kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            raise ctypes.WinError(ctypes.get_last_error())
        return mode.value

    def write(self, handle, events):
        class Character(ctypes.Union):
            _fields_ = [("unicode", wintypes.WCHAR), ("ascii", ctypes.c_char)]

        class Key(ctypes.Structure):
            _fields_ = [
                ("down", wintypes.BOOL),
                ("repeat", wintypes.WORD),
                ("vk", wintypes.WORD),
                ("scan", wintypes.WORD),
                ("char", Character),
                ("control", wintypes.DWORD),
            ]

        class Data(ctypes.Union):
            _fields_ = [("key", Key), ("padding", ctypes.c_byte * 16)]

        class Record(ctypes.Structure):
            _fields_ = [("type", wintypes.WORD), ("data", Data)]

        records = (Record * len(events))()
        for record, event in zip(records, events, strict=True):
            record.type = 1  # KEY_EVENT
            record.data.key = Key(
                event.down, 1, event.vk, 0, Character(chr(event.char)), event.control
            )
        write = self.kernel.WriteConsoleInputW
        write.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(Record),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        written = wintypes.DWORD()
        if not write(handle, records, len(records), ctypes.byref(written)):
            raise ctypes.WinError(ctypes.get_last_error())
        return written.value

    def close(self, handle):
        self.kernel.CloseHandle(handle)


def main():
    sys.stdout.reconfigure(encoding="utf-8")

    def emit(value):
        print(json.dumps(value, ensure_ascii=True), flush=True)

    try:
        raw = sys.stdin.buffer.read(1_000_001)
        if len(raw) > 1_000_000:
            raise InputError("后台输入请求过大。")
        request = json.loads(raw)
        window = RawWindow(**request["window"])
        backend = WindowsBackend(request["uia_timeout"], request["settle"])
        if "key" in request:
            inject_key(
                window,
                request["key"],
                request["expected_digest"],
                backend,
                ConsoleApi(),
            )
        else:
            inject(
                window,
                request["text"],
                request["expected_digest"],
                request["settle"],
                backend,
                ConsoleApi(),
                emit=emit,
                detector_rules=request.get("detector_rules"),
            )
        emit({"ok": True, "submitted": True})
    except InputError as exc:
        emit({"ok": False, "reason": str(exc)})
        raise SystemExit(1) from None
    except Exception as exc:
        emit({"ok": False, "reason": f"后台输入失败（{type(exc).__name__}），请检查终端。"})
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
