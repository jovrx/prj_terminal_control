"""Private Feishu pairing and per-conversation terminal selection."""

import hmac
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError

from .agent_discovery import AGENTS as SUPPORTED_AGENTS
from .detector import DRAFT_REASON, UNKNOWN_CODEX_FOOTER
from .feishu import EventError, FeishuBusy
from .models import TaskRequest
from .storage import Conflict, NotFound

HELP = "发送「终端」查看列表，「选择 1」选中窗口，「任务：你的要求」提交，「状态」查看最近任务。"
AGENTS = {**SUPPORTED_AGENTS, "shell": "Shell", "unknown": "未识别"}


@dataclass
class Conversation:
    targets: tuple[str, ...] = ()
    listed_at: float = 0
    terminal_id: str = ""
    agent: str = ""
    last_task_id: str = ""


class FeishuChat:
    # All calls are serialized by the API's Feishu lock.
    def __init__(self, store, reply, minimum_confidence, *, clock=time.monotonic):
        self.store, self.reply = store, reply
        self.minimum_confidence, self.clock = minimum_confidence, clock
        self.pairing = None
        self.conversations = OrderedDict()
        self.seen = OrderedDict()
        self.cards = None
        self.fleet = None

    def issue_code(self, settings):
        if not settings.enabled or not settings.app_id or not settings.app_secret:
            raise Conflict("请先启用机器人并保存 App ID 和 App Secret")
        code = secrets.token_hex(6).upper()
        self.pairing = (settings, code, self.clock() + 600)
        return code

    def revoke(self, settings):
        self.store.revoke_feishu_bindings(settings.app_id)
        self.pairing = None
        self.conversations.clear()

    def _can_submit(self, terminal, agent):
        return not self.submit_block_reason(terminal, agent)

    def submit_block_reason(self, terminal, agent):
        if not terminal.get("present", True) or not terminal.get("visible"):
            return "窗口已关闭或不可见，请重新选择终端。"
        if self.store.closing_terminal(terminal["terminal_id"]):
            return "终端正在关闭，请先在电脑上处理关闭提示，或确认保留后解除关闭保护。"
        task_id = terminal.get("current_task_id")
        if task_id:
            task = self.store.get_task(task_id)
            statuses = {
                "NEEDS_MANUAL_CHECK": "待人工检查",
                "WAITING_APPROVAL": "等待人工确认",
                "RUNNING": "执行中",
                "WAITING_RECOVERY": "等待自动恢复",
                "RECOVERING": "正在验证恢复",
                "TIMEOUT": "已超时",
                "FAILED": "已失败",
                "CANCELLED": "已停止跟踪",
                "COMPLETED": "已完成",
            }
            status = statuses.get(task["status"], "处理中")
            return (
                f"任务 {task_id[:8]}（{status}）仍占用此窗口。"
                "核对实际终端后，可展开「终端管理」并点击「强制释放占用」解除任务预留；"
                "终端空闲后再点击「查看状态」。"
            )
        if terminal.get("agent") == "unknown":
            if terminal.get("reason") == UNKNOWN_CODEX_FOOTER:
                return (
                    "无法识别 Codex 状态栏格式。请展开窗口后在「终端管理」重新识别；"
                    "若仍失败，请检查执行机器上的 TermLooper 版本。"
                )
            return "尚未识别终端中的 Agent，请确认受支持的 Agent 已启动且输入区可见。"
        if terminal.get("agent") != agent:
            return "终端中的 Agent 已变化，请重新选择终端。"
        if agent not in SUPPORTED_AGENTS:
            return "此窗口尚未运行受支持的 Agent，请先在电脑上启动。"
        state = terminal.get("screen_state")
        if state == "busy":
            return (
                "检测到终端正在执行。可点击「查看截图」确认，执行完成后点击「查看状态」。"
                "若输入框已空闲，请在「终端管理」中点击「重新识别」。"
            )
        if state == "approval":
            return "终端正在等待人工确认或登录，请先在电脑上处理。"
        if state != "ready" and terminal.get("reason") != DRAFT_REASON:
            return "未确认终端输入区空闲，请清空未发送内容、关闭浮层后点击「查看状态」。"
        if terminal.get("confidence", 0) < self.minimum_confidence():
            return "识别置信度不足，请在电脑上确认 Agent 输入区可见后点击「查看状态」。"
        try:
            age = time.time() - datetime.fromisoformat(terminal.get("updated_at") or "").timestamp()
        except (TypeError, ValueError, OverflowError):
            return "终端采样时间无效，请等待本机监控更新后点击「查看状态」。"
        if not 0 <= age <= 45:
            return "终端采样已过期，请等待本机监控更新后点击「查看状态」。"
        return ""

    def handle(self, settings, user_id, chat_id, chat_type, event_id, message_id, text):
        if (
            not re.fullmatch(r"ou_[\w-]{1,197}", user_id)
            or not re.fullmatch(r"oc_[\w-]{1,197}", chat_id)
            or not re.fullmatch(r"om[\w-]{1,198}", message_id)
        ):
            raise EventError("invalid Feishu conversation identifiers", 400)
        text = re.sub(r"^(?:@_user_\d+\s*)+", "", text.strip())
        pairing = re.fullmatch(r"绑定\s+([0-9a-fA-F]{12})", text)
        key = (settings.app_id, user_id, chat_id)

        def reply(value):
            self.reply(settings, message_id, value)
            return {"handled": True}

        if pairing or re.match(r"^绑定(?:\s|$)", text):
            if chat_type != "p2p":
                raise EventError("private pairing requires a private conversation")
            pending = self.pairing
            if (
                pairing is None
                or pending is None
                or pending[0] is not settings
                or self.clock() >= pending[2]
                or not hmac.compare_digest(pairing[1].upper(), pending[1])
            ):
                reply(
                    "绑定码无效或已过期。请在本机页面重新生成，点击「复制绑定命令」，将完整命令私聊发送给我。"
                )
                return {"handled": True, "pairing_rejected": True}
            self.store.bind_feishu(*key)
            self.pairing = None
            if self.cards:
                reply("绑定成功。下方卡片可直接选择终端并提交任务。")
                return self.cards.open(settings, user_id, chat_id, message_id)
            return reply("绑定成功。\n" + HELP)

        manual = user_id in settings.allowed_users and (
            not settings.allowed_chats or chat_id in settings.allowed_chats
        )
        if not manual and not (chat_type == "p2p" and self.store.feishu_bound(*key)):
            if chat_type == "p2p":
                reply(
                    "尚未绑定此私聊。请在本机页面生成绑定码，点击「复制绑定命令」，将完整命令发送给我。"
                )
                return {"handled": True, "pairing_required": True}
            raise EventError("sender or chat is not allowed")
        if self.fleet:
            content = self.fleet.message(settings, key, chat_type, message_id, text)
            if content is not None:
                return reply(content)
        if (
            self.cards
            and chat_type == "p2p"
            and text in {
                "控制台", "终端", "终端列表", "terminal", "terminals", "帮助", "help",
                "工作台", "待审批", "项目看板",
            }
            and self.store.feishu_bound(*key)
        ):
            claim = f"feishu-console-message:{settings.app_id}:{message_id}"
            if not self.store.claim_capture_request(claim, self.cards.clock()):
                return {"handled": True, "duplicate": True}
            try:
                if text in {"工作台", "待审批", "项目看板"}:
                    from .feishu_mobile import board

                    return reply({"card": board(self.cards, settings, user_id, chat_id)})
                return self.cards.open(settings, user_id, chat_id, message_id)
            except FeishuBusy:
                self.store.release_capture_request(claim)
                raise
        # Keep the original structured task format available after authorization.
        if text.startswith("{") or (
            re.search(r"(?im)^\s*Agent\s*[:：]", text)
            and re.search(r"(?im)^\s*Terminal\s*[:：]", text)
        ):
            return None
        existing = self.store.feishu_task(event_id, message_id, event_namespace=settings.app_id)
        if existing:
            return {"task_id": existing, "duplicate": True}
        if message_id in self.seen:
            return {"handled": True}
        session = self.conversations.setdefault(key, Conversation())
        self.conversations.move_to_end(key)
        if len(self.conversations) > 256:
            self.conversations.popitem(last=False)

        def respond(value):
            result = reply(value)
            self.seen[message_id] = True
            if len(self.seen) > 2048:
                self.seen.popitem(last=False)
            return result

        if text in {"终端", "终端列表", "terminal", "terminals"}:
            rows = self.store.list_terminals()[:30]
            project = self.store.feishu_project(settings.app_id)
            if project:
                rows = [
                    r
                    for r in self.store.list_terminals()
                    if r.get("project_id") == project["project_id"] and r["visible"]
                ][:30]
            session.targets = tuple(row["terminal_id"] for row in rows)
            session.listed_at = self.clock()
            # A fresh list requires an explicit selection.
            session.terminal_id = session.agent = ""
            if not rows:
                return respond("当前没有可见的终端。")
            lines = ["当前终端："]
            for index, row in enumerate(rows, 1):
                title = " ".join((row["title"] or row["terminal_id"]).split())[:100]
                state = "可选" if self._can_submit(row, row["agent"]) else "暂不可选"
                lines.append(f"{index}. {title} · {AGENTS.get(row['agent'], '未识别')} · {state}")
            return respond("\n".join(lines + ["发送「选择 1」选中对应窗口。"]))
        choice = re.fullmatch(r"选择\s*([0-9]{1,3})", text)
        if choice:
            if self.store.feishu_terminal(settings.app_id):
                return respond(
                    "此机器人已有固定终端。如需更换，请发送「终端」并点击「更换固定终端」。"
                )
            index = int(choice[1]) - 1
            if self.clock() - session.listed_at > 600 or not 0 <= index < len(session.targets):
                return respond("请先发送「终端」，再按列表编号选择。")
            row = self._terminal(session.targets[index])
            project = self.store.feishu_project(settings.app_id)
            if project and (not row or row.get("project_id") != project["project_id"]):
                return respond("终端所属项目已变化，请重新发送「终端」。")
            if not row or not self._can_submit(row, row["agent"]):
                return respond("该终端暂不可选，请确认窗口空闲后重新发送「终端」。")
            session.terminal_id, session.agent = row["terminal_id"], row["agent"]
            return respond(f"已选中 {AGENTS[row['agent']]}。发送「任务：你的要求」提交。")
        if text in {"状态", "任务状态"}:
            if not session.last_task_id:
                return respond("当前会话还没有通过「任务：」提交的任务。")
            task = self.store.get_task(session.last_task_id)
            return respond(
                f"任务 {task['task_id']}\n状态：{task['status']}\n截图请在本地任务详情查看。"
            )
        task_text = re.fullmatch(r"任务\s*[:：]\s*(.*)", text, re.S)
        if task_text:
            fixed = self.store.feishu_terminal(settings.app_id)
            terminal_id = fixed["terminal_id"] if fixed else session.terminal_id
            agent = fixed["agent"] if fixed else session.agent
            project = self.store.feishu_project(settings.app_id)
            if project:
                try:
                    self.store.get_project(project["project_id"])
                except NotFound:
                    return respond("绑定项目已删除，请重新绑定项目。")
                if not terminal_id:
                    targets = [
                        r
                        for r in self.store.list_terminals()
                        if r.get("project_id") == project["project_id"] and r["visible"]
                    ]
                    if len(targets) == 1:
                        terminal_id, agent = targets[0]["terminal_id"], targets[0]["agent"]
            if not terminal_id:
                return respond("请先发送「终端」并选择窗口。")
            row = self._terminal(terminal_id)
            if project and (not row or row.get("project_id") != project["project_id"]):
                return respond("终端所属项目已变化，请发送「终端」重新选择。")
            if not row or not self._can_submit(row, agent):
                return respond(
                    "固定终端暂不可用，请发送「终端」查看状态或更换固定终端。"
                    if fixed
                    else "所选终端已不可用，请发送「终端」重新选择。"
                )
            try:
                request = TaskRequest(
                    agent=agent, terminal_id=terminal_id, instruction=task_text[1]
                )
                task, created = self.store.create_task(
                    request,
                    event_id=event_id,
                    message_id=message_id,
                    event_namespace=settings.app_id,
                    feishu_origin={
                        "app_id": settings.app_id,
                        "user_id": user_id,
                        "chat_id": chat_id,
                    },
                )
            except ValidationError:
                return respond("任务正文为空、过长或包含不支持的控制字符。")
            except (Conflict, NotFound):
                return respond("所选终端已不可用，请发送「终端」重新选择。")
            session.last_task_id = task["task_id"]
            if created:
                reply(f"任务已提交：{task['task_id']}\n发送「状态」查询。")
            return {"task_id": task["task_id"], "duplicate": not created}
        return respond(HELP) if text in {"帮助", "help"} else {"ignored": True}

    def _terminal(self, terminal_id):
        return next(
            (row for row in self.store.list_terminals() if row["terminal_id"] == terminal_id), None
        )
