"""Request normal closure of one verified single-pane Windows Terminal window."""

import ctypes
import sys
import time

from .models import RawWindow
from .scrollshot_probe import UiaViewport
from .windows import InputError


def request_close(window, ready, deadline=None):
    import win32con
    import win32gui

    viewport = UiaViewport(window)
    viewport.validate()
    if any(
        element.is_visible()
        and (
            element.element_info.control_type in {"Edit", "Window", "Menu"}
            or element.element_info.class_name in {"ContentDialog", "Popup", "MenuFlyout"}
        )
        for element in viewport.wrapper.descendants()
    ):
        raise InputError("请先关闭终端弹窗或菜单。")
    if deadline is not None and time.time() > deadline:
        raise InputError("关闭辅助请求已过期。")
    ready()
    win32gui.PostMessage(window.hwnd, win32con.WM_CLOSE, 0, 0)


def main():
    import pythoncom

    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    pythoncom.CoInitialize()
    try:
        window = RawWindow(
            int(sys.argv[1]),
            int(sys.argv[2]),
            sys.argv[5],
            float(sys.argv[3]),
            "",
            window_token=int(sys.argv[4]),
        )

        def ready():
            sys.stdout.buffer.write(b'{"attempting":true}\n')
            sys.stdout.buffer.flush()

        request_close(window, ready, deadline=float(sys.argv[6]))
        sys.stdout.buffer.write(b'{"requested":true}\n')
    except Exception as exc:
        print(f"Close request failed ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        pythoncom.CoUninitialize()


if __name__ == "__main__":
    main()
