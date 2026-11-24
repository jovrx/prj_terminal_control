"""Short-lived console directory and title operations, without writing input."""

import ctypes
import json
import re
import sys
from contextlib import contextmanager
from ctypes import wintypes

import psutil

from .console_input_probe import ConsoleApi, discover_console
from .models import RawWindow
from .windows import InputError, WindowsBackend


class DirectoryConsole(ConsoleApi):
    def set_title(self, title):
        operation = self.kernel.SetConsoleTitleW
        operation.argtypes = (wintypes.LPCWSTR,)
        operation.restype = wintypes.BOOL
        if not operation(title):
            raise ctypes.WinError(ctypes.get_last_error())

    def process_ids(self):
        operation = self.kernel.GetConsoleProcessList
        operation.argtypes = (ctypes.POINTER(wintypes.DWORD), wintypes.DWORD)
        operation.restype = wintypes.DWORD
        size = 64
        while size <= 4096:
            values = (wintypes.DWORD * size)()
            count = operation(values, size)
            if not count:
                raise ctypes.WinError(ctypes.get_last_error())
            if count <= size:
                return list(values[:count])
            size = count
        raise InputError("控制台进程过多，无法确认目录。")


@contextmanager
def attached_console(window, backend, api):
    try:
        if not backend.validate(window):
            raise InputError("终端窗口身份已变化。")
        target = discover_console(window, api)
        if (
            not api.attach(target.pid)
            or api.created(target.pid) != target.created
            or api.console_window() != target.hwnd
            or api.owner(target.hwnd) != window.hwnd
            or not backend.validate(window)
        ):
            raise InputError("无法确认目标控制台。")
        yield
    finally:
        api.detach()


def probe(window, backend, api, process=psutil.Process):
    with attached_console(window, backend, api):
        agents, shells = [], []
        for pid in api.process_ids():
            try:
                item = process(pid)
                name = item.name().lower()
                if name in {"codex.exe", "claude.exe", "codex", "claude"}:
                    agents.append(item)
                elif name in {"python.exe", "python", "python3.exe", "python3"}:
                    if "terminal_agent.deepseek" in item.cmdline():
                        agents.append(item)
                elif name in {"node.exe", "node"}:
                    command = " ".join(item.cmdline()).replace("\\", "/").lower()
                    if "@openai/codex/" in command or "@anthropic-ai/claude-code/" in command:
                        agents.append(item)
                elif name in {"pwsh.exe", "powershell.exe", "cmd.exe", "bash.exe"}:
                    shells.append(item)
            except psutil.NoSuchProcess:
                continue
        candidates = agents or shells
        if not candidates:
            raise InputError("未找到可读取目录的 Agent 或 Shell。")
        # Native Agent wrappers share a console: use the innermost Agent process.
        ancestors = {parent.pid for item in candidates for parent in item.parents()}
        candidates = [item for item in candidates if item.pid not in ancestors]
        directories = set()
        for item in candidates:
            if item.name().lower() in {"pwsh.exe", "powershell.exe"}:
                # Set-Location changes PowerShell's provider location, not its OS cwd.
                screen = backend.capture(window)
                lines = screen.text.rstrip().splitlines()
                match = (
                    re.match(r"^PS\s+((?:[A-Za-z]:[\\/]|\\\\).*?)>[^\r\n]*$", lines[-1])
                    if lines
                    else None
                )
                if not screen.readable or screen.tabs != 1 or screen.panes != 1 or not match:
                    raise InputError("无法从当前 PowerShell 提示符确认目录。")
                directories.add(match[1])
            else:
                directories.add(item.cwd())
        if len(directories) != 1 or not backend.validate(window):
            raise InputError("终端目录不唯一或窗口已变化。")
        return directories.pop()


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    request = json.loads(sys.stdin.buffer.read(16384))
    try:
        window = RawWindow(**request["window"])
        backend = WindowsBackend(request["timeout"])
        api = DirectoryConsole()
        if "title" in request:
            with attached_console(window, backend, api):
                api.set_title(request["title"])
            result = {}
        else:
            result = {"directory": probe(window, backend, api)}
        print(json.dumps(result, ensure_ascii=True))
    except Exception:
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
