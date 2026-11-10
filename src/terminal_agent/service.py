import logging
import threading
import time
from dataclasses import dataclass

from .config import Settings
from .detector import Detector
from .models import Agent, RawWindow, ScreenState, Status
from .storage import Store

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    created: float
    phase_started: float
    sent: float | None = None
    baseline: str = ""
    saw_running: bool = False
    stable_text: str = ""
    stable_count: int = 0
    unknown_since: float | None = None

    def stable(self, text):
        self.stable_count = self.stable_count + 1 if text == self.stable_text else 1
        self.stable_text = text
        return self.stable_count

    def reset(self):
        self.stable_text, self.stable_count = "", 0


def raw_window(row):
    return RawWindow(**{name: row[name] for name in RawWindow.__dataclass_fields__})


class Manager:
    def __init__(self, settings: Settings, store: Store, backend, *, clock=time.monotonic):
        self.settings, self.store, self.backend, self.clock = settings, store, backend, clock
        self.detector = Detector(settings.detector_rules)
        self.lock = threading.RLock()
        self.runtimes = {}
        self.last_error = ""
        self.last_tick_at = None

    def refresh(self):
        with self.lock:
            return self.store.sync_windows(self.backend.enumerate())

    def tick(self):
        with self.lock:
            try:
                terminals = self.refresh()
            except Exception as exc:
                self.last_error = f"window enumeration failed ({type(exc).__name__})"
                log.error(self.last_error)
                for task in self.store.active_tasks():
                    self.store.transition(
                        task["task_id"],
                        Status.NEEDS_MANUAL_CHECK,
                        "window enumeration unavailable; monitoring stopped",
                    )
                return  # Enumeration failure must not mark every window as closed.
            self.last_error = ""
            observations = {}
            for terminal in terminals:
                try:
                    observation = self.detector.detect(self.backend.capture(raw_window(terminal)))
                    self.store.observation(terminal["terminal_id"], observation)
                    observations[terminal["terminal_id"]] = observation
                except Exception:
                    log.warning("Window sampling failed: %s", terminal["terminal_id"])
            for task in self.store.active_tasks():
                task_id = task["task_id"]
                runtime = self.runtimes.setdefault(task_id, Runtime(self.clock(), self.clock()))
                try:
                    self._advance(task, runtime, observations)
                except Exception as exc:
                    log.error("Task %s stopped: %s", task_id, type(exc).__name__)
                    self.store.transition(
                        task_id,
                        Status.NEEDS_MANUAL_CHECK,
                        "operation uncertain; inspect terminal; input will not be retried",
                    )
            active = {task["task_id"] for task in self.store.active_tasks()}
            self.runtimes = {key: value for key, value in self.runtimes.items() if key in active}
            from .models import now_iso

            self.last_tick_at = now_iso()

    def _advance(self, task, runtime, observations):
        task_id, status = task["task_id"], Status(task["status"])

        def change(new_status, reason):
            return self.store.transition(task_id, new_status, reason)

        now = self.clock()
        if now - runtime.created >= (task["timeout_seconds"] or self.settings.timeout_seconds):
            change(Status.TIMEOUT, "task time limit reached; agent may still be running")
            return
        terminal = self.store.get_terminal(task["terminal_id"])
        if not terminal["present"]:
            change(Status.FAILED, "target terminal closed")
            return
        observation = observations.get(task["terminal_id"])
        if observation is None:
            change(Status.NEEDS_MANUAL_CHECK, "cannot read target terminal")
            return
        if status in {Status.RECEIVED, Status.QUEUED}:
            change(Status.LOCATING, "target terminal located")
            status = Status.LOCATING
        if observation.state == ScreenState.ERROR:
            change(Status.FAILED, "agent error marker detected; inspect terminal")
            return
        if observation.state == ScreenState.APPROVAL:
            runtime.reset()
            runtime.unknown_since = None
            if status in {
                Status.STARTING_AGENT,
                Status.SENDING,
                Status.RUNNING,
                Status.WAITING_APPROVAL,
            }:
                change(Status.WAITING_APPROVAL, "agent requires user approval or login")
            else:
                change(Status.NEEDS_MANUAL_CHECK, "target is waiting for human interaction")
            return
        confident = observation.confidence >= self.settings.minimum_confidence
        ready = observation.state == ScreenState.READY and confident
        desired = observation.agent == task["agent"]
        if runtime.sent is not None and confident and observation.agent == Agent.SHELL:
            change(Status.FAILED, "agent exited to shell; inspect terminal")
            return
        if status == Status.LOCATING:
            if not ready or observation.agent not in {Agent.SHELL, task["agent"]}:
                change(Status.NEEDS_MANUAL_CHECK, "target busy, unknown, or different agent")
                return
            if runtime.stable(observation.text) < self.settings.stable_samples:
                return
            if observation.agent == Agent.SHELL:
                change(Status.STARTING_AGENT, "starting requested CLI in verified shell")
                runtime.phase_started = now
                self._send(
                    terminal, getattr(self.settings, f"{task['agent']}_command"), observation
                )
                self.store.audit(task_id, task["terminal_id"], "agent_start_command", task["agent"])
                runtime.reset()
                return
            self._dispatch(task, terminal, runtime, observation)
            return
        if status == Status.STARTING_AGENT:
            if now - runtime.phase_started >= self.settings.startup_seconds:
                change(
                    Status.NEEDS_MANUAL_CHECK, "CLI did not become ready before startup deadline"
                )
                return
            if ready and desired:
                if runtime.stable(observation.text) >= self.settings.stable_samples:
                    self._dispatch(task, terminal, runtime, observation)
            else:
                runtime.reset()
            return
        if status == Status.WAITING_APPROVAL and runtime.sent is None:
            change(
                Status.NEEDS_MANUAL_CHECK,
                "startup interaction resolved; resubmit only after manual inspection",
            )
            return
        if confident and desired and observation.state == ScreenState.BUSY:
            runtime.saw_running = True
            runtime.unknown_since = None
            runtime.reset()
            change(Status.RUNNING, "agent execution observed")
            return
        if ready and desired and runtime.saw_running and observation.text != runtime.baseline:
            if self.detector.has_new_error(runtime.baseline, observation.text):
                change(
                    Status.FAILED,
                    "new task error marker detected before ready prompt; inspect terminal",
                )
                return
            runtime.unknown_since = None
            if runtime.stable(observation.text) >= self.settings.stable_samples:
                self.store.transition(
                    task_id,
                    Status.COMPLETED,
                    "execution observed; changed output and stable agent prompt confirmed",
                    result_summary=self.detector.result_excerpt(
                        runtime.baseline, observation.text, task["instruction"]
                    ),
                )
            return
        runtime.reset()
        if runtime.unknown_since is None:
            runtime.unknown_since = now
        if now - runtime.unknown_since >= self.settings.unknown_seconds:
            change(Status.NEEDS_MANUAL_CHECK, "execution/completion cannot be reliably confirmed")

    def _send(self, terminal, text, expected):
        def guard(screen):
            current = self.detector.detect(screen)
            return (
                current.state == ScreenState.READY
                and current.agent == expected.agent
                and current.confidence >= self.settings.minimum_confidence
                and screen.text == expected.text
            )

        self.backend.send(raw_window(terminal), text, guard)

    def _dispatch(self, task, terminal, runtime, observation):
        task_id = task["task_id"]
        self.store.transition(task_id, Status.READY, "requested agent is ready")
        self.store.transition(
            task_id, Status.SENDING, "input attempt started; never automatically retry"
        )
        runtime.baseline = observation.text
        self._send(terminal, task["instruction"], observation)
        self.store.mark_sent(task_id)
        runtime.sent = self.clock()
        runtime.unknown_since = self.clock()
        runtime.reset()

    def cancel(self, task_id):
        with self.lock:
            return self.store.transition(
                task_id, Status.CANCELLED, "tracking cancelled; agent was not interrupted"
            )

    def release(self, task_id, reason):
        with self.lock:
            return self.store.release(task_id, reason)
