"""Run the workspace's Agent to edit conflicted files in the integration worktree."""

import json
import os
import subprocess
import time
from pathlib import Path

import psutil

from .agent_discovery import discover_agents
from .storage import Conflict


class AgentUnavailable(Conflict):
    pass


def repair_with_agent(path, agent, files, guidance, settings, *, guard=None):
    installations = sorted(
        (item for item in discover_agents(settings) if item["agent"] in {"codex", "claude"}),
        key=lambda item: item["agent"] != agent,
    )
    preferred, alternate = installations
    if (
        preferred["agent"] == "codex" and alternate["installed"]
        and not _codex_logged_in(preferred["executable"])
    ):
        installations.reverse()
    errors = []
    for installation in installations:
        if guard is not None and not guard():
            raise Conflict("开发操作已过期或授权已变化。")
        try:
            summary = _repair(path, installation, files, guidance, settings, guard)
            return f"{installation['name']} · {summary}"
        except AgentUnavailable as exc:
            errors.append(str(exc))
    raise Conflict("\n".join(errors))


def _codex_logged_in(executable):
    if not executable:
        return False
    try:
        return subprocess.run(
            _command(executable, ["login", "status"]), capture_output=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _repair(path, installation, files, guidance, settings, guard):
    executable = installation["executable"]
    if not executable:
        raise AgentUnavailable(f"本机未找到 {installation['name']}。")
    if installation["agent"] == "codex":
        args = [
            "-c", 'approval_policy="never"', "exec", "--sandbox", "workspace-write",
            "--color", "never", "-",
        ]
    else:
        args = [
            "--print", "--input-format", "text", "--output-format", "text",
            "--permission-mode", "acceptEdits", "--tools", "Read,Edit,Write,Glob,Grep",
            "--safe-mode",
        ]
    prompt = (
        "你在 TermLooper 为一次合并申请创建的 Git 集成工作区中。"
        "理解目标分支和需求分支的行为，按用户补充要求解决下列文件的合并冲突。"
        "只编辑列出的冲突文件，移除冲突标记，保留两边需要的行为。"
        "已有的手工改动应予保留。不要暂存、提交、切换分支、推送或修改其他文件。"
        "TermLooper 会负责提交和检查。若需要用户做业务决定，保留尚未解决的冲突。\n"
        "Write the final report in English. Start with TERMLOOPER_REPAIRED or "
        "TERMLOOPER_NEEDS_INPUT on its own line, then summarize the changes or list "
        "the decisions needed. Omit credentials and full file contents.\n"
        f"冲突文件：{json.dumps(files, ensure_ascii=False)}\n"
        f"用户补充要求：{guidance or '无'}\n"
    )
    try:
        with subprocess.Popen(
            _command(executable, args), cwd=path, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            deadline = time.monotonic() + settings.development_check_timeout
            while True:
                try:
                    output, _ = process.communicate(prompt, timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    prompt = None
                    if guard is not None and not guard():
                        _stop(process)
                        raise Conflict("开发操作已过期或授权已变化。") from None
                    if time.monotonic() >= deadline:
                        _stop(process)
                        raise AgentUnavailable(f"{installation['name']} 修复超时。") from None
    except OSError as exc:
        raise AgentUnavailable(f"无法启动 {installation['name']}。") from exc
    if process.returncode:
        raise AgentUnavailable(
            f"{installation['name']} 修复未完成（退出码 {process.returncode}）。"
        )
    status, _, report = output.strip().partition("\n")
    report = report.strip()[:1800]
    if status.strip() == "TERMLOOPER_REPAIRED":
        return report or "Resolved the merge conflicts in the integration worktree."
    if status.strip() == "TERMLOOPER_NEEDS_INPUT":
        raise Conflict(report or "The agent needs more information to resolve the merge conflicts.")
    raise Conflict(f"{installation['name']} 未返回修复结果，请补充要求后重试。")


def _command(executable, args):
    path = Path(executable)
    if os.name == "nt" and not path.suffix:
        executable = next((
            str(candidate) for suffix in (".exe", ".cmd", ".ps1")
            if (candidate := path.with_suffix(suffix)).is_file()
        ), executable)
    command = [executable, *args]
    if executable.lower().endswith(".ps1"):
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", *command]
    return command


def _stop(process):
    try:
        children = psutil.Process(process.pid).children(recursive=True)
    except psutil.Error:
        children = []
    for child in reversed(children):
        try:
            child.kill()
        except psutil.Error:
            pass
    process.kill()
    process.communicate()
