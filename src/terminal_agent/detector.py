import re
from collections import Counter
from difflib import SequenceMatcher

from .command_catalog import resets_context
from .deepseek import PROMPT as DEEPSEEK_PROMPT
from .deepseek import RUNNING as DEEPSEEK_RUNNING
from .deepseek import TURN as DEEPSEEK_TURN
from .models import Agent, Observation, Screen, ScreenState
from .text_normalizer import clean_result_text, normalize_terminal_text

DEFAULT_RULES = {
    "codex_identity": r"(?i)(?:OpenAI\s+Codex|Codex\s+(?:CLI|v\d))",
    "claude_identity": r"(?i)Claude\s+Code",
    "codex_ready": r"^\s*›\s*$",
    "codex_complete": r"(?i)^[ \t─━═-]*Worked for[ \t]+"
    r"(?P<duration>(?:\d+(?:\.\d+)?[ \t]*(?:ms|h|m|s)[ \t]*)+)"
    r"(?:[•·][ \t]*(?P<clock>(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?))?"
    r"[ \t─━═-]*$",
    "claude_ready": r"^\s*❯\s*$",
    "shell_ready": r"^(?:PS\s+[^\r\n>]+>|[A-Za-z]:\\[^\r\n>]*>)\s*$",
    "busy": r"(?i)(esc to (?:interrupt|cancel)|"
    r"(?:working|thinking|running|正在执行|思考中)\s*[.…(]|"
    r"(?m:^[^\w\r\n]*(?:compacting\b|compressing context\b|"
    r"clearing (?:context|conversation)\b|正在压缩|正在清空)))",
    "approval": r"(?i)(do you want to (?:proceed|allow)|would you like to (?:run|proceed)|"
    r"approve this|allow (?:once|always)|sign in|log in|login required|"
    r"trust this (?:folder|workspace)|确认授权|是否(?:允许|继续)|需要登录)",
    "error": r"(?i)^\s*(?:error:|fatal:|agent exited|错误[:：]|执行失败)",
}

# Match CLI error lines, not prose about quotas or the ordinary context meter.
_BLOCKER_PREFIX = (
    r"(?i)^[\s!✕×⚠■⎿│●]*(?:(?:api error|error|fatal|错误|unexpected status)[:：\s]+"
    r"(?:\d{3}\b[:\s-]*)?)?"
)
BLOCKER_MESSAGES = {
    "context": "上下文已耗尽，请检查当前任务并整理上下文。",
    "quota": "账户额度不足，请检查余额或计费状态。",
    "auth": "鉴权失败，请检查登录状态或凭据。",
}
MANUAL_BLOCKERS = {
    "context": re.compile(
        _BLOCKER_PREFIX + r"(?:context_length_exceeded|context (?:window|length) "
        r"(?:is full|exceeded|limit reached)|(?:codex )?ran out of room in the model['’]s "
        r"context window|(?:this model['’]s )?maximum context length (?:is|exceeded)|"
        r"prompt is too long|上下文(?:窗口|长度)?(?:已耗尽|已满|超出限制|超过限制))"
    ),
    "quota": re.compile(
        _BLOCKER_PREFIX + r"(?:insufficient_quota|credits? exhausted|credit balance is too low|"
        r"payment required|you exceeded your current quota|余额不足|额度不足|欠费)"
    ),
    "auth": re.compile(
        _BLOCKER_PREFIX + r"(?:unauthorized\b|invalid (?:api[ _-]?key|token)|"
        r"authentication_error|鉴权失败|认证失败)"
    ),
}

UNKNOWN_CODEX_FOOTER = "unrecognized Codex status footer"
CODEX_MODEL_STATUS = re.compile(
    r"(?i)^GPT-[\w.-]+[ \t]+(?:[a-z][a-z0-9.-]{0,31}[ \t]+)?"
    r"(?:default|minimal|low|medium|high|xhigh|max|ultra)\s+·\s+.+$"
)
CODEX_SHORTCUTS = re.compile(
    r"^(?:(?:← for agents · )?\? for shortcuts(?:\s.*)?|⚠ \d+ warnings? · f2 to view)$"
)
# Codex keeps its transcript above the composer. Match complete status lines there.
CODEX_BUSY = re.compile(
    r"(?im)^[ \t]*(?:[•●◦·][ \t]+)?(?:"
    r"(?:working|thinking|running|compacting|compressing|clearing|正在执行|思考中|正在压缩|正在清空)"
    r"(?:[ \t]+(?:context|conversation))?[ \t]*"
    r"(?:\((?:\d[^()\r\n]*[•·][ \t]*)?esc to (?:interrupt|cancel)\)|…|\.{3})"
    r"|compacting(?: context)?|compressing context|clearing (?:context|conversation)"
    r"|esc to (?:interrupt|cancel))"
    r"(?:[ \t]+·[^\r\n]*)?[ \t]*$"
)
TOOL_PROGRESS = re.compile(
    r"(?im)^\s*[•●]\s*(?:Ran |Read |Edited |Updated |Added |Deleted |Bash\(|Read\(|Edit\()"
)
DRAFT_REASON = "verified agent input draft"
COMMAND_MENU = re.compile(
    r"(?i)(enter to (?:select|confirm)|esc to (?:cancel|close|go back)|"
    r"press (?:enter|escape|esc) to|按(?:回车| Enter| Esc).*(?:选择|确认|返回|关闭))"
)


def composer_range(screen, prompt, *, modern=False):
    """Bound the composer by its prompt/footer and require a caret inside it."""
    lines = []
    offset = 0
    for part in screen.text.splitlines(keepends=True):
        if part.strip():
            lines.append((offset, part.rstrip("\r\n")))
        offset += len(part)
    if modern:
        if lines and CODEX_MODEL_STATUS.fullmatch(lines[-1][1].strip()):
            lines = lines[:-1]
        elif (
            len(lines) >= 2
            and CODEX_MODEL_STATUS.fullmatch(lines[-2][1].strip())
            and CODEX_SHORTCUTS.fullmatch(lines[-1][1].strip())
        ):
            lines = lines[:-2]
        else:
            return None
    candidates = [
        (index, offset, line, line.index(prompt))
        for index, (offset, line) in enumerate(lines)
        if re.fullmatch(r"[ \t]*" + re.escape(prompt) + r"(?: (.*))?", line.rstrip())
    ]
    if not candidates:
        return None
    gutter = min(candidate[3] for candidate in candidates)
    if gutter != 0:
        return None  # UIA may have truncated the real prompt, leaving an indented continuation.
    aligned = [candidate for candidate in candidates if candidate[3] == gutter]
    index, offset, line, _ = aligned[-1]
    if len(aligned) > 1 and not re.search(
        r"\r?\n[ \t]*\r?\n", screen.text[aligned[-2][1] : offset]
    ):
        return None  # Adjacent prompts at the same gutter have no safe composer boundary.
    start = offset + line.index(prompt) + 2
    end = lines[-1][0] + len(lines[-1][1].rstrip())
    return start, max(start, end), [value for _, value in lines[:index]]


def codex_input(screen, completion_rule):
    """Recognize the current Codex composer, including its status footer."""
    region = composer_range(screen, "›", modern=True)
    if region is None:
        return None
    start, end, context_lines = region
    value = screen.text[start:end].strip()
    empty = value in {"", "Ask Codex to do anything"} and screen.cursor_offset == start
    # A completion separator ends earlier execution/approval messages in scrollback.
    last_completion = max(
        (index for index, line in enumerate(context_lines) if completion_rule.fullmatch(line)),
        default=-1,
    )
    # Once a completion separator is found, every following line belongs to
    # the current turn. Do not truncate this context: a running indicator can
    # be followed by enough streamed output to sit more than five lines above
    # the composer.
    context = "\n".join(context_lines[last_completion + 1 :])
    return empty, context


class Detector:
    def __init__(self, rules=None):
        self.rules = {
            key: re.compile(value) for key, value in (DEFAULT_RULES | (rules or {})).items()
        }
        self.codex_busy = self.rules["busy"] if rules and "busy" in rules else CODEX_BUSY

    @staticmethod
    def _draft_value(screen, agent, *, modern=False):
        region = composer_range(screen, "›" if agent == Agent.CODEX else "❯", modern=modern)
        if region is None or screen.cursor_offset is None:
            return None
        start, end, _ = region
        value = screen.text[start:end]
        if not start <= screen.cursor_offset <= end or not value.strip() or len(value) > 24000:
            return None
        return value

    def draft(self, screen, *, include_placeholder=False):
        observation = self.detect(screen)
        modern = codex_input(screen, self.rules["codex_complete"]) is not None
        if observation.reason != DRAFT_REASON and not (
            include_placeholder
            and modern
            and observation.agent == Agent.CODEX
            and observation.state == ScreenState.READY
        ):
            return None
        value = self._draft_value(screen, observation.agent, modern=modern)
        return (observation.agent, value) if value is not None else None

    def detect(self, screen: Screen) -> Observation:
        def result(agent, state, confidence, reason):
            return Observation(agent, state, confidence, reason, screen.text)

        reason = getattr(screen, "capture_error", "")
        if not reason and screen.tabs != 1:
            reason = (
                f"multiple terminal tabs detected: {screen.tabs}"
                if screen.tabs > 1
                else "terminal tab count unavailable"
            )
        if not reason and screen.panes != 1:
            reason = (
                f"multiple terminal panes detected: {screen.panes}"
                if screen.panes > 1
                else "terminal pane count unavailable"
            )
        if not reason and not screen.readable:
            reason = "UIA terminal text unavailable"
        if not reason and screen.blocked:
            reason = "terminal input overlay visible"
        if reason:
            return result(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, reason)
        text = screen.text[-16000:]
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        if not lines:
            return result(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "no readable terminal text")
        modern_input = codex_input(screen, self.rules["codex_complete"])
        if modern_input is not None:
            empty, context = modern_input
            if self.rules["approval"].search(context):
                return result(
                    Agent.CODEX, ScreenState.APPROVAL, 0.95, "approval/login interaction visible"
                )
            if self.codex_busy.search(context):
                return result(Agent.CODEX, ScreenState.BUSY, 0.95, "agent execution indicator")
            if empty:
                return result(
                    Agent.CODEX,
                    ScreenState.READY,
                    0.97,
                    "Codex empty input cursor and status footer",
                )
            if self._draft_value(screen, Agent.CODEX, modern=True) is not None:
                return result(Agent.CODEX, ScreenState.UNKNOWN, 0.97, DRAFT_REASON)
            return result(
                Agent.CODEX,
                ScreenState.UNKNOWN,
                0.5,
                "Codex input is not empty or cursor unavailable",
            )
        # Diagnose layout drift without treating a possible footer as an editable draft.
        footer = lines[-2] if len(lines) > 1 and CODEX_SHORTCUTS.fullmatch(
            lines[-1].strip()
        ) else lines[-1]
        if (
            footer.lstrip().upper().startswith("GPT-") and "·" in footer
            and not CODEX_MODEL_STATUS.fullmatch(footer.strip())
            and any(line.startswith("›") for line in lines[-6:])
        ):
            return result(Agent.UNKNOWN, ScreenState.UNKNOWN, 0.1, UNKNOWN_CODEX_FOOTER)
        # Use the latest banner; historical banners from another CLI must not win.
        identities = []
        for agent in (Agent.CODEX, Agent.CLAUDE):
            identities.extend(
                (match.start(), agent) for match in self.rules[f"{agent}_identity"].finditer(text)
            )
        agent = max(identities, default=(-1, Agent.UNKNOWN))[1]
        last = lines[-1]
        if self.rules["shell_ready"].fullmatch(last):
            return result(Agent.SHELL, ScreenState.READY, 0.97, "current shell prompt")
        if last == DEEPSEEK_RUNNING:
            return result(Agent.DEEPSEEK, ScreenState.BUSY, 0.97, "agent execution indicator")
        if last.startswith(DEEPSEEK_PROMPT.rstrip()):
            prompt_start = len(screen.text.rstrip()) - len(last)
            if last == DEEPSEEK_PROMPT.rstrip() and (
                screen.cursor_offset == prompt_start + len(DEEPSEEK_PROMPT)
            ):
                return result(
                    Agent.DEEPSEEK, ScreenState.READY, 0.97, "DeepSeek empty input prompt"
                )
            return result(
                Agent.DEEPSEEK, ScreenState.UNKNOWN, 0.5,
                "DeepSeek input is not empty or cursor unavailable",
            )
        if agent == Agent.UNKNOWN:
            return result(
                agent, ScreenState.UNKNOWN, 0.1, "agent identity not established from UIA"
            )
        busy = self.codex_busy if agent == Agent.CODEX else self.rules["busy"]
        region = composer_range(screen, "›" if agent == Agent.CODEX else "❯")
        last_completion = max(
            (
                index
                for index, line in enumerate(lines)
                if self.rules["codex_complete"].fullmatch(line)
            ),
            default=-1,
        )
        activity = "\n".join(lines[last_completion + 1 :])
        if busy.search(activity):
            return result(agent, ScreenState.BUSY, 0.95, "agent execution indicator")
        if self.rules[f"{agent}_ready"].fullmatch(last) and (
            screen.cursor_offset is None
            or (region is not None and not screen.text[region[0] : region[1]].strip())
        ):
            return result(agent, ScreenState.READY, 0.97, "agent banner and empty input prompt")
        tail = "\n".join(lines[-5:])
        if self.rules["approval"].search(tail):
            return result(agent, ScreenState.APPROVAL, 0.95, "approval/login interaction visible")
        if self.rules["error"].search(last):
            return result(agent, ScreenState.ERROR, 0.95, "current error marker")
        if busy.search(tail):
            return result(agent, ScreenState.BUSY, 0.95, "agent execution indicator")
        if self._draft_value(screen, agent) is not None:
            context = "\n".join(region[2][-5:])
            if self.rules["approval"].search(context):
                return result(
                    agent, ScreenState.APPROVAL, 0.95, "approval/login interaction visible"
                )
            if busy.search(context):
                return result(agent, ScreenState.BUSY, 0.95, "agent execution indicator")
            return result(agent, ScreenState.UNKNOWN, 0.97, DRAFT_REASON)
        return result(agent, ScreenState.UNKNOWN, 0.5, "no current interactive state recognized")

    @staticmethod
    def new_lines(baseline, current):
        before, after = baseline.splitlines(), current.splitlines()
        for operation, _, _, start, end in SequenceMatcher(
            None, before, after, autojunk=False
        ).get_opcodes():
            if operation in {"insert", "replace"}:
                yield from after[start:end]

    def has_new_error(self, baseline, current, instruction="", *, error_rule=None):
        # Tool failures can be recovered within a turn. Only unresolved new errors count.
        error_rule = error_rule or self.rules["error"]
        added = set(self.new_lines(baseline, current))
        echoed = {line.strip() for line in instruction.splitlines()}
        lines, candidates, fenced = current.splitlines(), [], False
        for index, line in enumerate(lines):
            if line.strip().startswith("```"):
                fenced = not fenced
                continue
            if not fenced and line in added and line.strip() not in echoed:
                candidates.append((index, line))
        last_error = max(
            (index for index, line in candidates if error_rule.search(line)),
            default=-1,
        )
        if last_error < 0:
            return False
        following = [(index, line) for index, line in candidates if index > last_error]
        if any(TOOL_PROGRESS.search(line) for _, line in following):
            return False
        # A timer alone also appears after CLI failures. Require a fresh, unquoted
        # completion separator AND a final response after it, excluding composer chrome.
        ignored = [
            self.rules[name]
            for name in ("codex_identity", "claude_identity", "codex_ready", "claude_ready")
        ]
        for index, line in following:
            if not self.rules["codex_complete"].fullmatch(line):
                continue
            if not self.has_new_completion(baseline, "\n".join(lines[: index + 1]), instruction):
                continue
            if any(
                report.strip(" \t─━═-")
                and not any(rule.search(report) for rule in ignored)
                and not re.match(r"^\s*[›❯](?:\s|$)", report)
                and not self.rules["codex_complete"].fullmatch(report)
                and not CODEX_MODEL_STATUS.fullmatch(report.strip())
                and not CODEX_SHORTCUTS.fullmatch(report.strip())
                for position, report in following
                if position > index
            ):
                return False
        return True

    def manual_blocker(self, baseline, current, instruction=""):
        tail = current.splitlines()[-12:]
        for category, rule in MANUAL_BLOCKERS.items():
            if any(rule.search(line) for line in tail) and self.has_new_error(
                baseline, current, instruction, error_rule=rule
            ):
                return BLOCKER_MESSAGES[category]
        return None

    def has_command_menu(self, baseline, current):
        new = set(self.new_lines(baseline, current))
        return any(COMMAND_MENU.search(line) for line in current.splitlines()[-8:] if line in new)

    def has_command_response(self, baseline, current, instruction):
        """Ignore input echo and footer redraws; a reset may only remove old output."""
        echoed = {line.strip() for line in instruction.splitlines()}

        def content(text):
            lines = []
            for line in text.splitlines():
                line = line.strip()
                if (
                    not line
                    or line.lstrip("›❯> ") in echoed
                    or line in {"›", "❯", "› Ask Codex to do anything"}
                    or CODEX_SHORTCUTS.fullmatch(line)
                    or re.fullmatch(r"(?i)\d+% context left.*", line)
                ):
                    continue
                if CODEX_MODEL_STATUS.fullmatch(line):
                    line = line.split("·", 1)[0].strip()
                lines.append(line)
            return "\n".join(lines)

        before, after = content(baseline), content(current)
        if resets_context(instruction):
            return before != after
        return any(self.new_lines(before, after))

    def has_new_completion(self, baseline, current, instruction=""):
        def markers(text):
            # Normalize decoration/spacing; redrawing an old line is not a new completion.
            found = []
            fence_indent = None
            for line in text.splitlines():
                stripped = line.strip()
                # Collapsed tool output can omit its closing fence. A new message
                # at the Codex gutter is outside that indented output/code block.
                if fence_indent and re.match(r"^[•●›](?:[ \t]|$)", line):
                    fence_indent = None
                if stripped.startswith("```"):
                    fence_indent = (
                        len(line) - len(line.lstrip()) if fence_indent is None else None
                    )
                    continue
                if fence_indent is not None:
                    continue
                match = self.rules["codex_complete"].fullmatch(line)
                if match:
                    found.append(re.sub(r"\s+", "", match.group().strip(" \t─━═-")).casefold())
            return Counter(found)

        before, after = markers(baseline), markers(current)
        echoed = markers(instruction)
        return any(
            count > before[marker] and marker not in echoed for marker, count in after.items()
        )

    @staticmethod
    def deepseek_outcome(baseline, current):
        previous = {line.rstrip() for line in baseline.splitlines()}
        for line in reversed(current.splitlines()):
            marker = DEEPSEEK_TURN.fullmatch(line.rstrip())
            if marker:
                return marker[1] if line.rstrip() not in previous else None
        return None

    def result_text(self, baseline, current, instruction):
        baseline = normalize_terminal_text(baseline).text
        current = normalize_terminal_text(current).text
        instruction_lines = {line.strip() for line in instruction.splitlines()}
        ignored_rules = [
            self.rules[name]
            for name in (
                "codex_identity", "claude_identity", "codex_ready", "claude_ready",
                "codex_complete", "busy",
            )
        ]
        lines = [
            line
            for line in self.new_lines(baseline, current)
            if line.strip() not in instruction_lines
            and not line.startswith(DEEPSEEK_PROMPT.rstrip())
            and line != DEEPSEEK_RUNNING
            and not DEEPSEEK_TURN.fullmatch(line.rstrip())
            and not CODEX_MODEL_STATUS.fullmatch(line.strip())
            and not CODEX_SHORTCUTS.fullmatch(line.strip())
            and not any(rule.search(line) for rule in ignored_rules)
        ]
        return clean_result_text("\n".join(lines))
