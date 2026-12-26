"""Local evidence for a single development attempt. Never export repository data to chat."""

import json
from pathlib import Path

from .storage import Conflict


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS version_policies (
            run_id TEXT PRIMARY KEY REFERENCES autonomous_runs ON DELETE CASCADE,
            policy TEXT NOT NULL, minimum_level INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS version_evidence (
            task_id TEXT PRIMARY KEY REFERENCES tasks ON DELETE CASCADE,
            run_id TEXT, step_no INTEGER,
            policy TEXT NOT NULL, minimum_level INTEGER NOT NULL,
            git_json TEXT NOT NULL DEFAULT '{}', checks_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS evidence_run ON version_evidence(run_id,step_no);
    """)


def snapshot(store, task_id):
    rows = store._rows("SELECT * FROM version_evidence WHERE task_id=?", (task_id,))
    return rows[0] if rows else None


def checkout_state(directory, protected=""):
    from .development import git

    if Path(git(directory, "rev-parse", "--show-toplevel")).resolve() != directory:
        raise Conflict("L2 要求项目目录是 Git 工作区根目录。")
    branch = git(directory, "branch", "--show-current")
    if not branch or branch.casefold() in {"main", "master", protected.casefold()}:
        raise Conflict("L2 及以上需使用独立开发分支，不能在主分支或分离头指针上执行。")
    head = git(directory, "rev-parse", "--verify", "HEAD")
    if git(directory, "status", "--porcelain", "--ignore-submodules=none", "-unormal"):
        raise Conflict("L2 要求工作区干净，请核对未提交和未跟踪的文件。")
    return branch, head


def baseline(store, directory, protected, run_id, step_no):
    branch, base = checkout_state(directory, protected)
    start_head = base
    if run_id is not None:
        previous = store._rows(
            "SELECT git_json FROM version_evidence WHERE run_id=? AND step_no=? "
            "ORDER BY rowid LIMIT 1",
            (run_id, step_no),
        )
        if previous:
            # Repairs must be assessed against the full version, not just the last fix.
            original = json.loads(previous[0]["git_json"])
            if original.get("branch") != branch:
                raise Conflict("重试前开发分支已变化，需人工核对。")
            base = original["base"]
    return {"branch": branch, "base": base, "start_head": start_head}


def capture_delta(directory, initial):
    from .development import git

    branch, head = checkout_state(directory)
    base = initial["base"]
    if branch != initial["branch"] or base == head:
        raise Conflict("分支已变化或缺少新提交。")
    git(directory, "merge-base", "--is-ancestor", base, head)
    args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")
    files = git(directory, *args, "--name-only", "-z", base, head, "--", raw=True)
    names = files.rstrip("\0").split("\0") if files else []
    if not names:
        raise Conflict("缺少可验证的文件变更。")
    return {
        **initial,
        "head": head,
        "files": names[:500],
        "file_count": len(names),
        "stat": git(directory, *args, "--shortstat", base, head, "--"),
        "commits": git(directory, "log", "-100", "--format=%H", f"{base}..{head}").splitlines(),
    }


def verify_delta(directory, delta):
    if not all(delta.get(k) for k in ("branch", "base", "head", "files", "commits")):
        raise Conflict("缺少 Git 提交或文件记录。")
    if checkout_state(directory) != (delta["branch"], delta["head"]):
        raise Conflict("Git 验收证据缺失或工作区已变化。")


def valid_checks(checks, policy, count):
    expected = policy.checks()
    return len(checks) == count <= len(expected) and all(
        check.get("level") == expected[n][0]
        and check.get("exit_code") == 0
        and check.get("number") == n + 1
        for n, check in enumerate(checks)
    )
