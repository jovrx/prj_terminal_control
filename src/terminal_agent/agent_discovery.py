"""Locate supported Agent CLIs without executing third-party commands."""

import os
import re
from pathlib import Path

AGENTS = {"codex": "Codex", "claude": "Claude Code"}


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
        configured = getattr(settings, f"{agent}_command")
        executable = _executable(configured)
        command = configured
        if not executable:
            executable = _executable(agent)
            if not executable:
                executable = next(
                    (
                        str(path)
                        for directory in directories
                        for extension in (".exe", ".cmd", ".ps1", "")
                        if (path := directory / (agent + extension)).is_file()
                    ),
                    None,
                )
            if executable:
                suffix = configured[len(agent):] if configured.startswith(agent + " ") else ""
                command = "& '" + executable.replace("'", "''") + "'" + suffix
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
    # Keep operator-supplied commands intact, including shell aliases and wrappers.
    default = type(settings).model_fields[f"{agent}_command"].default
    if configured in {agent, default}:
        return next(item["command"] for item in discover_agents(settings) if item["agent"] == agent)
    return configured
