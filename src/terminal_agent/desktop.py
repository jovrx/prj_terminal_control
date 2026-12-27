"""Per-user Windows distribution. Only the offline installer switches releases."""

import re
import secrets
import shutil
import stat
import sys
import threading
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, StrictBool

from .agent_discovery import _executable
from .config import load_settings
from .instance import InstanceLock
from .storage import Conflict

REPOSITORY = "jovrx/prj_terminal_control"
_installed: Path | None = None
_update = ""


def active(root):
    key = (root / "current.txt").read_text(encoding="ascii").strip()
    if not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError("Invalid release")
    path = root / "releases" / key
    if not (path / "pythonw.exe").is_file():
        raise ValueError("Missing runtime")
    return path


def _switch(path):
    pending = path.parent.parent / "current.tmp"
    pending.write_text(path.name, encoding="ascii")
    pending.replace(pending.with_name("current.txt"))


def _validate(profile):
    settings = load_settings(profile / "config.local.toml")
    if len(settings.api_token) < 32 or Path(settings.database_path) != Path(
        "data/terminal-agent.db"
    ):
        raise ValueError("Desktop installations require the managed database")


def activate(path):
    root = path.parent.parent
    profile = path / "profile"
    profile.mkdir()
    if (root / "current.txt").exists():
        previous = active(root)
        source = previous / "profile"
        _validate(source)
        # Never follow user-created links out of the profile when cloning data.
        for p in [source, *source.rglob("*")]:
            if (
                p.is_symlink()
                or getattr(p.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("Unsupported link in profile")
        shutil.copytree(source, profile, dirs_exist_ok=True, ignore=shutil.ignore_patterns("logs"))
        (path / "previous.txt").write_text(previous.name, encoding="ascii")
    else:
        (profile / "config.local.toml").write_text(
            f'api_token = "{secrets.token_urlsafe(36)}"\n', encoding="utf-8"
        )
    _validate(profile)
    _switch(path)


def rollback(path):
    root = path.parent.parent
    if active(root) != path:
        raise ValueError("Stale release")
    key = (path / "previous.txt").read_text(encoding="ascii")
    if not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError("Invalid backup")
    previous = path.parent / key
    if not (previous / "pythonw.exe").is_file():
        raise ValueError("Missing runtime")
    _validate(previous / "profile")
    _switch(previous)


def newer(tag, current):
    if not re.fullmatch(r"v?\d{1,6}\.\d{1,6}\.\d{1,6}", tag):
        return False
    return tuple(map(int, tag.removeprefix("v").split("."))) > tuple(map(int, current.split(".")))


def _check(path):
    global _update
    try:
        result = httpx.get(
            f"https://api.github.com/repos/{REPOSITORY}/releases/latest", timeout=5, trust_env=False
        )
        result.raise_for_status()
        tag = result.json()["tag_name"]
        current = (path / "version.txt").read_text(encoding="ascii")
        _update = tag if newer(tag, current) else "current"
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        _update = "unavailable"


def _shortcut(folder, label="TermLooper"):
    from win32com.shell import shell, shellcon

    directory = shell.SHGetFolderPath(0, getattr(shellcon, "CSIDL_" + folder), 0, 0)
    return Path(directory) / (label + ".lnk")


def _links(path):
    import win32com.client

    launcher = path.parent.parent / "TermLooper.exe"
    if not launcher.exists():
        shutil.copyfile(path / launcher.name, launcher)
    shell = win32com.client.Dispatch("WScript.Shell")
    for name, args in [("TermLooper", ""), ("TermLooper 回滚", "rollback")]:
        link = shell.CreateShortcut(str(_shortcut("PROGRAMS", name)))
        link.TargetPath = str(launcher)
        link.Arguments = args
        link.WorkingDirectory = str(launcher.parent)
        link.Save()


class DesktopOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    startup: StrictBool
    updates: StrictBool


def status():
    path = _installed
    result = {"terminal": bool(_executable("wt.exe")), "installed": path is not None}
    if path:
        result.update(
            version=(path / "version.txt").read_text(encoding="ascii"),
            startup=_shortcut("STARTUP").is_file(),
            updates=(path / "profile/check-updates").exists(),
            update=_update,
        )
    return result


def configure(options):
    if not _installed:
        raise Conflict("仅安装版可管理登录启动和更新检查")
    try:
        startup = _shortcut("STARTUP")
        if options.startup:
            shutil.copyfile(_shortcut("PROGRAMS"), startup)
        else:
            startup.unlink(missing_ok=True)
        flag = _installed / "profile/check-updates"
        if options.updates:
            flag.touch()
            if not _update:
                threading.Thread(target=_check, args=(_installed,), daemon=True).start()
        else:
            flag.unlink(missing_ok=True)
        return status()
    except OSError as exc:
        raise Conflict("无法保存桌面设置，请检查开始菜单及数据目录权限") from exc


def main(action):
    global _installed
    import ctypes
    import subprocess

    from .tray import run_tray

    path = Path(sys.executable).parent
    root = path.parent.parent
    dialog = ctypes.windll.user32.MessageBoxW
    if action == "run":
        if active(root) != path:
            raise ValueError("Stale release")
        _installed = path
        if (path / "profile/check-updates").exists():
            threading.Thread(target=_check, args=(path,), daemon=True).start()
        run_tray(path / "profile/config.local.toml")
        return
    with InstanceLock(root / "install"):
        if action == "install":
            _links(path)
            activate(path)
        elif action == "rollback":
            if not (path / "previous.txt").is_file():
                dialog(0, "没有可回滚的版本。", "TermLooper", 0x40)
                return
            if (
                dialog(
                    0,
                    "恢复升级前的程序和数据？当前版本及其数据仍保留在磁盘上。",
                    "TermLooper",
                    0x34,
                )
                != 6
            ):
                return
            rollback(path)
        else:
            raise ValueError("Unknown operation")
        config = active(root) / "profile/config.local.toml"
    dialog(
        0,
        "已切换版本。请从托盘打开控制台，使用以下文件中的 api_token 登录：\n" + str(config),
        "TermLooper",
        0x40,
    )
    subprocess.Popen(["explorer.exe", "/select,", str(config)])
    subprocess.Popen([str(root / "TermLooper.exe")])


if __name__ == "__main__":
    try:
        from terminal_agent import desktop

        desktop.main(sys.argv[1])
    except Exception:
        import ctypes

        ctypes.windll.user32.MessageBoxW(
            0, "操作失败。请退出托盘和后台服务，检查磁盘、配置及备份后重试。", "TermLooper", 0x10
        )
        sys.exit(1)
