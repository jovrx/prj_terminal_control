"""Native input boundary tests use isolated console models, never user windows."""

from dataclasses import replace
from hashlib import sha256

import pytest

from terminal_agent import console_input_probe as probe
from terminal_agent.models import RawWindow, Screen
from terminal_agent.windows import InputError

WINDOW = RawWindow(10, 100, "WindowsTerminal.exe", 1, "Test", window_token=5)
EMPTY = Screen(text="OpenAI Codex\n›", focused=False)
DIGEST = sha256(b'{"cursor_offset": null, "text": "OpenAI Codex\\n\\u203a"}').hexdigest()


class Console:
    def __init__(self):
        self.processes = {20: (2, 200, 10), 30: (3, 300, 11)}
        self.attached = None
        self.mode = 0x1F0
        self.closed = False
        self.events = []
        self.limit = None

    def candidates(self, _):
        return [(pid, value[0]) for pid, value in self.processes.items()]

    def created(self, pid):
        return self.processes[pid][0]

    def attach(self, pid):
        self.attached = pid
        return True

    def detach(self):
        self.attached = None

    def console_window(self):
        return self.processes[self.attached][1]

    def owner(self, hwnd):
        return next(v[2] for v in self.processes.values() if v[1] == hwnd)

    def open_input(self):
        return self.console_window()

    def input_mode(self, handle):
        return self.mode

    def write(self, handle, events):
        assert handle == 200, "Only the verified target console can receive input"
        count = len(events) if self.limit is None else min(len(events), self.limit)
        self.events.extend(events[:count])
        return count

    def close(self, handle):
        self.closed = True


class Backend:
    def __init__(self):
        self.valid = True
        self.screens = [EMPTY, replace(EMPTY, text="OpenAI Codex\n› typed")]

    def validate(self, _):
        return self.valid

    def capture(self, _):
        return self.screens.pop(0)


def inject(api, backend, text="中文😀\n第二行", **kwargs):
    return probe.inject(WINDOW, text, DIGEST, 0, backend, api, sleep=lambda _: None, **kwargs)


def test_unicode_and_multiline_events_keep_surrogates_adjacent_and_do_not_submit():
    events = probe.input_records("中😀\r\n文")
    assert [(e.char, e.vk, e.control, e.down) for e in events] == [
        (0x4E2D, 0, 0, True),
        (0xD83D, 0, 0, True),
        (0xDE00, 0, 0, True),
        (13, 13, 16, True),
        (0x6587, 0, 0, True),
    ]
    assert not any(e.vk == 13 and e.control == 0 for e in events)


def test_virtual_terminal_input_uses_one_bracketed_paste_for_multiline_and_tabs():
    events = probe.input_records("中文\n\tline", vt_input=True)
    assert "".join(chr(e.char) for e in events) == "\x1b[200~中文\n\tline\x1b[201~"
    assert not any(e.vk == 13 for e in events)


def test_vt_console_receives_paste_wrapper_before_final_submit():
    api = Console()
    api.mode = 0x208
    inject(api, Backend(), "first\n\tsecond")
    assert "".join(chr(e.char) for e in api.events[:-2]) == "\x1b[200~first\n\tsecond\x1b[201~"


def test_vt_supplementary_characters_are_rejected_without_corrupting_input():
    api = Console()
    api.mode = 0x208
    with pytest.raises(InputError, match="表情"):
        inject(api, Backend(), "task 😀")
    assert api.events == []


@pytest.mark.parametrize("text", ["hello\tworld", "hello\x1b[31m", "bad\x00", "bad\x7f"])
def test_unsupported_controls_reject_before_any_input(text):
    api = Console()
    with pytest.raises(InputError):
        inject(api, Backend(), text)
    assert api.events == []


def test_existing_console_is_selected_by_owner_and_submit_is_last():
    api = Console()
    inject(api, Backend())
    assert [e.char for e in api.events[:3]] == [0x4E2D, 0x6587, 0xD83D]
    assert [(e.char, e.vk, e.control, e.down) for e in api.events[-2:]] == [
        (13, 13, 0, True),
        (13, 13, 0, False),
    ]
    assert api.closed and api.attached is None


@pytest.mark.parametrize("change", ["no_owner", "ambiguous", "reused_pid"])
def test_unverifiable_console_never_receives_input(change):
    api = Console()
    if change == "no_owner":
        api.processes[20] = (2, 200, 12)
    elif change == "ambiguous":
        api.processes[30] = (3, 300, 10)
    else:
        api.created = lambda _: 999
    with pytest.raises(InputError):
        inject(api, Backend())
    assert api.events == []


@pytest.mark.parametrize("when", [0, 1])
@pytest.mark.parametrize(
    "unsafe", [{"blocked": True}, {"tabs": 2}, {"panes": 2}, {"readable": False}]
)
def test_unsafe_screen_before_text_or_enter_stops_input(when, unsafe):
    api, backend = Console(), Backend()
    backend.screens[when] = replace(backend.screens[when], **unsafe)
    with pytest.raises(InputError):
        inject(api, backend)
    assert not any(e.vk == 13 and e.control == 0 for e in api.events)
    if when == 0:
        assert api.events == []
    assert api.closed and api.attached is None


def test_stale_parent_sample_is_rejected_before_text():
    api, backend = Console(), Backend()
    backend.screens[0] = replace(EMPTY, text="OpenAI Codex\n› user draft")
    with pytest.raises(InputError):
        inject(api, backend)
    assert api.events == []


@pytest.mark.parametrize("cursor", [None, 1, 2])
def test_same_text_with_changed_caret_does_not_pass_helper_revalidation(cursor):
    api, backend = Console(), Backend()
    original = replace(EMPTY, cursor_offset=19)
    request_digest = probe.screen_digest(original)
    backend.screens[0] = replace(original, cursor_offset=cursor)
    with pytest.raises(InputError):
        probe.inject(WINDOW, "task", request_digest, 0, backend, api, sleep=lambda _: None)
    assert api.events == []


def test_selection_after_text_aborts_enter_when_caret_was_previously_verified():
    api, backend = Console(), Backend()
    original = replace(EMPTY, cursor_offset=19)
    backend.screens = [original, replace(EMPTY, text="typed", cursor_offset=None)]
    with pytest.raises(InputError):
        probe.inject(
            WINDOW, "task", probe.screen_digest(original), 0, backend, api, sleep=lambda _: None
        )
    assert api.events and not any(e.vk == 13 for e in api.events)


@pytest.mark.parametrize("change", ["window", "console_owner", "process", "mode"])
def test_identity_or_console_mode_change_after_text_never_submits(change):
    api, backend = Console(), Backend()

    def changed(_):
        if change == "window":
            backend.valid = False
        elif change == "console_owner":
            api.processes[20] = (2, 200, 99)
        elif change == "process":
            api.processes[20] = (999, 200, 10)
        else:
            api.mode = 7

    with pytest.raises(InputError):
        probe.inject(WINDOW, "task", DIGEST, 0, backend, api, sleep=changed)
    assert api.events and not any(e.vk == 13 for e in api.events)
    assert api.closed and api.attached is None


def test_partial_native_write_does_not_retry_or_submit():
    api = Console()
    api.limit = 2
    with pytest.raises(InputError):
        inject(api, Backend(), "abcdef")
    assert [e.char for e in api.events] == [97, 98]
    assert api.closed and api.attached is None


@pytest.mark.parametrize("key, vk", [("up", 0x26), ("down", 0x28), ("esc", 0x1B), ("enter", 0x0D)])
def test_key_records_emit_one_virtual_key_press(key, vk):
    events = probe.key_records(key)
    assert [(event.char, event.vk, event.control, event.down) for event in events] == [
        (13 if key == "enter" else 0, vk, 0, True),
        (13 if key == "enter" else 0, vk, 0, False),
    ]


def test_key_records_reject_unsupported_key():
    with pytest.raises(InputError, match="不支持"):
        probe.key_records("delete")


def test_ctrl_c_injects_control_key_events_while_agent_is_busy():
    api, backend = Console(), Backend()
    busy = Screen(text="OpenAI Codex\n◦ Working (esc to interrupt)")
    backend.screens = [busy, busy]
    probe.inject_key(
        WINDOW, "ctrl_c", probe.screen_digest(busy), backend, api, sleep=lambda _: None
    )
    assert [(e.char, e.vk, e.control, e.down) for e in api.events] == [
        (3, 0x43, 0x8, True),
        (3, 0x43, 0x8, False),
    ]
    assert api.closed and api.attached is None


def test_draft_is_cleared_and_verified_empty_before_new_text_is_written():
    api, backend = Console(), Backend()
    draft = Screen(text="OpenAI Codex\n› old\n  draft", cursor_offset=17)
    empty = Screen(text="OpenAI Codex\n› ", cursor_offset=15)
    typed = Screen(text="OpenAI Codex\n› new", cursor_offset=18)
    backend.screens = [draft, empty, typed]
    probe.inject(WINDOW, "new", probe.screen_digest(draft), 0, backend, api, sleep=lambda _: None)
    first_text = next(i for i, e in enumerate(api.events) if e.char == ord("n"))
    assert first_text > 0
    assert any(e.vk == 8 for e in api.events[:first_text])
    assert any(e.vk == 0x2E for e in api.events[:first_text])
    assert [e.char for e in api.events[first_text:-2]] == [110, 101, 119]
    assert api.events[-2].vk == 13


@pytest.mark.parametrize("effort", ["default", "high"])
@pytest.mark.parametrize("newline,padding", [("\n", ""), ("\r\n", " " * 30)])
def test_placeholder_text_at_start_is_cleared_before_new_text(effort, newline, padding):
    api, backend = Console(), Backend()

    def screen(value, cursor):
        text = newline.join(
            line + padding
            for line in [
                "  >_ OpenAI Codex (v0.170.0)",
                "",
                "› " + value,
                "",
                f"  gpt-6.1-sol {effort} · D:\\work",
                "  ← for agents · ? for shortcuts    ⚠ 3 warnings · f2 to view",
            ]
        )
        return Screen(text=text, cursor_offset=text.index("› ") + 2 + cursor)

    original = screen("Ask Codex to do anything", 0)
    backend.screens = [original, original, screen("new", 3)]
    probe.inject(
        WINDOW, "new", probe.screen_digest(original), 0, backend, api, sleep=lambda _: None
    )
    first_text = next(i for i, event in enumerate(api.events) if event.char == ord("n"))
    assert first_text > 0
    assert all(event.vk in {8, 0x2E} for event in api.events[:first_text])
    assert [event.char for event in api.events[first_text:-2]] == [110, 101, 119]
    assert [(event.vk, event.down) for event in api.events[-2:]] == [(13, True), (13, False)]


def test_custom_identity_rules_are_used_to_clear_draft_before_new_input():
    api, backend = Console(), Backend()
    original = Screen(text="Private Agent\n› old", cursor_offset=19)
    backend.screens = [
        original,
        Screen(text="Private Agent\n› ", cursor_offset=16),
        Screen(text="Private Agent\n› new", cursor_offset=19),
    ]
    probe.inject(
        WINDOW,
        "new",
        probe.screen_digest(original),
        0,
        backend,
        api,
        sleep=lambda _: None,
        detector_rules={"codex_identity": "Private Agent"},
    )
    assert api.events[0].vk == 8


def test_helper_never_appends_to_unrecognized_input():
    api, backend = Console(), Backend()
    original = Screen(text="Private Agent\n› old", cursor_offset=19)
    backend.screens = [original, Screen(text="Private Agent\n› oldnew", cursor_offset=22)]
    with pytest.raises(InputError):
        probe.inject(
            WINDOW, "new", probe.screen_digest(original), 0, backend, api, sleep=lambda _: None
        )
    assert api.events == []


@pytest.mark.parametrize(
    "remaining", ["draft", "Do you want to proceed?", "◦ Working (esc to interrupt)"]
)
def test_failed_clear_never_writes_new_text_or_submits(remaining):
    api, backend = Console(), Backend()
    draft = Screen(text="OpenAI Codex\n› draft", cursor_offset=20)
    backend.screens = [draft, Screen(text=f"OpenAI Codex\n› {remaining}", cursor_offset=20)]
    with pytest.raises(InputError):
        probe.inject(
            WINDOW, "new", probe.screen_digest(draft), 0, backend, api, sleep=lambda _: None
        )
    assert api.events and all(e.vk in {8, 0x2E} for e in api.events)


def test_key_injection_rechecks_identity_and_console_mode_after_write():
    api, backend = Console(), Backend()

    def changed(_):
        backend.valid = False

    with pytest.raises(InputError):
        probe.inject_key(
            WINDOW,
            "esc",
            probe.screen_digest(EMPTY),
            backend,
            api,
            sleep=changed,
        )
    assert [(event.vk, event.down) for event in api.events] == [(0x1B, True), (0x1B, False)]
    assert api.closed and api.attached is None
