import re
from collections import Counter
from difflib import SequenceMatcher

from .models import Agent, Observation, Screen, ScreenState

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
    r"(?:working|thinking|running|正在执行|思考中)\s*[.…(])",
    "approval": r"(?i)(do you want to (?:proceed|allow)|would you like to (?:run|proceed)|"
    r"approve this|allow (?:once|always)|sign in|log in|login required|"
    r"trust this (?:folder|workspace)|确认授权|是否(?:允许|继续)|需要登录)",
    "error": r"(?i)^\s*(?:error:|fatal:|agent exited|错误[:：]|执行失败)",
}

CODEX_MODEL_STATUS = re.compile(
    r"(?i)^GPT-[\w.-]+\s+(?:minimal|low|medium|high|xhigh|max|ultra)\s+·\s+.+$"
)
CODEX_SHORTCUTS = re.compile(r"^(?:← for agents · )?\? for shortcuts(?:\s.*)?$")


def codex_input(screen, completion_rule):
    """Recognize the current Codex composer, including its status footer."""
    lines = []
    offset = 0
    for part in screen.text.splitlines(keepends=True):
        if part.strip():
            lines.append((offset, part.rstrip("\r\n")))
        offset += len(part)
    if len(lines) < 3:
        return None
    if not CODEX_MODEL_STATUS.fullmatch(lines[-2][1].strip()):
        return None
    if not CODEX_SHORTCUTS.fullmatch(lines[-1][1].strip()):
        return None
    start, line = lines[-3]
    prompt = re.fullmatch(r"[ \t]*›(?: (.*))?", line.rstrip())
    if not prompt:
        return None
    value = (prompt.group(1) or "").strip()
    empty = (
        value in {"", "Ask Codex to do anything"}
        and screen.cursor_offset == start + line.index("›") + 2
    )
    context_lines = [line for _, line in lines[:-3]]
    # A completion separator ends earlier execution/approval messages in scrollback.
    last_completion = max(
        (index for index, line in enumerate(context_lines) if completion_rule.fullmatch(line)),
        default=-1,
    )
    context = "\n".join(context_lines[last_completion + 1 :][-5:])
    return empty, context


class Detector:
    def __init__(self, rules=None):
        self.rules = {
            key: re.compile(value) for key, value in (DEFAULT_RULES | (rules or {})).items()
        }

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
            if self.rules["busy"].search(context):
                return result(Agent.CODEX, ScreenState.BUSY, 0.95, "agent execution indicator")
            if empty:
                return result(
                    Agent.CODEX,
                    ScreenState.READY,
                    0.97,
                    "Codex empty input cursor and status footer",
                )
            return result(
                Agent.CODEX,
                ScreenState.UNKNOWN,
                0.5,
                "Codex input is not empty or cursor unavailable",
            )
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
        if agent == Agent.UNKNOWN:
            return result(
                agent, ScreenState.UNKNOWN, 0.1, "agent identity not established from UIA"
            )
        if self.rules[f"{agent}_ready"].fullmatch(last):
            return result(agent, ScreenState.READY, 0.97, "agent banner and empty input prompt")
        tail = "\n".join(lines[-5:])
        if self.rules["approval"].search(tail):
            return result(agent, ScreenState.APPROVAL, 0.95, "approval/login interaction visible")
        if self.rules["error"].search(last):
            return result(agent, ScreenState.ERROR, 0.95, "current error marker")
        if self.rules["busy"].search(tail):
            return result(agent, ScreenState.BUSY, 0.95, "agent execution indicator")
        return result(agent, ScreenState.UNKNOWN, 0.5, "no current interactive state recognized")

    @staticmethod
    def new_lines(baseline, current):
        before, after = baseline.splitlines(), current.splitlines()
        for operation, _, _, start, end in SequenceMatcher(
            None, before, after, autojunk=False
        ).get_opcodes():
            if operation in {"insert", "replace"}:
                yield from after[start:end]

    def has_new_error(self, baseline, current):
        # Distinguish historical errors from new errors hidden by a trailing prompt.
        return any(self.rules["error"].search(line) for line in self.new_lines(baseline, current))

    def has_new_completion(self, baseline, current, instruction=""):
        def markers(text):
            # Normalize decoration/spacing; redrawing an old line is not a new completion.
            return Counter(
                re.sub(r"\s+", "", match.group().strip(" \t─━═-")).casefold()
                for line in text.splitlines()
                if (match := self.rules["codex_complete"].fullmatch(line))
            )

        before, after = markers(baseline), markers(current)
        echoed = markers(instruction)
        return any(
            count > before[marker] and marker not in echoed for marker, count in after.items()
        )

    def result_excerpt(self, baseline, current, instruction):
        instruction_lines = {line.strip() for line in instruction.splitlines()}
        ignored_rules = [
            self.rules[name]
            for name in ("codex_identity", "claude_identity", "codex_ready", "claude_ready", "busy")
        ]
        lines = [
            line
            for line in self.new_lines(baseline, current)
            if line.strip()
            and line.strip() not in instruction_lines
            and not any(rule.search(line) for rule in ignored_rules)
        ]
        return "\n".join(lines[-20:])[-2000:]
