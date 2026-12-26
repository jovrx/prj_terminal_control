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


@pytest.mark.parametrize(
    "output,failed",
    [
        ("Error: request failed\n›", True),
        ("Error: request failed\nTry again later\n›", True),
        ("Error: request failed\nWorked for 2s\n›", True),
        ("Error: preview failed\nWorked for 2s\n已完成优化，测试通过\n›", False),
        ("Error: preview failed\n• Ran pytest\n168 passed\n❯", False),
        ("Error: preview failed\n● Bash(pytest)\n168 passed\n❯", False),
        ("• Ran pytest\nError: request failed\n❯", True),
        ("Worked for 2s\nError: request failed\n›", True),
        ("Error: preview failed\n• Ran pytest\nFatal: agent exited\n›", True),
        ("```text\nError: example only\n```\nWorked for 2s\nDone\n›", False),
        ("Error: request failed\n```text\n• Ran pytest\n```\n›", True),
        ("Error: request failed\n```text\nWorked for 2s\n```\nDone\n›", True),
    ],
)
def test_only_unresolved_new_errors_fail_the_turn(output, failed):
    assert Detector().has_new_error("OpenAI Codex\n›", "OpenAI Codex\n" + output) == failed


def test_old_completion_cannot_clear_new_error():
    baseline = "OpenAI Codex\nWorked for 2s\nOld answer\n›"
    current = "OpenAI Codex\nError: request failed\nWorked for 2s\nNew answer\n›"
    assert Detector().has_new_error(baseline, current)


def test_echoed_completion_cannot_clear_new_error():
    current = "OpenAI Codex\nError: request failed\nWorked for 2s\nSome text\n›"
    assert Detector().has_new_error("OpenAI Codex\n›", current, "Worked for 2s")


def test_ready_composer_footer_is_not_a_final_report():
    screen = modern_codex_screen("Error: request failed\nWorked for 2s")
    assert Detector().has_new_error("OpenAI Codex\n›", screen.text)


def test_title_alone_cannot_authorize_input():
    result = Detector().detect(Screen(text="", title="Codex", readable=False))
    assert result.state == ScreenState.UNKNOWN
    assert result.confidence < 0.9


@pytest.mark.parametrize("kwargs", [{"tabs": 2}, {"panes": 2}, {"readable": False}])
def test_ambiguous_terminal_is_unknown(kwargs):
    assert Detector().detect(Screen(text="OpenAI Codex\n›", **kwargs)).state == ScreenState.UNKNOWN


def modern_codex_screen(prefix="Work completed", *, cursor=True, entered="", effort="high"):
    from dataclasses import asdict
    from types import SimpleNamespace

    prompt = "› " + (entered or "Ask Codex to do anything")
    text = (
        prefix
        + "\n\n"
        + prompt
        + f"\n\nGPT-6.1-Sol {effort} · D:\\work\\example"
        + "\n← for agents · ? for shortcuts    ⚠ 2 warnings · f2 to view"
    )
    offset = text.index(prompt) + 2 + len(entered) if cursor else None
    return SimpleNamespace(**(asdict(Screen(text=text)) | {"cursor_offset": offset}))


@pytest.mark.parametrize(
    "prefix,entered,state",
    [
        ("Done", "", ScreenState.READY),
        ("• Working (2s • esc to interrupt)", "", ScreenState.BUSY),
        ("Do you want to proceed?", "", ScreenState.APPROVAL),
        ("Done", "unfinished", ScreenState.UNKNOWN),
    ],
)
def test_codex_named_model_footer_retains_input_guards(prefix, entered, state):
    screen = modern_codex_screen(prefix, entered=entered)
    screen.text = screen.text.replace("GPT-6.1-Sol high", "GPT-6.3 Astra high")
    detector = Detector()
    observation = detector.detect(screen)
    assert (observation.agent, observation.state) == (Agent.CODEX, state)
    assert detector.draft(screen) == ((Agent.CODEX, entered) if entered else None)
    screen.cursor_offset = None
    assert detector.detect(screen).state != ScreenState.READY
    assert detector.draft(screen) is None


@pytest.mark.parametrize("effort", ["default", "high"])
def test_modern_codex_placeholder_with_empty_cursor_is_ready_without_scrollback_banner(effort):
    result = Detector().detect(modern_codex_screen(effort=effort))
    assert result.agent == Agent.CODEX
    assert result.state == ScreenState.READY
    assert result.confidence >= 0.9


@pytest.mark.parametrize("effort", ["default", "high"])
@pytest.mark.parametrize("entered", ["finish my changes", "Ask Codex to do anything"])
def test_modern_codex_typed_input_is_not_ready_even_if_it_matches_placeholder(entered, effort):
    screen = modern_codex_screen(entered=entered, effort=effort)
    assert Detector().detect(screen).state != ScreenState.READY


@pytest.mark.parametrize("effort", ["default", "high"])
def test_modern_codex_placeholder_needs_verified_empty_cursor(effort):
    screen = modern_codex_screen(cursor=False, effort=effort)
    assert Detector().detect(screen).state != ScreenState.READY


@pytest.mark.parametrize("agent,prompt", [(Agent.CODEX, "›"), (Agent.CLAUDE, "❯")])
@pytest.mark.parametrize("position", [0, 2, 5])
def test_verified_draft_can_be_replaced_but_is_never_ready(agent, prompt, position):
    banner = "OpenAI Codex" if agent == Agent.CODEX else "Claude Code"
    text = f"{banner}\n{prompt} draft"
    screen = Screen(text=text, cursor_offset=text.index(prompt) + 2 + position)
    observation = Detector().detect(screen)
    assert observation.agent == agent and observation.state == ScreenState.UNKNOWN
    assert observation.confidence >= 0.9
    assert Detector().draft(screen) == (agent, "draft")


@pytest.mark.parametrize("effort", ["default", "high"])
def test_modern_multiline_draft_has_verified_cursor_and_status_footer(effort):
    screen = modern_codex_screen(entered="first\n  second", effort=effort)
    assert Detector().draft(screen) == (Agent.CODEX, "first\n  second")
    assert Detector().detect(screen).state == ScreenState.UNKNOWN


@pytest.mark.parametrize("agent,prompt", [("OpenAI Codex", "›"), ("Claude Code", "❯")])
@pytest.mark.parametrize("indicator", ["◦ Working (esc to interrupt)", "Do you want to proceed?"])
def test_long_draft_cannot_hide_current_execution_or_approval(agent, prompt, indicator):
    text = f"{agent}\n{indicator}\n{prompt} first\n  second\n  third\n  fourth\n  fifth\n  sixth"
    screen = Screen(text=text, cursor_offset=len(text))
    assert Detector().draft(screen) is None
    assert Detector().detect(screen).state in {ScreenState.BUSY, ScreenState.APPROVAL}


@pytest.mark.parametrize("prompt", ["›", "  ›"])
def test_prompt_like_continuation_cannot_create_false_empty_composer(prompt):
    text = f"OpenAI Codex\n› preserved old instruction\n{prompt} \nGPT-6.1-Sol high · D:\\work"
    screen = Screen(text=text, cursor_offset=text.index(prompt + " \n") + len(prompt) + 1)
    assert Detector().detect(screen).state != ScreenState.READY


def test_truncated_outer_prompt_cannot_turn_indented_continuation_into_composer():
    text = "  › partial\nGPT-6.1-Sol high · D:\\work"
    screen = Screen(text=text, cursor_offset=11)
    assert Detector().draft(screen) is None


@pytest.mark.parametrize("kind", ["selection", "busy", "approval", "overlay", "outside"])
def test_unsafe_composer_never_authorizes_draft_replacement(kind):
    prefix = {"busy": "◦ Working (esc to interrupt)", "approval": "Do you want to proceed?"}.get(
        kind, "Done"
    )
    screen = modern_codex_screen(prefix, entered="draft", cursor=kind != "selection")
    if kind == "overlay":
        screen.blocked = True
    if kind == "outside":
        screen.cursor_offset = 0
    assert Detector().draft(screen) is None


@pytest.mark.parametrize("entered", ["", "请继续", "Ask Codex to do anything"])
def test_codex_merged_status_footer_preserves_input_guard(entered):
    screen = modern_codex_screen(entered=entered)
    screen.text = screen.text.rsplit("\n", 1)[0] + " · Main [default]  ⚠ 1 warning · f2 to view"
    result = Detector().detect(screen)
    assert result.agent == Agent.CODEX
    assert result.state == (ScreenState.READY if not entered else ScreenState.UNKNOWN)


def test_codex_merged_footer_running_indicator_still_blocks_input():
    screen = modern_codex_screen("◦ Working (36m 46s • esc to interrupt)")
    screen.text = screen.text.rsplit("\n", 1)[0] + " · ← for agents  ⚠ 2 warnings"
    assert Detector().detect(screen).state == ScreenState.BUSY


@pytest.mark.parametrize("warning", ["1 warning", "2 warnings"])
@pytest.mark.parametrize("entered", ["", "开发"])
def test_codex_warning_only_footer_recognizes_current_composer(warning, entered):
    screen = modern_codex_screen(
        "Worked for 24m 59s • 11:29\n1 background terminal running · /ps to view · /stop to close",
        entered=entered,
    )
    screen.text = screen.text.rsplit("\n", 1)[0] + f"\n    ⚠ {warning} · f2 to view"
    detector = Detector()
    observation = detector.detect(screen)
    assert observation.agent == Agent.CODEX
    assert observation.state == (ScreenState.UNKNOWN if entered else ScreenState.READY)
    assert detector.draft(screen) == ((Agent.CODEX, entered) if entered else None)

    screen.cursor_offset = None
    assert detector.detect(screen).state == ScreenState.UNKNOWN
    assert detector.draft(screen) is None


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


def test_modern_running_indicator_farther_than_five_lines_blocks_readiness():
    result = Detector().detect(
        modern_codex_screen(
            "Worked for 2s • 01:01\n"
            "◦ Working (esc to interrupt)\n"
            "Reading files\none\ntwo\nthree\nfour\nfive\nsix"
        )
    )
    assert result.state == ScreenState.BUSY


@pytest.mark.parametrize(
    "output",
    [
        "• The local service is running.",
        "• Wait for the turn, or press esc to interrupt.",
    ],
)
def test_codex_transcript_prose_does_not_keep_empty_composer_busy(output):
    screen = modern_codex_screen(f"Worked for 2s • 01:01\n{output}")
    assert Detector().detect(screen).state == ScreenState.READY


def test_codex_running_status_can_include_background_terminal_summary():
    screen = modern_codex_screen(
        "• Working (4m 52s • esc to interrupt) · 1 background terminal running · /ps to view"
    )
    assert Detector().detect(screen).state == ScreenState.BUSY


def test_worked_marker_inside_code_block_is_not_completion_evidence():
    before = "OpenAI Codex\n›"
    after = "OpenAI Codex\nHere is an example:\n```text\nWorked for 2s\n```\n›"
    assert not Detector().has_new_completion(before, after)


@pytest.mark.parametrize("boundary", ["• Ran Get-Date", "• Answer completed", "› New question"])
def test_collapsed_tool_code_fence_does_not_hide_later_completion(boundary):
    before = (
        'OpenAI Codex\n• Called browser\n    ```json\n    {"ok": true}\n'
        "    +2 lines (ctrl+t to view transcript)\n"
        "• Previous answer\n  Worked for 8m 28s • 13:58\n›"
    )
    after = before + f"\n{boundary}\n  Worked for 1m 8s • 14:00\n›"
    assert Detector().has_new_completion(before, after)
    assert not Detector().has_new_completion(before, before + "\n• Ordinary new output\n›")


def test_message_bullets_inside_code_example_cannot_expose_quoted_completion():
    after = (
        "OpenAI Codex\n• Example:\n  ```text\n  • Answer completed\n"
        "  Worked for 2s\n  ```\n›"
    )
    assert not Detector().has_new_completion("OpenAI Codex\n›", after)


@pytest.mark.parametrize("prefix", ["Done", "OpenAI Codex v1"])
def test_unrecognized_codex_footer_is_diagnosed_but_not_authorized(prefix):
    screen = modern_codex_screen(prefix, effort="Astra new-mode")
    result = Detector().detect(screen)
    assert result.state == ScreenState.UNKNOWN
    assert result.reason == "unrecognized Codex status footer"
    assert Detector().draft(screen) is None


def test_manual_blocker_ignores_stale_quoted_echo_and_resolved_errors():
    detector = Detector()
    line = "API Error: 400 context_length_exceeded"
    assert not detector.manual_blocker(line, line + "\n›")
    assert not detector.manual_blocker("", line, line)
    assert not detector.manual_blocker("", f"```\n{line}\n```\n›")
    assert not detector.manual_blocker("", f"{line}\nWorked for 2s\n任务已完成\n›")
