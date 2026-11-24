"""Locate supported Agent CLIs without executing third-party commands."""

import os
import re
import sys
from pathlib import Path

AGENTS = {"codex": "Codex", "claude": "Claude Code", "deepseek": "DeepSeek Harness"}
EXECUTABLE_NAMES = {"deepseek": "dsh"}


def _quote(value):
    return "'" + value.replace("'", "''") + "'"


def _deepseek_desktop():
    if os.name != "nt":
        return None
    import winreg

    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    app_id = "1bf39983-50d0-5fe0-9ef4-cece76f67c5e"
    for hive, view in (
        (winreg.HKEY_CURRENT_USER, 0),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
    ):
        try:
            with winreg.OpenKey(hive, f"{uninstall}\\{app_id}", 0, winreg.KEY_READ | view) as key:
                location, _ = winreg.QueryValueEx(key, "InstallLocation")
            if isinstance(location, str):
                path = Path(os.path.expandvars(location)) / "resources/runtime/cli/bin/dsh.cmd"
                if path.is_absolute() and path.is_file():
                    return str(path)
        except OSError:
            continue
    return None


def _executable(command):
    match = re.match(r"""^\s*(?:&\s*)?(?:'((?:[^']|'')+)'|"([^"]+)"|([^\s;&|]+))""", command)
    if not match:
        return None
    name = next(value for value in match.groups() if value is not None).replace("''", "'")
    # Never search the project working directory for an unqualified executable.
    path = Path(os.path.expandvars(name)).expanduser()
    if path.is_absolute():
        return str(path) if path.is_file() else None
    if path.parent != Path("."):
        return None
    extensions = ("", ".exe", ".cmd", ".bat", ".ps1") if os.name == "nt" else ("",)
    for entry in os.get_exec_path():
        if not entry or not Path(entry).is_absolute():
            continue
        for extension in extensions:
            candidate = Path(entry) / (name + extension)
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def discover_agents(settings):
    home = Path.home()
    directories = [home / ".local/bin", home / ".cargo/bin", home / "bin"]
    for variable, suffix in (("APPDATA", "npm"), ("LOCALAPPDATA", "Microsoft/WinGet/Links")):
        if root := os.environ.get(variable):
            directories.append(Path(root) / suffix)
    result = []
    for agent, name in AGENTS.items():
        binary = EXECUTABLE_NAMES.get(agent, agent)
        configured = getattr(settings, f"{agent}_command")
        path = Path(os.path.expandvars(configured)).expanduser()
        executable = (
            str(path) if agent == "deepseek" and path.is_absolute() and path.is_file() else None
        ) or _executable(configured)
        command = configured
        if not executable and (agent != "deepseek" or configured == binary):
            executable = _executable(binary)
            if not executable:
                executable = next(
                    (
                        str(path)
                        for directory in directories
                        for extension in (".exe", ".cmd", ".ps1", "")
                        if (path := directory / (binary + extension)).is_file()
                    ),
                    None,
                )
            if not executable and agent == "deepseek":
                executable = _deepseek_desktop()
            if executable:
                suffix = configured[len(binary) :] if configured.startswith(binary + " ") else ""
                command = "& " + _quote(executable) + suffix
        result.append(
            {
                "agent": agent,
                "name": name,
                "installed": executable is not None,
                "executable": executable,
                "command": command,
            }
        )
    return result


def launch_command(settings, agent):
    configured = getattr(settings, f"{agent}_command")
    if agent == "deepseek":
        from .storage import Conflict

        installation = next(item for item in discover_agents(settings) if item["agent"] == agent)
        if not installation["executable"]:
            raise Conflict("未找到 DeepSeek Harness，请在设置中指定 dsh 启动器路径。")
        interpreter = Path(sys.executable)
        if interpreter.name.lower() == "pythonw.exe":
            interpreter = interpreter.with_name("python.exe")
        launcher = _quote(installation["executable"])
        return f"& {_quote(str(interpreter))} -X utf8 -m terminal_agent.deepseek {launcher}"
    # Keep operator-supplied commands intact, including shell aliases and wrappers.
    default = type(settings).model_fields[f"{agent}_command"].default
    if configured in {agent, default}:
        return next(item["command"] for item in discover_agents(settings) if item["agent"] == agent)
    return configured
