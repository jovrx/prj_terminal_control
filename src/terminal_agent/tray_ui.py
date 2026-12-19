"""DPI-aware native tray presentation; no service or network operations."""

import ctypes
import io
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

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


def font(height, weight=400, family=FONT):
    import win32gui

    description = win32gui.LOGFONT()
    description.lfFaceName = family
    description.lfHeight = -height
    description.lfWeight = weight
    description.lfQuality = 5  # ClearType
    return win32gui.CreateFontIndirect(description)


def fill(dc, rect, color, radius=0):
    import win32gui

    brush = win32gui.CreateSolidBrush(color)
    try:
        if not radius:
            win32gui.FillRect(dc, rect, brush)
            return
        region = win32gui.CreateRoundRectRgn(*rect, radius * 2, radius * 2)
        try:
            win32gui.FillRgn(dc, region, brush)
        finally:
            win32gui.DeleteObject(region)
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


SIGNAL_COLORS = {
    "online": "#43db99",
    "busy": "#499bff",
    "attention": "#ffb338",
    "error": "#ff586b",
    "offline": "#a0abba",
}


def status_icon(theme, signal):
    """Rasterize once per theme/state change; caller owns the returned HICON."""
    import win32gui
    from PIL import Image, ImageDraw

    with Image.open(Path(__file__).parent / f"assets/tray-{theme}.ico") as source:
        image = source.convert("RGBA").resize((128, 128), Image.Resampling.LANCZOS)
    ImageDraw.Draw(image).ellipse((76, 76, 127, 127), SIGNAL_COLORS[signal], "#101824", 6)
    data = io.BytesIO()
    image.resize((32, 32), Image.Resampling.LANCZOS).save(data, format="PNG")
    return win32gui.CreateIconFromResource(data.getvalue(), True, 0x00030000)


class TrayMenu:
    def __init__(self, items, status_id, exit_id, *, palette, signal, glyphs):
        import win32api
        import win32gui

        self.labels = dict(items)
        self.palette = palette
        self.glyphs = glyphs
        self.signal = signal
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
        self.small = font(self.px(12))
        self.symbols = font(self.px(16), family="Segoe MDL2 Assets")
        dc = win32gui.GetDC(0)
        previous = win32gui.SelectObject(dc, self.regular)
        try:
            self.width = max(
                self.px(222),
                max(
                    win32gui.GetTextExtentPoint32(dc, label.replace("\t", "  "))[0] + self.px(68)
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
        item.height = self.px(48 if item.item_id == self.exit_id else 38)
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
        px = self.px
        exiting = item.item_id == self.exit_id
        label, _, detail = self.labels[item.item_id].partition("\t")
        flags = win32con.DT_SINGLELINE | win32con.DT_VCENTER | win32con.DT_NOPREFIX

        def text(value, face, color, bounds, align=0):
            win32gui.SelectObject(dc, face)
            win32gui.SetTextColor(dc, colors["muted"] if disabled else color)
            win32gui.DrawText(dc, value, -1, bounds, flags | align)

        try:
            fill(dc, (left, top, right, bottom), colors["background"])
            win32gui.SetBkMode(dc, win32con.TRANSPARENT)
            if exiting:
                y = top + px(4)
                fill(dc, (left + px(12), y, right - px(12), y + px(1)), colors["hover"])
                top += px(7)
            if selected and not disabled:
                fill(
                    dc,
                    (left + px(4), top + px(2), right - px(4), bottom - px(2)),
                    colors["hover"],
                    px(6),
                )
            text(
                self.glyphs[item.item_id],
                self.symbols,
                colors["muted"],
                (left + px(10), top, left + px(34), bottom),
                win32con.DT_CENTER,
            )
            bounds = (left + px(42), top, right - px(14), bottom)
            text(label, self.regular, colors["text"], bounds)
            if detail:
                color = colors["muted"]
                if item.item_id == self.status_id:
                    color = colors["danger"] if self.signal == "error" else colors["accent"]
                text(detail, self.small, color, bounds, win32con.DT_RIGHT)
        finally:
            win32gui.RestoreDC(dc, saved)
        return True

    def close(self):
        import win32gui

        for handle in (self.regular, self.small, self.symbols):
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
            (0, 0, 252, 106),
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
            ["STATIC", heading, 101, (16, 12, 220, 19), child],
            ["STATIC", content, 102, (16, 34, 220, 32), child],
            [
                "BUTTON",
                "继续运行" if confirm else "知道了",
                win32con.IDCANCEL,
                (100 if confirm else 172, 71, 64, 22),
                button,
            ],
        ]
    )
    if confirm:
        template.append(["BUTTON", "确认退出", win32con.IDOK, (172, 71, 64, 22), button])
    resources = []
    background = win32gui.CreateSolidBrush(colors["background"])

    def message(hwnd, event, wparam, lparam):
        if event == win32con.WM_INITDIALOG:
            dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) or 96
            resources.append(font(round(19 * dpi / 96), 600))
            win32gui.SendMessage(
                win32gui.GetDlgItem(hwnd, 101), win32con.WM_SETFONT, resources[0], 1
            )
            # Match the system caption to the dialog surface on supported Windows builds.
            dark = wintypes.BOOL((colors["background"] & 255) < 128)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), 20, ctypes.byref(dark), ctypes.sizeof(dark)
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
                wparam, colors["text"] if win32gui.GetDlgCtrlID(lparam) == 101 else colors["muted"]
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
            danger = item.control_id == win32con.IDOK
            focused = bool(item.state & win32con.ODS_FOCUS)
            pressed = bool(item.state & win32con.ODS_SELECTED)
            color = colors["danger"] if danger else colors["accent"]
            rect = (left, top, right, bottom)
            radius = max(3, (bottom - top) // 5)
            fill(item.dc, rect, colors["background"])
            fill(item.dc, rect, color if focused or pressed else colors["hover"], radius)
            if focused and not pressed:
                fill(item.dc, (left + 1, top + 1, right - 1, bottom - 1), colors["hover"], radius)
            win32gui.SetTextColor(item.dc, colors["background"] if pressed else color)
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
