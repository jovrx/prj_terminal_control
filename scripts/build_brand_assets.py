"""Build packaged Web/tray artwork from the repository's logo.png."""

import colorsys
import json
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src/terminal_agent/assets"


def main():
    source = Image.open(ROOT / "logo.png").convert("RGBA")
    edge = round(source.width * 0.115)
    source = source.crop((edge, edge, source.width - edge, source.height - edge))
    mask = Image.new("L", source.size)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, source.width - 1, source.height - 1), radius=source.width * 0.23, fill=255
    )
    source.putalpha(mask)
    web = ROOT / "frontend/public/assets"
    web.mkdir(parents=True, exist_ok=True)
    source.resize((512, 512), Image.Resampling.LANCZOS).save(web / "termlooper-logo.png")
    mark = source.resize((256, 256), Image.Resampling.LANCZOS)
    palettes = json.loads((ASSETS / "themes.json").read_text(encoding="utf-8"))
    sizes = [(size, size) for size in (16, 20, 24, 32, 48, 64, 128, 256)]
    for name, palette in palettes.items():
        icon = mark.copy()
        if name != "termlooper":
            pixels = []
            for r, g, b, a in icon.getdata():
                hue, saturation, value = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
                if 0.45 <= hue <= 0.7 and saturation > 0.45 and value > 0.35:
                    hue = (hue + (palette["hue"] - 200) / 360) % 1
                    r, g, b = [
                        round(channel * 255)
                        for channel in colorsys.hsv_to_rgb(hue, saturation, value)
                    ]
                pixels.append((r, g, b, a))
            icon.putdata(pixels)
        icon.save(ASSETS / f"tray-{name}.ico", sizes=sizes)
    mark.save(ASSETS / "tray.ico", sizes=sizes)


if __name__ == "__main__":
    main()
