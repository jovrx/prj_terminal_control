"""Persistent workspaces and immutable integration requests, using local Git only."""

import contextlib
import hashlib
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

import psutil

from .parallel_development import repository_root
from .storage import Conflict, NotFound

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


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
    """)

    additions = {
        "development_workspaces": {
            "project_directory": "TEXT NOT NULL DEFAULT ''",
            "next_branch": "TEXT",
            "next_title": "TEXT",
            "reset_required": "INTEGER NOT NULL DEFAULT 0",
        },
        "development_operations": {"owner_pid": "INTEGER", "owner_created": "REAL"},
    }
    for table, fields in additions.items():
        columns = {row[1] for row in store.db.execute(f"PRAGMA table_info({table})")}
        for name, definition in fields.items():
            if name not in columns:
                store.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def git(path, *args, check=True):
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Conflict(f"Git 操作未能完成，请检查仓库：{exc}") from exc
    if check and result.returncode:
        raise Conflict((result.stderr or result.stdout or "Git 操作失败").strip()[-6000:])
    return result.stdout.strip() if check else result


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
        for op in self.store._rows("SELECT * FROM development_operations WHERE status='running'"):
            try:
                alive = abs(psutil.Process(op["owner_pid"]).create_time() - op["owner_created"]) < 1
            except (psutil.Error, TypeError):
                alive = False
            if not alive:
                self._update(
                    "development_operations",
                    "operation_id",
                    op["operation_id"],
                    status="interrupted",
                    detail="上次服务中断，请核对工作区和合并状态后刷新重试。",
                )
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

    def submit(self, workspace_id, title, *, expected_branch=None, guard=None):
        w = self.workspace(workspace_id)
        with repository_lock(w["root"]):
            w = self.workspace(workspace_id)
            w = self._validate(w)
            if expected_branch is not None and expected_branch != w["branch"]:
                raise Conflict("需求分支已变化，请刷新开发卡片。")
            if guard is not None and not guard():
                raise Conflict("开发操作已过期或授权已变化。")
            if git(w["path"], "status", "--porcelain"):
                git(w["path"], "add", "--all")
                git(w["path"], "commit", "-m", title or "完成并行开发需求")
            sha = git(w["path"], "rev-parse", "HEAD")
            rows = self.store._rows(
                "SELECT * FROM development_merges WHERE workspace_id=? "
                "AND branch=? AND source_sha=?",
                (workspace_id, w["branch"], sha),
            )
            if rows:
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
                        title or "并行开发需求",
                        "pending",
                    ),
                )
            return self.request(request_id)

    def _checks(self, path):
        commands = [["git", "diff", "--check", "HEAD^", "HEAD"]]
        commands += getattr(self.settings, "development_check_commands", [])
        logs = []
        for argv in commands:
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
            logs.append(f"{' '.join(argv)}: exit {run.returncode}\n{run.stdout}\n{run.stderr}")
            if run.returncode:
                return False, "\n".join(logs)[-6000:]
        try:
            self._clean(path)
        except Conflict as exc:
            return False, "\n".join(logs + [str(exc)])[-6000:]
        return True, "\n".join(logs)[-6000:]

    def prepare(self, request_id):
        r = self.request(request_id)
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
            try:
                git(r["root"], "worktree", "add", "-b", branch, str(path), target_sha)
                merge = git(
                    path,
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    f"Merge: {r['title']}",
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
                    ok, detail = self._checks(str(path))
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

    def recheck(self, request_id):
        """Validate manual conflict repairs without discarding their integration worktree."""
        r = self.request(request_id)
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
            ok, detail = self._checks(str(path))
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
    ):
        r = self.request(request_id)
        with repository_lock(r["root"]):
            r = self.request(request_id)
            if r["status"] == "merged":
                return r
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
                    self._clean(target_path)
                    git(target_path, "merge", "--ff-only", r["result_sha"])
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
