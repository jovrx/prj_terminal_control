import re
from difflib import SequenceMatcher

from .models import Agent, Observation, Screen, ScreenState

DEFAULT_RULES = {
    "codex_identity": r"(?i)(?:OpenAI\s+Codex|Codex\s+(?:CLI|v\d))",
    "claude_identity": r"(?i)Claude\s+Code",
    "codex_ready": r"^\s*›\s*$",
    "claude_ready": r"^\s*❯\s*$",
    "shell_ready": r"^(?:PS\s+[^\r\n>]+>|[A-Za-z]:\\[^\r\n>]*>)\s*$",
    "busy": r"(?i)(esc to (?:interrupt|cancel)|"
    r"(?:working|thinking|running|正在执行|思考中)\s*[.…(])",
    "approval": r"(?i)(do you want to (?:proceed|allow)|would you like to (?:run|proceed)|"
    r"approve this|allow (?:once|always)|sign in|log in|login required|"
    r"trust this (?:folder|workspace)|确认授权|是否(?:允许|继续)|需要登录)",
    "error": r"(?i)^\s*(?:error:|fatal:|agent exited|错误[:：]|执行失败)",
}


class Detector:
    def __init__(self, rules=None):
        self.rules = {
            key: re.compile(value) for key, value in (DEFAULT_RULES | (rules or {})).items()
        }

    def detect(self, screen: Screen) -> Observation:
        def result(agent, state, confidence, reason):
            return Observation(agent, state, confidence, reason, screen.text)

        if not screen.readable or screen.tabs != 1 or screen.panes != 1 or screen.blocked:
            return result(
                Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "UIA unavailable or multiple tabs/panes"
            )
        text = screen.text[-16000:]
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        if not lines:
            return result(Agent.UNKNOWN, ScreenState.UNKNOWN, 0, "no readable terminal text")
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
