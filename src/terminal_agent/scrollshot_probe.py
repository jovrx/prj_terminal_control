"""Isolated UIA scroll/capture helper. No focus, clipboard or keyboard operations."""

import ctypes
import hashlib
import io
import json
import statistics
import sys
import time

from PIL import Image

from .models import RawWindow
from .screenshot_probe import capture_window
from .scrollshot import HistoryChanged, View, capture_history, restore_bottom
from .uia_probe import terminal_elements
from .windows import InputError, WindowsBackend


class UiaViewport:
    def __init__(self, window, expected_element=None):
        from pywinauto import Desktop

        self.window, self.backend = window, WindowsBackend()
        self.validate()
        self.wrapper = Desktop(backend="uia").window(handle=window.hwnd).wrapper_object()
        descendants = self.wrapper.descendants()
        elements = terminal_elements(self.wrapper, descendants)
        tabs = [e for e in descendants if e.element_info.control_type == "TabItem"]
        if len(elements) != 1 or len(tabs) != 1:
            raise InputError("多屏截图仅支持单标签页、单窗格窗口。")
        if any(
            e.is_visible() and e.element_info.control_type in {"Edit", "Window", "Menu"}
            for e in descendants
        ):
            raise InputError("请先关闭终端弹窗或搜索框。")
        self.element = elements[0]
        self.element_id = list(self.element.element_info.runtime_id)
        if expected_element is not None and self.element_id != expected_element:
            raise InputError("终端窗格已变化，不能滚动替代窗格。")
        self.pattern = self.element.iface_text

    def validate(self):
        import win32gui

        if (
            not self.backend.validate(self.window)
            or not win32gui.IsWindowVisible(self.window.hwnd)
            or win32gui.IsIconic(self.window.hwnd)
        ):
            raise InputError("目标窗口身份变化、已隐藏或最小化。")
        if hasattr(self, "element"):
            descendants = self.wrapper.descendants()
            elements = terminal_elements(self.wrapper, descendants)
            if (
                len(elements) != 1
                or sum(e.element_info.control_type == "TabItem" for e in descendants) != 1
                or list(elements[0].element_info.runtime_id) != self.element_id
            ):
                raise InputError("终端标签页或窗格已变化。")

    def visible(self):
        self.validate()
        ranges = self.pattern.GetVisibleRanges()
        if ranges.Length != 1:
            raise InputError("无法确认终端可见范围。")
        return ranges.GetElement(0)

    def bottom(self):
        self.validate()
        end = self.pattern.DocumentRange.Clone()
        end.MoveEndpointByRange(0, end, 1)
        end.ScrollIntoView(False)
        time.sleep(0.12)

    def at_bottom(self):
        return self.visible().CompareEndpoints(1, self.pattern.DocumentRange, 1) >= 0

    def at_top(self):
        return self.visible().CompareEndpoints(0, self.pattern.DocumentRange, 0) <= 0

    def seek_up(self, view, offset_rows):
        self.validate()
        start = view.top.Clone()
        if start.MoveEndpointByUnit(0, 3, -offset_rows) != -offset_rows:
            raise HistoryChanged()
        start.MoveEndpointByRange(1, start, 0)
        start.ScrollIntoView(True)
        time.sleep(0.12)
        if self.visible().CompareEndpoints(0, start, 0) != 0:
            raise HistoryChanged()

    def page_up(self, view, overlap_rows):
        self.validate()
        start = view.top.Clone()
        start.MoveEndpointByUnit(0, 3, -(view.rows - overlap_rows))  # UIA TextUnit_Line.
        start.MoveEndpointByRange(1, start, 0)
        start.ScrollIntoView(True)
        time.sleep(0.12)

    def distance_rows(self, current, older):
        # Compare actual UIA positions, never infer scroll from repeated output text.
        if current.CompareEndpoints(0, older, 0) == 0:
            return 0
        cursor = current.Clone()
        for count in range(1, 301):
            if cursor.MoveEndpointByUnit(0, 3, 1) != 1:
                break
            order = cursor.CompareEndpoints(0, older, 0)
            if order == 0:
                return count
            if order > 0:
                break
        raise InputError("终端滚动位置发生变化，无法确认接缝。")

    def view(self):
        import win32gui

        visible = self.visible()
        rectangles = list(visible.GetBoundingRectangles())
        rows = sorted(
            {
                (round(rectangles[i + 1], 3), round(rectangles[i + 3], 3))
                for i in range(0, len(rectangles), 4)
                if rectangles[i + 3] > 0
            }
        )
        if len(rows) < 2:
            raise InputError("无法读取终端行高。")
        row_height = statistics.median(rows[i + 1][0] - rows[i][0] for i in range(len(rows) - 1))
        # A continuation may reach any retained row. Hash the whole bounded document,
        # including pane identity, so output/eviction/pane replacement invalidates it.
        document = self.pattern.DocumentRange.GetText(2_000_001)
        if len(document) > 2_000_000:
            raise InputError("终端历史过大，无法校验多屏截图。")
        content_token = hashlib.sha256(
            (json.dumps(getattr(self, "element_id", [])) + "\n" + document).encode()
        ).hexdigest()
        rectangle = self.element.rectangle()
        window_rectangle = win32gui.GetWindowRect(self.window.hwnd)
        image = Image.open(io.BytesIO(capture_window(self.window))).convert("RGB")
        # UIA and PrintWindow use physical coordinates in this DPI-aware helper.
        left = rectangle.left - window_rectangle[0]
        top = round(rows[0][0]) - window_rectangle[1]
        right = rectangle.right - window_rectangle[0]
        bottom = (
            min(round(rows[0][0] + len(rows) * row_height), rectangle.bottom) - window_rectangle[1]
        )
        if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height):
            raise InputError("终端截图区域超出窗口。")
        if visible.CompareEndpoints(0, self.visible(), 0) != 0:
            raise InputError("终端滚动位置在截图时变化。")
        start = visible.Clone()
        start.MoveEndpointByRange(1, start, 0)
        return View(
            image.crop((left, top, right, bottom)), start, len(rows), row_height, content_token
        )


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
        expected = (
            json.loads(sys.argv[sys.argv.index("--element-id") + 1])
            if "--element-id" in sys.argv
            else None
        )
        viewport = UiaViewport(window, expected)
        if "--restore" in sys.argv:
            restore_bottom(viewport)
            sys.stdout.buffer.write(b'{"restored":true}\n')
        else:
            # Flush the exact pane identity before any scroll. A timeout recovery must
            # never operate on a newly selected/replaced pane in the same HWND.
            sys.stdout.buffer.write(
                json.dumps({"element_id": viewport.element_id}).encode() + b"\n"
            )
            sys.stdout.buffer.flush()
            cursor = (
                json.loads(sys.argv[sys.argv.index("--cursor") + 1])
                if "--cursor" in sys.argv
                else None
            )
            try:
                pages = int(sys.argv[sys.argv.index("--pages") + 1]) if "--pages" in sys.argv else 3
                result = capture_history(viewport, pages=pages, cursor=cursor)
            except HistoryChanged:
                sys.stdout.buffer.write(b'{"error":"history_changed","restored":true}\n')
                return
            sys.stdout.buffer.write(
                json.dumps(
                    {
                        "pages": result.pages,
                        "restored": True,
                        "cursor": result.cursor,
                        "reached_top": result.reached_top,
                    }
                ).encode()
                + b"\n"
                + result.png
            )
    except Exception as exc:
        print(f"History screenshot failed ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        pythoncom.CoUninitialize()


if __name__ == "__main__":
    main()
