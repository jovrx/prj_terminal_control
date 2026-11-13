import sys
from types import SimpleNamespace

import pytest

from terminal_agent.models import RawWindow
from terminal_agent.windows import InputError, WindowsBackend


@pytest.fixture
def activation(monkeypatch):
    state = SimpleNamespace(
        foreground=20,
        direct="denied",
        attached=False,
        allow_attach=True,
        allow_bring=True,
        detach_ok=True,
        iconic=False,
        calls=[],
    )

    def set_foreground(hwnd):
        state.calls.append(("foreground", hwnd))
        if state.direct == "success":
            state.foreground = hwnd
        elif state.direct == "raises_after_success":
            state.foreground = hwnd
            raise OSError(0, "No error message is available")
        elif state.direct == "raises":
            raise OSError(0, "No error message is available")

    def bring(hwnd):
        state.calls.append(("bring", hwnd))
        if state.attached and state.allow_bring:
            state.foreground = hwnd

    def attach(caller, foreground, enable):
        state.calls.append(("attach", caller, foreground, enable))
        if enable:
            state.attached = state.allow_attach
            return state.allow_attach
        state.attached = False
        return state.detach_ok

    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            GetForegroundWindow=lambda: state.foreground,
            IsIconic=lambda _: state.iconic,
            ShowWindow=lambda *args: state.calls.append(("show", *args)),
            SetForegroundWindow=set_foreground,
            BringWindowToTop=bring,
        ),
    )
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(SW_RESTORE=9))
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetCurrentThreadId=lambda: 1))
    monkeypatch.setitem(
        sys.modules,
        "win32process",
        SimpleNamespace(
            GetWindowThreadProcessId=lambda _: (2, 100),
        ),
    )
    backend = WindowsBackend()
    backend.validate = lambda _: True
    backend._attach_thread_input = attach
    return backend, RawWindow(10, 100, "WindowsTerminal.exe", 1, ""), state


@pytest.mark.parametrize("direct", ["denied", "raises"])
def test_background_activation_links_only_temporarily_and_verifies_foreground(activation, direct):
    backend, window, state = activation
    state.direct = direct
    backend._activate_window(window)
    assert state.foreground == window.hwnd
    assert not state.attached
    assert ("attach", 1, 2, True) in state.calls
    assert ("attach", 1, 2, False) in state.calls
    assert not any(call[0] == "show" for call in state.calls)


@pytest.mark.parametrize("direct", ["success", "raises_after_success"])
def test_actual_foreground_state_controls_success_even_if_win32_wrapper_raises(activation, direct):
    backend, window, state = activation
    state.direct = direct
    backend._activate_window(window)
    assert not any(call[0] == "attach" for call in state.calls)


def test_already_foreground_does_not_move_or_restore_window(activation):
    backend, window, state = activation
    state.foreground = window.hwnd
    backend._activate_window(window)
    assert state.calls == []


@pytest.mark.parametrize("allowed", [True, False])
def test_denied_activation_never_succeeds_and_always_detaches_when_linked(activation, allowed):
    backend, window, state = activation
    state.allow_attach = allowed
    state.allow_bring = False
    with pytest.raises(InputError, match="foreground activation"):
        backend._activate_window(window)
    assert not state.attached
    assert (("attach", 1, 2, False) in state.calls) == allowed


def test_window_identity_change_prevents_activation(activation):
    backend, window, state = activation
    backend.validate = lambda _: False
    with pytest.raises(InputError, match="identity"):
        backend._activate_window(window)
    assert state.calls == []


def test_minimized_window_is_restored_before_activation(activation):
    backend, window, state = activation
    state.iconic = True
    state.direct = "success"
    backend._activate_window(window)
    assert state.calls[0] == ("show", window.hwnd, 9)


def test_detach_failure_aborts_even_if_target_became_foreground(activation):
    backend, window, state = activation
    state.detach_ok = False
    with pytest.raises(InputError, match="detach"):
        backend._activate_window(window)


def test_send_aborts_before_clipboard_or_keys_when_activation_is_refused(monkeypatch):
    import ctypes

    calls = []
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(OleInitialize=lambda: None))
    monkeypatch.setitem(sys.modules, "win32clipboard", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace())
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            ole32=SimpleNamespace(OleUninitialize=lambda: calls.append("uninitialize")),
        ),
    )
    backend = WindowsBackend()
    backend.validate = lambda _: True

    def refuse(_):
        raise InputError("Windows refused foreground activation; task text was not pasted")

    backend._activate_window = refuse
    backend._keys = lambda _: calls.append("keys")
    backend.capture = lambda _: calls.append("capture")
    with pytest.raises(InputError, match="task text was not pasted"):
        backend.send_foreground(
            RawWindow(10, 100, "WindowsTerminal.exe", 1, ""), "task", lambda _: True
        )
    assert calls == ["uninitialize"]
