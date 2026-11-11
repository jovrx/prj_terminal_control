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
            backend.send(RawWindow(10, 100, "WindowsTerminal.exe", 1, ""), "task", lambda _: True)
        assert keys == [[0x11, 0x10, 0x56]]
    else:
        backend.send(RawWindow(10, 100, "WindowsTerminal.exe", 1, ""), "task", lambda _: True)
        assert keys == [[0x11, 0x10, 0x56], [0x0D]]
