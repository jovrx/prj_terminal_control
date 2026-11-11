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


def modern_codex_screen(prefix="Work completed", *, cursor=True, entered=""):
    from dataclasses import asdict
    from types import SimpleNamespace

    prompt = "› " + (entered or "Ask Codex to do anything")
    text = (
        prefix
        + "\n\n"
        + prompt
        + "\n\nGPT-6.1-Sol high · D:\\work\\example"
        + "\n← for agents · ? for shortcuts    ⚠ 2 warnings · f2 to view"
    )
    offset = text.index(prompt) + 2 + len(entered) if cursor else None
    return SimpleNamespace(**(asdict(Screen(text=text)) | {"cursor_offset": offset}))


def test_modern_codex_placeholder_with_empty_cursor_is_ready_without_scrollback_banner():
    result = Detector().detect(modern_codex_screen())
    assert result.agent == Agent.CODEX
    assert result.state == ScreenState.READY
    assert result.confidence >= 0.9


@pytest.mark.parametrize("entered", ["finish my changes", "Ask Codex to do anything"])
def test_modern_codex_typed_input_is_not_ready_even_if_it_matches_placeholder(entered):
    assert Detector().detect(modern_codex_screen(entered=entered)).state != ScreenState.READY


def test_modern_codex_placeholder_needs_verified_empty_cursor():
    assert Detector().detect(modern_codex_screen(cursor=False)).state != ScreenState.READY


def test_modern_codex_running_indicator_wins_over_idle_placeholder():
    result = Detector().detect(
        modern_codex_screen("◦ Working (esc to interrupt)\n  └ Reading files")
    )
    assert result.agent == Agent.CODEX
    assert result.state == ScreenState.BUSY


def test_modern_codex_approval_wins_over_placeholder():
    result = Detector().detect(modern_codex_screen("Do you want to proceed?\n1. Yes\n2. No"))
    assert result.state == ScreenState.APPROVAL


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"tabs": 2}, "multiple terminal tabs detected: 2"),
        ({"panes": 2}, "multiple terminal panes detected: 2"),
        ({"readable": False}, "UIA terminal text unavailable"),
        ({"blocked": True}, "terminal input overlay visible"),
    ],
)
def test_unknown_reason_identifies_the_actual_blocker(kwargs, reason):
    result = Detector().detect(Screen(text="OpenAI Codex\n›", **kwargs))
    assert result.reason == reason
    assert result.state == ScreenState.UNKNOWN


@pytest.mark.parametrize(
    "marker",
    [
        "Worked for 2s • 01:01",
        "Worked for 1m 15s • 01:05",
        "─ Worked for 2h 3m 4s ─────",
        "Worked for 0.5s",
    ],
)
def test_new_codex_worked_for_marker_is_completion_evidence(marker):
    assert Detector().has_new_completion("OpenAI Codex\n›", f"OpenAI Codex\n{marker}\n›")


@pytest.mark.parametrize(
    "marker",
    [
        "› please print Worked for 2s",
        "The output includes Worked for 2s",
        "Worked for a while",
        "Worked for 2s but still running",
        "Worked for 2s",
    ],
)
def test_existing_or_quoted_completion_text_is_not_new_evidence(marker):
    before = "OpenAI Codex\nWorked for 2s\n›"
    after = f"OpenAI Codex\nnew ordinary answer\n{marker}\n›"
    assert not Detector().has_new_completion(before, after)


def test_old_completion_surviving_scrollback_trim_is_not_new():
    before = "Old scrollback\nWorked for 2s • 01:01\nOld answer\n›"
    after = "Worked for 2s • 01:01\nOld answer\nnew output\n›"
    assert not Detector().has_new_completion(before, after)


def test_two_turns_with_identical_completion_duration_are_distinguished_by_new_occurrence():
    before = "OpenAI Codex\nWorked for 2s\nOld answer\n›"
    after = "OpenAI Codex\nWorked for 2s\nOld answer\nWorked for 2s\nNew answer\n›"
    assert Detector().has_new_completion(before, after)


def test_completion_marker_echoed_from_task_instruction_is_not_evidence():
    instruction = "请输出以下文本\nWorked for 2s • 01:01"
    assert not Detector().has_new_completion("OpenAI Codex\n›", instruction + "\n›", instruction)


def test_redrawing_old_completion_decoration_is_not_a_new_marker():
    assert not Detector().has_new_completion(
        "─ Worked for 2s • 01:01 ─────", "Worked for 2s • 01:01\nNew ordinary output"
    )


@pytest.mark.parametrize(
    "previous",
    [
        "◦ Working (esc to interrupt)",
        "Do you want to proceed?\n1. Yes\n2. No",
    ],
)
def test_completion_separator_supersedes_previous_turn_activity(previous):
    result = Detector().detect(modern_codex_screen(f"{previous}\nWorked for 2s • 01:01\nDone"))
    assert result.state == ScreenState.READY


@pytest.mark.parametrize(
    "current,state",
    [
        ("◦ Working (esc to interrupt)", ScreenState.BUSY),
        ("Do you want to proceed?", ScreenState.APPROVAL),
    ],
)
def test_activity_after_completion_separator_still_blocks_readiness(current, state):
    result = Detector().detect(modern_codex_screen(f"Worked for 2s • 01:01\n{current}"))
    assert result.state == state
