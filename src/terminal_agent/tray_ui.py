"""DPI-aware native tray presentation; no service or network operations."""

import ctypes
from contextlib import contextmanager
from ctypes import wintypes

from .appearance import tray_palette

FONT = "Microsoft YaHei UI"


@contextmanager
def dpi_aware():
    # Scope awareness to UI operations: service/capture workers keep their own context.
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    setter = user32.SetThreadDpiAwarenessContext
    setter.argtypes, setter.restype = [ctypes.c_void_p], ctypes.c_void_p
    previous = setter(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    try:
        yield
    finally:
        if previous:
            setter(previous)


def font(height, weight=400):
    import win32gui

    description = win32gui.LOGFONT()
    description.lfFaceName = FONT
    description.lfHeight = -height
    description.lfWeight = weight
    description.lfQuality = 5  # ClearType
    return win32gui.CreateFontIndirect(description)


def fill(dc, rect, color):
    import win32gui

    brush = win32gui.CreateSolidBrush(color)
    try:
        win32gui.FillRect(dc, rect, brush)
    finally:
        win32gui.DeleteObject(brush)


class MeasureItem(ctypes.Structure):
    _fields_ = [
        (name, wintypes.UINT)
        for name in (
            "control_type",
            "control_id",
            "item_id",
            "width",
            "height",
        )
    ] + [("data", ctypes.c_size_t)]


class DrawItem(ctypes.Structure):
    _fields_ = [
        (name, wintypes.UINT)
        for name in (
            "control_type",
            "control_id",
            "item_id",
            "action",
            "state",
        )
    ] + [
        ("window", wintypes.HWND),
        ("dc", wintypes.HDC),
        ("rect", wintypes.RECT),
        ("data", ctypes.c_size_t),
    ]


class TrayMenu:
    def __init__(self, items, status_id, exit_id, *, palette=None):
        import win32api
        import win32gui

        self.labels = dict(items)
        self.palette = palette or tray_palette()
        self.status_id, self.exit_id = status_id, exit_id
        monitor = win32api.MonitorFromPoint(win32gui.GetCursorPos(), 2)
        api = ctypes.WinDLL("shcore").GetDpiForMonitor
        api.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT),
        ]
        x, y = wintypes.UINT(96), wintypes.UINT(96)
        api(int(monitor), 0, ctypes.byref(x), ctypes.byref(y))
        self.scale = x.value / 96
        self.regular = font(self.px(14))
        self.heading = font(self.px(14), 600)
        self.small = font(self.px(12))
        dc = win32gui.GetDC(0)
        previous = win32gui.SelectObject(dc, self.regular)
        try:
            self.width = max(
                self.px(282),
                max(
                    win32gui.GetTextExtentPoint32(dc, label)[0] + self.px(60)
                    for label in self.labels.values()
                ),
            )
        finally:
            win32gui.SelectObject(dc, previous)
            win32gui.ReleaseDC(0, dc)

    def px(self, value):
        return round(value * self.scale)

    def measure(self, address):
        item = MeasureItem.from_address(address)
        item.width = self.width
        item.height = self.px(64 if item.item_id == self.status_id else 40)
        return True

    def draw(self, address):
        import win32con
        import win32gui

        item = DrawItem.from_address(address)
        left, top, right, bottom = (
            item.rect.left,
            item.rect.top,
            item.rect.right,
            item.rect.bottom,
        )
        selected = bool(item.state & win32con.ODS_SELECTED)
        disabled = bool(item.state & (win32con.ODS_DISABLED | win32con.ODS_GRAYED))
        dc = item.dc
        saved = win32gui.SaveDC(dc)
        colors = self.palette
        try:
            fill(
                dc,
                (left, top, right, bottom),
                colors["hover"] if selected else colors["background"],
            )
            win32gui.SetBkMode(dc, win32con.TRANSPARENT)
            color = (
                colors["muted"]
                if disabled
                else colors["danger"]
                if item.item_id == self.exit_id
                else colors["text"]
            )
            win32gui.SetTextColor(dc, color)
            inset = self.px(20)
            bounds = (left + inset, top, right - inset, bottom)
            flags = win32con.DT_SINGLELINE | win32con.DT_VCENTER | win32con.DT_NOPREFIX
            if item.item_id == self.status_id:
                win32gui.SelectObject(dc, self.heading)
                win32gui.SetTextColor(dc, colors["accent"])
                win32gui.DrawText(
                    dc,
                    "TermLooper",
                    -1,
                    (bounds[0], top + self.px(8), bounds[2], top + self.px(31)),
                    flags,
                )
                win32gui.SelectObject(dc, self.small)
                win32gui.SetTextColor(dc, colors["muted"])
                bounds = (bounds[0], top + self.px(31), bounds[2], bottom - self.px(6))
            else:
                win32gui.SelectObject(dc, self.regular)
            win32gui.DrawText(dc, self.labels[item.item_id], -1, bounds, flags)
        finally:
            win32gui.RestoreDC(dc, saved)
        return True

    def close(self):
        import win32gui

        for handle in (self.regular, self.heading, self.small):
            win32gui.DeleteObject(handle)


def show_dialog(owner, title, heading, content, *, confirm=False, palette=None):
    import win32api
    import win32con
    import win32gui

    colors = palette or tray_palette()
    child = win32con.WS_CHILD | win32con.WS_VISIBLE
    button = child | win32con.WS_TABSTOP | win32con.BS_OWNERDRAW
    template = [
        [
            title,
            (0, 0, 280, 152),
            win32con.WS_POPUP
            | win32con.WS_CAPTION
            | win32con.WS_SYSMENU
            | win32con.DS_MODALFRAME
            | win32con.DS_SETFONT,
            None,
            (10, FONT),
        ]
    ]
    template.extend(
        [
            ["STATIC", heading, 101, (22, 16, 236, 22), child],
            ["STATIC", content, 102, (22, 43, 236, 52), child],
            [
                "STATIC",
                "终端窗口和进程会继续运行。" if confirm else "TermLooper",
                103,
                (22, 99, 236, 14),
                child,
            ],
            [
                "BUTTON",
                "继续运行" if confirm else "知道了",
                win32con.IDCANCEL,
                (122 if confirm else 194, 120, 64, 22),
                button,
            ],
        ]
    )
    if confirm:
        template.append(["BUTTON", "退出管理服务", win32con.IDOK, (194, 120, 64, 22), button])
    resources = []
    background = win32gui.CreateSolidBrush(colors["background"])

    def message(hwnd, event, wparam, lparam):
        if event == win32con.WM_INITDIALOG:
            dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) or 96
            resources.extend([font(round(20 * dpi / 96), 600), font(round(12 * dpi / 96))])
            for control, selected_font in [(101, resources[0]), (103, resources[1])]:
                win32gui.SendMessage(
                    win32gui.GetDlgItem(hwnd, control), win32con.WM_SETFONT, selected_font, 1
                )
            monitor = win32api.MonitorFromPoint(win32gui.GetCursorPos(), 2)
            left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
            x1, y1, x2, y2 = win32gui.GetWindowRect(hwnd)
            win32gui.SetWindowPos(
                hwnd,
                0,
                (left + right - x2 + x1) // 2,
                (top + bottom - y2 + y1) // 2,
                0,
                0,
                win32con.SWP_NOSIZE | win32con.SWP_NOZORDER,
            )
            win32gui.SendMessage(hwnd, win32con.DM_SETDEFID, win32con.IDCANCEL, 0)
            win32gui.SetFocus(win32gui.GetDlgItem(hwnd, win32con.IDCANCEL))
            return False
        if event == win32con.WM_CTLCOLORDLG:
            return background
        if event == win32con.WM_CTLCOLORSTATIC:
            win32gui.SetBkColor(wparam, colors["background"])
            win32gui.SetTextColor(
                wparam, colors["accent"] if win32gui.GetDlgCtrlID(lparam) == 101 else colors["text"]
            )
            return background
        if event == win32con.WM_DRAWITEM:
            item = DrawItem.from_address(lparam)
            left, top, right, bottom = (
                item.rect.left,
                item.rect.top,
                item.rect.right,
                item.rect.bottom,
            )
            primary = item.control_id == win32con.IDOK
            focused = bool(item.state & win32con.ODS_FOCUS)
            fill(
                item.dc,
                (left, top, right, bottom),
                colors["primary"] if primary else colors["hover"],
            )
            win32gui.SetTextColor(item.dc, 0xFFFFFF if primary else colors["accent"])
            win32gui.SetBkMode(item.dc, win32con.TRANSPARENT)
            old_font = win32gui.SelectObject(
                item.dc, win32gui.SendMessage(hwnd, win32con.WM_GETFONT)
            )
            try:
                win32gui.DrawText(
                    item.dc,
                    win32gui.GetWindowText(item.window),
                    -1,
                    (left, top, right, bottom),
                    win32con.DT_CENTER | win32con.DT_VCENTER | win32con.DT_SINGLELINE,
                )
                if focused:
                    win32gui.DrawFocusRect(item.dc, (left + 3, top + 3, right - 3, bottom - 3))
            finally:
                win32gui.SelectObject(item.dc, old_font)
            return True
        if event == win32con.WM_COMMAND:
            choice = wparam & 0xFFFF
            if choice in (win32con.IDOK, win32con.IDCANCEL):
                win32gui.EndDialog(hwnd, choice)
                return True
        if event == win32con.WM_CLOSE:
            win32gui.EndDialog(hwnd, win32con.IDCANCEL)
            return True
        return False

    try:
        with dpi_aware():
            return (
                win32gui.DialogBoxIndirect(win32api.GetModuleHandle(None), template, owner, message)
                == win32con.IDOK
            )
    finally:
        for handle in [background, *resources]:
            win32gui.DeleteObject(handle)
