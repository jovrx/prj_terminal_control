import pytest

from terminal_agent.detector import Detector
from terminal_agent.models import Agent, Screen, ScreenState


@pytest.mark.parametrize(
    "text,agent,state",
    [
        ("OpenAI Codex v1\n›", Agent.CODEX, ScreenState.READY),
        ("Claude Code v2\n❯", Agent.CLAUDE, ScreenState.READY),
        ("PS D:\\work>", Agent.SHELL, ScreenState.READY),
        ("Microsoft Windows\nC:\\Users\\cc>", Agent.SHELL, ScreenState.READY),
        ("OpenAI Codex\n• Working (esc to interrupt)", Agent.CODEX, ScreenState.BUSY),
        ("Claude Code\nDo you want to proceed?\n1. Yes\n2. No", Agent.CLAUDE, ScreenState.APPROVAL),
        ("OpenAI Codex\nError: connection failed", Agent.CODEX, ScreenState.ERROR),
        ("Claude Code\nold Error: failed\nnew output\n❯", Agent.CLAUDE, ScreenState.READY),
        ("Claude Code\nDo you want to proceed?\nold response\n❯", Agent.CLAUDE, ScreenState.READY),
        ("just text", Agent.UNKNOWN, ScreenState.UNKNOWN),
        ("›", Agent.UNKNOWN, ScreenState.UNKNOWN),
        ("Claude Code\n❯ unfinished input", Agent.CLAUDE, ScreenState.UNKNOWN),
    ],
)
def test_current_screen_signals(text, agent, state):
    result = Detector().detect(Screen(text=text))
    assert result.agent == agent
    assert result.state == state


def test_title_alone_cannot_authorize_input():
    result = Detector().detect(Screen(text="", title="Codex", readable=False))
    assert result.state == ScreenState.UNKNOWN
    assert result.confidence < 0.9


@pytest.mark.parametrize("kwargs", [{"tabs": 2}, {"panes": 2}, {"readable": False}])
def test_ambiguous_terminal_is_unknown(kwargs):
    assert Detector().detect(Screen(text="OpenAI Codex\n›", **kwargs)).state == ScreenState.UNKNOWN
