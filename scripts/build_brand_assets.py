"""Copy Termlooper V1 artwork into the Web and Windows tray asset directories."""

from pathlib import Path
from shutil import copyfile

ROOT = Path(__file__).resolve().parents[1]
ARTWORK = ROOT / "asserts/Termlooper-V1"
PUBLIC = ROOT / "frontend/public"
ASSETS = ROOT / "src/terminal_agent/assets"


def main():
    web = PUBLIC / "assets"
    web.mkdir(parents=True, exist_ok=True)
    for source, destination in (
        ("Horizontal/Termlooper-V1-Horizontal-Charcoal.svg", web / "termlooper-logo.svg"),
        ("Horizontal/Termlooper-V1-Horizontal-White.svg", web / "termlooper-logo-white.svg"),
        ("Symbol/Termlooper-V1-Symbol-Charcoal.svg", web / "termlooper-symbol.svg"),
        ("Tray/Termlooper-Tray-Large-Charcoal.ico", ASSETS / "tray-light.ico"),
        ("Tray/Termlooper-Tray-Large-White.ico", ASSETS / "tray-dark.ico"),
        ("Tray/Termlooper-V1-Tray-Charcoal.png", ROOT / "logo.png"),
    ):
        copyfile(ARTWORK / source, destination)

    # SVG favicons can choose their fill based on the browser's color scheme.
    favicon = (ARTWORK / "Tray/Termlooper-V1-Tray-Charcoal.svg").read_text(encoding="utf-8")
    opening_tag_end = favicon.index(">") + 1
    style = "\n<style>@media (prefers-color-scheme: dark) { svg { fill: #fff; } }</style>"
    (PUBLIC / "favicon.svg").write_text(
        favicon[:opening_tag_end] + style + favicon[opening_tag_end:], encoding="utf-8"
    )


if __name__ == "__main__":
    main()
