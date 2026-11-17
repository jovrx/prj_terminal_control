"""Prepare interactive Superpowers sessions without creating speculative worktrees."""

import json
import os
import subprocess
import tomllib
from pathlib import Path

from .storage import Conflict

SESSION_MARKER = "TermLooper Worktree 并行开发会话"


def _complete_skill(path):
    return path.is_file() and (path.parent.parent / "using-git-worktrees/SKILL.md").is_file()


def _read(path, *, toml=False):
    if not path.exists():
        return {}
    try:
        content = path.read_text(encoding="utf-8-sig")
        value = tomllib.loads(content) if toml else json.loads(content)
        if not isinstance(value, dict):
            raise ValueError("configuration must be an object")
        return value
    except (OSError, ValueError) as exc:
        raise Conflict(f"无法读取 Superpowers 配置：{path.name}，请在本机检查。") from exc


def superpowers_skill(agent, directory, *, home=None):
    home, directory = Path(home or Path.home()), Path(directory)
    if agent == "codex":
        root = Path(os.environ.get("CODEX_HOME") or home / ".codex")
        plugins = dict(_read(root / "config.toml", toml=True).get("plugins", {}))
        plugins.update(_read(directory / ".codex/config.toml", toml=True).get("plugins", {}))
        for name, config in plugins.items():
            if not name.startswith("superpowers@") or config.get("enabled") is not True:
                continue
            marketplace = name.split("@", 1)[1]
            if Path(marketplace).name != marketplace:
                continue
            candidates = list(
                (root / "plugins/cache" / marketplace / "superpowers").glob(
                    "*/skills/using-superpowers/SKILL.md"
                )
            )
            candidates = [p for p in candidates if _complete_skill(p)]
            if candidates:
                return max(candidates, key=lambda p: p.stat().st_mtime_ns).resolve()
        skill_roots = [home / ".agents/skills", root / "skills", directory / ".agents/skills"]
    elif agent == "claude":
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        enabled = {}
        for path in (
            root / "settings.json",
            directory / ".claude/settings.json",
            directory / ".claude/settings.local.json",
        ):
            enabled.update(_read(path).get("enabledPlugins", {}))
        plugins = _read(root / "plugins/installed_plugins.json").get("plugins", {})
        for name, records in plugins.items():
            if not name.startswith("superpowers@") or enabled.get(name) is not True:
                continue
            for record in records:
                if (
                    record.get("scope") in {"project", "local"}
                    and Path(record.get("projectPath", "")).resolve() != directory.resolve()
                ):
                    continue
                skill = Path(record.get("installPath", "")) / "skills/using-superpowers/SKILL.md"
                if _complete_skill(skill):
                    return skill.resolve()
        skill_roots = [root / "skills", directory / ".claude/skills"]
    else:
        raise Conflict("并行开发仅支持 Codex 或 Claude。")
    for root in skill_roots:
        for path in (
            root / "superpowers/using-superpowers/SKILL.md",
            root / "using-superpowers/SKILL.md",
        ):
            if _complete_skill(path):
                return path.resolve()
    raise Conflict(f"未检测到 {agent.title()} 已安装并启用的 Superpowers，请在本机安装后重试。")


def _git(directory, *arguments):
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *arguments],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise Conflict("并行开发需要可用的 Git 仓库和初始提交，请在本机检查项目。") from exc


def repository_root(directory):
    if _git(directory, "rev-parse", "--is-inside-work-tree") != "true":
        raise Conflict("并行开发需要 Git 工作目录。")
    _git(directory, "rev-parse", "--verify", "HEAD")
    first = _git(directory, "worktree", "list", "--porcelain", "-z").split("\0", 1)[0]
    if not first.startswith("worktree "):
        raise Conflict("无法确定 Git 主仓库目录，请在本机检查 worktree 配置。")
    root = Path(first[len("worktree ") :]).resolve()
    if not (root / ".worktrees").resolve().is_relative_to(root):
        raise Conflict("项目的 .worktrees 目录指向仓库外部，请先检查目录链接。")
    return root


def parallel_command(command, directory, agent):
    root = repository_root(directory)
    skill = superpowers_skill(agent, directory)
    prompt = (
        f"{SESSION_MARKER}。用户已选择使用 Superpowers 进行独立任务的 worktree 并行开发。"
        f"启动目录：{directory}；Git 主仓库：{root}。"
        f"先读取并使用 using-superpowers 技能（{skill}），并遵循项目指令。"
        "当前没有开发需求：只检查技能和 Git 环境，简短确认就绪，然后等待用户输入；"
        "此初始化步骤不要修改代码、创建 worktree、安装依赖或启动开发服务。"
        "收到具体需求后按 Superpowers 流程澄清、规划、开发和验证，使用 using-git-worktrees 技能。"
        f"所有新 worktree 必须放在主仓库内的 {root / '.worktrees'} / <任务名>，"
        "禁止使用用户目录、项目外目录或在 worktree 内嵌套创建。"
        "先用 git worktree list 检查当前隔离状态并复用合适的工作区；"
        "创建前用 git check-ignore 检查 .worktrees/，未忽略时先补充主仓库 .gitignore。"
        "根据选定提交创建任务分支，主目录未提交修改不会自动带入；不要自动暂存、丢弃或复制这些修改。"
        "实际代码修改和测试必须在该任务 worktree 内进行，主目录仅用于协调。"
        "每次会话处理一个独立需求；不在未收到需求时自动拆分任务或启动子 Agent。"
        "完成后汇报分支、worktree 路径、改动和验证结果，等待用户决定合并或清理；"
        "不得仅因关闭终端而删除 worktree。若技能无法加载，明确说明并等待，不要声称已经启用。"
    )
    # One literal PowerShell argument; paths and prompts cannot expand $ or execute commands.
    return command + " '" + prompt.replace("'", "''") + "'"
