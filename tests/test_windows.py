import pytest

from terminal_agent.models import RawWindow
from terminal_agent.windows import InputError, same_window


def test_hwnd_reuse_or_pid_reuse_is_rejected():
    expected = RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "Codex")
    assert same_window(expected, RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "New title"))
    assert not same_window(expected, RawWindow(10, 100, "WindowsTerminal.exe", 2.0, "Codex"))
    assert not same_window(expected, RawWindow(10, 101, "WindowsTerminal.exe", 1.0, "Codex"))
    assert not same_window(expected, RawWindow(10, 100, "other.exe", 1.0, "Codex"))


def test_native_input_rejects_invalid_identity_before_touching_clipboard():
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: False
    with pytest.raises(InputError):
        backend.send(RawWindow(0, 0, "WindowsTerminal.exe", 0.0, ""), "text", lambda _: True)


def test_uia_timeout_is_reported_without_exposing_terminal_text(monkeypatch):
    import subprocess

    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend(uia_timeout=10)
    backend.validate = lambda _: True

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("probe", 10, output="private terminal content")

    monkeypatch.setattr(subprocess, "run", timeout)
    screen = backend.capture(RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "Codex"))
    assert getattr(screen, "capture_error", "") == "UIA capture timed out after 10s"
    assert screen.capture_timed_out
    assert not screen.readable
    assert not screen.text


def test_uia_tab_header_is_not_counted_as_a_terminal_pane():
    from types import SimpleNamespace

    from terminal_agent.uia_probe import terminal_elements

    def element(class_name):
        return SimpleNamespace(
            element_info=SimpleNamespace(class_name=class_name, control_type="Text"),
            is_visible=lambda: True,
        )

    header, terminal = element("TextBlock"), element("TermControl")
    root = SimpleNamespace(descendants=lambda: [header, terminal])
    assert terminal_elements(root) == [terminal]


def test_same_process_recycled_hwnd_has_a_different_lifetime_tag():
    old = RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "A", window_token=111)
    recycled = RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "B", window_token=222)
    assert not same_window(old, recycled)


@pytest.mark.parametrize(
    "screen",
    [
        {"focused": False},
        {"focused": True, "blocked": True},
        {"focused": True, "tabs": 2},
        {"focused": True, "readable": False},
    ],
)
def test_native_submission_requires_focused_unblocked_single_terminal(screen):
    from terminal_agent.models import Screen
    from terminal_agent.windows import input_screen_safe

    assert not input_screen_safe(Screen(text="OpenAI Codex\n›", **screen))


def test_focused_terminal_is_allowed_for_input():
    from terminal_agent.models import Screen
    from terminal_agent.windows import input_screen_safe

    assert input_screen_safe(Screen(text="OpenAI Codex\n›", focused=True))


def test_window_property_tag_lasts_for_one_native_window_lifetime():
    import sys

    if sys.platform != "win32":
        pytest.skip("Win32 window properties require Windows")
    import win32gui

    from terminal_agent.windows import ensure_window_token, read_window_token

    # A hidden test-owned STATIC window; never activate or touch a user's terminal.
    hwnd = win32gui.CreateWindowEx(0, "STATIC", "terminal-agent-test", 0, 0, 0, 1, 1, 0, 0, 0, None)
    try:
        assert read_window_token(hwnd) == 0
        token = ensure_window_token(hwnd)
        assert token > 0
        assert ensure_window_token(hwnd) == token
    finally:
        win32gui.DestroyWindow(hwnd)
    assert read_window_token(hwnd) == 0


@pytest.mark.parametrize("blocked_after_paste", [True, False])
@pytest.mark.parametrize("restore_fails", [False, True])
def test_native_input_preserves_delivery_result_when_clipboard_cleanup_fails(
    monkeypatch, blocked_after_paste, restore_fails
):
    import ctypes
    import sys
    from types import SimpleNamespace

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    def restore(_):
        if restore_fails:
            raise RuntimeError("clipboard restore rejected")

    monkeypatch.setitem(
        sys.modules,
        "pythoncom",
        SimpleNamespace(
            CoInitialize=lambda: None,
            CoUninitialize=lambda: None,
            OleInitialize=lambda: None,
            OleGetClipboard=lambda: "saved",
            OleSetClipboard=restore,
            OleFlushClipboard=lambda: None,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32clipboard",
        SimpleNamespace(
            OpenClipboard=lambda _: None,
            EmptyClipboard=lambda: None,
            SetClipboardText=lambda *_: None,
            CloseClipboard=lambda: None,
        ),
    )
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(SW_RESTORE=9, CF_UNICODETEXT=13))
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            ShowWindow=lambda *_: None,
            SetForegroundWindow=lambda _: None,
        ),
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            ole32=SimpleNamespace(OleUninitialize=lambda: None),
            user32=SimpleNamespace(
                GetAsyncKeyState=lambda _: 0,
                GetClipboardSequenceNumber=lambda: 123,
            ),
        ),
        raising=False,
    )
    backend = WindowsBackend(paste_settle=0)
    backend.validate = lambda _: True
    backend._activate_window = lambda _: None
    backend._foreground_guard = lambda _: None
    samples = iter(
        [
            Screen(text="OpenAI Codex\n›", focused=True),
            Screen(
                text="OpenAI Codex\n›", focused=not blocked_after_paste, blocked=blocked_after_paste
            ),
        ]
    )
    backend.capture = lambda _: next(samples)
    keys = []
    backend._keys = keys.append
    if blocked_after_paste:
        with pytest.raises(InputError, match="Enter aborted"):
            backend.send_foreground(
                RawWindow(10, 100, "WindowsTerminal.exe", 1, ""), "task", lambda _: True
            )
        assert keys == [[0x11, 0x10, 0x56]]
    else:
        backend.send_foreground(
            RawWindow(10, 100, "WindowsTerminal.exe", 1, ""), "task", lambda _: True
        )
        assert keys == [[0x11, 0x10, 0x56], [0x0D]]


def test_default_send_uses_guarded_background_helper_without_activating(monkeypatch):
    import hashlib
    import json
    import subprocess

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text="OpenAI Codex\n›", focused=False)
    backend._activate_window = lambda _: pytest.fail("background send must not activate a window")
    backend.send_foreground = lambda *a: pytest.fail("no foreground fallback")
    requests = []

    def helper(args, **kwargs):
        assert args[1:3] == ["-m", "terminal_agent.console_input_probe"]
        assert "private 中文" not in " ".join(args)
        requests.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(args, 0, '{"ok": true, "submitted": true}\n', "")

    monkeypatch.setattr(subprocess, "run", helper)
    backend.send(WINDOW_FOR_INPUT, "private 中文", lambda screen: screen.text.endswith("›"))
    assert requests[0]["text"] == "private 中文"
    assert (
        requests[0]["expected_digest"]
        == hashlib.sha256(b'{"cursor_offset": null, "text": "OpenAI Codex\\n\\u203a"}').hexdigest()
    )


@pytest.mark.parametrize("key", ["up", "ctrl_c"])
def test_send_key_uses_guarded_background_helper_without_activating(monkeypatch, key):
    import json
    import subprocess

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text="OpenAI Codex\n›", focused=False)
    backend._activate_window = lambda _: pytest.fail("key input must not activate a window")
    requests = []

    def helper(args, **kwargs):
        assert args[1:3] == ["-m", "terminal_agent.console_input_probe"]
        requests.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(args, 0, '{"ok": true, "submitted": true}\n', "")

    monkeypatch.setattr(subprocess, "run", helper)
    backend.send_key(WINDOW_FOR_INPUT, key)
    assert requests[0]["key"] == key
    assert "text" not in requests[0]


def test_send_key_rejects_unsupported_key_before_starting_helper(monkeypatch):
    import subprocess

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text="OpenAI Codex\n›", focused=False)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("invalid key must not write")
    )
    with pytest.raises(InputError, match="不支持"):
        backend.send_key(WINDOW_FOR_INPUT, "delete")


def test_menu_enter_rejects_a_changed_highlight_before_starting_helper(monkeypatch):
    import subprocess

    from terminal_agent.console_input_probe import screen_digest
    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    earlier = Screen(text="Select a session\n› First\n  Second")
    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text="Select a session\n  First\n› Second")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("stale menu must not send Enter")
    )
    with pytest.raises(InputError, match="画面已变化"):
        backend.send_key(WINDOW_FOR_INPUT, "enter", expected_digest=screen_digest(earlier))


@pytest.mark.parametrize(
    "text,agent",
    [
        ("PS D:\\work> danger", "codex"),
        ("Claude Code\n❯", "codex"),
        ("OpenAI Codex\n› draft", "codex"),
    ],
)
def test_enter_cannot_submit_to_changed_agent_or_unverified_composer(monkeypatch, text, agent):
    import subprocess

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text=text)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("unverified Enter must not write")
    )
    with pytest.raises(InputError):
        backend.send_key(WINDOW_FOR_INPUT, "enter", expected_agent=agent)


def test_bring_to_front_clears_persistent_topmost_and_can_be_repeated(monkeypatch):
    import sys
    from types import SimpleNamespace

    from terminal_agent.windows import WindowsBackend

    state = {"style": 8, "calls": [], "foreground": 20}
    monkeypatch.setitem(
        sys.modules,
        "win32con",
        SimpleNamespace(
            GWL_EXSTYLE=-20,
            WS_EX_TOPMOST=8,
            HWND_TOPMOST=-1,
            HWND_NOTOPMOST=-2,
            SWP_NOMOVE=2,
            SWP_NOSIZE=1,
            SWP_NOACTIVATE=16,
        ),
    )

    def set_window_pos(hwnd, after, x, y, cx, cy, flags):
        state["calls"].append((hwnd, after, flags))
        state["style"] = 8 if after == -1 else 0
        return True

    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            GetWindowLong=lambda hwnd, index: state["style"],
            SetWindowPos=set_window_pos,
            GetForegroundWindow=lambda: state["foreground"],
        ),
    )
    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend._activate_window = lambda window: state.update(foreground=window.hwnd)
    backend.bring_to_front(WINDOW_FOR_INPUT)
    assert state["foreground"] == WINDOW_FOR_INPUT.hwnd and state["style"] == 0
    state["foreground"] = 20
    backend.bring_to_front(WINDOW_FOR_INPUT)
    assert state["foreground"] == WINDOW_FOR_INPUT.hwnd and state["style"] == 0
    assert [call[1] for call in state["calls"]] == [-2, -2]


def test_bring_to_front_rejects_replaced_window_before_touching_style(monkeypatch):
    import sys
    from types import SimpleNamespace

    from terminal_agent.windows import WindowsBackend

    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(GWL_EXSTYLE=-20))
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(SetWindowPos=lambda *_: pytest.fail("stale window must not be moved")),
    )
    backend = WindowsBackend()
    backend.validate = lambda _: False
    with pytest.raises(InputError, match="identity"):
        backend.bring_to_front(WINDOW_FOR_INPUT)


WINDOW_FOR_INPUT = RawWindow(10, 100, "WindowsTerminal.exe", 1, "", window_token=5)


@pytest.mark.parametrize("unsafe", [{"blocked": True}, {"readable": False}, {"panes": 2}])
def test_background_send_rejects_unsafe_ui_before_starting_helper(monkeypatch, unsafe):
    import subprocess

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text="OpenAI Codex\n›", **unsafe)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unsafe UI must not write"))
    with pytest.raises(InputError):
        backend.send(WINDOW_FOR_INPUT, "task", lambda _: True)


@pytest.mark.parametrize("failure", ["partial", "timeout", "invalid_response"])
def test_background_send_failure_never_retries_or_falls_back(monkeypatch, failure):
    import subprocess

    from terminal_agent.models import Screen
    from terminal_agent.windows import WindowsBackend

    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend.capture = lambda _: Screen(text="OpenAI Codex\n›", focused=False)
    backend.send_foreground = lambda *a: pytest.fail("no foreground fallback")
    attempted = []

    def fail(args, **kwargs):
        attempted.append(True)
        if len(attempted) > 1:
            pytest.fail("uncertain input must never retry")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 10, output=b'{"phase":"text_attempt"}\n')
        if failure == "partial":
            return subprocess.CompletedProcess(args, 1, '{"ok":false,"reason":"partial input"}', "")
        return subprocess.CompletedProcess(args, 0, "invalid response", "")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(InputError):
        backend.send(WINDOW_FOR_INPUT, "task", lambda _: True)
    assert attempted == [True]
