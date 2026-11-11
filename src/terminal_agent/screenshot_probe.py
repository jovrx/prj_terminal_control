"""Bounded helper: render only the verified HWND, never the desktop framebuffer."""

import ctypes
import io
import sys

from .models import RawWindow
from .windows import InputError, WindowsBackend


def capture_window(window):
    import win32gui
    import win32ui
    from PIL import Image

    backend = WindowsBackend()
    if not backend.validate(window):
        raise InputError("screenshot target identity changed")
    if win32gui.IsIconic(window.hwnd) or not win32gui.IsWindowVisible(window.hwnd):
        raise InputError("screenshot target is minimized or hidden")
    left, top, right, bottom = win32gui.GetWindowRect(window.hwnd)
    width, height = right - left, bottom - top
    if width < 32 or height < 64 or width * height > 20_000_000:
        raise InputError("screenshot window size unsupported")
    hdc = win32gui.GetWindowDC(window.hwnd)
    source = memory = bitmap = previous = None
    try:
        source = win32ui.CreateDCFromHandle(hdc)
        memory = source.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source, width, height)
        previous = memory.SelectObject(bitmap)
        render = ctypes.WinDLL("user32", use_last_error=True).PrintWindow
        render.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint)
        render.restype = ctypes.c_bool
        if not render(window.hwnd, memory.GetSafeHdc(), 2):  # PW_RENDERFULLCONTENT
            raise InputError("window renderer rejected screenshot")
        if not backend.validate(window):
            raise InputError("screenshot target identity changed during capture")
        image = Image.frombuffer(
            "RGB", (width, height), bitmap.GetBitmapBits(True), "raw", "BGRX", 0, 1
        )
        interior = image.crop((8, min(48, height // 4), width - 8, height - 8))
        if all(high - low < 3 for low, high in interior.getextrema()):
            raise InputError("window renderer returned a blank image")
        output = io.BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()
    finally:
        if previous is not None:
            memory.SelectObject(previous)
        if bitmap is not None:
            win32gui.DeleteObject(bitmap.GetHandle())
        if memory is not None:
            memory.DeleteDC()
        if source is not None:
            source.DeleteDC()
        win32gui.ReleaseDC(window.hwnd, hdc)


def main():
    try:
        # Match physical pixel dimensions when Windows uses display scaling.
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        window = RawWindow(
            int(sys.argv[1]),
            int(sys.argv[2]),
            sys.argv[5],
            float(sys.argv[3]),
            "",
            window_token=int(sys.argv[4]),
        )
        sys.stdout.buffer.write(capture_window(window))
    except Exception as exc:
        print(f"Window screenshot failed ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
