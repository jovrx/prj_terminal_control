"""One automation controller per interactive Windows session."""

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

MUTEX_NAME = "Local\\TerminalAgentManager.AutomationOwner"


class InstanceLock:
    def __init__(self, database_path: Path):
        self.database_path = database_path
        self.handle = None
        self.file = None

    def __enter__(self):
        if sys.platform == "win32":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
            kernel.CreateMutexW.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            ctypes.set_last_error(0)
            handle = kernel.CreateMutexW(None, False, MUTEX_NAME)
            error = ctypes.get_last_error()
            if not handle:
                raise OSError(error, "could not create automation instance lock")
            if error == 183:  # ERROR_ALREADY_EXISTS; close this duplicate handle.
                kernel.CloseHandle(handle)
                raise RuntimeError("terminal-agent is already running in this Windows session")
            self.handle = handle
        else:
            # Testable on other platforms; the production backend remains Windows only.
            import fcntl

            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            self.file = self.database_path.with_suffix(".lock").open("a")
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                self.file.close()
                raise RuntimeError("terminal-agent is already running") from exc
        return self

    def __exit__(self, *_):
        if self.handle is not None:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel.CloseHandle(self.handle)
            self.handle = None
        if self.file is not None:
            self.file.close()
            self.file = None
