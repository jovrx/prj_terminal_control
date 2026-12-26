"""Persistent sequential development runs for unattended multi-version work."""

import json
import re
import time
import uuid

from .acceptance import (
    MissingUpstream,
    attempts,
    record_attempt,
    repair_hint,
    version_instruction,
)
from .models import STOPPED, Status, TaskRequest, now_iso
from .storage import Conflict, NotFound

TARGET_CHANGED = (
    "终端项目、目录或工作区已变化，请恢复后重试；旧计划缺少快照时请取消并重新创建。"
)
ATTENTION_TASK_STATES = {
    Status.WAITING_APPROVAL,
    Status.WAITING_RECOVERY,
    Status.RECOVERING,
    Status.NEEDS_MANUAL_CHECK,
}


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS autonomous_runs (
            run_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
            terminal_id TEXT NOT NULL REFERENCES terminals(terminal_id) ON DELETE CASCADE,
            agent TEXT NOT NULL,
            status TEXT NOT NULL,
            current_step INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS autonomous_steps (
            run_id TEXT NOT NULL REFERENCES autonomous_runs(run_id) ON DELETE CASCADE,
            step_no INTEGER NOT NULL,
            title TEXT NOT NULL,
            instruction TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            task_id TEXT REFERENCES tasks(task_id) ON DELETE SET NULL,
            result_summary TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY(run_id, step_no)
        );
        CREATE TABLE IF NOT EXISTS autonomous_dependencies (
            run_id TEXT NOT NULL REFERENCES autonomous_runs ON DELETE CASCADE,
            requires TEXT NOT NULL,
            PRIMARY KEY(run_id, requires)
        );
        CREATE INDEX IF NOT EXISTS autonomous_runs_project
            ON autonomous_runs(project_id, updated_at);
        CREATE INDEX IF NOT EXISTS autonomous_steps_task ON autonomous_steps(task_id);
    """)
    columns = {row[1] for row in store.db.execute("PRAGMA table_info(autonomous_runs)")}
    if "directory_key" not in columns:
        store.db.execute("ALTER TABLE autonomous_runs ADD COLUMN directory_key TEXT")
        store.db.execute(
            "UPDATE autonomous_runs SET directory_key=(SELECT directory_key FROM projects p "
            "WHERE p.project_id=autonomous_runs.project_id)"
        )
    for name, definition in (
        ("dependency_gate", "TEXT NOT NULL DEFAULT 'pass'"),
        ("scheduled_at", "REAL"), ("max_run_minutes", "INTEGER"), ("dispatch_until", "REAL"),
    ):
        if name not in columns:
            store.db.execute(f"ALTER TABLE autonomous_runs ADD COLUMN {name} {definition}")
    if "target_stamp" not in columns:
        # Historical runs have no proven checkout; do not infer one from today's binding.
        store.db.execute("ALTER TABLE autonomous_runs ADD COLUMN target_stamp TEXT")
    if "waiting_task" not in columns:
        store.db.execute("ALTER TABLE autonomous_runs ADD COLUMN waiting_task INTEGER DEFAULT 0")
    if "timeout_seconds" not in columns:
        store.db.execute("ALTER TABLE autonomous_runs ADD COLUMN timeout_seconds INTEGER")
        store.db.execute("""
            UPDATE autonomous_runs SET timeout_seconds=(
                SELECT t.timeout_seconds FROM autonomous_steps s JOIN tasks t USING(task_id)
                WHERE s.run_id=autonomous_runs.run_id AND s.step_no=0
            )
        """)


class AutonomousDevelopment:
    """Advance one persisted development step only after its task is complete."""

    def __init__(self, store, acceptance, *, wall_clock=time.time):
        self.store, self.acceptance = store, acceptance
        self.wall_clock = wall_clock

    def _run(self, run_id):
        rows = self.store._rows("SELECT * FROM autonomous_runs WHERE run_id=?", (run_id,))
        if not rows:
            raise NotFound("自动开发计划不存在")
        return rows[0]

    def _target_matches(self, run):
        project = self.store.get_project(run["project_id"])
        terminal = self.store.get_terminal(run["terminal_id"])
        return (
            terminal["project_id"] == run["project_id"]
            and project["machine_id"] == self.store.machine_id
            and project["directory_key"] == run["directory_key"]
            and bool(run["target_stamp"])
            and run["target_stamp"] == self.store.automation_targets(run["terminal_id"]).get(
                run["terminal_id"]
            )
        )

    def _steps(self, run_id):
        return self.store._rows(
            "SELECT s.*,c.status AS check_status FROM autonomous_steps s "
            "LEFT JOIN version_checks c USING(task_id) WHERE s.run_id=? ORDER BY s.step_no",
            (run_id,),
        )

    def _dependencies(self, run_id):
        # A removed predecessor must not silently unblock its dependents.
        parents = self.store._rows(
            "SELECT d.requires AS run_id, COALESCE(r.status,'MISSING') AS status,"
            "r.agent, r.terminal_id, a.verdict, e.minimum_level, e.git_json "
            "FROM autonomous_dependencies d LEFT JOIN autonomous_runs r ON d.requires=r.run_id "
            "LEFT JOIN autonomous_steps s ON s.run_id=r.run_id AND s.step_no=("
            "SELECT MAX(step_no) FROM autonomous_steps WHERE run_id=r.run_id) "
            "LEFT JOIN version_attempts a ON a.task_id=s.task_id AND a.run_id=s.run_id "
            "AND a.step_no=s.step_no LEFT JOIN version_evidence e ON e.task_id=s.task_id "
            "AND e.run_id=s.run_id AND e.step_no=s.step_no WHERE d.run_id=? ORDER BY d.rowid",
            (run_id,),
        )
        for parent in parents:
            data = parent.pop("git_json")
            if (parent["status"] == "COMPLETED" and parent["verdict"] == "PASS"
                    and (parent["minimum_level"] or 0) >= 2 and data):
                try:
                    delta = json.loads(data)
                except ValueError:
                    continue
                if (isinstance(delta, dict) and isinstance(delta.get("branch"), str)
                        and delta["branch"] and delta.get("commits") and delta.get("files")
                        and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", str(delta.get("head")))):
                    parent.update(branch=delta["branch"], head=delta["head"])
        return parents

    @staticmethod
    def _handoff(parents, gate):
        # Never forward upstream terminal output or executable expressions.
        notice = "已包含" if gate == "included" else "未确认包含"
        lines = [f"上游末版验收通过；本工作区{notice}下列提交。不要自动合并。"]
        for parent in parents:
            branch = parent["branch"]
            if not re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", branch):
                branch = "见计划记录"
            lines.append(f"{parent['run_id']} L{parent['minimum_level']} {branch} {parent['head']}")
        return "\n".join(lines) + "\n\n"

    def _report(self, run):
        run_id = run["run_id"]
        policy = self.store._rows(
            "SELECT minimum_level FROM version_policies WHERE run_id=?", (run_id,),
        )
        run["minimum_level"] = policy[0]["minimum_level"] if policy else None
        run["steps"] = self._steps(run_id)
        run["attempts"] = attempts(self.store, run_id)
        run["dependencies"] = self._dependencies(run_id)
        return run

    def detail(self, run_id):
        with self.store.lock:
            return self._report(self._run(run_id))

    def list(self, project_id=None):
        where = " WHERE project_id=?" if project_id else ""
        params = (project_id,) if project_id else ()
        with self.store.lock:
            runs = self.store._rows(
                "SELECT * FROM autonomous_runs" + where + " ORDER BY updated_at DESC", params
            )
            return [self._report(run) for run in runs]

    def create(
        self, project_id, terminal_id, agent, steps, timeout_seconds=None, *, depends_on=(),
        scheduled_at=None, max_run_minutes=None, dependency_gate="pass",
    ):
        if dependency_gate not in {"pass", "commit", "included"}:
            raise ValueError("未知前置条件。")
        if dependency_gate != "pass" and not depends_on:
            raise ValueError("提交条件需要至少一个前置计划。")
        start = self.wall_clock()
        if scheduled_at is not None:
            if scheduled_at <= start:
                raise ValueError("定时启动时间必须晚于当前时间。")
            start = scheduled_at
        if max_run_minutes is not None and not 1 <= max_run_minutes <= 10080:
            raise ValueError("派发时长必须在 1 到 10080 分钟之间。")
        project = self.store.get_project(project_id)
        terminal = self.store.get_terminal(terminal_id)
        if (
            terminal["project_id"] != project["project_id"]
            or project["machine_id"] != self.store.machine_id
        ):
            raise Conflict("终端不属于指定项目")
        if agent not in {"codex", "claude", "deepseek"}:
            raise ValueError("agent must be codex, claude or deepseek")
        if not steps:
            raise ValueError("至少需要一个版本步骤")
        for number, step in enumerate(steps, 1):
            version_instruction(number, len(steps), step["title"], step["instruction"])
        now = now_iso()
        run_id = "run-" + uuid.uuid4().hex[:12]
        with self.store.transaction():
            active = self.store._rows(
                "SELECT 1 FROM autonomous_runs WHERE terminal_id=? AND status IN ('RUNNING','PAUSED','WAITING_MANUAL')",  # noqa: E501
                (terminal_id,),
            )
            if active:
                raise Conflict("该终端已有未完成的自动开发计划")
            stamp = self.store.automation_targets(terminal_id).get(terminal_id)
            if not stamp:
                raise Conflict("无法确认终端项目或工作区。")
            self.store.db.execute(
                "INSERT INTO autonomous_runs(run_id,project_id,terminal_id,agent,status,"
                "current_step,last_error,created_at,updated_at,timeout_seconds,directory_key,"
                "target_stamp,scheduled_at,max_run_minutes,dispatch_until,dependency_gate) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    project_id,
                    terminal_id,
                    agent,
                    "RUNNING",
                    0,
                    "",
                    now,
                    now,
                    timeout_seconds,
                    project["directory_key"],
                    stamp,
                    scheduled_at,
                    max_run_minutes,
                    start + max_run_minutes * 60 if max_run_minutes else None,
                    dependency_gate,
                ),
            )
            policy = self.acceptance.settings.autonomous_checks.get(project_id)
            self.store.db.execute(
                "INSERT INTO version_policies VALUES(?,?,?)",
                (run_id, self.acceptance.fingerprint(policy),
                 policy.minimum_level if policy else 1),
            )
            # Only immutable edges to pre-existing runs: cycles cannot be introduced.
            for required in dict.fromkeys(depends_on):
                if required == run_id or not self.store._rows(
                    "SELECT 1 FROM autonomous_runs WHERE run_id=? AND project_id=? "
                    "AND directory_key=? AND status!='CANCELLED'",
                    (required, project_id, project["directory_key"]),
                ):
                    raise Conflict("前置计划不存在、已取消或不属于当前项目目录。")
                self.store.db.execute(
                    "INSERT INTO autonomous_dependencies VALUES(?,?)",
                    (run_id, required),
                )
            for number, step in enumerate(steps):
                self.store.db.execute(
                    "INSERT INTO autonomous_steps(run_id,step_no,title,instruction,status,updated_at) VALUES(?,?,?,?,?,?)",  # noqa: E501
                    (run_id, number, step["title"], step["instruction"], "PENDING", now),
                )
            self._enqueue_next(run_id)
        return self.detail(run_id)

    def _enqueue_next(self, run_id):
        run = self._run(run_id)
        steps = self._steps(run_id)
        pending = next((step for step in steps if step["status"] == "PENDING"), None)
        if pending is None:
            self._set_run(run_id, "COMPLETED", current_step=len(steps), last_error="")
            return
        now = self.wall_clock()
        if run["scheduled_at"] is not None and now < run["scheduled_at"]:
            return
        if run["dispatch_until"] is not None and now >= run["dispatch_until"]:
            self._set_run(
                run_id, "PAUSED", last_error="已到派发时限。手动恢复将开启同样时长的新窗口。"
            )
            return
        if not self._target_matches(run):
            self._set_run(run_id, "WAITING_MANUAL", last_error=TARGET_CHANGED)
            return
        policy = self.acceptance.settings.autonomous_checks.get(run["project_id"])
        saved = self.store._rows("SELECT policy FROM version_policies WHERE run_id=?", (run_id,))
        if saved and saved[0]["policy"] != self.acceptance.fingerprint(policy):
            self._set_run(
                run_id, "WAITING_MANUAL", last_error="验收配置变化，请恢复配置或重建计划。",
            )
            return
        gate = run["dependency_gate"]
        handoff, required_heads = "", ()
        if pending["step_no"] == 0 or gate != "pass":
            dependencies = self._dependencies(run_id)
            if gate != "pass" and not dependencies:
                self._set_run(run_id, "WAITING_MANUAL", last_error="缺少前置计划。")
                return
            for parent in dependencies:
                state = parent["status"]
                if state in {"FAILED", "CANCELLED", "MISSING", "WAITING_MANUAL"}:
                    self._set_run(
                        run_id,
                        "WAITING_MANUAL",
                        last_error=f"前置计划 {parent['run_id']} 被阻塞（{state}），请处理后恢复。",
                    )
                    return
                if state == "COMPLETED" and self.store._rows(
                    "SELECT 1 FROM autonomous_steps s LEFT JOIN version_attempts a USING(task_id) "
                    "WHERE s.run_id=? AND COALESCE(a.verdict,'')!='PASS' LIMIT 1",
                    (parent["run_id"],),
                ):
                    self._set_run(run_id, "WAITING_MANUAL", last_error="前置计划缺少验收记录。")
                    return
            if any(parent["status"] != "COMPLETED" for parent in dependencies):
                return
            if gate != "pass":
                if any(not parent.get("head") for parent in dependencies):
                    self._set_run(run_id, "WAITING_MANUAL", last_error="前置末版缺少 L2 提交证据。")
                    return
                handoff = self._handoff(dependencies, gate)
                if gate == "included":
                    required_heads = tuple(parent["head"] for parent in dependencies)
        instruction = version_instruction(
            pending["step_no"] + 1,
            len(steps),
            pending["title"],
            handoff + pending["instruction"],
            repair=repair_hint(self.store, pending),
        )
        try:
            task = self.acceptance.dispatch(
                TaskRequest(
                    agent=run["agent"],
                    terminal_id=run["terminal_id"],
                    instruction=instruction,
                    timeout_seconds=run["timeout_seconds"],
                ),
                required_heads=required_heads,
                source="autonomous", run_id=run_id, step_no=pending["step_no"],
            )
        except MissingUpstream as exc:
            self._set_run(run_id, "WAITING_MANUAL", last_error=str(exc))
            return
        now = now_iso()
        self.store.db.execute(
            "UPDATE autonomous_steps SET status='RUNNING',task_id=?,updated_at=? WHERE run_id=? AND step_no=?",  # noqa: E501
            (task["task_id"], now, run_id, pending["step_no"]),
        )
        self._set_run(run_id, "RUNNING", current_step=pending["step_no"], last_error="")

    def _set_run(self, run_id, status, *, current_step=None, last_error=None, waiting_task=False):
        fields = {"status": status, "updated_at": now_iso(), "waiting_task": waiting_task}
        if current_step is not None:
            fields["current_step"] = current_step
        if last_error is not None:
            fields["last_error"] = last_error
        assignments = ",".join(f"{key}=?" for key in fields)
        self.store.db.execute(
            f"UPDATE autonomous_runs SET {assignments} WHERE run_id=?",
            (*fields.values(), run_id),
        )

    def reconcile(self):
        for run in self.store._rows(
            "SELECT run_id FROM autonomous_runs WHERE status='RUNNING' OR waiting_task=1"
        ):
            with self.store.transaction():
                run = self._run(run["run_id"])
                if run["status"] != "RUNNING" and not run["waiting_task"]:
                    continue
                try:
                    self._advance(run["run_id"])
                except (NotFound, Conflict, ValueError) as exc:
                    self._set_run(run["run_id"], "FAILED", last_error=str(exc)[:500])

    def _advance(self, run_id, *, retry=False):
        current = next((s for s in self._steps(run_id) if s["status"] == "RUNNING"), None)
        if current is not None:
            task = self.store.get_task(current["task_id"])
            waiting = self._run(run_id)["waiting_task"]
            if task["status"] not in STOPPED and task["status"] in ATTENTION_TASK_STATES:
                if not waiting:
                    self._set_run(
                        run_id,
                        "WAITING_MANUAL",
                        last_error="当前版本需要人工处理",
                        waiting_task=True,
                    )
                return
            if waiting:
                self._set_run(run_id, "RUNNING", last_error="")
            if task["status"] not in STOPPED:
                return
            result, evidence = None, ""
            if task["status"] == Status.COMPLETED:
                result, evidence = self.acceptance.evaluate(task)
                if result in {"PENDING", "RUNNING", "CANCELLING"}:
                    return
                retry = (
                    record_attempt(
                        self.store,
                        current,
                        result,
                        evidence,
                        self.acceptance.settings.autonomous_max_repairs,
                    )
                    or retry
                )
            if result != "PASS":
                if not retry:
                    manual = result == "BLOCKED" or task["status"] in ATTENTION_TASK_STATES
                    reason = task["error"] or "验收未通过，请检查后重试当前版本。"
                    if result:
                        reason = f"验收未通过，请核对后重试当前版本。{evidence}"
                    self._set_run(
                        run_id, "WAITING_MANUAL" if manual else "FAILED", last_error=reason
                    )
                    return
                self.store.db.execute(
                    "UPDATE autonomous_steps SET status='PENDING',task_id=NULL,updated_at=? "
                    "WHERE run_id=? AND step_no=?",
                    (now_iso(), run_id, current["step_no"]),
                )
            else:
                self.store.db.execute(
                    "UPDATE autonomous_steps SET status='COMPLETED',result_summary=?,updated_at=? "
                    "WHERE run_id=? AND step_no=?",
                    (
                        task["result_summary"] or task["summary"] or "",
                        now_iso(),
                        run_id,
                        current["step_no"],
                    ),
                )
        self._enqueue_next(run_id)

    def pause(self, run_id):
        with self.store.transaction():
            run = self._run(run_id)
            if run["status"] == "RUNNING" or run["waiting_task"]:
                self._set_run(run_id, "PAUSED")
        return self.detail(run_id)

    def resume(self, run_id, timeout_seconds=None):
        with self.store.transaction():
            run = self._run(run_id)
            if run["status"] in {"COMPLETED", "CANCELLED"}:
                raise Conflict("该自动开发计划已经结束")
            if not self._target_matches(run):
                self._set_run(
                    run_id, "WAITING_MANUAL", last_error=TARGET_CHANGED
                )
                return self.detail(run_id)
            if self.store._rows(
                "SELECT 1 FROM autonomous_runs WHERE terminal_id=? AND run_id!=? "
                "AND status IN ('RUNNING','PAUSED','WAITING_MANUAL')",
                (run["terminal_id"], run_id),
            ):
                raise Conflict("该终端已有其他未完成的自动开发计划")
            now = self.wall_clock()
            if (
                run["status"] != "RUNNING" and run["dispatch_until"] is not None
                and now >= run["dispatch_until"]
            ):
                self.store.db.execute(
                    "UPDATE autonomous_runs SET dispatch_until=? WHERE run_id=?",
                    (now + run["max_run_minutes"] * 60, run_id),
                )
            if timeout_seconds is not None:
                self.store.db.execute(
                    "UPDATE autonomous_runs SET timeout_seconds=? WHERE run_id=?",
                    (timeout_seconds, run_id),
                )
            self._set_run(run_id, "RUNNING", last_error="")
            try:
                self._advance(run_id, retry=run["status"] in {"FAILED", "WAITING_MANUAL"})
            except ValueError as exc:
                self._set_run(run_id, "FAILED", last_error=str(exc)[:500])
        return self.detail(run_id)

    def cancel(self, run_id):
        with self.store.transaction():
            if self._run(run_id)["status"] in {"CANCELLED", "COMPLETED"}:
                return self.detail(run_id)
            current = next((s for s in self._steps(run_id) if s["status"] == "RUNNING"), None)
            if current and current["task_id"]:
                task = self.store.get_task(current["task_id"])
                self.acceptance.cancel(current["task_id"])
                if task["status"] not in STOPPED:
                    self.store.transition(
                        current["task_id"], Status.CANCELLED, "自动开发计划已取消"
                    )
            self._set_run(run_id, "CANCELLED", last_error="用户取消自动开发计划")
        return self.detail(run_id)
