"""Shared, non-secret appearance settings for the Web console and resident tray."""

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

PRESETS = json.loads((Path(__file__).parent / "assets/themes.json").read_text(encoding="utf-8"))
Theme = Literal["termlooper", "system", "light", "dark", "blue", "purple", "sand"]


class Appearance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    theme: Theme = "termlooper"


def public_appearance(store):
    return Appearance.model_validate(
        store.get_runtime_settings().get("appearance", {})
    ).model_dump()


def _windows_uses_light_theme(setting, *, default):
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            light, _ = winreg.QueryValueEx(key, setting)
        return bool(light)
    except (ImportError, OSError):
        return default


def taskbar_theme():
    return "light" if _windows_uses_light_theme("SystemUsesLightTheme", default=False) else "dark"


def resolved_theme(theme):
    if theme == "system":
        return "light" if _windows_uses_light_theme("AppsUseLightTheme", default=True) else "dark"
    return theme if theme in PRESETS else "termlooper"


TRAY_PALETTES = {
    # The tray is a small system surface, so it deliberately uses a neutral
    # material instead of inheriting the more expressive web-console palette.
    "termlooper": {
        "background": "#1c1d20", "text": "#f5f5f7", "muted": "#a7abb5",
        "accent": "#8ab4f8", "hover": "#2a2d34", "danger": "#ff9b9b",
    },
    "dark": {
        "background": "#1c201e", "text": "#f2f7f3", "muted": "#a6b2aa",
        "accent": "#82d6aa", "hover": "#29342e", "danger": "#ff9b9b",
    },
    "light": {
        "background": "#fbfbfd", "text": "#1d1d1f", "muted": "#6e6e73",
        "accent": "#1769e0", "hover": "#eef3fb", "danger": "#c6283d",
    },
    "blue": {
        "background": "#fbfbfd", "text": "#1d1d1f", "muted": "#697386",
        "accent": "#315fca", "hover": "#edf2fc", "danger": "#c6283d",
    },
    "purple": {
        "background": "#201d24", "text": "#f8f2ff", "muted": "#b7adbe",
        "accent": "#c7a5ff", "hover": "#302b38", "danger": "#ff9b9b",
    },
    "sand": {
        "background": "#211f1b", "text": "#fff8ec", "muted": "#bdb4a4",
        "accent": "#e8bd72", "hover": "#332f27", "danger": "#ff9b9b",
    },
}


def tray_palette(theme="termlooper"):
    selected = resolved_theme(theme)
    palette = TRAY_PALETTES.get(selected, TRAY_PALETTES["termlooper"])
    return {
        name: int(value[5:7] + value[3:5] + value[1:3], 16)
        for name, value in palette.items()
    }
