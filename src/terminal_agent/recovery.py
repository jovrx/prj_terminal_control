"""Durable, serial recovery of interrupted requests sharing one usage allowance."""

import json
import re
from datetime import UTC, datetime

from .detector import TOOL_PROGRESS
from .models import FLEET_GROUP_SOURCE, Agent, RawWindow, ScreenState, Status

CONTINUE_PROMPT = (
    "继续刚才因模型请求错误中断的任务。先核对已完成的步骤和当前执行结果，"
    "从未完成处继续，避免重复执行已成功的操作。"
)
RECOVERY_STATES = {Status.WAITING_RECOVERY, Status.RECOVERING}
PERMANENT_ERROR = re.compile(
    r"(?i)insufficient_quota|billing|payment required|balance|credits? exhausted|"
    r"(?:API error|status)[ :]+(?:401|403)|unauthorized|invalid.{0,8}(?:api.?key|token)|"
    r"余额不足|欠费|账户.{0,4}(?:停用|禁用)"
)
REQUEST_ERROR = re.compile(
    r"(?i)^(?:[\s!✕×⚠■⎿│●]+)?(?:"
    r"(?:you['’]ve |you have )?hit your (?:usage )?limit\b|"
    r"(?:usage|rate) limit (?:reached|exceeded)|"
    r"(?:API error|error|model request failed|request failed|unexpected status)[:\s].*"
    r"(?:\b429\b|\b50[0234]\b|\b529\b|too many requests|rate.?limit|"
    r"usage.?limit|timed? out|timeout|connection|network|overloaded|temporarily unavailable)|"
    r"(?:stream disconnected|connection (?:error|reset)|network error|request timed out)\b|"
    r"unable to connect to (?:API|server)\b|error sending request\b|"
    r"(?:模型请求|API请求|请求)(?:失败|超时)|(?:当前周期)?(?:用量|使用量|额度).{0,6}(?:超限|达到上限)"
    r")"
)
REQUEST_FAILURE = re.compile(
    r"(?im)^[\s•●!✕×⚠■⎿│]*(?:API error|error|fatal|model request failed|request failed)[:\s]"
)


def initialize_recovery(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS recovery_schedule (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), step INTEGER NOT NULL DEFAULT 0,
            next_at REAL, inflight TEXT, draining INTEGER NOT NULL DEFAULT 0,
            sequence INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO recovery_schedule(singleton) VALUES(1);
        CREATE TABLE IF NOT EXISTS task_recoveries (
            id INTEGER PRIMARY KEY, task_id TEXT NOT NULL UNIQUE REFERENCES tasks,
            since REAL NOT NULL, last_attempt INTEGER NOT NULL DEFAULT 0,
            attempted_at REAL, active_seconds REAL NOT NULL, baseline TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS recovery_notifications (
            id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
            app_id TEXT NOT NULL, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
            payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0, delivered_at TEXT
        );
    """)


def recovery_text(payload):
    when = (
        datetime.fromtimestamp(payload["occurred_at"], UTC)
        .astimezone()
        .isoformat(timespec="seconds")
    )
    return (
        f"TermLooper · {payload['recovery_label']}\n"
        f"项目：{payload['project_name']}\n终端：{payload['terminal_name']}\n"
        f"任务：{payload['task_id']}\n发生时间：{when}\n{payload['summary']}"
    )


def record_notice(store, task_id, event, summary, occurred_at):
    task = store.get_task(task_id)
    if task["source"] == FLEET_GROUP_SOURCE:
        return
    terminal = store.get_terminal(task["terminal_id"])
    project = store.get_project(terminal["project_id"]) if terminal["project_id"] else None
    payload = task | {
        "recovery_event": event,
        "recovery_label": {
            "interrupted": "执行中断，等待自动恢复",
            "recovered": "已恢复执行",
            "stopped": "自动恢复已停止，需要人工处理",
        }[event],
        "summary": summary,
        "occurred_at": occurred_at,
        "project_name": project["name"] if project else "未分组",
        "terminal_name": terminal["display_name"] or terminal["title"] or terminal["terminal_id"],
    }
    # Do not put instructions, screen text, or credentials into notification payloads.
    payload = {
        key: payload[key]
        for key in (
            "task_id",
            "agent",
            "terminal_id",
            "status",
            "started_at",
            "sent_at",
            "completed_at",
            "duration_seconds",
            "time_basis",
            "summary",
            "recovery_event",
            "recovery_label",
            "occurred_at",
            "project_name",
            "terminal_name",
        )
    }
    encoded = json.dumps(payload, ensure_ascii=False)
    route = store.feishu_task_route(task_id)
    if route:
        store.db.execute(
            "INSERT INTO recovery_notifications(task_id,app_id,user_id,chat_id,payload) "
            "VALUES(?,?,?,?,?)",
            (task_id, route["app_id"], route["user_id"], route["chat_id"], encoded),
        )
        if event == "stopped":
            store.db.execute(
                "UPDATE feishu_task_routes SET last_status=? WHERE task_id=?",
                (task["status"], task_id),
            )
    else:
        store.db.execute("INSERT INTO outbox(task_id,payload) VALUES(?,?)", (task_id, encoded))


class AutomaticRecovery:
    def __init__(self, manager, wall_clock):
        self.manager, self.store, self.wall_clock = manager, manager.store, wall_clock
        self.ready_samples = {}

    def schedule(self):
        return self.store._rows("SELECT * FROM recovery_schedule WHERE singleton=1")[0]

    def entry(self, task_id):
        rows = self.store._rows("SELECT * FROM task_recoveries WHERE task_id=?", (task_id,))
        return rows[0] if rows else None

    def temporary_error(self, baseline, text, instruction=""):
        # Only new, CLI-shaped errors close to the current input count. Ignore code and echoes.
        candidates, fenced = [], False
        added = set(self.manager.detector.new_lines(baseline, text))
        echoed = {line.strip() for line in instruction.splitlines()}
        for line in text.splitlines():
            if line.strip().startswith("```"):
                fenced = not fenced
                continue
            if not fenced and line in added and line.strip() not in echoed:
                candidates.append(line)
        candidates = candidates[-12:]
        tail = "\n".join(candidates)
        if PERMANENT_ERROR.search(tail):
            return False
        errors = [i for i, line in enumerate(candidates) if REQUEST_ERROR.search(line)]
        if not errors:
            return False
        # Use the same recovery/completion boundaries as terminal failure detection.
        return self.manager.detector.has_new_error(
            baseline, text, instruction, error_rule=REQUEST_ERROR
        )

    def _delay(self, step):
        settings = self.manager.settings
        minimum, maximum = settings.recovery_min_minutes, settings.recovery_max_minutes
        return min(maximum, [minimum, minimum * 1.5, minimum * 2, maximum][min(step, 3)]) * 60

    def _set_due(self, due):
        self.store.db.execute("UPDATE recovery_schedule SET next_at=?", (due,))
        self.store.db.execute(
            "UPDATE tasks SET recovery_next_at=? WHERE status='WAITING_RECOVERY'", (due,)
        )

    def _stop(self, task, reason):
        self.store.transition(
            task["task_id"],
            Status.NEEDS_MANUAL_CHECK,
            reason,
            notify=False,
            recovery_notice=self._notice("stopped", reason),
        )
        self.ready_samples.pop(task["task_id"], None)

    def _notice(self, event, summary):
        return {"event": event, "summary": summary, "occurred_at": self.wall_clock()}

    def _ready(self, task, observation):
        return (
            observation is not None
            and observation.agent == task["agent"]
            and observation.state == ScreenState.READY
            and observation.confidence >= self.manager.settings.minimum_confidence
        )

    def _budget_exhausted(self, task):
        if task["recovery_attempts"] < self.manager.settings.recovery_max_attempts:
            return False
        self._stop(task, "已达到本任务自动恢复次数上限，请人工检查。")
        return True

    def handle(self, task, runtime, observation):
        """Own waiting/probing tasks; intercept only explicit temporary request failures."""
        task_id, now = task["task_id"], self.wall_clock()
        recovering = task["status"] in RECOVERY_STATES
        terminal = self.store.get_terminal(task["terminal_id"])
        if recovering:
            entry = self.entry(task_id)
            if not entry:
                self._stop(task, "恢复记录缺失，请检查终端。")
                return True
            runtime.created = self.manager.clock() - entry["active_seconds"]
            runtime.sent = runtime.sent if runtime.sent is not None else self.manager.clock()
            runtime.baseline = entry["baseline"]
        if (
            runtime.sent is not None and task["input_kind"] == "task" and observation
            and observation.agent == task["agent"]
            and observation.state in {ScreenState.READY, ScreenState.ERROR}
            and observation.confidence >= self.manager.settings.minimum_confidence
        ):
            reason = self.manager.detector.manual_blocker(
                runtime.baseline, observation.text, task["instruction"]
            )
            if reason:
                if recovering:
                    self._stop(task, reason)
                else:
                    self.store.transition(task_id, Status.NEEDS_MANUAL_CHECK, reason)
                return True
        if recovering:
            if not self.manager.settings.auto_recovery:
                self._stop(task, "自动恢复已关闭，请人工检查终端。")
                return True
            if not terminal["present"]:
                self._stop(task, "终端已关闭，自动恢复停止。")
                return True
            if now - entry["since"] >= self.manager.settings.recovery_max_wait_hours * 3600:
                self._stop(task, "已达到自动恢复最长等待时间，请人工处理。")
                return True
            if observation and (
                observation.agent not in {task["agent"], Agent.UNKNOWN}
                or observation.state == ScreenState.APPROVAL
            ):
                self._stop(task, "Agent 已退出、切换或等待人工确认，自动恢复停止。")
                return True
            if task["status"] == Status.RECOVERING:
                if (
                    observation
                    and observation.agent == task["agent"]
                    and observation.state == ScreenState.BUSY
                ):
                    runtime.saw_running = True
                turn = self.manager.hooks.turn(task_id)
                if self._ready(task, observation) and self.temporary_error(
                    runtime.baseline, observation.text
                ):
                    self._failed_attempt(task, observation.text)
                elif turn and turn["fresh"] and turn["event"] in {"failed", "interrupted"}:
                    if turn["event"] == "failed":
                        if runtime.hook_failure_since is None:
                            runtime.hook_failure_since = self.manager.clock()
                        if self.manager.clock() - runtime.hook_failure_since < 10:
                            return True  # StopFailure may precede the terminal redraw.
                        if (
                            self._ready(task, observation)
                            and observation.text == runtime.baseline
                            and self.temporary_error("", observation.text)
                        ):
                            self._failed_attempt(task, observation.text)
                            return True
                    self._stop(task, "恢复尝试收到失败或中断事件，请人工检查终端。")
                elif observation and PERMANENT_ERROR.search(
                    "\n".join(self.manager.detector.new_lines(runtime.baseline, observation.text))
                ):
                    self._stop(task, "恢复尝试出现账户或鉴权错误，请人工处理。")
                elif observation and self._progress(task, runtime, observation):
                    self._recovered(task, runtime)
                elif now - entry["attempted_at"] >= 120:
                    self._stop(task, "恢复指令已发送，但两分钟内未确认有效进展，请检查终端。")
                return True
            if self._budget_exhausted(task):
                return True
            if observation and observation.state == ScreenState.BUSY:
                self._stop(task, "等待期间终端开始执行，已停止自动输入，请人工确认执行状态。")
                return True
            if observation and self._progress(task, runtime, observation):
                self._stop(task, "等待期间出现新的执行进展，已停止自动输入，请人工确认任务状态。")
                return True
            if self._ready(task, observation) and terminal["visible"]:
                old_text, since, count = self.ready_samples.get(task_id, ("", now, 0))
                self.ready_samples[task_id] = (
                    (observation.text, since, count + 1)
                    if old_text == observation.text
                    else (observation.text, now, 1)
                )
            else:
                self.ready_samples.pop(task_id, None)
            return True
        if (
            not self.manager.settings.auto_recovery
            or runtime.sent is None
            or task["input_kind"] != "task"
            or not self._ready(task, observation)
            or not self.temporary_error(runtime.baseline, observation.text, task["instruction"])
        ):
            return False
        if self._budget_exhausted(task):
            return True
        with self.store.transaction():
            schedule = self.schedule()
            waiting = self.store._rows(
                "SELECT 1 FROM tasks WHERE status IN ('WAITING_RECOVERY','RECOVERING')"
            )
            due = (
                schedule["next_at"]
                if waiting and schedule["next_at"] is not None
                else now + self._delay(0)
            )
            if waiting and (schedule["draining"] or schedule["inflight"]):
                due = now + self._delay(0)
                self.store.db.execute("UPDATE recovery_schedule SET step=0,draining=0")
                self._set_due(due)
            self.store.db.execute(
                "INSERT INTO task_recoveries(task_id,since,active_seconds,baseline) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(task_id) DO UPDATE SET since=excluded.since, "
                "active_seconds=excluded.active_seconds,baseline=excluded.baseline,last_attempt=0,"
                "attempted_at=NULL",
                (task_id, now, self.manager.clock() - runtime.created, observation.text),
            )
            self.store.db.execute(
                "UPDATE tasks SET recovery_started_at=?,recovery_next_at=? WHERE task_id=?",
                (now, due, task_id),
            )
            if not waiting:
                self.store.db.execute(
                    "UPDATE recovery_schedule SET step=0,draining=0,inflight=NULL"
                )
                self._set_due(due)
        self.store.transition(
            task_id,
            Status.WAITING_RECOVERY,
            "临时模型请求错误，等待自动恢复。",
            notify=False,
            recovery_notice=self._notice(
                "interrupted",
                f"请求失败，已加入共用额度恢复队列，下次尝试时间：{self._time(due)}。",
            ),
        )
        runtime.reset_completion()
        return True

    @staticmethod
    def _time(value):
        return datetime.fromtimestamp(value, UTC).astimezone().isoformat(timespec="seconds")

    def _failed_attempt(self, task, baseline):
        if self._budget_exhausted(task):
            return
        self.store.transition(
            task["task_id"],
            Status.WAITING_RECOVERY,
            "恢复尝试仍报请求错误，继续轮换等待。",
            notify=False,
        )
        with self.store.transaction():
            schedule = self.schedule()
            step = 0 if schedule["draining"] else min(schedule["step"] + 1, 3)
            self.store.db.execute(
                "UPDATE recovery_schedule SET step=?,inflight=NULL,draining=0", (step,)
            )
            self.store.db.execute(
                "UPDATE task_recoveries SET baseline=? WHERE task_id=?", (baseline, task["task_id"])
            )
            self._set_due(self.wall_clock() + self._delay(step))
        self.ready_samples.pop(task["task_id"], None)

    def _progress(self, task, runtime, observation):
        if (
            observation.agent != task["agent"]
            or observation.confidence < self.manager.settings.minimum_confidence
        ):
            return False
        turn = self.manager.hooks.turn(task["task_id"])
        if turn and turn["fresh"] and turn["event"] == "resumed":
            return True  # A correlated PostToolUse, not UserPromptSubmit.
        added = "\n".join(self.manager.detector.new_lines(runtime.baseline, observation.text))
        if PERMANENT_ERROR.search(added) or self.temporary_error(
            runtime.baseline, observation.text
        ):
            return False
        if TOOL_PROGRESS.search(added):
            return True
        if REQUEST_FAILURE.search(added):
            return False
        response = [
            line.strip()
            for line in added.splitlines()
            if line.strip()
            and line.strip() not in CONTINUE_PROMPT.splitlines()
            and not self.manager.detector.rules["codex_complete"].fullmatch(line)
            and not self.manager.detector.rules["busy"].search(line)
            and not self.manager.detector.rules["error"].search(line)
            and not self.manager.detector.rules["codex_identity"].search(line)
            and not self.manager.detector.rules["claude_identity"].search(line)
            and line.strip() not in {"›", "❯"}
        ]
        return self._ready(task, observation) and (
            (
                response
                and (
                    self.manager.detector.has_new_completion(
                        runtime.baseline, observation.text, CONTINUE_PROMPT
                    )
                    or (
                        task["agent"] == Agent.CLAUDE
                        and (runtime.saw_running or re.search(r"(?m)^\s*●\s+\S", added))
                    )
                )
            )
            or (
                turn
                and turn["fresh"]
                and turn["event"] == "completed"
                and self.manager.detector.has_command_response(
                    runtime.baseline, observation.text, CONTINUE_PROMPT
                )
            )
        )

    def _recovered(self, task, runtime):
        entry = self.entry(task["task_id"])
        runtime.created = self.manager.clock() - entry["active_seconds"]
        runtime.unknown_since = None
        runtime.saw_running = True
        runtime.reset()
        runtime.reset_completion()
        self.store.transition(
            task["task_id"],
            Status.RUNNING,
            "自动恢复已确认：观察到正常响应或工具执行。",
            notify=False,
            recovery_notice=self._notice(
                "recovered",
                f"已确认恢复执行，本次等待 {int(self.wall_clock() - entry['since'])} 秒。",
            ),
        )
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE tasks SET recovery_next_at=NULL WHERE task_id=?", (task["task_id"],)
            )
            schedule = self.schedule()
            due = schedule["next_at"] or 0
            cooling_down = due > self.wall_clock()
            self.store.db.execute(
                "UPDATE recovery_schedule SET step=0,inflight=NULL,draining=?",
                (0 if cooling_down else 1,),
            )
            self._set_due(due if cooling_down else self.wall_clock() + 10)

    def tick(self, observations):
        schedule, now = self.schedule(), self.wall_clock()
        if schedule["inflight"]:
            if self.store.get_task(schedule["inflight"])["status"] == Status.RECOVERING:
                return
            with self.store.transaction():
                self.store.db.execute("UPDATE recovery_schedule SET inflight=NULL,draining=0")
                self._set_due(now + self._delay(schedule["step"]))
            return
        if schedule["next_at"] is None or now < schedule["next_at"]:
            return
        candidates = self.store._rows(
            "SELECT r.* FROM task_recoveries r JOIN tasks t USING(task_id) "
            "WHERE t.status='WAITING_RECOVERY' ORDER BY r.last_attempt,r.since,r.id"
        )
        for entry in candidates:
            task = self.store.get_task(entry["task_id"])
            observation = observations.get(task["terminal_id"])
            sample = self.ready_samples.get(task["task_id"])
            if (
                not self._ready(task, observation)
                or not sample
                or sample[2] < 2
                or now - sample[1] < 5
            ):
                continue
            terminal = self.store.get_terminal(task["terminal_id"])
            if (
                not terminal["visible"]
                or not terminal["present"]
                or self.store.closing_terminal(task["terminal_id"])
                or task["terminal_id"] in self.store.capturing_windows
            ):
                continue
            if not self.store.task_target_matches(task, terminal):
                self._stop(task, "终端项目已变化，已停止自动恢复。")
                continue
            # Commit intent before input; a restart requires inspection, never replay.
            self.store.transition(
                task["task_id"],
                Status.RECOVERING,
                "已开始一次自动恢复尝试，等待有效进展。",
                notify=False,
            )
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE recovery_schedule SET inflight=?,sequence=sequence+1",
                    (task["task_id"],),
                )
                self.store.db.execute(
                    "UPDATE task_recoveries SET "
                    "last_attempt=(SELECT sequence FROM recovery_schedule),"
                    "attempted_at=?,baseline=? WHERE task_id=?",
                    (now, observation.text, task["task_id"]),
                )
                self.store.db.execute(
                    "UPDATE tasks SET recovery_attempts=recovery_attempts+1,"
                    "recovery_next_at=NULL WHERE task_id=?",
                    (task["task_id"],),
                )
                # New input gets a new Hook turn key; old callbacks must not complete it.
                self.store.db.execute(
                    "DELETE FROM agent_hook_turns WHERE task_id=?", (task["task_id"],)
                )
            runtime = self.manager.runtimes[task["task_id"]]
            runtime.baseline = observation.text
            runtime.sent = self.manager.clock()
            runtime.hook_failure_since = None
            runtime.saw_running = False
            runtime.reset_completion()

            def guard(screen, task=task, observation=observation):
                return (
                    self._ready(task, self.manager.detector.detect(screen))
                    and screen.text == observation.text
                )

            try:
                self.manager.backend.send(
                    RawWindow(**{k: terminal[k] for k in RawWindow.__dataclass_fields__}),
                    CONTINUE_PROMPT,
                    guard,
                    detector_rules=self.manager.settings.detector_rules,
                )
                self.store.audit(
                    task["task_id"], task["terminal_id"], "recovery_sent", "continue request sent"
                )
            except Exception:
                self._stop(task, "恢复指令输入结果不确定，已停止自动输入，请人工检查。")
            return
