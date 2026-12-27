import json
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime

import psutil

from .agent_discovery import AGENTS, launch_command
from .command_catalog import DEVELOPMENT_RESET_COMMAND
from .config import Settings
from .detector import DRAFT_REASON, Detector
from .development_history import MERGE_ACTIONS, record
from .hook_store import HookStore
from .models import STOPPED, Agent, Observation, RawWindow, ScreenState, Status
from .parallel_development import SESSION_MARKER, parallel_command
from .projects import normalize_directory
from .sampling import SamplingMetrics
from .storage import Conflict, Store
from .terminal_names import git_branch
from .windows import CloseUncertain, InputError, ScreenshotProbeError, same_window

log = logging.getLogger(__name__)
UNCERTAIN_TRACKING = "execution state uncertain; monitoring continues"
MAX_CONCURRENT_WINDOW_READS = 3


@dataclass
class Runtime:
    created: float
    phase_started: float
    sent: float | None = None
    baseline: str = ""
    saw_running: bool = False
    saw_command_response: bool = False
    stable_text: str = ""
    stable_count: int = 0
    unknown_since: float | None = None
    completion_text: str = ""
    completion_count: int = 0
    completion_since: float | None = None
    hook_failure_since: float | None = None

    def stable(self, text):
        self.stable_count = self.stable_count + 1 if text == self.stable_text else 1
        self.stable_text = text
        return self.stable_count

    def reset(self):
        self.stable_text, self.stable_count = "", 0

    def reset_completion(self):
        self.completion_text = ""
        self.completion_count = 0
        self.completion_since = None


def raw_window(row):
    return RawWindow(**{name: row[name] for name in RawWindow.__dataclass_fields__})


class Manager:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        backend,
        *,
        clock=time.monotonic,
        wall_clock=time.time,
    ):
        self.settings, self.store, self.backend, self.clock = settings, store, backend, clock
        self.wall_clock = wall_clock
        self.detector = Detector(settings.detector_rules)
        self.sampling = SamplingMetrics()
        self.lock = threading.RLock()
        self.launch_lock = threading.Lock()
        self.runtimes = {}
        self.timeout_idle_samples = {}
        self.last_error = ""
        self.last_tick_at = None
        self.passive_cursor = 0
        self.title_attempts = {}
        self.title_directories = {}
        self.hooks = HookStore(store)
        from .development import Development

        self.development = Development(store, settings)
        from .recovery import AutomaticRecovery

        self.recovery = AutomaticRecovery(self, wall_clock)
        from .acceptance import Acceptance
        from .autonomous import AutonomousDevelopment

        self.acceptance = Acceptance(store, settings)
        self.autonomous = AutonomousDevelopment(store, self.acceptance, wall_clock=wall_clock)
        from .roadmap import RoadmapAutomation

        self.roadmap = RoadmapAutomation(store, self.autonomous)
        for task in store.active_tasks():
            if task["sent_at"] and (saved := store.monitoring(task["task_id"])) is not None:
                now = self.clock()
                elapsed = saved["elapsed_seconds"] + max(0, wall_clock() - saved["saved_at"])
                self.runtimes[task["task_id"]] = Runtime(
                    now - elapsed, now, sent=now, baseline=saved["baseline"],
                    saw_running=saved["saw_running"],
                    saw_command_response=saved["saw_command_response"],
                )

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

    def rescan(self, terminal_id=None):
        """Read current windows now without advancing tasks or clearing reservations."""
        with self.lock:
            terminals = self.refresh()
            if terminal_id is not None:
                terminals = [t for t in terminals if t["terminal_id"] == terminal_id]
                if not terminals:
                    raise Conflict("终端已关闭或窗口身份已变化，请重新选择。")
            for terminal in terminals:
                try:
                    observation = self.detector.detect(self.backend.capture(raw_window(terminal)))
                except Exception:
                    observation = Observation(
                        Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "UIA window sampling failed"
                    )
                self.store.observation(terminal["terminal_id"], observation)
        self.refresh_terminal_names(terminal_id, update_native=False)
        return self.store.list_terminals()

    def refresh_terminal_names(self, terminal_id=None, *, update_native=True):
        targets = self.store.terminal_title_targets(terminal_id)
        if update_native:
            present = {target["terminal_id"] for target in targets}
            self.title_attempts = {
                key: attempt for key, attempt in self.title_attempts.items() if key in present
            }
            self.title_directories = {
                key: entry for key, entry in self.title_directories.items() if key in present
            }
        directories = {}
        probe_available = True
        for target in targets:
            window = raw_window(target)
            directory = target["launch_directory"]
            if directory is None:
                if not hasattr(self.backend, "working_directory"):
                    continue
                if update_native:
                    key = target["terminal_id"]
                    directory, next_probe = self.title_directories.get(key, (None, 0))
                    now = self.clock()
                    if probe_available and now >= next_probe:
                        probe_available = False
                        directory = self._terminal_directory(window) or directory
                        self.title_directories[key] = (directory, now + (30 if directory else 10))
                else:
                    directory = self._terminal_directory(window)
                if directory is None:
                    continue
            if directory not in directories:
                directories[directory] = git_branch(directory)
            branch = directories[directory]
            if branch != target["git_branch"]:
                self.store.set_terminal_branch(target, branch)
            name = target["display_name"] if target["uses_creation_time"] else None
            if not name and branch:
                name = f"{target['project_name']} · {branch}"
            if name and update_native and hasattr(self.backend, "set_terminal_title"):
                self._sync_native_title(target, window, name)

    def _terminal_directory(self, window):
        try:
            return self.backend.working_directory(window)
        except (InputError, OSError):
            return None

    def _sync_native_title(self, target, window, name):
        key = target["terminal_id"]
        if window.title == name:
            self.title_attempts.pop(key, None)
            return
        attempt = (window.title, name)
        now = self.clock()
        previous, retry_at = self.title_attempts.get(key, (None, 0))
        if previous == attempt and now < retry_at:
            return
        try:
            self.backend.set_terminal_title(window, name)
        except (InputError, OSError):
            self.title_attempts[key] = (attempt, now + 15)
        else:
            self.title_attempts[key] = (attempt, float("inf"))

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
        parallel=False,
    ):
        if agent is not None and agent not in AGENTS:
            raise ValueError("不支持的 Agent 类型")
        if parallel and (not project_id or not agent):
            raise Conflict("并行开发需要选择项目及 Agent。")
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
                    startup = launch_command(self.settings, agent) if agent else ""
                else:
                    startup = existing[0]["startup_command"]
                    if parallel != (
                        SESSION_MARKER in startup or "using-git-worktrees" in startup
                    ):
                        raise Conflict("该创建请求已用于其他启动模式，请重新打开表单。")
            if parallel and not existing:
                # Git and plugin checks must not hold up sampling or other bot callbacks.
                startup = parallel_command(startup, directory, agent)
            with self.lock:
                if guard is not None and not guard():
                    raise Conflict("终端操作已过期或授权已撤销。")
                if parallel and not existing:
                    current, _ = normalize_directory(
                        self.store.get_project(project_id)["directory"]
                    )
                    if current != directory:
                        raise Conflict("项目目录已变化，请重新打开并行开发表单。")
            if parallel and not existing:
                workspace = self.development.create(
                    self.store.get_project(project_id), request_id, agent
                )
                directory = workspace["path"]
            with self.lock:
                if guard is not None and not guard():
                    raise Conflict("终端操作已过期或授权已撤销。")
                if parallel and not existing:
                    current, _ = normalize_directory(
                        self.store.get_project(project_id)["directory"]
                    )
                    if current != expected_directory and expected_directory is not None:
                        raise Conflict("项目目录已变化，请重新打开并行开发表单。")
                launch, new = self.store.reserve_launch(
                    project_id,
                    request_id,
                    display_name,
                    directory=directory,
                    agent=agent,
                    startup_command=startup,
                    parallel=parallel,
                )
            if new:
                try:
                    options = {}
                    if (
                        launch["project_id"] and hasattr(self.backend, "set_terminal_title")
                        and git_branch(launch["directory"])
                    ):
                        options["dynamic_title"] = True
                    if launch["agent"]:
                        options["command"] = self.hooks.command(
                            launch["startup_command"],
                            launch["project_id"],
                            launch["agent"],
                            launch_id=request_id,
                        )
                    self.backend.launch_terminal(launch["directory"], launch["marker"], **options)
                except subprocess.TimeoutExpired:
                    self.store.fail_launch(request_id, uncertain=True)
                except (OSError, subprocess.SubprocessError):
                    self.store.fail_launch(request_id)
            return self.store.get_launch(request_id)

    def development_action(
        self, workspace_id, action, operation_id, *, expected_branch, title="", guard=None,
        request_id=None, expected_result_sha=None, expected_target_sha=None, feishu_origin=None,
        expected_attempt=None, repair_guidance="",
    ):
        """Keep Git off the sampling lock; reserve input while switching or committing."""
        from .development import merge_request_title
        from .models import TaskRequest

        workspace = self.development.workspace(workspace_id)
        progress_id = operation_id if action in MERGE_ACTIONS else None
        if action == "submit":
            title = merge_request_title(title)
        with self.store.transaction():
            if guard is not None and not guard():
                raise Conflict("开发操作已过期或授权已变化。")
            previous = self.store._rows(
                "SELECT * FROM development_operations WHERE operation_id=?", (operation_id,)
            )
            if previous:
                op = previous[0]
                if (
                    op["workspace_id"] != workspace_id or op["action"] != action
                    or (op["status"] == "queued" and (
                        op["branch"] != expected_branch or op["request_id"] != request_id
                    ))
                ):
                    raise Conflict("操作标识已被占用。")
                if op["status"] == "done":
                    return json.loads(op["result"])
                if op["status"] != "queued":
                    raise Conflict(op["detail"] or "此操作已开始，结果尚未确认；请刷新状态后核对。")
            if self.store._rows(
                "SELECT 1 FROM development_operations WHERE workspace_id=? AND status='running'",
                (workspace_id,),
            ):
                raise Conflict("此工作区正在处理其他开发操作，请稍后刷新重试。")
            owner = (os.getpid(), psutil.Process().create_time())
            if previous:
                self.store.db.execute(
                    "UPDATE development_operations "
                    "SET status='running',owner_pid=?,owner_created=? WHERE operation_id=?",
                    (*owner, operation_id),
                )
            else:
                self.store.db.execute(
                    "INSERT INTO development_operations(operation_id,workspace_id,action,status,"
                    "owner_pid,owner_created,request_id,branch,title) "
                    "VALUES(?,?,?,'running',?,?,?,?,?)",
                    (
                        operation_id, workspace_id, action, *owner, request_id,
                        expected_branch if progress_id else None,
                        title or "Parallel development request",
                    ),
                )
            if progress_id:
                record(self.store, progress_id, {
                    "submit": "submitting", "prepare": "starting_prepare",
                    "repair": "repairing", "recheck": "rechecking", "confirm": "confirming",
                }[action])
        terminal_id = None
        reserved = False
        try:
            if action in {"submit", "next", "reset"}:
                rows = self.store._rows(
                    "SELECT terminal_id FROM terminal_launches WHERE request_id=?",
                    (workspace["launch_id"],),
                )
                terminal_id = rows[0]["terminal_id"] if rows else None
                if not terminal_id:
                    raise Conflict("工作区尚未关联终端，请刷新终端列表。")
                self.rescan(terminal_id)
                with self.lock, self.store.lock:
                    terminal = next(
                        (t for t in self.store.list_terminals() if t["terminal_id"] == terminal_id),
                        None,
                    )
                    if terminal is None:
                        raise Conflict("终端已关闭或身份已变化，请重新选择。")
                    if (
                        terminal_id in self.store.developing_windows
                        or terminal_id in self.store.capturing_windows
                        or terminal.get("current_task_id")
                        or self.store.closing_terminal(terminal_id)
                        or terminal["agent"] != workspace["agent"]
                        or terminal["screen_state"] != "ready"
                        or terminal["confidence"] < self.settings.minimum_confidence
                        or not terminal["visible"]
                    ):
                        raise Conflict("请等待当前终端任务完成，并确认 Agent 输入区空闲后重试。")
                    if self.development.workspace(workspace_id)["branch"] != expected_branch:
                        raise Conflict("需求分支已变化，请刷新开发卡片。")
                    if guard is not None and not guard():
                        raise Conflict("开发操作已过期或授权已变化。")
                    self.store.developing_windows.add(terminal_id)
                    reserved = True
            if guard is not None and not guard():
                raise Conflict("开发操作已过期或授权已变化。")
            if action == "submit":
                result = self.development.submit(
                    workspace_id, title, expected_branch=expected_branch, guard=guard,
                    operation_id=progress_id,
                )
                result = self.development.prepare(result["request_id"], operation_id=progress_id)
            elif action in {"next", "reset"}:
                if action == "next":
                    result = self.development.next_requirement(
                        workspace_id, title, expected_branch=expected_branch, guard=guard
                    )
                else:
                    result = self.development.workspace(workspace_id)
                # Queue a fresh conversation before other tasks can take this terminal.
                with self.store.transaction():
                    self.store.developing_windows.discard(terminal_id)
                    reset, _ = self.store.create_task(
                        TaskRequest(
                            terminal_id=terminal_id,
                            agent=workspace["agent"],
                            instruction=DEVELOPMENT_RESET_COMMAND,
                            task_id=operation_id,
                        ),
                        development_operation_id=operation_id,
                        feishu_origin=feishu_origin,
                    )
                    result["reset_task_id"] = reset["task_id"]
            elif action in MERGE_ACTIONS:
                if self.development.request(request_id)["workspace_id"] != workspace_id:
                    raise Conflict("合并申请不属于此工作区。")
                if action == "confirm":
                    result = self.development.confirm(
                        request_id, expected_result_sha=expected_result_sha,
                        expected_target_sha=expected_target_sha, guard=guard,
                    )
                elif action == "repair":
                    result = self.development.repair(
                        request_id, expected_attempt=expected_attempt, guidance=repair_guidance,
                        guard=guard, operation_id=progress_id,
                    )
                else:
                    result = getattr(self.development, action)(request_id, operation_id=progress_id)
            else:
                raise ValueError("不支持的开发操作")
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE development_operations SET status='done',result=? WHERE operation_id=?",
                    (json.dumps(result, ensure_ascii=False), operation_id),
                )
                if progress_id:
                    status = result["status"]
                    detail = result["result_sha"] if status == "merged" else result["detail"]
                    record(self.store, progress_id, status, detail or "")
            return result
        except Exception as exc:
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE development_operations SET status='failed',detail=? "
                    "WHERE operation_id=?",
                    (str(exc)[:2000], operation_id),
                )
                record(self.store, progress_id, "failed", str(exc))
            raise
        finally:
            if reserved:
                with self.store.lock:
                    self.store.developing_windows.discard(terminal_id)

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

    def history_screenshot(self, terminal_id, agent, *, cursor=None):
        with self.lock:
            with self.store.lock:
                terminal = next(
                    (t for t in self.store.list_terminals() if t["terminal_id"] == terminal_id),
                    None,
                )
                if not terminal:
                    raise Conflict("终端已关闭或不可用，请重新选择终端。")
                if not terminal["visible"]:
                    raise Conflict("终端窗口不可见，请在电脑上显示窗口后重试。")
                if self.store.closing_terminal(terminal_id):
                    raise Conflict("终端存在关闭保护，请先在电脑上确认关闭状态或解除保护。")
                if terminal["agent"] != agent:
                    raise Conflict("终端 Agent 未识别或已变化，请刷新状态并重新选择终端。")
                if terminal["confidence"] < self.settings.minimum_confidence:
                    raise Conflict("无法确认终端身份，请刷新状态后再截取多屏。")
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
                screen = self.backend.capture(raw_window(terminal))
                if not screen.readable or screen.tabs != 1 or screen.panes != 1 or screen.blocked:
                    raise Conflict("终端窗口结构或内容不可安全读取，请稍后重试。")
                observation = self.detector.detect(screen)
                if (
                    observation.agent != agent
                    or observation.confidence < self.settings.minimum_confidence
                ):
                    raise Conflict("终端 Agent 身份已变化，请刷新状态后再截取多屏。")
                if cursor is not None:
                    return self.backend.history_screenshot(raw_window(terminal), cursor=cursor)
                return self.backend.history_screenshot(raw_window(terminal))
            finally:
                with self.store.lock:
                    self.store.capturing_windows.discard(terminal_id)

    def bring_to_front(self, terminal_id):
        with self.lock:
            with self.store.lock:
                terminal = next(
                    (t for t in self.store.list_terminals() if t["terminal_id"] == terminal_id),
                    None,
                )
                if not terminal or not terminal["present"]:
                    raise Conflict("终端已关闭或不可用，请重新选择终端。")
                if not terminal["visible"]:
                    raise Conflict("终端窗口不可见，请在电脑上显示窗口后重试。")
                if self.store.closing_terminal(terminal_id):
                    raise Conflict("终端存在关闭保护，请先处理关闭状态。")
                self.backend.bring_to_front(raw_window(terminal))

    def send_key(self, terminal_id, agent, key, *, guard=None, expected_digest=None):
        if key not in {"up", "down", "esc", "enter", "ctrl_c"}:
            raise Conflict("不支持的终端快捷键。")
        with self.lock:
            with self.store.lock:
                if guard is not None and not guard():
                    raise Conflict("快捷键授权已撤销或请求已过期，请重新打开卡片。")
                terminal = next(
                    (t for t in self.store.list_terminals() if t["terminal_id"] == terminal_id),
                    None,
                )
                if not terminal or not terminal["present"]:
                    raise Conflict("终端已关闭或不可用，请重新选择终端。")
                if not terminal["visible"]:
                    raise Conflict("终端窗口不可见，请在电脑上显示窗口后重试。")
                if self.store.closing_terminal(terminal_id):
                    raise Conflict("终端存在关闭保护，请先处理关闭状态。")
                if terminal["agent"] != agent and not (
                    expected_digest and terminal["agent"] == Agent.UNKNOWN
                ):
                    raise Conflict("终端 Agent 未识别或已变化，请刷新状态并重新选择终端。")
                if terminal_id in self.store.capturing_windows:
                    raise Conflict("终端正在截取多屏截图，请稍后再发送快捷键。")
                if expected_digest:
                    self.backend.send_key(
                        raw_window(terminal), key, expected_digest=expected_digest
                    )
                elif key == "enter":
                    self.backend.send_key(raw_window(terminal), key, expected_agent=agent)
                else:
                    self.backend.send_key(raw_window(terminal), key)

    def tick(self):
        with self.lock, self.sampling.round():
            try:
                terminals = self.refresh()
            except Exception as exc:
                self.timeout_idle_samples.clear()
                self.last_error = f"window enumeration failed ({type(exc).__name__})"
                log.error(self.last_error)
                for task in self.store.active_tasks():
                    self._advance_safely(task, {})
                return  # Enumeration failure must not mark every window as closed.
            self.last_error = ""
            tasks = {task["terminal_id"]: task for task in self.store.active_tasks()}
            present = {terminal["terminal_id"] for terminal in terminals}
            timeouts = {
                task["terminal_id"]: task
                for task in self.store.timed_out_reservations()
                if task["terminal_id"] in present
            }
            timeout_ids = {task["task_id"] for task in timeouts.values()}
            self.timeout_idle_samples = {
                key: value for key, value in self.timeout_idle_samples.items() if key in timeout_ids
            }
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
            for terminal, screen in self._poll_captures(priority + passive):
                terminal_id = terminal["terminal_id"]
                timed_out = timeouts.get(terminal_id)
                try:
                    if screen is not None:
                        observation = self.detector.detect(screen)
                        self.store.observation(terminal_id, observation)
                        observations[terminal_id] = observation
                        if timed_out:
                            self._release_idle_timeout(timed_out, terminal, observation)
                    elif timed_out:
                        self.timeout_idle_samples.pop(timed_out["task_id"], None)
                except Exception:
                    if timed_out:
                        self.timeout_idle_samples.pop(timed_out["task_id"], None)
                    log.warning("Window sampling failed: %s", terminal_id)
                if task := tasks.get(terminal_id):
                    self._advance_safely(task, observations)
            self.recovery.tick(observations)
            try:
                self.autonomous.reconcile()
            except Exception:
                log.exception("Autonomous development reconciliation failed")
            try:
                self.roadmap.reconcile()
            except Exception:
                log.exception("Roadmap automation reconciliation failed")
            active = {task["task_id"] for task in self.store.active_tasks()}
            self.runtimes = {key: value for key, value in self.runtimes.items() if key in active}
            from .models import now_iso

            self.last_tick_at = now_iso()

    def _poll_captures(self, terminals):
        if len(terminals) < 2 or not getattr(self.backend, "supports_parallel_capture", False):
            for terminal in terminals:
                yield terminal, self._capture_for_poll(terminal)
            return
        # Only UIA reads leave the scheduler thread. Detection, task transitions and
        # guarded input still run under the manager lock, one terminal at a time.
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_WINDOW_READS) as executor:
            pending = {
                executor.submit(self._capture_for_poll, terminal): terminal
                for terminal in terminals
            }
            for completed in as_completed(pending):
                yield pending[completed], completed.result()

    def _capture_for_poll(self, terminal):
        terminal_id = terminal["terminal_id"]
        try:
            return self.sampling.capture(terminal_id, self.backend.capture, raw_window(terminal))
        except Exception:
            log.warning("Window sampling failed: %s", terminal_id)
            return None

    def _release_idle_timeout(self, task, terminal, observation):
        """Reconcile occupancy from live samples without rewriting a timeout as success."""
        task_id, terminal_id = task["task_id"], task["terminal_id"]
        if (
            not terminal["visible"]
            or observation.agent != task["agent"]
            or observation.state != ScreenState.READY
            or observation.confidence < self.settings.minimum_confidence
        ):
            self.timeout_idle_samples.pop(task_id, None)
            return
        previous, count = self.timeout_idle_samples.get(task_id, (None, 0))
        count = count + 1 if previous == observation.text else 1
        self.timeout_idle_samples[task_id] = (observation.text, count)
        if count < self.settings.stable_samples:
            return
        with self.store.lock:
            current = self.store.get_task(task_id)
            if (
                current["status"] == Status.TIMEOUT
                and current["reserved"]
                and current["sent_at"]
                and not self.store.closing_terminal(terminal_id)
                and terminal_id not in self.store.capturing_windows
            ):
                self.store.release(
                    task_id,
                    "timeout reservation automatically released after stable idle agent samples; "
                    "task outcome remains TIMEOUT",
                )
        self.timeout_idle_samples.pop(task_id, None)

    def _advance_safely(self, task, observations):
        task_id = task["task_id"]
        runtime = self.runtimes.setdefault(task_id, Runtime(self.clock(), self.clock()))
        try:
            if task["sent_at"] and runtime.sent is None and task["status"] not in {
                Status.WAITING_RECOVERY, Status.RECOVERING,
            }:
                self.store.transition(
                    task_id, Status.NEEDS_MANUAL_CHECK,
                    "monitoring checkpoint missing; inspect terminal; input will not be retried",
                )
                return
            self._advance(task, runtime, observations)
        except Exception as exc:
            log.error("Task %s stopped: %s", task_id, type(exc).__name__)
            reason = "operation uncertain; inspect terminal; input will not be retried"
            if isinstance(exc, InputError):
                reason += f"; {exc}"
            self.store.transition(task_id, Status.NEEDS_MANUAL_CHECK, reason)
        finally:
            if runtime.sent is not None and self.store.get_task(task_id)["status"] not in STOPPED:
                if self.clock() - runtime.created >= (
                    task["timeout_seconds"] or self.settings.timeout_seconds
                ):
                    self.store.mark_tracking_overdue(task_id)
                self._save_monitoring(task_id, runtime)

    def _save_monitoring(self, task_id, runtime):
        self.store.save_monitoring(task_id, {
            "baseline": runtime.baseline,
            "saw_running": runtime.saw_running,
            "saw_command_response": runtime.saw_command_response,
            "elapsed_seconds": max(0, self.clock() - runtime.created),
            "saved_at": self.wall_clock(),
        })

    def _uncertain_observation(self, task, runtime, reason):
        runtime.reset()
        runtime.reset_completion()
        now = self.clock()
        if runtime.unknown_since is None:
            runtime.unknown_since = now
        if now - runtime.unknown_since < self.settings.unknown_seconds:
            return
        if runtime.sent is not None and runtime.saw_running:
            self.store.tracking_summary(task["task_id"], UNCERTAIN_TRACKING)
            return
        self.store.transition(task["task_id"], Status.NEEDS_MANUAL_CHECK, reason)

    def _advance(self, task, runtime, observations):
        task_id, status = task["task_id"], Status(task["status"])

        def change(new_status, reason):
            return self.store.transition(task_id, new_status, reason)

        now = self.clock()
        observation = observations.get(task["terminal_id"])
        terminal = self.store.get_terminal(task["terminal_id"])
        if runtime.sent is None and not self.store.task_target_matches(task, terminal):
            change(Status.NEEDS_MANUAL_CHECK, "终端项目已变化或工作区无法确认，已阻止输入。")
            return
        if runtime.sent is None and task["source"] == "team":
            from .team import can_send

            if (not can_send(self.store, task) or not observation
                    or observation.agent != task["agent"]
                    or observation.state != ScreenState.READY):
                change(Status.NEEDS_MANUAL_CHECK, "团队授权或终端状态已变化，已阻止输入。")
                return
        if self.recovery.handle(task, runtime, observation):
            return
        # Once input is sent, the deadline is a reminder; keep observing the same task.
        if runtime.sent is None and now - runtime.created >= (
            task["timeout_seconds"] or self.settings.timeout_seconds
        ):
            change(Status.TIMEOUT, "task time limit reached before input was sent")
            return
        if not terminal["present"]:
            change(Status.FAILED, "target terminal closed")
            return
        native_command = task["input_kind"] == "command"
        if status == Status.QUEUED and task["follow_up_to"]:
            route = self.store.feishu_task_route(task_id)
            if not route or not self.store.feishu_bound(
                route["app_id"], route["user_id"], route["chat_id"]
            ):
                change(Status.CANCELLED, "飞书会话授权已撤销，已取消追加需求。")
                return
            if (
                not terminal["visible"]
                or observation is None
                or observation.confidence < self.settings.minimum_confidence
            ):
                runtime.reset()
                return
            if observation.agent not in {Agent.UNKNOWN, task["agent"]}:
                change(Status.FAILED, "终端中的 Agent 已变化，无法发送追加需求。")
                return
            if observation.state != ScreenState.READY or observation.agent != task["agent"]:
                runtime.reset()
                return
            if runtime.stable(observation.text) < self.settings.stable_samples:
                return
            change(Status.LOCATING, "target terminal located")
            self._dispatch(task, terminal, runtime, observation)
            return
        if runtime.sent is not None:
            turn = self.hooks.turn(task_id)
            if (
                turn
                and turn["fresh"]
                and (not native_command or turn["event"] not in {"started", "resumed"})
            ):
                if self._advance_hook(task, runtime, observations.get(task["terminal_id"]), turn):
                    return
        if observation is None:
            if runtime.sent is None:
                change(Status.NEEDS_MANUAL_CHECK, "cannot read target terminal")
            else:
                self._uncertain_observation(task, runtime, "cannot read target terminal")
            return
        if status in {Status.RECEIVED, Status.QUEUED}:
            change(Status.LOCATING, "target terminal located")
            status = Status.LOCATING
        if observation.state == ScreenState.ERROR:
            change(Status.FAILED, "agent error marker detected; inspect terminal")
            return
        if self._wait_for_command_menu(task, runtime, observation):
            return
        if observation.state == ScreenState.APPROVAL:
            runtime.reset()
            runtime.reset_completion()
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
        replaceable = observation.reason == DRAFT_REASON and confident
        desired = observation.agent == task["agent"]
        if runtime.sent is not None and confident and observation.agent == Agent.SHELL:
            change(Status.FAILED, "agent exited to shell; inspect terminal")
            return
        if status == Status.LOCATING:
            if not (ready or replaceable) or observation.agent not in {Agent.SHELL, task["agent"]}:
                change(Status.NEEDS_MANUAL_CHECK, "target busy, unknown, or different agent")
                return
            if runtime.stable(observation.text) < self.settings.stable_samples:
                return
            if observation.agent == Agent.SHELL:
                change(Status.STARTING_AGENT, "starting requested CLI in verified shell")
                runtime.phase_started = now
                self._send(
                    terminal,
                    self.hooks.command(
                        launch_command(self.settings, task["agent"]),
                        terminal["project_id"],
                        task["agent"],
                        terminal_id=task["terminal_id"],
                    ),
                    observation,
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
            if (ready or replaceable) and desired:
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
            runtime.reset_completion()
            self.store.tracking_summary(task_id, "agent execution observed")
            change(Status.RUNNING, "agent execution observed")
            return
        deepseek = task["agent"] == Agent.DEEPSEEK
        if deepseek and ready and desired and runtime.sent is not None:
            outcome = self.detector.deepseek_outcome(runtime.baseline, observation.text)
            if outcome == "failed":
                self.store.transition(
                    task_id,
                    Status.FAILED,
                    "DeepSeek Harness reported a failed turn",
                    result_text=self.detector.result_text(
                        runtime.baseline, observation.text, task["instruction"]
                    ),
                )
                return
        else:
            outcome = None
        completed_marker = (
            ready
            and desired
            and runtime.sent is not None
            and (
                (
                    native_command
                    and (
                        runtime.saw_running
                        or runtime.saw_command_response
                        or self.detector.has_command_response(
                            runtime.baseline, observation.text, task["instruction"]
                        )
                    )
                )
                or (
                    not native_command
                    and task["agent"] == Agent.CODEX
                    and self.detector.has_new_completion(
                        runtime.baseline, observation.text, task["instruction"]
                    )
                )
                or (deepseek and not native_command and outcome == "completed")
            )
        )
        if (
            ready
            and desired
            and runtime.sent is not None
            and self.detector.has_new_error(
                runtime.baseline, observation.text, task["instruction"]
            )
        ):
            change(
                Status.FAILED,
                "new task error marker detected before ready prompt; inspect terminal",
            )
            return
        if (
            ready
            and desired
            and (task["agent"] == Agent.CODEX or deepseek or native_command)
            and runtime.sent is not None
        ):
            if not completed_marker:
                runtime.reset_completion()
            else:
                if runtime.completion_text != observation.text:
                    runtime.completion_text = observation.text
                    runtime.completion_count = 1
                    runtime.completion_since = now
                else:
                    runtime.completion_count += 1
                if (
                    runtime.completion_count >= self.settings.completion_stable_samples
                    and runtime.completion_since is not None
                    and now - runtime.completion_since >= self.settings.completion_quiet_seconds
                ):
                    runtime.unknown_since = None
                    screenshot, screenshot_error = self._result_screenshot(
                        task_id, raw_window(terminal)
                    )
                    self.store.transition(
                        task_id,
                        Status.COMPLETED,
                        (
                            "native command response, stable agent prompt, "
                            "and quiet output confirmed"
                            if native_command
                            else "new DeepSeek turn marker, stable agent prompt, "
                            "and quiet output confirmed"
                            if deepseek
                            else "new Codex Worked for marker, stable agent prompt, "
                            "and quiet output confirmed"
                        ),
                        result_text=self.detector.result_text(
                            runtime.baseline, observation.text, task["instruction"]
                        ),
                        screenshot=screenshot,
                        screenshot_error=screenshot_error,
                    )
                    return
                return

        if (
            ready
            and desired
            and task["agent"] == Agent.CLAUDE
            and not native_command
            and runtime.saw_running
            and observation.text != runtime.baseline
        ):
            if self.detector.has_new_error(runtime.baseline, observation.text, task["instruction"]):
                change(
                    Status.FAILED,
                    "new task error marker detected before ready prompt; inspect terminal",
                )
                return
            runtime.unknown_since = None
            if runtime.stable(observation.text) >= self.settings.stable_samples:
                screenshot, screenshot_error = self._result_screenshot(
                    task_id, raw_window(terminal)
                )
                self.store.transition(
                    task_id,
                    Status.COMPLETED,
                    (
                        "new Codex Worked for marker and stable agent prompt confirmed"
                        if completed_marker
                        else "execution observed; changed output and stable agent prompt confirmed"
                    ),
                    result_text=self.detector.result_text(
                        runtime.baseline, observation.text, task["instruction"]
                    ),
                    screenshot=screenshot,
                    screenshot_error=screenshot_error,
                )
            return
        self._uncertain_observation(
            task, runtime, "execution/completion cannot be reliably confirmed"
        )

    def _result_screenshot(self, task_id, window):
        # Capture while the task still owns the terminal; a later retry may show a new task.
        deadline = time.monotonic() + 2
        for attempt in range(3):
            try:
                return self.backend.screenshot(window), ""
            except Exception as exc:
                reason = (
                    exc.failure.name if isinstance(exc, ScreenshotProbeError)
                    else f"window screenshot unavailable ({type(exc).__name__})"
                )
                timed_out = isinstance(exc, subprocess.TimeoutExpired) or isinstance(
                    exc.__cause__, subprocess.TimeoutExpired
                )
            if attempt == 2 or timed_out or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        log.warning(
            "Task %s screenshot failed after %d attempt(s) (%s)", task_id, attempt + 1, reason
        )
        return None, reason

    def _wait_for_command_menu(self, task, runtime, observation):
        if (
            task["input_kind"] != "command"
            or runtime.sent is None
            or not observation
            or observation.agent != task["agent"]
            or observation.confidence < self.settings.minimum_confidence
            or not self.detector.has_command_menu(runtime.baseline, observation.text)
        ):
            return False
        runtime.saw_command_response = True
        runtime.reset_completion()
        runtime.unknown_since = None
        self.store.transition(
            task["task_id"],
            Status.WAITING_APPROVAL,
            "native command menu requires user interaction",
        )
        return True

    def _advance_hook(self, task, runtime, observation, turn):
        """Return True when a fresh, correlated Hook owns execution monitoring."""
        event, task_id = turn["event"], task["task_id"]
        if event in {"failed", "interrupted"}:
            if (
                event == "failed"
                and self.settings.auto_recovery
                and task["input_kind"] == "task"
                and (
                    not observation
                    or observation.state == ScreenState.BUSY
                    or observation.text == runtime.baseline
                )
            ):
                # The synchronous callback can arrive before the CLI redraws its error/prompt.
                since = runtime.hook_failure_since
                if since is None:
                    runtime.hook_failure_since = self.clock()
                    return True
                if self.clock() - since < 10:
                    return True
            self.store.transition(
                task_id,
                Status.FAILED if event == "failed" else Status.NEEDS_MANUAL_CHECK,
                f"project Agent Hook: {event}",
            )
            return True
        runtime.unknown_since = None
        if observation and (
            observation.state == ScreenState.ERROR
            or (
                observation.state == ScreenState.READY
                and self.detector.has_new_error(
                    runtime.baseline, observation.text, task["instruction"]
                )
            )
        ):
            self.store.transition(task_id, Status.FAILED, "new Agent error observed despite Hook")
            return True
        if self._wait_for_command_menu(task, runtime, observation):
            return True
        if event == "waiting_approval":
            runtime.reset_completion()
            self.store.transition(
                task_id, Status.WAITING_APPROVAL, "project Agent Hook: waiting approval"
            )
            return True
        if observation and observation.state == ScreenState.APPROVAL:
            runtime.reset_completion()
            self.store.transition(task_id, Status.WAITING_APPROVAL, "live Agent approval observed")
            return True
        if (
            observation
            and observation.agent == Agent.SHELL
            and observation.confidence >= self.settings.minimum_confidence
        ):
            self.store.transition(task_id, Status.FAILED, "agent exited to shell; inspect terminal")
            return True
        runtime.saw_running = True
        self.store.transition(task_id, Status.RUNNING, "project Agent Hook: execution started")
        self.store.tracking_summary(task_id, "project Agent Hook: execution started")
        if event != "completed":
            runtime.reset_completion()
            return True
        if (
            not observation
            or observation.agent != task["agent"]
            or observation.state != ScreenState.READY
            or observation.confidence < self.settings.minimum_confidence
        ):
            runtime.reset_completion()
            return True
        now = self.clock()
        if runtime.completion_text != observation.text:
            runtime.completion_text = observation.text
            runtime.completion_count = 1
            runtime.completion_since = now
        else:
            runtime.completion_count += 1
        if (
            runtime.completion_count < self.settings.completion_stable_samples
            or runtime.completion_since is None
            or now - runtime.completion_since < self.settings.completion_quiet_seconds
        ):
            return True
        screenshot, screenshot_error = self._result_screenshot(
            task_id, raw_window(self.store.get_terminal(task["terminal_id"]))
        )
        self.store.transition(
            task_id,
            Status.COMPLETED,
            "project Agent Stop Hook and stable ready window confirmed",
            completion_source="hook",
            result_text=self.detector.result_text(
                runtime.baseline, observation.text, task["instruction"]
            ),
            screenshot=screenshot,
            screenshot_error=screenshot_error,
        )
        return True

    def _send(self, terminal, text, expected):
        def guard(screen):
            current = self.detector.detect(screen)
            return (
                (current.state == ScreenState.READY or current.reason == DRAFT_REASON)
                and current.agent == expected.agent
                and current.confidence >= self.settings.minimum_confidence
                and screen.text == expected.text
            )

        self.backend.send(
            raw_window(terminal), text, guard, detector_rules=self.settings.detector_rules
        )

    def _dispatch(self, task, terminal, runtime, observation):
        task_id = task["task_id"]
        if not self.store.task_target_matches(task, self.store.get_terminal(task["terminal_id"])):
            self.store.transition(
                task_id, Status.NEEDS_MANUAL_CHECK, "终端项目或工作区已变化，已阻止输入。"
            )
            return
        if not self.acceptance.ready_for_input(task):
            self.store.transition(
                task_id, Status.NEEDS_MANUAL_CHECK, "验收策略、分支或提交已变化，已阻止输入。"
            )
            return
        self.store.transition(task_id, Status.READY, "requested agent is ready")
        self.store.transition(
            task_id, Status.SENDING, "input attempt started; never automatically retry"
        )
        runtime.baseline = observation.text
        self._send(terminal, task["instruction"], observation)
        runtime.sent = self.clock()
        with self.store.transaction():
            self.store.mark_sent(task_id)
            self._save_monitoring(task_id, runtime)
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
