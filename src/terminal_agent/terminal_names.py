import re
from pathlib import Path


def git_branch(directory):
    """Read the current worktree's HEAD without starting Git on every poll."""
    try:
        path = Path(directory).resolve(strict=True)
        for parent in (path, *path.parents):
            metadata = parent / ".git"
            if metadata.is_dir():
                break
            if metadata.is_file():
                pointer = metadata.read_text(encoding="utf-8").strip()
                if not pointer.startswith("gitdir: "):
                    return None
                metadata = parent / pointer.removeprefix("gitdir: ")
                break
        else:
            return None
        head = (metadata / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError, ValueError):
        return None
    if head.startswith("ref: refs/heads/"):
        return head.removeprefix("ref: refs/heads/") or None
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        return f"detached@{head[:12]}"
    return None
