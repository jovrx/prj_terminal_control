"""Shared contract for agent turns in sequential plans (not ordinary terminal tasks)."""

import contextlib
import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import psutil

from .models import TaskRequest, now_iso
from .storage import Conflict, NotFound

REPORT = (
    "末行单独写 TERMLOOPER: PASS 表示验收通过，"
    "失败写 TERMLOOPER: FAIL，需要人工确认写 TERMLOOPER: BLOCKED。"
)


def verdict(text):
    last = (text or "").strip().splitlines()[-1:]
    if last == ["TERMLOOPER: PASS"]:
        return "PASS"
    if last == ["TERMLOOPER: FAIL"]:
        return "FAIL"
    return "BLOCKED"


def version_instruction(number, total, title, body, *, repair=""):
    TaskRequest.safe_text(title)
    TaskRequest.safe_text(body)
    action = "修复上次失败并再验收。" if repair else "完成开发、测试和验收。"
    text = f"【自动开发版本 {number}/{total}：{title}】\n{action}{REPORT}\n\n{body}"
    limit = 1000
    if len(text) > limit:
        raise ValueError(f"第 {number} 版含验收说明超过 {limit} 字符，请缩短标题或正文。")
    if repair and len(text) + len(repair) + 1 <= limit:
        return text.replace("\n\n", f"\n{repair}\n\n", 1)
    return text


def task_verdict(store, task):
    saved = store.task_result_text(task)
    return verdict(saved["text"] if saved else "")


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS version_checks (
            task_id TEXT PRIMARY KEY REFERENCES tasks ON DELETE CASCADE,
            policy TEXT NOT NULL, status TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0,
            evidence TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS checks_pending ON version_checks(status,updated_at);
        CREATE TABLE IF NOT EXISTS version_attempts (
            task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, step_no INTEGER NOT NULL,
            verdict TEXT NOT NULL, evidence TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS attempts_run ON version_attempts(run_id,step_no);
    """)


def attempts(store, run_id):
    return store._rows("SELECT * FROM version_attempts WHERE run_id=? ORDER BY rowid", (run_id,))


def attempt_summary(run):
    history = run.get("attempts")
    if not history:
        return ""
    latest = history[-1]
    number = latest["step_no"]
    count = sum(item["step_no"] == number for item in history)
    return (
        f"版本 {number + 1} · 第 {count} 次验收 · {latest['verdict']}\n"
        + latest["evidence"].strip()[-400:]
    )


def repair_hint(store, step):
    rows = store._rows(
        "SELECT evidence FROM version_attempts WHERE run_id=? AND step_no=? AND "
        "verdict='FAIL' ORDER BY rowid DESC LIMIT 1",
        (step["run_id"], step["step_no"]),
    )
    if not rows:
        return ""
    # Never inject arbitrary terminal output, command arguments or remote text into a retry.
    codes = re.findall(r"#[0-9]{1,2} exit -?[0-9]{1,12}\b", rows[0]["evidence"])
    return f"上次检查：{codes[-1]}" if codes else "上次 Agent 报告失败。"


def record_attempt(store, step, result, evidence, limit):
    """Return true only for a new, retryable failure within the per-step budget."""
    inserted = store.db.execute(
        "INSERT OR IGNORE INTO version_attempts VALUES(?,?,?,?,?,?)",
        (step["task_id"], step["run_id"], step["step_no"], result, evidence, now_iso()),
    ).rowcount
    if not inserted or result != "FAIL" or not limit:
        return False
    failures = store.db.execute(
        "SELECT COUNT(*) FROM version_attempts WHERE run_id=? AND step_no=? AND verdict='FAIL'",
        (step["run_id"], step["step_no"]),
    ).fetchone()[0]
    return failures <= limit


class Acceptance:
    """Execute only operator-configured, project-pinned checks, outside scheduler locks."""

    def __init__(self, store, settings):
        self.store, self.settings = store, settings
        self.shutdown = threading.Event()

    @staticmethod
    def fingerprint(policy):
        return hashlib.sha256(policy.model_dump_json().encode()).hexdigest()

    def recover(self):
        # A crash between starting a process and recording its exit is ambiguous. Never replay it.
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE version_checks SET status='BLOCKED',evidence=evidence||?,updated_at=? "
                "WHERE status IN ('RUNNING','CANCELLING')",
                ("验收期间服务中断，需人工核对。", now_iso()),
            )

    def cancel(self, task_id):
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE version_checks SET status='BLOCKED',evidence=evidence||?,updated_at=? "
                "WHERE task_id=? AND status='PENDING'",
                ("验收已取消。", now_iso(), task_id),
            )
            self.store.db.execute(
                "UPDATE version_checks SET status='CANCELLING' WHERE "
                "task_id=? AND status='RUNNING'",
                (task_id,),
            )

    def evaluate(self, task):
        result = task_verdict(self.store, task)
        if result != "PASS":
            return result, f"Agent: {result}"
        with self.store.transaction():
            rows = self.store._rows(
                "SELECT * FROM version_checks WHERE task_id=?", (task["task_id"],)
            )
            if rows:
                row = rows[0]
                return row["status"], row["evidence"]
            policy = self.settings.autonomous_checks.get(task["task_project_id"])
            if not policy:
                return result, "Agent: PASS"
            if self.store._rows(
                "SELECT 1 FROM tasks WHERE terminal_id=? AND reserved=1 AND task_id!=?",
                (task["terminal_id"], task["task_id"]),
            ):
                return "BLOCKED", "终端已有其他任务，未执行验收。"
            self.store.db.execute(
                "INSERT INTO version_checks(task_id,policy,status,updated_at) "
                "VALUES(?,?,'PENDING',?)",
                (task["task_id"], self.fingerprint(policy), now_iso()),
            )
            return "PENDING", ""

    def directory(self, task, policy):
        terminal = self.store.get_terminal(task["terminal_id"])
        if not self.store.task_target_matches(task, terminal):
            raise ValueError("terminal changed")
        project = self.store.get_project(task["task_project_id"])
        root = policy.directory.resolve(strict=True)
        if project["machine_id"] != self.store.machine_id or root != Path(
            project["directory"]
        ).resolve(strict=True):
            raise ValueError("project changed")
        if task["development_workspace"]:
            rows = self.store._rows(
                "SELECT path FROM development_workspaces WHERE workspace_id=? "
                "AND project_id=? AND branch=?",
                (task["development_workspace"], project["project_id"], task["development_branch"]),
            )
            if not rows:
                raise ValueError("workspace changed")
            path = Path(rows[0]["path"]).resolve(strict=True)
            if not path.is_relative_to(root / ".worktrees"):
                raise ValueError("unexpected workspace")
            from .development import git, repository_root

            if (
                repository_root(str(path)) != root
                or git(path, "branch", "--show-current") != task["development_branch"]
            ):
                raise ValueError("workspace branch changed")
            return path
        return root

    def _run_command(self, task_id, policy, index, directory):
        def interrupted():
            return self.shutdown.is_set() or not self.store._rows(
                "SELECT 1 FROM version_checks WHERE task_id=? AND status='RUNNING'", (task_id,)
            )

        if interrupted():
            return None
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("TERMINAL_AGENT_", "FEISHU_"))
        }
        deadline = time.monotonic() + policy.timeout_seconds
        with subprocess.Popen(
            policy.commands[index],
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                while not interrupted():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired("acceptance", policy.timeout_seconds)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        return process.wait(timeout=min(remaining, 0.25))
            finally:
                if process.poll() is None:
                    with contextlib.suppress(psutil.Error):
                        for child in psutil.Process(process.pid).children(recursive=True):
                            with contextlib.suppress(psutil.Error):
                                child.kill()
                    process.kill()
        return None

    def tick(self):
        with self.store.transaction():
            rows = self.store._rows(
                "SELECT * FROM version_checks WHERE status='PENDING' ORDER BY "
                "updated_at,rowid LIMIT 1"
            )
            if not rows:
                return
            row = rows[0]
            task_id, index = row["task_id"], row["position"]
            task = self.store.get_task(task_id)
            policy = self.settings.autonomous_checks.get(task["task_project_id"])
            self.store.db.execute(
                "UPDATE version_checks SET status='RUNNING' WHERE task_id=?", (task_id,)
            )
        started = time.monotonic()
        status, message = "BLOCKED", "验收配置或项目已变化，请人工核对。"
        try:
            if policy and self.fingerprint(policy) == row["policy"]:
                directory = self.directory(task, policy)
                code = self._run_command(task_id, policy, index, directory)
                if code is None:
                    message = "验收已中断，请人工核对。"
                elif self.directory(task, policy) == directory:
                    message = f"exit {code}"
                    status = (
                        "FAIL"
                        if code
                        else ("PASS" if index + 1 == len(policy.commands) else "PENDING")
                    )
        except subprocess.TimeoutExpired:
            message = "验收超时，需人工核对。"
        except (Conflict, NotFound, OSError, ValueError, subprocess.SubprocessError) as exc:
            message = f"验收无法执行：{type(exc).__name__}"
        finally:
            elapsed = time.monotonic() - started
            evidence = f"#{index + 1} {message} ({elapsed:.2f}s)\n"
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE version_checks SET status='BLOCKED',evidence=evidence||?,updated_at=? "
                    "WHERE task_id=? AND status='CANCELLING'",
                    ("验收已取消。", now_iso(), task_id),
                )
                self.store.db.execute(
                    "UPDATE version_checks SET status=?,position=position+1,evidence=evidence||?,"
                    "updated_at=? WHERE task_id=? AND status='RUNNING'",
                    (status, evidence, now_iso(), task_id),
                )
