"""Persistent sequential development runs for unattended multi-version work."""

import uuid

from .models import STOPPED, Status, TaskRequest, now_iso
from .storage import Conflict, NotFound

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
        CREATE INDEX IF NOT EXISTS autonomous_runs_project
            ON autonomous_runs(project_id, updated_at);
        CREATE INDEX IF NOT EXISTS autonomous_steps_task ON autonomous_steps(task_id);
    """)


class AutonomousDevelopment:
    """Advance one persisted development step only after its task is complete."""

    def __init__(self, store):
        self.store = store
        with store.lock:
            initialize(store)

    def _run(self, run_id):
        rows = self.store._rows("SELECT * FROM autonomous_runs WHERE run_id=?", (run_id,))
        if not rows:
            raise NotFound("自动开发计划不存在")
        return rows[0]

    def _steps(self, run_id):
        return self.store._rows(
            "SELECT * FROM autonomous_steps WHERE run_id=? ORDER BY step_no", (run_id,)
        )

    def detail(self, run_id):
        run = self._run(run_id)
        run["steps"] = self._steps(run_id)
        return run

    def list(self, project_id=None):
        where = " WHERE project_id=?" if project_id else ""
        params = (project_id,) if project_id else ()
        runs = self.store._rows(
            "SELECT * FROM autonomous_runs" + where + " ORDER BY updated_at DESC", params
        )
        for run in runs:
            run["steps"] = self._steps(run["run_id"])
        return runs

    def create(self, project_id, terminal_id, agent, steps, timeout_seconds=None):
        project = self.store.get_project(project_id)
        terminal = self.store.get_terminal(terminal_id)
        if terminal["project_id"] != project["project_id"]:
            raise Conflict("终端不属于指定项目")
        if agent not in {"codex", "claude", "deepseek"}:
            raise ValueError("agent must be codex, claude or deepseek")
        if not steps:
            raise ValueError("至少需要一个版本步骤")
        now = now_iso()
        run_id = "run-" + uuid.uuid4().hex[:12]
        with self.store.transaction():
            active = self.store._rows(
                "SELECT 1 FROM autonomous_runs WHERE terminal_id=? AND status IN ('RUNNING','PAUSED','WAITING_MANUAL')",  # noqa: E501
                (terminal_id,),
            )
            if active:
                raise Conflict("该终端已有未完成的自动开发计划")
            self.store.db.execute(
                "INSERT INTO autonomous_runs(run_id,project_id,terminal_id,agent,status,current_step,last_error,created_at,updated_at) "  # noqa: E501
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (run_id, project_id, terminal_id, agent, "RUNNING", 0, "", now, now),
            )
            for number, step in enumerate(steps):
                self.store.db.execute(
                    "INSERT INTO autonomous_steps(run_id,step_no,title,instruction,status,updated_at) VALUES(?,?,?,?,?,?)",  # noqa: E501
                    (run_id, number, step["title"], step["instruction"], "PENDING", now),
                )
            self._enqueue_next(run_id, timeout_seconds=timeout_seconds)
        return self.detail(run_id)

    def _enqueue_next(self, run_id, *, timeout_seconds=None):
        run = self._run(run_id)
        steps = self._steps(run_id)
        pending = next((step for step in steps if step["status"] == "PENDING"), None)
        if pending is None:
            self._set_run(run_id, "COMPLETED", current_step=len(steps), last_error="")
            return
        label = f"自动开发版本 {pending['step_no'] + 1}/{len(steps)}：{pending['title']}"
        instruction = (
            f"【{label}】\n"
            "这是一个连续多版本开发计划中的当前版本。请在当前终端直接完成本版本，"
            "自行实现、运行测试、修复问题并验收；完成后不要等待用户输入，"
            "由 TermLooper 自动发送下一个版本。除非遇到必须人工决策、审批或无法解决的阻塞，"
            "否则不要停在中间步骤。\n\n"
            f"{pending['instruction']}"
        )
        task, _ = self.store.create_task(
            TaskRequest(
                agent=run["agent"],
                terminal_id=run["terminal_id"],
                instruction=instruction,
                timeout_seconds=timeout_seconds,
            ),
            source="autonomous",
        )
        now = now_iso()
        self.store.db.execute(
            "UPDATE autonomous_steps SET status='RUNNING',task_id=?,updated_at=? WHERE run_id=? AND step_no=?",  # noqa: E501
            (task["task_id"], now, run_id, pending["step_no"]),
        )
        self._set_run(run_id, "RUNNING", current_step=pending["step_no"], last_error="")

    def _set_run(self, run_id, status, *, current_step=None, last_error=None):
        fields = {"status": status, "updated_at": now_iso()}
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
        """Advance completed runs; safe to call after every terminal sampling tick."""
        for run in self.store._rows(
            "SELECT * FROM autonomous_runs WHERE status IN ('RUNNING','WAITING_MANUAL','FAILED')"
        ):
            steps = self._steps(run["run_id"])
            current = next((s for s in steps if s["status"] == "RUNNING"), None)
            if current is None:
                if run["status"] == "RUNNING":
                    self._enqueue_next(run["run_id"])
                continue
            task = self.store.get_task(current["task_id"]) if current["task_id"] else None
            if not task or task["status"] not in STOPPED:
                continue
            if task["status"] == Status.COMPLETED:
                with self.store.transaction():
                    self.store.db.execute(
                        "UPDATE autonomous_steps SET status='COMPLETED',result_summary=?,updated_at=? WHERE run_id=? AND step_no=?",  # noqa: E501
                        (
                            task["result_summary"] or task["summary"] or "",
                            now_iso(),
                            run["run_id"],
                            current["step_no"],
                        ),
                    )
                    self._set_run(
                        run["run_id"], "RUNNING", current_step=current["step_no"] + 1, last_error=""
                    )
                    self._enqueue_next(run["run_id"])
            elif task["status"] in ATTENTION_TASK_STATES:
                self._set_run(
                    run["run_id"],
                    "WAITING_MANUAL",
                    last_error=task["error"] or "当前版本需要人工处理",
                )
            else:
                self._set_run(
                    run["run_id"],
                    "FAILED",
                    last_error=task["error"] or task["summary"] or "版本任务失败",
                )

    def pause(self, run_id):
        run = self._run(run_id)
        if run["status"] == "RUNNING":
            with self.store.transaction():
                self._set_run(run_id, "PAUSED")
        return self.detail(run_id)

    def resume(self, run_id, timeout_seconds=None):
        run = self._run(run_id)
        if run["status"] in {"COMPLETED", "CANCELLED"}:
            raise Conflict("该自动开发计划已经结束")
        with self.store.transaction():
            current = next((s for s in self._steps(run_id) if s["status"] == "RUNNING"), None)
            active_current = False
            completed_current = False
            if current and current["task_id"]:
                task = self.store.get_task(current["task_id"])
                if task["status"] == Status.COMPLETED:
                    self.store.db.execute(
                        "UPDATE autonomous_steps SET status='COMPLETED',result_summary=?,updated_at=? "  # noqa: E501
                        "WHERE run_id=? AND step_no=?",
                        (
                            task["result_summary"] or task["summary"] or "",
                            now_iso(),
                            run_id,
                            current["step_no"],
                        ),
                    )
                    completed_current = True
                elif task["status"] in STOPPED:
                    self.store.db.execute(
                        "UPDATE autonomous_steps SET status='PENDING',task_id=NULL,updated_at=? "
                        "WHERE run_id=? AND step_no=?",
                        (now_iso(), run_id, current["step_no"]),
                    )
                else:
                    active_current = True
            self._set_run(
                run_id,
                "RUNNING",
                current_step=current["step_no"] + 1 if completed_current else None,
                last_error="",
            )
            if not active_current:
                self._enqueue_next(run_id, timeout_seconds=timeout_seconds)
        return self.detail(run_id)

    def cancel(self, run_id):
        self._run(run_id)
        with self.store.transaction():
            current = next((s for s in self._steps(run_id) if s["status"] == "RUNNING"), None)
            if current and current["task_id"]:
                task = self.store.get_task(current["task_id"])
                if task["status"] not in STOPPED:
                    self.store.transition(
                        current["task_id"], Status.CANCELLED, "自动开发计划已取消"
                    )
            self._set_run(run_id, "CANCELLED", last_error="用户取消自动开发计划")
        return self.detail(run_id)
