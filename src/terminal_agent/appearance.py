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


def resolved_theme(theme):
    if theme == "system":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if light else "dark"
        except (ImportError, OSError):
            return "light"
    return theme if theme in PRESETS else "termlooper"


def tray_palette(theme="termlooper"):
    return {
        name: int(value[5:7] + value[3:5] + value[1:3], 16)
        for name, value in PRESETS[resolved_theme(theme)].items()
        if isinstance(value, str) and value.startswith("#")
    }
