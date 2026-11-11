import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from .config import Settings
from .detector import Detector
from .models import Agent, Observation, RawWindow, ScreenState, Status
from .projects import normalize_directory
from .storage import Conflict, Store
from .windows import CloseUncertain, InputError, same_window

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
        self.launch_lock = threading.Lock()
        self.runtimes = {}
        self.last_error = ""
        self.last_tick_at = None
        self.passive_cursor = 0

    def refresh(self):
        with self.lock:
            terminals = self.store.sync_windows(self.backend.enumerate())
            if hasattr(self.backend, "window_gone"):
                for request in self.store._rows(
                    "SELECT * FROM terminal_close_requests "
                    "WHERE status IN ('pending','requested','uncertain')"
                ):
                    if self.backend.window_gone(RawWindow(**json.loads(request["identity"]))):
                        self.store.finish_close(request["request_id"], "closed")
            return terminals

    def create_terminal(
        self,
        project_id,
        request_id,
        display_name=None,
        *,
        directory=None,
        expected_directory=None,
        guard=None,
        agent=None,
    ):
        if agent not in (None, "codex", "claude"):
            raise ValueError("不支持的 Agent 类型")
        # Only launch starts serialize. Sampling does not wait for wt.exe to return.
        with self.launch_lock:
            with self.lock:
                if guard is not None and not guard():
                    raise Conflict("终端操作已过期或授权已撤销。")
                existing = self.store._rows(
                    "SELECT * FROM terminal_launches WHERE request_id=?", (request_id,)
                )
                if not existing:
                    directory, _ = normalize_directory(
                        self.store.get_project(project_id)["directory"] if project_id else directory
                    )
                    if expected_directory is not None and directory != expected_directory:
                        raise Conflict("项目目录已变化，请重新选择项目后创建终端。")
                launch, new = self.store.reserve_launch(
                    project_id,
                    request_id,
                    display_name,
                    directory=directory,
                    agent=agent,
                    startup_command=getattr(self.settings, f"{agent}_command") if agent else "",
                )
            if new:
                try:
                    if launch["agent"]:
                        self.backend.launch_terminal(
                            launch["directory"], launch["marker"], command=launch["startup_command"]
                        )
                    else:
                        self.backend.launch_terminal(launch["directory"], launch["marker"])
                except subprocess.TimeoutExpired:
                    self.store.fail_launch(request_id, uncertain=True)
                except (OSError, subprocess.SubprocessError):
                    self.store.fail_launch(request_id)
            return self.store.get_launch(request_id)

    def close_terminal(self, terminal_id, request_id, identity, *, guard=None):
        with self.lock:
            if guard is not None and not guard():
                raise Conflict("终端操作已过期或授权已撤销。")
            existing = self.store._rows(
                "SELECT * FROM terminal_close_requests WHERE request_id=?", (request_id,)
            )
            if existing:
                if existing[0]["terminal_id"] != terminal_id:
                    raise Conflict("关闭请求已用于其他终端")
                return existing[0]
            terminal = self.store.get_terminal(terminal_id)
            expected = RawWindow(**identity)
            if not terminal["present"] or not same_window(expected, raw_window(terminal)):
                raise Conflict("终端已关闭或窗口身份已变化，请重新选择。")
            request, new = self.store.claim_close(terminal_id, request_id, identity)
            if not new:
                return request
            try:
                self.backend.close_terminal(expected)
            except CloseUncertain:
                return self.store.finish_close(
                    request_id, "uncertain", "关闭结果尚未确认，请在电脑上检查；不会自动重试。"
                )
            except (InputError, OSError):
                return self.store.finish_close(
                    request_id,
                    "rejected",
                    "无法安全关闭：请确认窗口只有一个标签和窗格、没有弹窗且身份未变化。",
                )
            except Exception:
                return self.store.finish_close(
                    request_id, "uncertain", "关闭结果尚未确认，请在电脑上检查；不会自动重试。"
                )
            return self.store.finish_close(request_id, "requested")

    def recover_close(self, terminal_id, request_id, identity, *, guard=None):
        with self.lock:
            if guard is not None and not guard():
                raise Conflict("操作已过期或授权已撤销。")
            request = self.store.get_close_request(request_id)
            expected = RawWindow(**identity)
            terminal = self.store.get_terminal(terminal_id)
            if (
                request["terminal_id"] != terminal_id
                or request["status"] not in {"pending", "requested", "uncertain"}
                or not terminal["present"]
                or not same_window(expected, raw_window(terminal))
                or not same_window(expected, RawWindow(**json.loads(request["identity"])))
            ):
                raise Conflict("关闭保护状态或窗口身份已变化，请刷新。")
            age = (
                datetime.now().astimezone() - datetime.fromisoformat(request["created_at"])
            ).total_seconds()
            if age < 30:
                raise Conflict("关闭请求仍可能处理，请等待30秒后，在电脑取消关闭提示再解除保护。")
            screen = self.backend.capture(expected)
            observation = self.detector.detect(screen)
            if (
                not screen.readable
                or screen.tabs != 1
                or screen.panes != 1
                or screen.blocked
                or observation.state != ScreenState.READY
                or observation.confidence < self.settings.minimum_confidence
            ):
                raise Conflict("请先在电脑上取消关闭提示，并确认终端输入区空闲。")
            return self.store.finish_close(request_id, "cancelled")

    def history_screenshot(self, terminal_id, agent):
        with self.lock:
            with self.store.lock:
                terminal = next(
                    (t for t in self.store.list_terminals() if t["terminal_id"] == terminal_id),
                    None,
                )
                if (
                    not terminal
                    or not terminal["visible"]
                    or terminal["agent"] != agent
                    or terminal["screen_state"] != ScreenState.READY
                    or terminal["confidence"] < self.settings.minimum_confidence
                    or terminal["current_task_id"]
                    or self.store.closing_terminal(terminal_id)
                ):
                    raise Conflict("多屏截图需要终端空闲、没有任务占用，请稍后刷新再试。")
                try:
                    age = (
                        datetime.now().astimezone() - datetime.fromisoformat(terminal["updated_at"])
                    ).total_seconds()
                except (ValueError, TypeError):
                    age = float("inf")
                if not 0 <= age <= max(45, self.settings.poll_seconds * 4):
                    raise Conflict("终端采样已过期，请刷新后再截取多屏。")
                self.store.capturing_windows.add(terminal_id)
            try:
                observation = self.detector.detect(self.backend.capture(raw_window(terminal)))
                if (
                    observation.agent != agent
                    or observation.state != ScreenState.READY
                    or observation.confidence < self.settings.minimum_confidence
                ):
                    raise Conflict("终端当前未处于空闲状态，请稍后刷新再截取多屏。")
                return self.backend.history_screenshot(raw_window(terminal))
            finally:
                with self.store.lock:
                    self.store.capturing_windows.discard(terminal_id)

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
            tasks = {task["terminal_id"]: task for task in self.store.active_tasks()}
            present = {terminal["terminal_id"] for terminal in terminals}
            for terminal_id, task in tasks.items():
                if terminal_id not in present:
                    self._advance_safely(task, {})
            priority = [t for t in terminals if t["terminal_id"] in tasks]
            passive = sorted(
                (t for t in terminals if t["terminal_id"] not in tasks),
                key=lambda terminal: terminal["terminal_id"],
            )
            if tasks and passive:
                index = self.passive_cursor % len(passive)
                self.passive_cursor = index + 1
                passive = [passive[index]]
            observations = {}
            for terminal in priority + passive:
                try:
                    observation = self.detector.detect(self.backend.capture(raw_window(terminal)))
                    self.store.observation(terminal["terminal_id"], observation)
                    observations[terminal["terminal_id"]] = observation
                except Exception:
                    log.warning("Window sampling failed: %s", terminal["terminal_id"])
                if task := tasks.get(terminal["terminal_id"]):
                    self._advance_safely(task, observations)
            active = {task["task_id"] for task in self.store.active_tasks()}
            self.runtimes = {key: value for key, value in self.runtimes.items() if key in active}
            from .models import now_iso

            self.last_tick_at = now_iso()

    def _advance_safely(self, task, observations):
        task_id = task["task_id"]
        runtime = self.runtimes.setdefault(task_id, Runtime(self.clock(), self.clock()))
        try:
            self._advance(task, runtime, observations)
        except Exception as exc:
            log.error("Task %s stopped: %s", task_id, type(exc).__name__)
            reason = "operation uncertain; inspect terminal; input will not be retried"
            if isinstance(exc, InputError):
                reason += f"; {exc}"
            self.store.transition(task_id, Status.NEEDS_MANUAL_CHECK, reason)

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
        completed_marker = (
            ready
            and desired
            and runtime.sent is not None
            and task["agent"] == Agent.CODEX
            and self.detector.has_new_completion(
                runtime.baseline, observation.text, task["instruction"]
            )
        )
        if (
            ready
            and desired
            and (runtime.saw_running or completed_marker)
            and observation.text != runtime.baseline
        ):
            if self.detector.has_new_error(runtime.baseline, observation.text):
                change(
                    Status.FAILED,
                    "new task error marker detected before ready prompt; inspect terminal",
                )
                return
            runtime.unknown_since = None
            if runtime.stable(observation.text) >= self.settings.stable_samples:
                screenshot, screenshot_error = None, ""
                try:
                    screenshot = self.backend.screenshot(raw_window(terminal))
                except Exception as exc:
                    screenshot_error = f"window screenshot unavailable ({type(exc).__name__})"
                    log.warning("Task %s screenshot failed (%s)", task_id, type(exc).__name__)
                self.store.transition(
                    task_id,
                    Status.COMPLETED,
                    (
                        "new Codex Worked for marker and stable agent prompt confirmed"
                        if completed_marker
                        else "execution observed; changed output and stable agent prompt confirmed"
                    ),
                    result_summary=self.detector.result_excerpt(
                        runtime.baseline, observation.text, task["instruction"]
                    ),
                    screenshot=screenshot,
                    screenshot_error=screenshot_error,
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
        if task["input_kind"] == "command":
            self.store.observation(
                task["terminal_id"],
                Observation(
                    Agent.UNKNOWN,
                    ScreenState.UNKNOWN,
                    0,
                    "native command sent; awaiting fresh terminal sample",
                ),
            )
            self.store.transition(
                task_id,
                Status.COMMAND_SENT,
                "native command input sent; terminal response is not an execution success check",
            )

    def cancel(self, task_id):
        with self.lock:
            return self.store.transition(
                task_id, Status.CANCELLED, "tracking cancelled; agent was not interrupted"
            )

    def release(self, task_id, reason):
        with self.lock:
            return self.store.release(task_id, reason)

    def force_release(self, task_id, terminal_id, reason):
        with self.lock:
            task = self.store.force_release(task_id, terminal_id, reason)
            self.runtimes.pop(task_id, None)
            return task
