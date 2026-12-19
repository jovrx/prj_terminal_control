"""On-demand Quick view hosted by the tray UI thread. No service calls here."""

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView

from .appearance import PRESETS, TRAY_PALETTES
from .tray_ui import SIGNAL_COLORS


class TrayPanel(QQuickView):
    def __init__(self, command):
        super().__init__()
        self.command = command
        self.current = None
        self.setTitle("TermLooper")
        self.setPersistentGraphics(False)
        self.setPersistentSceneGraph(False)
        self.setFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.NoDropShadowWindowHint
        )
        self.setColor(Qt.transparent)
        assets = Path(__file__).parent / "assets"
        self.setInitialProperties(
            {
                "logo": QUrl.fromLocalFile(str(assets.parent / "web/assets/termlooper-logo.png")),
            }
        )
        self.setSource(QUrl.fromLocalFile(str(assets / "TrayPanel.qml")))
        if not self.rootObject():
            raise RuntimeError("Unable to load tray panel")
        self.rootObject().action.connect(self._dispatch)
        self.activeChanged.connect(self._on_activation)

    def _on_activation(self):
        if not self.isActive():
            self.hide()

    def _dispatch(self, action):
        self.hide()
        self.command(action)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)

    def present(self, state, theme, anchor):
        self.anchor = anchor
        self.refresh(state, theme)
        self._place()
        self.show()
        self.raise_()
        self.requestActivate()

    def _place(self):
        # QCursor and QScreen are both in logical coordinates, including on mixed-DPI desktops.
        screen = QGuiApplication.screenAt(self.anchor) or QGuiApplication.primaryScreen()
        self.setScreen(screen)
        area = screen.availableGeometry()
        x = self.anchor.x() - self.width() // 2
        y = self.anchor.y() - self.height()
        if y < area.top():
            y = self.anchor.y()
        self.setPosition(
            max(area.left(), min(x, area.right() + 1 - self.width())),
            max(area.top(), min(y, area.bottom() + 1 - self.height())),
        )

    def refresh(self, state, theme):
        if self.current == (state, theme):
            return
        self.current = (state, theme)
        counts = state.counts
        data = {
            **PRESETS[theme],
            "trayAccent": TRAY_PALETTES.get(theme, TRAY_PALETTES["termlooper"])["accent"],
            "label": state.label,
            "online": state.state == "running" and not state.detail,
            "dot": SIGNAL_COLORS["online" if counts else state.signal],
            "error": state.signal == "error",
            "retry": state.state in ("error", "stopped"),
            "terminals": str(counts.terminals) if counts else "—",
            "running": str(counts.running) if counts else "—",
            "available": str(counts.available) if counts else "—",
            "attention": counts.attention if counts else 0,
        }
        self.rootObject().setProperty("stateData", data)
        # Quick normally resizes the window on the next frame, too late for placement.
        self.resize(self.rootObject().size().toSize())
        if self.isVisible():
            self._place()

