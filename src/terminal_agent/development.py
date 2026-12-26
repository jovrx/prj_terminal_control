"""Persistent workspaces and immutable integration requests, using local Git only."""

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import psutil

from .development_history import record
from .merge_repair import repair_with_agent
from .parallel_development import repository_root
from .storage import Conflict, NotFound

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()

_SUBJECT_OBJECTS = (
    ("终端名称", "terminal naming"),
    ("后台配色", "admin colors"),
    ("渠道页面", "channel page"),
    ("工作区", "worktree"),
    ("截图", "screenshots"),
    ("请求队列", "request queue"),
    ("输入", "input"),
)
_SUBJECT_ACTIONS = (
    ("修复", "Fix"),
    ("支持", "Support"),
    ("添加", "Add"),
    ("增加", "Add"),
    ("优化", "Improve"),
    ("改进", "Improve"),
    ("重构", "Refactor"),
    ("删除", "Remove"),
    ("实现", "Implement"),
    ("更新", "Update"),
    ("修改", "Update"),
    ("调整", "Update"),
)


def merge_request_title(title):
    """Normalize a submission title before it is displayed or stored."""
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        return "Implement requested change"
    if all(not char.isalpha() or "LATIN" in unicodedata.name(char, "") for char in text):
        return text
    first = re.split(r"[,，。；;\n]|\s+·\s+", text, maxsplit=1)[0].strip()
    if text.startswith("并行终端") and "需求" in text:
        match = re.search(r"需求\s*(\d+)", text)
        return f"Implement requirement {match.group(1)}" if match else "Implement requirement"
    action_pair = next(
        ((chinese, english) for chinese, english in _SUBJECT_ACTIONS if first.startswith(chinese)),
        None,
    )
    action = action_pair[1] if action_pair else None
    if action:
        remainder = first[len(action_pair[0]) :]
        object_name = next(
            (english for chinese, english in _SUBJECT_OBJECTS if chinese in remainder),
            None,
        )
        if object_name:
            return f"{action} {object_name}"
    for chinese, english in _SUBJECT_OBJECTS:
        if chinese in first:
            return f"Update {english}"
    return "Implement requested change"


def commit_subject(title):
    return merge_request_title(title)[:72].rstrip(" .") or "Implement requested change"


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS development_workspaces (
            workspace_id TEXT PRIMARY KEY, launch_id TEXT UNIQUE NOT NULL,
            project_id TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL,
            branch TEXT NOT NULL, target TEXT NOT NULL, agent TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', generation INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS development_merges (
            request_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
            root TEXT NOT NULL, target TEXT NOT NULL, branch TEXT NOT NULL,
            source_sha TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
            target_sha TEXT, result_sha TEXT, integration_path TEXT,
            detail TEXT NOT NULL DEFAULT '', attempt INTEGER NOT NULL DEFAULT 0,
            UNIQUE(workspace_id, branch, source_sha)
        );
        CREATE TABLE IF NOT EXISTS development_terminal_locks (
            terminal_id TEXT PRIMARY KEY, owner_pid INTEGER NOT NULL, owner_created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS development_operations (
            operation_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
            action TEXT NOT NULL, status TEXT NOT NULL, result TEXT,
            detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS development_merge_events (
            id INTEGER PRIMARY KEY, operation_id TEXT NOT NULL, at TEXT NOT NULL,
            stage TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS development_merge_event_operation
            ON development_merge_events(operation_id, id);
    """)

    additions = {
        "development_workspaces": {
            "project_directory": "TEXT NOT NULL DEFAULT ''",
            "next_branch": "TEXT",
            "next_title": "TEXT",
            "reset_required": "INTEGER NOT NULL DEFAULT 0",
        },
        "development_operations": {
            "owner_pid": "INTEGER", "owner_created": "REAL",
            "request_id": "TEXT", "branch": "TEXT", "title": "TEXT",
        },
        "development_merges": {
            "bundle_json": "TEXT",
            "bundle_repair_id": "TEXT",
            "stash_path": "TEXT",
            "stash_ref": "TEXT",
            "stash_sha": "TEXT",
            "stash_state": "TEXT",
            "stash_excludes": "TEXT",
        },
    }
    for table, fields in additions.items():
        columns = {row[1] for row in store.db.execute(f"PRAGMA table_info({table})")}
        for name, definition in fields.items():
            if name not in columns:
                store.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def git(path, *args, check=True, raw=False, env=None, stdin=None):
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env=env,
            input=stdin,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Conflict(f"Git 操作未能完成，请检查仓库：{exc}") from exc
    if check and result.returncode:
        raise Conflict((result.stderr or result.stdout or "Git 操作失败").strip()[-6000:])
    if not check:
        return result
    return result.stdout if raw else result.stdout.strip()


@contextlib.contextmanager
def repository_lock(root):
    """Serialize across bot workers, service instances, and processes."""
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    key = os.path.normcase(str(common.resolve()))
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    with lock:
        with (common / "termlooper-development.lock").open("a+b") as stream:
            stream.seek(0)
            if not stream.read(1):
                stream.write(b"0")
                stream.flush()
            deadline = time.monotonic() + 30
            while True:
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise Conflict("仓库正在处理其他开发操作，请稍后重试。") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)


class Development:
    def __init__(self, store, settings=None):
        self.store, self.settings = store, settings
        with store.lock:
            initialize(store)
        self.recover()

    def recover(self):
        for lease in self.store._rows("SELECT * FROM development_terminal_locks"):
            try:
                alive = (
                    abs(psutil.Process(lease["owner_pid"]).create_time() - lease["owner_created"])
                    < 0.01
                )
            except (psutil.Error, TypeError):
                alive = False
            if not alive:
                with self.store.transaction():
                    self.store.db.execute(
                        "DELETE FROM development_terminal_locks WHERE terminal_id=? "
                        "AND owner_pid=? AND owner_created=?",
                        (lease["terminal_id"], lease["owner_pid"], lease["owner_created"]),
                    )
        for op in self.store._rows(
            "SELECT * FROM development_operations WHERE status IN ('queued','running')"
        ):
            try:
                alive = abs(psutil.Process(op["owner_pid"]).create_time() - op["owner_created"]) < 1
            except (psutil.Error, TypeError):
                alive = False
            if not alive:
                detail = "上次服务中断，请核对工作区和合并状态后刷新重试。"
                with self.store.transaction():
                    changed = self.store.db.execute(
                        "UPDATE development_operations SET status='interrupted',detail=? "
                        "WHERE operation_id=? AND status=?",
                        (detail, op["operation_id"], op["status"]),
                    ).rowcount
                    if changed and op["branch"] is not None:
                        record(self.store, op["operation_id"], "interrupted", detail)
        for w in self.store._rows(
            "SELECT * FROM development_workspaces WHERE next_branch IS NOT NULL"
        ):
            try:
                with repository_lock(w["root"]):
                    self._validate(self.workspace(w["workspace_id"]))
            except (Conflict, OSError):
                # Preserve the record for inspection; an unavailable repo cannot block startup.
                continue

    def _update(self, table, key, value, **fields):
        with self.store.transaction():
            self.store.db.execute(
                f"UPDATE {table} SET "
                + ",".join(f"{name}=?" for name in fields)
                + f" WHERE {key}=?",
                (*fields.values(), value),
            )

    def workspace(self, workspace_id):
        rows = self.store._rows(
            "SELECT * FROM development_workspaces WHERE workspace_id=?", (workspace_id,)
        )
        if not rows:
            raise NotFound("开发工作区不存在")
        return rows[0]

    def for_terminal(self, terminal_id):
        rows = self.store._rows(
            "SELECT w.* FROM development_workspaces w JOIN terminal_launches l "
            "ON w.launch_id=l.request_id WHERE l.terminal_id=?",
            (terminal_id,),
        )
        return rows[0] if rows else None

    def request(self, request_id):
        rows = self.store._rows(
            "SELECT * FROM development_merges WHERE request_id=?", (request_id,)
        )
        if not rows:
            raise NotFound("合并申请不存在")
        return rows[0]

    def requests(self, workspace_id):
        return self.store._rows(
            "SELECT * FROM development_merges WHERE workspace_id=? ORDER BY rowid DESC",
            (workspace_id,),
        )

    def _path(self, root, name):
        root = Path(root).resolve()
        parent = root / ".worktrees"
        path = parent / name
        if parent.resolve() != parent or not path.resolve().is_relative_to(parent):
            raise Conflict(".worktrees 路径必须位于主仓库内，不能指向其他位置。")
        return path

    def _target(self, root):
        configured = getattr(self.settings, "development_target_branch", "")
        for branch in [configured] if configured else ["master", "main"]:
            if (
                git(root, "show-ref", "--verify", f"refs/heads/{branch}", check=False).returncode
                == 0
            ):
                return branch
        raise Conflict("找不到本地主分支 master/main，请配置 development_target_branch。")

    def _ignored(self, root):
        if git(root, "check-ignore", ".worktrees/probe", check=False).returncode == 0:
            return
        path = Path(root) / ".gitignore"
        if path.is_symlink() or path.resolve().parent != Path(root).resolve():
            raise Conflict(".gitignore 不能指向仓库之外。")
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n.worktrees/\n")
        raise Conflict("已在 .gitignore 加入 .worktrees/；请先提交此忽略规则，再启动并行开发。")

    def create(self, project, launch_id, agent):
        root = repository_root(project["directory"])
        with repository_lock(root):
            self._ignored(root)
            rows = self.store._rows(
                "SELECT * FROM development_workspaces WHERE launch_id=?", (launch_id,)
            )
            if rows:
                w = rows[0]
                if (
                    w["project_id"] != project["project_id"]
                    or w["agent"] != agent
                    or w["root"] != str(root)
                ):
                    raise Conflict("创建请求已用于其他工作区。")
            else:
                name = "dev-" + hashlib.sha256(launch_id.encode()).hexdigest()[:16]
                path = self._path(root, name)
                target = self._target(root)
                w = dict(
                    workspace_id=uuid.uuid4().hex,
                    launch_id=launch_id,
                    project_id=project["project_id"],
                    root=str(root),
                    path=str(path),
                    branch=f"parallel/{name}-1",
                    target=target,
                    agent=agent,
                    project_directory=project["directory"],
                )
                with self.store.transaction():
                    self.store.db.execute(
                        "INSERT INTO development_workspaces "
                        "(workspace_id,launch_id,project_id,root,path,branch,target,agent,"
                        "project_directory) VALUES(?,?,?,?,?,?,?,?,?)",
                        tuple(w.values()),
                    )
            path = self._path(root, Path(w["path"]).name)
            if not path.exists():
                exists = git(root, "show-ref", "--verify", f"refs/heads/{w['branch']}", check=False)
                if exists.returncode == 0:
                    raise Conflict("工作区目录缺失但分支已存在，请检查后恢复，系统不会覆盖分支。")
                git(
                    root,
                    "worktree",
                    "add",
                    "-b",
                    w["branch"],
                    str(path),
                    f"refs/heads/{w['target']}",
                )
            self._validate(w)
            return self.workspace(w["workspace_id"])

    def _validate(self, w):
        path = self._path(w["root"], Path(w["path"]).name)
        if str(path) != w["path"] or repository_root(str(path)) != Path(w["root"]):
            raise Conflict("工作区仓库或路径已变化。")
        actual = git(path, "branch", "--show-current")
        if w.get("next_branch"):
            if actual == w["next_branch"]:
                self._update(
                    "development_workspaces",
                    "workspace_id",
                    w["workspace_id"],
                    branch=actual,
                    title=w["next_title"],
                    generation=w["generation"] + 1,
                    reset_required=1,
                    next_branch=None,
                    next_title=None,
                )
                w = self.workspace(w["workspace_id"])
            elif actual == w["branch"]:
                self._update(
                    "development_workspaces",
                    "workspace_id",
                    w["workspace_id"],
                    next_branch=None,
                    next_title=None,
                )
            else:
                raise Conflict("中断操作的工作区分支与记录不一致，请在电脑上核对。")
        if actual != w["branch"]:
            raise Conflict("工作区分支已被切换，请先恢复卡片记录的需求分支。")
        self._no_operation(path)
        return w

    def _no_operation(self, path):
        git_dir = Path(git(path, "rev-parse", "--path-format=absolute", "--git-dir"))
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", "rebase-apply"):
            marker = git_dir / name
            if marker.exists():
                raise Conflict("仓库有未完成的合并或变基，请先在电脑上处理。")

    def _clean(self, path):
        if git(path, "status", "--porcelain"):
            raise Conflict("目录存在未提交修改，请先提交或处理后重试。")
        self._no_operation(path)

    def _exclude_runtime(self, path):
        """Keep generated Hook registrations available while saving user files."""
        if not (Path(path) / ".terminal-agent").is_dir():
            return
        exclude = Path(
            git(path, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
        )
        exclude.parent.mkdir(parents=True, exist_ok=True)
        content = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if "/.terminal-agent/" not in content.splitlines():
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write("\n/.terminal-agent/\n")

    def _exclude_file(self, path):
        return Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))

    def _clear_stash_excludes(self, r):
        if r["stash_excludes"]:
            exclude = self._exclude_file(r["stash_path"])
            content = exclude.read_text(encoding="utf-8")
            exclude.write_text(content.replace(r["stash_excludes"], "", 1), encoding="utf-8")

    def _saved_stash(self, r):
        if r["stash_sha"]:
            return r["stash_sha"]
        # A process may stop after Git saved the files but before SQLite recorded the SHA.
        for line in git(r["stash_path"], "stash", "list", "--format=%H %gs").splitlines():
            sha, _, subject = line.partition(" ")
            if subject.endswith(": " + r["stash_ref"]):
                return sha
        return None

    def _apply_stash(self, path, sha):
        for attempt in range(20):
            result = git(path, "stash", "apply", "--index", sha, check=False)
            error = (result.stderr or result.stdout) if result.returncode else ""
            if not error:
                return ""
            if "index.lock" not in error.lower() or attempt == 19:
                return error
            time.sleep(0.5)
        return error

    def _save_target_changes(self, r, path):
        self._no_operation(path)
        if git(path, "diff", "--name-only", "--diff-filter=U"):
            raise Conflict("主目录存在未解决的冲突，请先处理后再合并。")
        self._exclude_runtime(path)
        for pending in self.store._rows(
            "SELECT * FROM development_merges WHERE stash_state IN "
            "('saving','saved','restoring') AND request_id<>?",
            (r["request_id"],),
        ):
            if Path(pending["stash_path"]).resolve() == Path(path).resolve():
                raise Conflict(f"主目录仍有待恢复的备份 {pending['stash_ref']}，请先处理。")
        if not git(path, "status", "--porcelain"):
            return
        ref = f"refs/termlooper/autostash/{uuid.uuid4().hex}"
        # Removing a dirty .gitignore must not expose caches, secrets or virtualenvs.
        ignored = git(
            path, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"
        )
        patterns = []
        for name in ignored.split("\0"):
            if name:
                escaped = "".join("\\" + char if char in "\\*?[]!# " else char for char in name)
                patterns.append("/" + escaped)
        block = "\n# " + ref + "\n" + "\n".join(patterns) + "\n# end " + ref + "\n"
        self._update(
            "development_merges",
            "request_id",
            r["request_id"],
            stash_path=str(path),
            stash_ref=ref,
            stash_sha=None,
            stash_state="saving",
            stash_excludes=block,
        )
        exclude = self._exclude_file(path)
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write(block)
        git(path, "stash", "push", "--include-untracked", "--message", ref)
        saved = self.request(r["request_id"])
        sha = self._saved_stash(saved)
        if not sha:
            raise Conflict("未能确认主目录改动的备份，请检查 Git stash 后重试。")
        git(path, "update-ref", ref, sha)
        self._update(
            "development_merges",
            "request_id",
            r["request_id"],
            stash_sha=sha,
            stash_state="saved",
        )

    def _restore_target_changes(self, r):
        if r["stash_state"] not in {"saving", "saved", "restoring"}:
            return
        path, ref = r["stash_path"], r["stash_ref"]
        sha = self._saved_stash(r)
        if not sha:
            self._clear_stash_excludes(r)
            self._update(
                "development_merges",
                "request_id",
                r["request_id"],
                stash_state="restored",
            )
            return
        # A stable ref survives later stash pushes/drops; never pop or delete the backup.
        git(path, "update-ref", ref, sha)
        if r["stash_state"] == "restoring":
            state = "conflict"
            message = f"恢复本地改动时服务中断，请检查主目录；备份保留在 {ref}，请勿重复应用。"
        else:
            self._update(
                "development_merges",
                "request_id",
                r["request_id"],
                stash_sha=sha,
                stash_state="restoring",
            )
            try:
                error = self._apply_stash(path, sha)
            except Conflict as exc:
                error = str(exc)
            if error:
                state = "conflict"
                message = (
                    "本地改动自动恢复未完成，请在主目录处理冲突。"
                    f"完整备份保留在 {ref}；核对目录后可用 git stash apply --index {ref} 恢复。\n"
                    + error[-1600:]
                )
            else:
                self._clear_stash_excludes(r)
                state = "restored"
                message = f"主目录未提交改动已自动保存并恢复（含暂存区）；备份：{ref}。"
        self._update(
            "development_merges",
            "request_id",
            r["request_id"],
            stash_sha=sha,
            stash_state=state,
            detail=r["detail"] + "\n" + message,
        )

    def submit(self, workspace_id, title, *, expected_branch=None, guard=None, operation_id=None):
        w = self.workspace(workspace_id)
        title = merge_request_title(title)
        with repository_lock(w["root"]):
            w = self.workspace(workspace_id)
            w = self._validate(w)
            if expected_branch is not None and expected_branch != w["branch"]:
                raise Conflict("需求分支已变化，请刷新开发卡片。")
            if guard is not None and not guard():
                raise Conflict("开发操作已过期或授权已变化。")
            if git(w["path"], "status", "--porcelain"):
                git(w["path"], "add", "--all")
                git(w["path"], "commit", "-m", commit_subject(title))
            sha = git(w["path"], "rev-parse", "HEAD")
            record(self.store, operation_id, "committed", sha)
            rows = self.store._rows(
                "SELECT * FROM development_merges WHERE workspace_id=? "
                "AND branch=? AND source_sha=?",
                (workspace_id, w["branch"], sha),
            )
            if rows:
                self._link_operation(operation_id, rows[0]["request_id"])
                return rows[0]
            if (
                git(
                    w["root"],
                    "merge-base",
                    "--is-ancestor",
                    sha,
                    f"refs/heads/{w['target']}",
                    check=False,
                ).returncode
                == 0
            ):
                raise Conflict("当前需求没有尚未合入主分支的提交。")
            request_id = uuid.uuid4().hex
            with self.store.transaction():
                self.store.db.execute(
                    "INSERT INTO development_merges "
                    "(request_id,workspace_id,root,target,branch,source_sha,title,status) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        request_id,
                        workspace_id,
                        w["root"],
                        w["target"],
                        w["branch"],
                        sha,
                        title,
                        "pending",
                    ),
                )
                self._link_operation(operation_id, request_id)
            return self.request(request_id)

    def _link_operation(self, operation_id, request_id):
        if operation_id is not None:
            self._update(
                "development_operations", "operation_id", operation_id, request_id=request_id
            )

    def _checks(self, path, operation_id=None):
        commands = [["git", "diff", "--check", "HEAD^", "HEAD"]]
        commands += getattr(self.settings, "development_check_commands", [])
        logs = []
        for argv in commands:
            command = " ".join(argv)
            record(self.store, operation_id, "checking", command)
            try:
                run = subprocess.run(
                    argv,
                    cwd=path,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=getattr(self.settings, "development_check_timeout", 300),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, "\n".join(logs + [f"{argv}: {exc}"])[-6000:]
            logs.append(f"{command}: exit {run.returncode}\n{run.stdout}\n{run.stderr}")
            if run.returncode:
                return False, "\n".join(logs)[-6000:]
        try:
            self._clean(path)
        except Conflict as exc:
            return False, "\n".join(logs + [str(exc)])[-6000:]
        return True, "\n".join(logs)[-6000:]

    def prepare(self, request_id, *, operation_id=None):
        r = self.request(request_id)
        if r["bundle_json"]:
            raise Conflict("多分支申请请在自动开发的多分支集成中处理。")
        with repository_lock(r["root"]):
            r = self.request(request_id)
            if r["status"] == "merged":
                return r
            target_sha = git(r["root"], "rev-parse", f"refs/heads/{r['target']}")
            if r["status"] == "ready" and r["target_sha"] == target_sha:
                return r
            # Each attempt is retained: conflict repairs and failed check evidence are never erased.
            attempt = r["attempt"] + 1
            path = self._path(r["root"], f"integration-{request_id[:16]}-{attempt}")
            branch = f"parallel/integration-{request_id}-{attempt}"
            with self.store.transaction():
                self._update(
                    "development_merges",
                    "request_id",
                    request_id,
                    status="preparing",
                    attempt=attempt,
                    target_sha=target_sha,
                    integration_path=str(path),
                    result_sha=None,
                    detail="",
                )
                record(self.store, operation_id, "preparing", str(path))
            try:
                git(r["root"], "worktree", "add", "-b", branch, str(path), target_sha)
                merge = git(
                    path,
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    f"Merge: {commit_subject(r['title'])}",
                    r["source_sha"],
                    check=False,
                )
                if merge.returncode:
                    files = git(path, "diff", "--name-only", "--diff-filter=U")
                    status = "conflict" if files else "failed"
                    detail = f"{files}\n{merge.stdout}\n{merge.stderr}"[-6000:]
                    self._update(
                        "development_merges", "request_id", request_id, status=status, detail=detail
                    )
                else:
                    record(self.store, operation_id, "integrated", str(path))
                    ok, detail = self._checks(str(path), operation_id)
                    self._update(
                        "development_merges",
                        "request_id",
                        request_id,
                        status="ready" if ok else "failed",
                        detail=detail,
                        result_sha=git(path, "rev-parse", "HEAD"),
                    )
            except Conflict as exc:
                self._update(
                    "development_merges", "request_id", request_id, status="failed", detail=str(exc)
                )
            return self.request(request_id)

    def repair(self, request_id, *, expected_attempt, guidance, guard, operation_id):
        r = self.request(request_id)
        if r["bundle_json"]:
            raise Conflict("多分支申请请在自动开发的多分支集成中处理。")
        with repository_lock(r["root"]):
            r = self.request(request_id)
            if r["attempt"] == expected_attempt and (
                r["status"] in {"ready", "merged"} or r["result_sha"]
            ):
                return r
            path = self._path(r["root"], Path(r["integration_path"] or "").name)
            self._validate_repair(r, path, expected_attempt, guard)
            files = git(path, "diff", "--name-only", "--diff-filter=U", "-z", raw=True)
            files = files.split("\0")[:-1]
            index = git(path, "ls-files", "--stage", "-z", raw=True)
            self._repair_changes(path, files)

        summary = ""
        if files:
            record(self.store, operation_id, "repairing", "\n".join(files))
            agent = self.workspace(r["workspace_id"])["agent"]
            try:
                summary = repair_with_agent(
                    path, agent, files, guidance, self.settings, guard=guard
                )
            except Conflict as exc:
                raise Conflict(f"{exc}\n冲突文件：\n" + "\n".join(files)) from exc

        with repository_lock(r["root"]):
            self._validate_repair(r, path, expected_attempt, guard)
            if index != git(path, "ls-files", "--stage", "-z", raw=True):
                raise Conflict("集成目录的暂存区已变化，请重新检查集成目录。")
            self._repair_changes(path, files)
            if files:
                args = ("--literal-pathspecs", "add", "-A", "--", *files)
                # Validate the prospective commit without losing unmerged entries on failure.
                index_path = git(
                    path, "rev-parse", "--path-format=absolute", "--git-path", "index"
                )
                with tempfile.TemporaryDirectory(prefix="termlooper-merge-") as directory:
                    temp_index = Path(directory) / "index"
                    shutil.copyfile(index_path, temp_index)
                    env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}
                    git(path, *args, env=env)
                    git(path, "diff", "--cached", "--check", env=env)
                if guard is not None and not guard():
                    raise Conflict("开发操作已过期或授权已变化。")
                git(path, *args)
            else:
                git(path, "diff", "--cached", "--check")
            git(path, "commit", "-m", f"Merge: {commit_subject(r['title'])}")

        record(self.store, operation_id, "rechecking", summary)
        return self.recheck(request_id, operation_id=operation_id, repair_summary=summary)

    def _validate_repair(self, r, path, expected_attempt, guard):
        current = self.request(r["request_id"])
        if guard is not None and not guard():
            raise Conflict("开发操作已过期或授权已变化。")
        if current["attempt"] != expected_attempt or not r["integration_path"]:
            raise Conflict("集成版本已变化，请刷新卡片后重试。")
        if git(r["root"], "rev-parse", f"refs/heads/{r['target']}") != r["target_sha"]:
            raise Conflict("主分支已变化，请重新准备合并。")
        if current["status"] != "conflict" or current["integration_path"] != str(path):
            raise Conflict("当前申请已不在合并冲突状态，请刷新卡片。")
        branch = f"parallel/integration-{r['request_id']}-{expected_attempt}"
        head = git(path, "rev-parse", "HEAD")
        merge_head = git(path, "rev-parse", "--verify", "-q", "MERGE_HEAD", check=False)
        if (
            git(path, "branch", "--show-current") != branch
            or head != r["target_sha"]
            or merge_head.stdout.strip() != r["source_sha"]
        ):
            raise Conflict("集成提交已变化，请重新检查。")

    @staticmethod
    def _repair_changes(path, files):
        changed = git(path, "diff", "--name-only", "-z", raw=True).split("\0")[:-1]
        untracked = git(path, "ls-files", "--others", "--exclude-standard", "-z", raw=True)
        if set(changed).difference(files) or untracked:
            raise Conflict("集成目录有冲突文件以外的未提交改动，请查看后重试。")

    def recheck(self, request_id, *, operation_id=None, repair_summary=""):
        """Validate manual conflict repairs without discarding their integration worktree."""
        r = self.request(request_id)
        if r["bundle_json"]:
            raise Conflict("多分支申请请在自动开发的多分支集成中处理。")
        with repository_lock(r["root"]):
            r = self.request(request_id)
            if r["status"] == "merged":
                return r
            if not r["integration_path"]:
                raise Conflict("请先准备合并。")
            path = self._path(r["root"], Path(r["integration_path"]).name)
            self._clean(path)
            if git(r["root"], "rev-parse", f"refs/heads/{r['target']}") != r["target_sha"]:
                raise Conflict("主分支已变化，请重新准备合并。")
            for sha in (r["target_sha"], r["source_sha"]):
                git(path, "merge-base", "--is-ancestor", sha, "HEAD")
            ok, detail = self._checks(str(path), operation_id)
            if repair_summary:
                detail = f"Repair summary: {repair_summary}\n{detail}"
            self._update(
                "development_merges",
                "request_id",
                request_id,
                status="ready" if ok else "failed",
                detail=detail,
                result_sha=git(path, "rev-parse", "HEAD"),
            )
            return self.request(request_id)

    @contextlib.contextmanager
    def _target_idle(self, target_path):
        """Reserve target terminals while Git updates their checked-out files."""
        reserved = []
        target = Path(target_path).resolve()
        worktrees = [
            Path(value[9:]).resolve()
            for value in git(target_path, "worktree", "list", "--porcelain", "-z").split("\0")
            if value.startswith("worktree ")
        ]
        try:
            with self.store.transaction():
                projects = {p["project_id"]: p["directory"] for p in self.store.list_projects()}
                launches = {
                    launch["terminal_id"]: launch["directory"]
                    for launch in self.store.list_launches()
                    if launch.get("terminal_id")
                }
                for terminal in self.store.list_terminals():
                    terminal_id = terminal["terminal_id"]
                    directory = launches.get(terminal_id) or projects.get(
                        terminal.get("project_id")
                    )
                    if not directory:
                        continue
                    location = Path(directory).resolve()
                    containing = [path for path in worktrees if location.is_relative_to(path)]
                    if (
                        not containing
                        or max(containing, key=lambda path: len(path.parts)) != target
                    ):
                        continue
                    if (
                        terminal.get("current_task_id")
                        or terminal.get("screen_state") == "busy"
                        or terminal_id in self.store.developing_windows
                        or terminal_id in self.store.capturing_windows
                        or self.store.closing_terminal(terminal_id)
                        or self.store._rows(
                            "SELECT 1 FROM development_terminal_locks WHERE terminal_id=?",
                            (terminal_id,),
                        )
                    ):
                        raise Conflict("主分支所在终端仍在执行任务或被占用，请等待空闲后合入。")
                    self.store.db.execute(
                        "INSERT INTO development_terminal_locks VALUES(?,?,?)",
                        (terminal_id, os.getpid(), psutil.Process().create_time()),
                    )
                    self.store.developing_windows.add(terminal_id)
                    reserved.append(terminal_id)
            yield
        finally:
            with self.store.transaction():
                for terminal_id in reserved:
                    self.store.db.execute(
                        "DELETE FROM development_terminal_locks WHERE terminal_id=?",
                        (terminal_id,),
                    )
                    self.store.developing_windows.discard(terminal_id)

    def confirm(
        self,
        request_id,
        *,
        expected_result_sha=None,
        expected_target_sha=None,
        guard=None,
        batch_approval=False,
    ):
        r = self.request(request_id)
        if r["bundle_json"] and not batch_approval:
            raise Conflict("多分支申请请在自动开发的多分支集成中处理。")
        with repository_lock(r["root"]):
            r = self.request(request_id)
            if r["status"] == "merged":
                if r["stash_state"] in {"saving", "saved", "restoring"}:
                    with self._target_idle(r["stash_path"]):
                        self._restore_target_changes(r)
                return self.request(request_id)
            if r["status"] != "ready":
                raise Conflict("合并尚未通过检查，请先准备合并或修复后重新检查。")
            if (
                expected_result_sha is not None
                and expected_result_sha != r["result_sha"]
                or expected_target_sha is not None
                and expected_target_sha != r["target_sha"]
            ):
                raise Conflict("集成版本已变化，请刷新并确认新的检查结果。")
            if guard is not None and not guard():
                raise Conflict("开发操作已过期或授权已变化。")
            current = git(r["root"], "rev-parse", f"refs/heads/{r['target']}")
            # Recover a crash after the ref was advanced but before the DB was updated.
            if current == r["result_sha"]:
                self._update("development_merges", "request_id", request_id, status="merged")
                if r["stash_state"] in {"saving", "saved", "restoring"}:
                    with self._target_idle(r["stash_path"]):
                        self._restore_target_changes(r)
                return self.request(request_id)
            if current != r["target_sha"]:
                raise Conflict("主分支已变化，请重新准备合并并检查后再确认。")
            self._clean(r["integration_path"])
            if git(r["integration_path"], "rev-parse", "HEAD") != r["result_sha"]:
                raise Conflict("集成提交已变化，请重新检查。")
            target_path = None
            for entry in git(r["root"], "worktree", "list", "--porcelain", "-z").split("\0\0"):
                values = entry.split("\0")
                if f"branch refs/heads/{r['target']}" in values:
                    target_path = next(v[9:] for v in values if v.startswith("worktree "))
            if target_path:
                with self._target_idle(target_path):
                    if r["stash_state"] in {"saving", "saved", "restoring"}:
                        self._restore_target_changes(r)
                        r = self.request(request_id)
                    if r["stash_state"] == "conflict":
                        raise Conflict(f"主目录改动尚未恢复，请先核对备份 {r['stash_ref']}。")
                    try:
                        self._save_target_changes(r, target_path)
                        self._clean(target_path)
                        git(
                            target_path,
                            "merge",
                            "--ff-only",
                            "--no-overwrite-ignore",
                            r["result_sha"],
                        )
                        self._update(
                            "development_merges", "request_id", request_id, status="merged"
                        )
                    finally:
                        self._restore_target_changes(self.request(request_id))
            else:
                git(
                    r["root"],
                    "update-ref",
                    f"refs/heads/{r['target']}",
                    r["result_sha"],
                    r["target_sha"],
                )
            self._update("development_merges", "request_id", request_id, status="merged")
            return self.request(request_id)

    def next_requirement(self, workspace_id, title, *, expected_branch=None, guard=None):
        w = self.workspace(workspace_id)
        with repository_lock(w["root"]):
            w = self.workspace(workspace_id)
            w = self._validate(w)
            if expected_branch is not None and expected_branch != w["branch"]:
                raise Conflict("需求分支已变化，请刷新开发卡片。")
            self._clean(w["path"])
            if guard is not None and not guard():
                raise Conflict("开发操作已过期或授权已变化。")
            generation = w["generation"] + 1
            branch = w["branch"].rsplit("-", 1)[0] + f"-{generation}"
            self._update(
                "development_workspaces",
                "workspace_id",
                workspace_id,
                next_branch=branch,
                next_title=title,
            )
            git(w["path"], "switch", "-c", branch, f"refs/heads/{w['target']}")
            self._update(
                "development_workspaces",
                "workspace_id",
                workspace_id,
                branch=branch,
                title=title,
                generation=generation,
                next_branch=None,
                next_title=None,
                reset_required=1,
            )
            return self.workspace(workspace_id)
