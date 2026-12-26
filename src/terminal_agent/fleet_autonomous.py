"""Persist sequential development plans and dispatch their work through the fleet gateway."""

import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .acceptance import attempts, record_attempt, repair_hint, verdict, version_instruction
from .autonomous import ATTENTION_TASK_STATES
from .models import Status, TaskRequest, now_iso
from .roadmap import MAX_INSTRUCTION_LENGTH, MAX_STEPS, MAX_TITLE_LENGTH, planning_instruction
from .storage import Conflict, NotFound

TARGET = ("machine_id", "project_id", "terminal_id", "agent")
OWNER = ("app_id", "user_id", "chat_id")
ACTIVE = "status NOT IN ('COMPLETED','CANCELLED')"
SOURCE = "fleet_autonomous"


class RoadmapStep(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    instruction: str = Field(min_length=1, max_length=MAX_INSTRUCTION_LENGTH)

    @field_validator("title", "instruction")
    @classmethod
    def safe_text(cls, value):
        return TaskRequest.safe_text(value)


class FleetAutonomous:
    def __init__(self, gateway):
        self.gateway, self.store = gateway, gateway.store
        with self.store.lock:
            self.store.db.executescript("""
                CREATE TABLE IF NOT EXISTS fleet_autonomous_runs (
                    run_id TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                    machine_id TEXT NOT NULL, project_id TEXT NOT NULL, terminal_id TEXT NOT NULL,
                    agent TEXT NOT NULL, machine_name TEXT NOT NULL, project_name TEXT NOT NULL,
                    terminal_name TEXT NOT NULL, roadmap_mode TEXT NOT NULL,
                    status TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                    notified INTEGER NOT NULL DEFAULT -1, next_attempt REAL NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS fleet_autonomous_terminal
                    ON fleet_autonomous_runs(machine_id,terminal_id)
                    WHERE status NOT IN ('COMPLETED','CANCELLED');
                CREATE TABLE IF NOT EXISTS fleet_autonomous_steps (
                    run_id TEXT NOT NULL REFERENCES fleet_autonomous_runs ON DELETE CASCADE,
                    step_no INTEGER NOT NULL, title TEXT NOT NULL, instruction TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    task_id TEXT UNIQUE REFERENCES fleet_tasks ON DELETE SET NULL,
                    result_summary TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(run_id,step_no)
                );
            """)

            columns = self.store.db.execute("PRAGMA table_info(fleet_autonomous_runs)")
            if "target_stamp" not in {row[1] for row in columns}:
                self.store.db.execute(
                    "ALTER TABLE fleet_autonomous_runs ADD COLUMN target_stamp TEXT"
                )

    def authorized(self, key, target=None):
        return self.gateway.feishu_authorized(key, target)

    def revoke_group_runs(self, app_id, chat_id):
        for run in self.store._rows(
            "SELECT * FROM fleet_autonomous_runs WHERE app_id=? AND chat_id=? AND " + ACTIVE,
            (app_id, chat_id),
        ):
            if not self.authorized(tuple(run[field] for field in OWNER), run):
                self._change(run["run_id"], "CANCELLED", "项目群绑定或操作权限已变更。")

    def _run(self, run_id):
        rows = self.store._rows("SELECT * FROM fleet_autonomous_runs WHERE run_id=?", (run_id,))
        if not rows:
            raise NotFound("多机自动开发计划不存在。")
        return rows[0]

    def detail(self, run_id, key):
        with self.store.lock:
            run = self._run(run_id)
            if tuple(run[field] for field in OWNER) != key:
                raise Conflict("此自动开发计划不属于当前飞书会话。")
            run["attempts"] = attempts(self.store, run_id)
            run["steps"] = self.store._rows(
                "SELECT s.*,t.status AS task_status FROM fleet_autonomous_steps s "
                "LEFT JOIN fleet_tasks t USING(task_id) WHERE s.run_id=? AND s.step_no>=0 "
                "ORDER BY s.step_no",
                (run_id,),
            )
            return run

    def active(self, key, selection):
        rows = self.store._rows(
            "SELECT run_id FROM fleet_autonomous_runs WHERE app_id=? AND user_id=? AND chat_id=? "
            "AND machine_id=? AND project_id=? AND terminal_id=? AND " + ACTIVE,
            (*key, *(selection[field] for field in TARGET[:3])),
        )
        return self.detail(rows[0]["run_id"], key) if rows else None

    def _target(self, target, *, roadmap_mode=""):
        machine, project, terminal = (target[field] for field in TARGET[:3])
        name, project, terminal = self.gateway.target(
            machine,
            project,
            terminal,
            require_ready=False,
        )
        if terminal.agent != target["agent"]:
            raise Conflict("目标终端的 Agent 已变化，请重新选择。")
        if machine != self.store.machine_id:
            _, _, controls, roadmap, _, _, acceptance = self.gateway.snapshots[machine]
            if not controls or not acceptance or (roadmap_mode and not roadmap):
                raise Conflict("目标执行节点需要更新后才能执行此自动开发计划。")
        if not terminal.target_stamp:
            raise Conflict("请更新执行节点并确认目标工作区。")
        return name, project, terminal

    def create(self, key, selection, submission, *, steps=(), roadmap_mode="", count=None):
        run_id = f"fleet-run-{submission}"
        with self.store.transaction():
            if not self.authorized(key, selection):
                raise Conflict("飞书授权或机器人绑定已变化。")
            try:
                return self.detail(run_id, key)
            except NotFound:
                pass
            name, project, terminal = self._target(selection, roadmap_mode=roadmap_mode)
            machine, project_id, terminal_id, agent = (selection[field] for field in TARGET)
            if self.store._rows(
                "SELECT 1 FROM fleet_autonomous_runs WHERE machine_id=? AND terminal_id=? AND "
                + ACTIVE,
                (machine, terminal_id),
            ):
                raise Conflict("此终端已有未完成的多机自动开发计划。")
            if not terminal.ready:
                raise Conflict("目标终端当前不可接收任务。")
            status = "PLANNING" if roadmap_mode else "RUNNING"
            self.store.db.execute(
                "INSERT INTO fleet_autonomous_runs("
                "run_id,app_id,user_id,chat_id,machine_id,project_id,terminal_id,agent,"
                "machine_name,project_name,terminal_name,roadmap_mode,status,updated_at,"
                "target_stamp) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    *key,
                    machine,
                    project_id,
                    terminal_id,
                    agent,
                    name,
                    project.name,
                    terminal.name,
                    roadmap_mode,
                    status,
                    now_iso(),
                    terminal.target_stamp,
                ),
            )
            if roadmap_mode:
                instruction = (
                    planning_instruction(count)
                    if roadmap_mode == "plan"
                    else ("读取项目根目录的 ROADMAP.md")
                )
                self.store.db.execute(
                    "INSERT INTO fleet_autonomous_steps(run_id,step_no,title,instruction) "
                    "VALUES(?,-1,?,?)",
                    (run_id, "准备路线图", instruction),
                )
            else:
                self._insert_steps(run_id, steps)
            self._dispatch(self._run(run_id), self._current(run_id))
            return self.detail(run_id, key)

    def _insert_steps(self, run_id, steps):
        if not 1 <= len(steps) <= MAX_STEPS:
            raise Conflict(f"版本数量必须是 1 到 {MAX_STEPS} 个。")
        versions = [RoadmapStep.model_validate(step) for step in steps]
        for number, step in enumerate(versions, 1):
            try:
                version_instruction(number, len(versions), step.title, step.instruction)
            except ValueError as exc:
                raise Conflict(str(exc)) from exc
        self.store.db.executemany(
            "INSERT INTO fleet_autonomous_steps(run_id,step_no,title,instruction) VALUES(?,?,?,?)",
            [(run_id, index, step.title, step.instruction) for index, step in enumerate(versions)],
        )

    def _current(self, run_id):
        rows = self.store._rows(
            "SELECT * FROM fleet_autonomous_steps WHERE run_id=? AND status!='COMPLETED' "
            "ORDER BY step_no LIMIT 1",
            (run_id,),
        )
        return rows[0] if rows else None

    def _change(self, run_id, status, error="", *, force=False):
        self.store.db.execute(
            "UPDATE fleet_autonomous_runs SET status=?,last_error=?,updated_at=?,"
            "revision=revision+1,next_attempt=0 WHERE run_id=? "
            "AND (? OR status!=? OR last_error!=?)",
            (status, error, now_iso(), run_id, force, status, error),
        )

    def _dispatch(self, run, step):
        prep = step["step_no"] == -1
        instruction = step["instruction"]
        if not prep:
            total = self.store.db.execute(
                "SELECT COUNT(*) FROM fleet_autonomous_steps WHERE run_id=? AND step_no>=0",
                (run["run_id"],),
            ).fetchone()[0]
            instruction = version_instruction(
                step["step_no"] + 1, total, step["title"], instruction,
                repair=repair_hint(self.store, step),
            )
        key = tuple(run[field] for field in OWNER)
        if not self.authorized(key, run):
            raise Conflict("飞书授权或机器人绑定已变化。")
        task_id = self.gateway.enqueue(
            SOURCE,
            key,
            uuid.uuid4().hex,
            instruction,
            run,
            roadmap_mode=run["roadmap_mode"] if prep else "",
        )
        self.store.db.execute(
            "UPDATE fleet_autonomous_steps SET status='RUNNING',task_id=? "
            "WHERE run_id=? AND step_no=?",
            (task_id, run["run_id"], step["step_no"]),
        )
        self._change(run["run_id"], "PLANNING" if prep else "RUNNING", force=True)

    def accept_roadmap(self, report):
        if not report.roadmap or report.status != Status.COMPLETED:
            return
        rows = self.store._rows(
            "SELECT s.run_id FROM fleet_autonomous_steps s JOIN fleet_autonomous_runs r "
            "USING(run_id) WHERE s.task_id=? AND s.step_no=-1 AND r.status!='CANCELLED'",
            (report.task_id,),
        )
        if rows:
            try:
                self._insert_steps(rows[0]["run_id"], report.roadmap)
            except (Conflict, ValueError) as exc:
                self._change(rows[0]["run_id"], "FAILED", str(exc)[:500])

    def reconcile(self, machine_id):
        for run in self.store._rows(
            "SELECT * FROM fleet_autonomous_runs WHERE machine_id=? "
            "AND status IN ('PLANNING','RUNNING','WAITING_MANUAL','PAUSED')",
            (machine_id,),
        ):
            self._advance(run)

    def _advance(self, run):
        run_id = run["run_id"]
        step = self._current(run_id)
        paused = run["status"] == "PAUSED"
        if step and step["task_id"]:
            task = self.gateway.console_task(step["task_id"])
            if task["status"] == Status.COMPLETED:
                if step["step_no"] >= 0:
                    result = verdict(task["result"])
                    evidence = task["result"].rpartition("本机验收：")[2] or f"Agent: {result}"
                    repair = record_attempt(
                        self.store, step, result, evidence[-1500:],
                        self.gateway.node.manager.settings.autonomous_max_repairs,
                    )
                    if result != "PASS":
                        if repair:
                            self.store.db.execute(
                                "UPDATE fleet_autonomous_steps SET status='PENDING',task_id=NULL "
                                "WHERE run_id=? AND step_no=?", (run_id, step["step_no"]),
                            )
                            if not paused:
                                self._change(run_id, "RUNNING", force=True)
                                self._advance(self._run(run_id))
                        elif not paused:
                            state = "FAILED" if result == "FAIL" else "WAITING_MANUAL"
                            self._change(
                                run_id, state, f"版本未确认通过，请核对后重试。{evidence[-300:]}"
                            )
                        return
                if step["step_no"] == -1 and not self.store._rows(
                    "SELECT 1 FROM fleet_autonomous_steps WHERE run_id=? AND step_no>=0",
                    (run_id,),
                ):
                    if not paused:
                        self._change(run_id, "FAILED", "执行节点未返回可运行的路线图。")
                    return
                self.store.db.execute(
                    "UPDATE fleet_autonomous_steps SET status='COMPLETED',result_summary=? "
                    "WHERE run_id=? AND step_no=?",
                    (task["result"], run_id, step["step_no"]),
                )
                step = self._current(run_id)
                self._change(run_id, "PAUSED" if paused else "RUNNING", force=True)
            elif not paused:
                state = task["status"]
                if state in ATTENTION_TASK_STATES:
                    self._change(run_id, "WAITING_MANUAL", task["result"] or state)
                elif task["finished"]:
                    self._change(run_id, "FAILED", task["result"] or state)
                else:
                    self._change(run_id, "PLANNING" if step["step_no"] == -1 else "RUNNING")
                return
        if paused or (run["status"] == "WAITING_MANUAL" and step and not step["task_id"]):
            return
        if not step:
            self._change(run_id, "COMPLETED")
            return
        try:
            mode = run["roadmap_mode"] if step["step_no"] == -1 else ""
            _, _, terminal = self._target(run, roadmap_mode=mode)
            if terminal.target_stamp != run["target_stamp"]:
                self._change(
                    run_id, "WAITING_MANUAL",
                    "项目目录或工作区已变化，请恢复后重试。" if run["target_stamp"]
                    else "旧计划缺少目标快照，请取消并重新创建。",
                )
                return
            occupied = self.store._rows(
                "SELECT 1 FROM fleet_tasks WHERE machine_id=? AND terminal_id=? AND finished=0",
                (run["machine_id"], run["terminal_id"]),
            )
            if terminal.ready and not occupied:
                self._dispatch(run, step)
        except (Conflict, ValueError, NotFound) as exc:
            self._change(run_id, "FAILED", str(exc))

    def control(self, key, run_id, operation):
        with self.store.transaction():
            run = self.detail(run_id, key)
            if not self.authorized(key, run):
                raise Conflict("飞书授权或机器人绑定已变化。")
            if operation == "refresh" or run["status"] in {"COMPLETED", "CANCELLED"}:
                return run
            step = self._current(run_id)
            if operation == "pause":
                self._change(run_id, "PAUSED")
            elif operation == "cancel":
                if step and step["task_id"]:
                    self.gateway.request_stop(
                        self.gateway.console_task(step["task_id"]),
                        defer_until_online=True,
                    )
                self._change(run_id, "CANCELLED")
            elif operation == "resume" and run["status"] in {"PAUSED", "FAILED", "WAITING_MANUAL"}:
                if step and step["task_id"]:
                    task = self.gateway.console_task(step["task_id"])
                    needs_roadmap = step["step_no"] == -1 and not run["steps"]
                    unaccepted = step["step_no"] >= 0 and verdict(task["result"]) != "PASS"
                    if task["finished"] and (
                        task["status"] != Status.COMPLETED or needs_roadmap or unaccepted
                    ):
                        self.store.db.execute(
                            "UPDATE fleet_autonomous_steps SET status='PENDING',task_id=NULL "
                            "WHERE run_id=? AND step_no=?",
                            (run_id, step["step_no"]),
                        )
                status = "PLANNING" if step and step["step_no"] == -1 else "RUNNING"
                self._change(run_id, status)
                if self.gateway.online(run["machine_id"]):
                    self._advance(self._run(run_id))
            return self.detail(run_id, key)

    def pending_notice(self, app_id):
        rows = self.store._rows(
            "SELECT * FROM fleet_autonomous_runs WHERE app_id=? AND revision!=notified "
            "AND next_attempt<=? ORDER BY updated_at LIMIT 1",
            (app_id, self.gateway.clock()),
        )
        return rows[0] if rows else None

    def finish_notice(self, run, *, retry=False):
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE fleet_autonomous_runs SET notified=?,next_attempt=? "
                "WHERE run_id=? AND revision=?",
                (
                    run["notified"] if retry else run["revision"],
                    self.gateway.clock() + 2 if retry else 0,
                    run["run_id"],
                    run["revision"],
                ),
            )
