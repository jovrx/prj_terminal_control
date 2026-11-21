"""Preview and remove Git resources recorded by the parallel development workflow."""

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from .development import git, repository_lock
from .parallel_development import repository_root
from .storage import Conflict

RETENTION = timedelta(days=7)


def _refs(root, *options):
    return dict(
        line.split(" ", 1)
        for line in git(
            root, "for-each-ref", *options, "--format=%(refname) %(objectname)", "refs/heads/"
        ).splitlines()
    )


def _worktrees(root):
    result = {}
    for block in git(root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = {}
        for field in block.split("\0"):
            key, _, value = field.partition(" ")
            if key:
                fields[key] = value
        if "worktree" in fields:
            result[Path(fields["worktree"])] = fields
    return result


def _in_use(store):
    directories = [p["directory"] for p in store.list_projects()]
    directories.extend(
        row["directory"]
        for row in store._rows(
            "SELECT l.directory FROM terminal_launches l "
            "LEFT JOIN terminals t ON t.terminal_id=l.terminal_id "
            "WHERE t.present=1 OR l.status IN ('pending', 'unassociated') "
            "OR EXISTS (SELECT 1 FROM tasks WHERE terminal_id=t.terminal_id AND reserved=1)"
        )
    )
    directories.extend(
        process.info["cwd"] for process in psutil.process_iter(["cwd"]) if process.info["cwd"]
    )
    paths = set()
    for directory in set(directories):
        path = Path(directory)
        try:
            path = path.resolve()
        except OSError:
            pass
        paths.add(path)
    return paths


def _managed(store, project, root, heads):
    workspaces = store._rows(
        "SELECT w.*,t.present,t.closed_at FROM development_workspaces w "
        "LEFT JOIN terminal_launches l ON l.request_id=w.launch_id "
        "LEFT JOIN terminals t ON t.terminal_id=l.terminal_id WHERE w.project_id=?",
        (project["project_id"],),
    )
    merges = store._rows(
        "SELECT m.* FROM development_merges m "
        "JOIN development_workspaces w ON w.workspace_id=m.workspace_id WHERE w.project_id=?",
        (project["project_id"],),
    )
    unfinished = {m["branch"] for m in merges if m["status"] != "merged"}
    active = {
        row["workspace_id"]
        for row in store._rows(
            "SELECT workspace_id FROM development_operations WHERE status IN ('queued','running')"
        )
    }
    cutoff = datetime.now().astimezone() - RETENTION
    for w in workspaces:
        if Path(w["root"]) != root:
            continue
        name = "dev-" + hashlib.sha256(w["launch_id"].encode()).hexdigest()[:16]
        path = root / ".worktrees" / name
        prefix = f"refs/heads/parallel/{name}-"
        current = f"parallel/{name}-{w['generation']}"
        if Path(w["path"]) != path or w["branch"] != current:
            continue
        for ref in heads:
            version = ref.removeprefix(prefix)
            if not ref.startswith(prefix) or not version.isascii() or not version.isdecimal():
                continue
            generation = int(version)
            if not 1 <= generation <= w["generation"] or str(generation) != version:
                continue
            branch = ref.removeprefix("refs/heads/")
            reason = "需求仍有待处理的合并申请或操作" if (
                branch in unfinished or w["workspace_id"] in active or w["next_branch"]
            ) else None
            if branch == current:
                if w["present"]:
                    reason = "开发终端仍打开"
                elif not w["closed_at"]:
                    reason = "尚无终端关闭记录"
                elif datetime.fromisoformat(w["closed_at"]) > cutoff:
                    reason = "终端关闭未满 7 天"
                yield branch, w["target"], path, "development", reason
            else:
                yield branch, w["target"], None, "branch", reason

    for merge in merges:
        if Path(merge["root"]) != root:
            continue
        request_id = merge["request_id"]
        for attempt in range(1, merge["attempt"] + 1):
            branch = f"parallel/integration-{request_id}-{attempt}"
            if f"refs/heads/{branch}" not in heads:
                continue
            path = root / ".worktrees" / f"integration-{request_id[:16]}-{attempt}"
            reason = "合并尚未完成" if merge["status"] != "merged" else None
            if merge["stash_state"] in {"saving", "saved", "restoring", "conflict"}:
                reason = "主工作区的备份尚待恢复"
            yield branch, merge["target"], path, "integration", reason


def _path_reason(development, path, ref, worktrees, in_use):
    registered = [p for p, fields in worktrees.items() if fields.get("branch") == ref]
    if path is None:
        return "分支仍在工作区中检出" if registered else None
    if path.parent.resolve() != path.parent or path.resolve() != path:
        return "工作区位置已变化"
    if registered and registered != [path]:
        return "工作区位置已变化"
    if not registered:
        if path.exists() or path in worktrees:
            return "工作区目录仍存在，但未登记为此分支"
        return None
    if not path.is_dir() or "prunable" in worktrees[path]:
        return "Git 工作区记录与目录不一致"
    if "locked" in worktrees[path]:
        return "Git 工作区已锁定"
    if any(directory.is_relative_to(path) for directory in in_use):
        return "有项目、终端或进程正在使用此目录"
    try:
        _check_files(development, path)
    except (Conflict, OSError) as exc:
        return str(exc)
    return None


def _check_files(development, path):
    development._no_operation(path)
    if git(
        path, "status", "--porcelain", "--untracked-files=all", "--ignored=matching",
        "--ignore-submodules=none",
    ):
        raise Conflict("工作区含未提交、未跟踪或被忽略的文件")


def _preview(development, project, root):
    heads, worktrees = _refs(root), _worktrees(root)
    in_use = _in_use(development.store)
    merged = {}
    entries = {}
    for branch, target, path, kind, reason in _managed(development.store, project, root, heads):
        ref, target_ref = f"refs/heads/{branch}", f"refs/heads/{target}"
        if branch == target or target_ref not in heads:
            reason = reason or "目标分支不可用于核对合入状态"
        if not reason:
            if target not in merged:
                merged[target] = _refs(root, f"--merged={heads[target_ref]}")
            if merged[target].get(ref) != heads[ref]:
                reason = "分支最新提交尚未合入目标分支"
        if not reason:
            try:
                reason = _path_reason(development, path, ref, worktrees, in_use)
            except OSError as exc:
                reason = str(exc)
        # A new checkout at a previously removed path requires a fresh preview.
        registered_path = str(path) if path in worktrees else None
        revision = hashlib.sha256(
            repr((branch, heads[ref], target, registered_path)).encode()
        ).hexdigest()
        entries[branch] = dict(
            branch=branch, kind=kind, path=registered_path, target=target, reason=reason,
            revision=revision, sha=heads[ref], target_sha=heads.get(target_ref),
        )
    return entries


def cleanup(development, project, items=None):
    root = repository_root(project["directory"])
    with repository_lock(root):
        entries = _preview(development, project, root)
        if items is None:
            return [
                dict(
                    branch=entry["branch"], kind=entry["kind"], path=entry["path"],
                    target=entry["target"], reason=entry["reason"],
                    revision=None if entry["reason"] else entry["revision"],
                )
                for entry in entries.values()
            ]
        return [
            _remove(development, root, entries.get(branch), branch, revision)
            for branch, revision in items.items()
        ]


def _remove(development, root, entry, branch, revision):
    result = dict(branch=branch, status="skipped", reason=None)
    if not entry or entry["revision"] != revision:
        return dict(result, reason="清理项目已变化，请刷新预览")
    if entry["reason"]:
        return dict(result, reason=entry["reason"])
    ref = f"refs/heads/{branch}"
    target = f"refs/heads/{entry['target']}"
    path = Path(entry["path"]) if entry["path"] else None
    removed_path = False
    try:
        worktrees = _worktrees(root)
        in_use = _in_use(development.store) if path is not None else ()
        reason = _path_reason(development, path, ref, worktrees, in_use)
        if reason:
            raise Conflict(reason)
        if git(root, "rev-parse", "--verify", ref) != entry["sha"]:
            raise Conflict("分支提交已变化，请刷新预览")
        target_sha = git(root, "rev-parse", "--verify", target)
        if target_sha != entry["target_sha"]:
            raise Conflict("目标分支已变化，请刷新预览")
        if path is not None:
            if worktrees.get(path, {}).get("branch") != ref:
                raise Conflict("工作区检出分支已变化，请刷新预览")
            git(root, "worktree", "remove", "--", str(path))
            removed_path = True
        if git(root, "for-each-ref", "--format=%(worktreepath)", ref):
            raise Conflict("分支仍在工作区中检出")
        git(
            root, "update-ref", "--stdin", "-z",
            stdin=f"verify {target}\0{target_sha}\0option no-deref\0delete {ref}\0{entry['sha']}\0",
        )
    except (Conflict, OSError) as exc:
        return dict(result, status="partial" if removed_path else "skipped", reason=str(exc))
    return dict(result, status="removed")
