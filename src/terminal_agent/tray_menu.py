"""Rounded Qt popover used for the tray context menu."""

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView


class TrayMenuPopup(QQuickView):
    def __init__(self, command):
        super().__init__()
        self.command = command
        self.anchor = None
        self.setTitle("TermLooper Menu")
        self.setFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.NoDropShadowWindowHint
            | Qt.Popup
        )
        self.setColor(Qt.transparent)
        assets = Path(__file__).parent / "assets"
        self.setInitialProperties({"menuItems": [], "palette": {}, "menuHeight": 80})
        self.setSource(QUrl.fromLocalFile(str(assets / "TrayMenu.qml")))
        if not self.rootObject():
            raise RuntimeError("Unable to load tray menu")
        self.rootObject().action.connect(self._dispatch)
        self.activeChanged.connect(self._on_activation)

    def _on_activation(self):
        if not self.isActive():
            self.hide()

    def _dispatch(self, command):
        self.hide()
        self.command(int(command))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)

    def present(self, items, palette, anchor):
        self.anchor = anchor
        menu_items = []
        for command, label in items:
            if command == 1005:
                menu_items.append({"separator": True})
            main, _, detail = label.partition("\t")
            menu_items.append(
                {
                    "command": command,
                    "label": main,
                    "detail": detail,
                    "glyph": {
                        1001: "\ue8a7",
                        1002: "\ue9d9",
                        1003: "\ue72c",
                        1004: "\ue7b8",
                        1005: "\ue7e8",
                    }.get(command, ""),
                    "separator": False,
                    "disabled": False,
                }
            )
        height = 16 + sum(13 if item["separator"] else 42 for item in menu_items) + 8
        root = self.rootObject()
        root.setProperty("menuItems", menu_items)
        root.setProperty("palette", palette)
        root.setProperty("menuHeight", height)
        self.resize(304, height)
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()
        self.setScreen(screen)
        area = screen.availableGeometry()
        x = anchor.x() - 8
        y = anchor.y() + 8
        if x + self.width() > area.right() + 1:
            x = anchor.x() - self.width() + 8
        if y + self.height() > area.bottom() + 1:
            y = anchor.y() - self.height() - 8
        self.setPosition(
            max(area.left(), min(x, area.right() + 1 - self.width())),
            max(area.top(), min(y, area.bottom() + 1 - self.height())),
        )
        self.show()
        self.raise_()
        self.requestActivate()


