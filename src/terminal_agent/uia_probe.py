"""Short-lived, read-only UIA helper; stdout is a single UTF-8 JSON object."""

import json
import sys

from .models import Screen


def terminal_elements(wrapper, descendants=None):
    # Tab captions also implement TextPattern. Only WT TermControl is a console pane.
    return [
        element
        for element in (wrapper.descendants() if descendants is None else descendants)
        if element.element_info.class_name == "TermControl"
        and element.element_info.control_type in {"Document", "Text"}
        and element.is_visible()
    ]


def cursor_offset(pattern, text_range, text):
    """WT exposes its insertion caret as a single degenerate selection range."""
    try:
        selection = pattern.GetSelection()
        if selection.Length != 1:
            return None
        caret = selection.GetElement(0)
        if caret.CompareEndpoints(0, caret, 1) != 0:
            return None
        if caret.CompareEndpoints(0, text_range, 0) < 0:
            return None
        beyond_document = caret.CompareEndpoints(0, text_range, 1) > 0
        if beyond_document:
            # WT can report a document end before a caret that is still in its text.
            visible_ranges = pattern.GetVisibleRanges()
            if visible_ranges.Length != 1:
                return None
            visible = visible_ranges.GetElement(0)
            if (
                caret.CompareEndpoints(0, visible, 0) < 0
                or caret.CompareEndpoints(0, visible, 1) > 0
            ):
                return None
        prefix = text_range.Clone()
        prefix.MoveEndpointByRange(1, caret, 0)
        prefix_text = prefix.GetText(-1)
        if beyond_document and (not prefix_text or not text.startswith(prefix_text)):
            return None
        return len(prefix_text)
    except Exception:
        return None


def read_terminal_text(pattern, limit=24000):
    # TextUnit_Character counts CRLF as one unit in WT, while GetText returns
    # both characters. Reading with the same numeric limit truncates the END
    # of this range, losing the current composer and its caret in long sessions.
    end = pattern.DocumentRange.Clone()
    end.MoveEndpointByRange(0, end, 1)
    end.MoveEndpointByUnit(0, 0, -limit)
    text = end.GetText(-1)  # The range itself is already bounded.
    offset = cursor_offset(pattern, end, text)
    trimmed = max(0, len(text) - limit)
    if offset is not None:
        offset = offset - trimmed if offset >= trimmed else None
    return text[trimmed:], offset


def probe(hwnd, pid, process_created, window_token):
    import psutil
    import win32gui
    import win32process
    from pywinauto import Desktop

    from .windows import read_window_token

    _, actual_pid = win32process.GetWindowThreadProcessId(hwnd)
    if (
        actual_pid != pid
        or psutil.Process(pid).create_time() != process_created
        or read_window_token(hwnd) != window_token
    ):
        return Screen(readable=False)
    wrapper = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
    descendants = wrapper.descendants()
    tabs = [element for element in descendants if element.element_info.control_type == "TabItem"]
    # WT terminal controls expose TextPattern; Edit controls may be search/input overlays.
    documents = []
    elements = terminal_elements(wrapper, descendants)
    blocked = any(
        element.is_visible()
        and (
            element.element_info.control_type in {"Edit", "Window", "Menu"}
            or element.element_info.class_name in {"ContentDialog", "Popup", "MenuFlyout"}
        )
        for element in descendants
    )
    for element in elements:
        try:
            pattern = element.iface_text
            documents.append(read_terminal_text(pattern))
        except Exception:
            continue
    if len(documents) != 1 or len(elements) != 1:
        return Screen(
            title=win32gui.GetWindowText(hwnd), readable=False, tabs=len(tabs), panes=len(elements)
        )
    return Screen(
        text=documents[0][0],
        cursor_offset=documents[0][1],
        title=win32gui.GetWindowText(hwnd),
        tabs=len(tabs),
        panes=len(documents),
        focused=elements[0].has_keyboard_focus(),
        blocked=blocked,
    )


def main():
    import pythoncom

    sys.stdout.reconfigure(encoding="utf-8")
    pythoncom.CoInitialize()
    try:
        try:
            screen = probe(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4]))
        except Exception:
            screen = Screen(readable=False)
        from dataclasses import asdict

        print(json.dumps(asdict(screen), ensure_ascii=True))
    finally:
        pythoncom.CoUninitialize()


if __name__ == "__main__":
    main()
