"""Install only project-local lifecycle callbacks; never touch user settings."""

import json
import os
import re
import secrets
import sys
import tomllib
from pathlib import Path

from .storage import Conflict

EVENTS = ["started", "waiting_approval", "completed", "failed", "resumed", "interrupted"]
NATIVE_EVENTS = ["UserPromptSubmit", "PermissionRequest", "PostToolUse", "Stop", "SessionEnd"]
BEGIN = "# BEGIN terminal-agent project hooks"
END = "# END terminal-agent project hooks"


def read_hook_config(project):
    path = Path(project["directory"]) / ".terminal-agent" / "hooks.json"
    result = {
        "enabled": False,
        "config_path": str(path),
        "fallback": "keyword",
        "auto_registration": False,
    }
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data.get("project_id") == project["project_id"] and data.get("enabled") is True:
            grace = data.get("fallback_seconds", 15)
            events = data.get("events", EVENTS)
            if not isinstance(events, list) or any(e not in EVENTS for e in events):
                raise ValueError("invalid events")
            result.update(
                enabled=True,
                fallback_seconds=max(5, min(120, float(grace))),
                events=events,
                auto_registration=(
                    data.get("auto_registration") is True
                    and (path.parent / "registration.token").is_file()
                ),
            )
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return result


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def install_hooks(project, settings):
    root = Path(project["directory"]).resolve(strict=True)
    local = root / ".terminal-agent"
    claude_path = root / ".claude" / "settings.local.json"
    codex_path = root / ".codex" / "config.toml"
    # A junction/symlink must not turn a local install into a user/global install.
    targets = [
        claude_path,
        codex_path,
        local / "hooks.json",
        local / ".gitignore",
        local / "hooks/report.py",
        local / "hooks/agent-event.ps1",
        local / "registration.token",
    ]
    if root == Path.home().resolve() or any(not p.resolve().is_relative_to(root) for p in targets):
        raise Conflict("Hook 配置路径必须位于项目内，不能指向用户全局配置或项目外目录。")
    # Validate every input and every generated config before writing any file.
    try:
        claude = (
            json.loads(claude_path.read_text(encoding="utf-8-sig"))
            if (claude_path.exists())
            else {}
        )
        codex = codex_path.read_text(encoding="utf-8-sig") if codex_path.exists() else ""
        tomllib.loads(codex)
        hooks = claude.setdefault("hooks", {})
        reporter = (local / "hooks" / "agent-event.ps1").as_posix()
        for agent in ("claude",):
            command = (
                "powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass "
                f'-File "{reporter}" -Agent {agent}'
            )
            for event in NATIVE_EVENTS + ["StopFailure"]:
                handler = {"type": "command", "command": command, "timeout": 5}
                if agent == "claude":
                    groups = hooks.setdefault(event, [])
                    # Keep all unrelated hooks, including members of a shared group.
                    groups[:] = [
                        dict(
                            g,
                            hooks=[
                                h
                                for h in g["hooks"]
                                if (
                                    "terminal-agent project reporter" != h.get("statusMessage")
                                    and reporter not in h.get("command", "")
                                )
                            ],
                        )
                        for g in groups
                    ]
                    groups[:] = [g for g in groups if g["hooks"]]
                    groups.append({"hooks": [handler]})
        codex = (
            re.sub(
                re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", "", codex, flags=re.S
            ).rstrip()
            + "\n"
        )
        features = re.search(r"(?m)^[ \t]*\[[ \t]*features[ \t]*\][ \t]*(?:#[^\r\n]*)?$", codex)
        if features:
            end = re.search(r"(?m)^[ \t]*\[", codex[features.end() :])
            stop = features.end() + end.start() if end else len(codex)
            section = codex[features.end() : stop]
            if re.search(r"(?m)^\s*hooks\s*=", section):
                section = re.sub(r"(?m)^(\s*hooks\s*=).*?$", r"\1 true", section)
            else:
                section = "\nhooks = true\n" + section
            codex = codex[: features.end()] + section + codex[stop:]
        else:
            codex += "\n[features]\nhooks = true\n"
        command = (
            "powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            f'-File "{reporter}" -Agent codex'
        )
        block = [BEGIN]
        for event in NATIVE_EVENTS + ["Interrupt"]:
            block.extend(
                [
                    f"[[hooks.{event}]]",
                    f"[[hooks.{event}.hooks]]",
                    'type = "command"',
                    f"command = {json.dumps(command)}",
                    "timeout = 5",
                ]
            )
        block.append(END)
        codex = codex.rstrip() + "\n\n" + "\n".join(block) + "\n"
        tomllib.loads(codex)
        config = {
            "enabled": True,
            "auto_registration": True,
            "project_id": project["project_id"],
            "events": EVENTS,
            "fallback_seconds": 15,
            "endpoint": f"http://127.0.0.1:{settings.port}/api/agent-hooks/events",
        }
        config_path = local / "hooks.json"
        if config_path.exists():
            old = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if old.get("project_id") != project["project_id"]:
                raise ValueError("different project")
            config.update({k: old[k] for k in ("events", "fallback_seconds") if k in old})
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise Conflict("项目 Hook 配置无效或与现有配置冲突，原文件未修改。") from exc
    interpreter = Path(sys.executable)
    if interpreter.name.lower() == "pythonw.exe":
        interpreter = interpreter.with_name("python.exe")
    python = interpreter.as_posix().replace("'", "''")
    script = (local / "hooks" / "report.py").as_posix().replace("'", "''")
    directory = root.as_posix().replace("'", "''")
    ps = (
        "param([ValidateSet('codex','claude')][string]$Agent)\n"
        "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        "$payload = [Console]::In.ReadToEnd()\n"
        f"$payload | & '{python}' '{script}' --project '{directory}' --agent $Agent\n"
        "exit 0\n"
    )
    from . import hook_reporter

    atomic_write(
        local / "hooks" / "report.py", Path(hook_reporter.__file__).read_text(encoding="utf-8")
    )
    # Windows PowerShell 5 reads scripts without a BOM as ANSI, corrupting CJK paths.
    atomic_write(local / "hooks" / "agent-event.ps1", "\ufeff" + ps)
    ignore = local / ".gitignore"
    patterns = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    for pattern in ("bindings/", "runs/", "registration.token", "*.tmp"):
        if pattern not in patterns.splitlines():
            patterns = patterns.rstrip() + "\n" + pattern + "\n"
    atomic_write(ignore, patterns.lstrip("\n"))
    registration = local / "registration.token"
    if not registration.exists():
        atomic_write(registration, secrets.token_urlsafe(32))
    atomic_write(claude_path, json.dumps(claude, ensure_ascii=False, indent=2) + "\n")
    atomic_write(codex_path, codex)
    atomic_write(config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return read_hook_config(project)


def session_command(command, credential_path):
    path = str(credential_path).replace("'", "''")
    return (
        f"$env:TERMINAL_AGENT_HOOK_TOKEN = "
        f"(Get-Content -Raw -LiteralPath '{path}').Trim(); {command}"
    )
