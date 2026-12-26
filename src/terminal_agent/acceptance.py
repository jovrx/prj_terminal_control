"""Shared contract for agent turns in sequential plans (not ordinary terminal tasks)."""

import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import psutil

from . import review, verification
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
    verification.initialize(store)
    review.initialize(store)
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
        "SELECT a.evidence,r.verdict,r.category FROM version_attempts a "
        "LEFT JOIN version_reviews r USING(task_id) WHERE a.run_id=? AND a.step_no=? "
        "AND a.verdict='FAIL' ORDER BY a.rowid DESC LIMIT 1",
        (step["run_id"], step["step_no"]),
    )
    if not rows:
        return ""
    if rows[0]["verdict"] == "FAIL":
        hint = review.CATEGORIES.get(rows[0]["category"], "复查需求与测试")
        return f"独立审查退回：{hint}。"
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


def task_checkout(store, task, root):
    """Resolve the managed checkout after checking the terminal's task target."""
    if task["development_workspace"]:
        rows = store._rows(
            "SELECT path FROM development_workspaces WHERE workspace_id=? "
            "AND project_id=? AND branch=?",
            (task["development_workspace"], task["task_project_id"], task["development_branch"]),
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


class MissingUpstream(Conflict):
    """Stop before dispatch; no task or workspace reservation is retained."""


class Acceptance:
    """Execute only operator-configured, project-pinned checks, outside scheduler locks."""

    def __init__(self, store, settings):
        self.store, self.settings = store, settings
        self.shutdown = threading.Event()

    @staticmethod
    def fingerprint(policy):
        if not policy:
            return ""
        # Preserve hashes of pending, command-only checks from older installations.
        exclude = {"minimum_level", "test_commands", "functional_commands",
                   "reviewer_terminal_id", "reviewer_agent"} if policy.minimum_level == 1 else set()
        return hashlib.sha256(policy.model_dump_json(exclude=exclude).encode()).hexdigest()

    def dispatch(self, request, source, *, run_id=None, step_no=None, required_heads=()):
        with self.store.transaction():
            terminal = self.store.get_terminal(request.terminal_id)
            policy = self.settings.autonomous_checks.get(terminal["project_id"])
            level = policy.minimum_level if policy else 1
            if level >= 2:
                if len(self.with_commit_notice(request.instruction)) > 1000:
                    raise Conflict("版本内容含分支提交说明超过 1000 字符，请缩短需求。")
                request = TaskRequest.model_validate({
                    **request.model_dump(),
                    "instruction": self.with_commit_notice(request.instruction),
                })
            task, _ = self.store.create_task(request, source=source)
            if level == 5:
                if len(review.prompt(task, {"base": "0" * 64, "head": "0" * 64})) > 1000:
                    raise Conflict("独立审查指令含提交范围超过 1000 字符，请缩短版本需求。")
                review.bind(self.store, task, policy)
            initial = {}
            if level >= 2:
                try:
                    initial = verification.baseline(
                        self.store, self.directory(task, policy),
                        self.settings.development_target_branch, run_id, step_no,
                    )
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    raise Conflict("无法核对 L2 Git 工作区，未派发任务。") from exc
            if required_heads:
                from .development import git

                if level < 2:
                    raise MissingUpstream("核对上游提交需要本项目配置 L2 或更高验收等级。")
                directory = self.directory(task, policy)
                for head in required_heads:
                    result = git(
                        directory,
                        "merge-base",
                        "--is-ancestor",
                        head,
                        initial["start_head"],
                        check=False,
                    )
                    if result.returncode:
                        raise MissingUpstream(
                            f"工作区未包含上游提交 {head} 或无法核对，请处理后恢复。"
                        )
            self.store.db.execute(
                "INSERT INTO version_evidence(task_id,run_id,step_no,policy,minimum_level,git_json)"
                " VALUES(?,?,?,?,?,?)",
                (
                    task["task_id"],
                    run_id,
                    step_no,
                    self.fingerprint(policy),
                    level,
                    json.dumps(initial),
                ),
            )
            return task

    @staticmethod
    def with_commit_notice(instruction):
        return "仅在当前开发分支提交本版变更，保持工作区干净，不推送、不合并。\n" + instruction

    def ready_for_input(self, task):
        proof = verification.snapshot(self.store, task["task_id"])
        if not proof:
            return True
        policy = self.settings.autonomous_checks.get(task["task_project_id"])
        if proof["policy"] != self.fingerprint(policy):
            return False
        if proof["minimum_level"] < 2:
            return True
        try:
            initial = json.loads(proof["git_json"])
            current = verification.checkout_state(
                self.directory(task, policy), self.settings.development_target_branch,
            )
            return current == (initial["branch"], initial["start_head"])
        except (Conflict, NotFound, OSError, ValueError, subprocess.SubprocessError):
            return False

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
            review.cancel(self.store, task_id)
            self.store.db.execute(
                "UPDATE version_checks SET status='BLOCKED',evidence=evidence||?,updated_at=? "
                "WHERE task_id=? AND status IN ('PENDING','REVIEWING')",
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
            policy = self.settings.autonomous_checks.get(task["task_project_id"])
            proof = verification.snapshot(self.store, task["task_id"])
            if proof and proof["policy"] != self.fingerprint(policy):
                self.cancel(task["task_id"])
                return "BLOCKED", "派发后的验收配置已变化，需人工核对。"
            strict = policy and policy.minimum_level >= 2
            if strict and not proof:
                self.cancel(task["task_id"])
                return "BLOCKED", "缺少 Git 基线，不能判定验收通过。"
            if rows:
                row = rows[0]
                if row["status"] == "REVIEWING":
                    return self._review(task, policy, proof, row)
                if row["status"] == "PASS" and strict:
                    if policy.minimum_level == 5 and not self.store._rows(
                        "SELECT 1 FROM version_reviews WHERE task_id=? AND verdict='PASS' "
                        "AND review_task_id IS NOT NULL", (task["task_id"],),
                    ):
                        return "BLOCKED", "缺少独立审查通过记录。"
                    try:
                        verification.verify_delta(
                            self.directory(task, policy), json.loads(proof["git_json"]),
                        )
                        if not verification.valid_checks(
                            json.loads(proof["checks_json"]), policy, len(policy.checks()),
                        ):
                            return "BLOCKED", "缺少必需的命令验收记录。"
                    except (Conflict, NotFound, OSError, ValueError, subprocess.SubprocessError):
                        return "BLOCKED", "验收完成后目标或 Git 证据已变化。"
                return row["status"], row["evidence"]
            if not policy or (not strict and not policy.checks()):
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

    def _review(self, task, policy, proof, row):
        try:
            delta = json.loads(proof["git_json"])
            if not verification.valid_checks(
                json.loads(proof["checks_json"]), policy, len(policy.checks()),
            ):
                raise Conflict("缺少功能验收记录。")
            active = self.store._rows(
                "SELECT 1 FROM version_reviews r JOIN tasks t ON t.task_id=r.review_task_id "
                "WHERE r.task_id=? AND t.completed_at IS NULL", (task["task_id"],),
            )
            if not active:
                verification.verify_delta(self.directory(task, policy), delta)
            result, note = review.poll(self.store, task, policy, delta)
            if result == "PENDING":
                return result, ""
        except (Conflict, NotFound, OSError, ValueError, subprocess.SubprocessError):
            review.cancel(self.store, task["task_id"])
            result, note = "BLOCKED", "审查终端不可用、证据缺失或 Git 目标变化，需人工核对。"
        self.store.db.execute(
            "UPDATE version_checks SET status=?,evidence=evidence||?,updated_at=? WHERE task_id=?",
            (result, note, now_iso(), task["task_id"]),
        )
        return result, row["evidence"] + note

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
        return task_checkout(self.store, task, root)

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
            policy.checks()[index][1],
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
        proof = verification.snapshot(self.store, task_id)
        checks, delta = [], {}
        status, message = "BLOCKED", "验收配置或项目已变化，请人工核对。"
        prefix = ""
        try:
            if not policy or self.fingerprint(policy) != row["policy"]:
                return
            if proof:
                checks = json.loads(proof["checks_json"])
                delta = json.loads(proof["git_json"])
            directory = self.directory(task, policy)
            strict = policy.minimum_level >= 2
            if strict:
                if not proof or not verification.valid_checks(checks, policy, index):
                    message = "缺少必需的验收证据。"
                    return
                if not index:
                    delta = verification.capture_delta(directory, delta)
                    prefix = f"L1 Agent: PASS · L2 Git: {delta['file_count']} 个变更文件\n"
                else:
                    verification.verify_delta(directory, delta)
            if not policy.checks():
                status, message = "PASS", "Git 验收通过"
                return
            level = policy.checks()[index][0]
            if strict:
                prefix += f"L{level} "
            code = self._run_command(task_id, policy, index, directory)
            if code is None:
                message = "验收已中断，请人工核对。"
            elif self.directory(task, policy) == directory:
                if strict:
                    verification.verify_delta(directory, delta)
                message = f"exit {code}"
                checks.append({
                    "number": index + 1, "level": level, "exit_code": code,
                    "seconds": round(time.monotonic() - started, 3),
                })
                status = "FAIL" if code else (
                    "PASS" if index + 1 == len(policy.checks()) else "PENDING"
                )
                if status == "PASS" and policy.minimum_level == 5:
                    status = "REVIEWING"
        except subprocess.TimeoutExpired:
            message = "验收超时，需人工核对。"
        except (Conflict, NotFound, OSError, ValueError, subprocess.SubprocessError) as exc:
            message = f"验收无法执行，请核对目录、分支及提交变更：{type(exc).__name__}"
        finally:
            elapsed = time.monotonic() - started
            evidence = f"{prefix}#{index + 1} {message} ({elapsed:.2f}s)\n"
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE version_checks SET status='BLOCKED',evidence=evidence||?,updated_at=? "
                    "WHERE task_id=? AND status='CANCELLING'",
                    ("验收已取消。", now_iso(), task_id),
                )
                changed = self.store.db.execute(
                    "UPDATE version_checks SET status=?,position=position+1,evidence=evidence||?,"
                    "updated_at=? WHERE task_id=? AND status='RUNNING'",
                    (status, evidence, now_iso(), task_id),
                ).rowcount
                if changed:
                    self.store.db.execute(
                        "UPDATE version_evidence SET git_json=?,checks_json=? WHERE task_id=?",
                        (json.dumps(delta), json.dumps(checks), task_id),
                    )
