"""Capture a bounded scrollback strip, preserving real pixels and restoring bottom."""

import io
from dataclasses import dataclass

from PIL import Image

from .windows import InputError

MAX_PIXELS = 24_000_000
MAX_BYTES = 9_500_000


class RestoreError(InputError):
    pass


@dataclass
class View:
    image: Image.Image
    top: object
    rows: int
    row_height: float
    content_token: object


@dataclass(frozen=True)
class CaptureResult:
    png: bytes
    pages: int


def restore_bottom(viewport):
    try:
        viewport.bottom()
        if not viewport.at_bottom():
            raise RuntimeError("bottom not reached")
    except Exception as exc:
        raise RestoreError("未能确认回到底部，请在电脑上手动回到底部。") from exc


def capture_history(viewport, pages=3):
    if pages != 3:
        raise ValueError("history capture uses three screens")
    strips = []
    try:
        viewport.bottom()
        first = viewport.view()
        if first.rows < 2 or first.row_height <= 0:
            raise InputError("终端可见区域过小，无法截取多屏。")
        if first.image.width * first.image.height * pages > MAX_PIXELS:
            raise InputError("终端画面过大，请缩小窗口后重试。")
        strips.append(first.image)
        previous = first
        for _ in range(pages - 1):
            viewport.page_up(previous, overlap_rows=min(3, first.rows - 1))
            current = viewport.view()
            if (
                current.image.size != first.image.size
                or abs(current.row_height - first.row_height) > 0.1
                or current.content_token != first.content_token
            ):
                raise InputError("终端内容或窗口尺寸在截图时变化，请空闲后重试。")
            delta = viewport.distance_rows(current.top, previous.top)
            if delta == 0:
                break
            if not 0 < delta < first.rows:
                raise InputError("无法确认滚动距离，已停止拼接。")
            pixels = round(delta * first.row_height)
            if not 0 < pixels < current.image.height:
                raise InputError("无法确认截图接缝。")
            strips.append(current.image.crop((0, 0, current.image.width, pixels)))
            previous = current
        # Detect output or resize even if it arrived during the final image capture.
        final = viewport.view()
        if (
            final.content_token != first.content_token
            or final.image.size != first.image.size
            or abs(final.row_height - first.row_height) > 0.1
            or final.rows != first.rows
        ):
            raise InputError("终端内容或窗口尺寸在截图时变化，请稍后重试。")
    finally:
        restore_bottom(viewport)
    height = sum(strip.height for strip in strips)
    combined = Image.new("RGB", (first.image.width, height))
    offset = 0
    for strip in reversed(strips):
        combined.paste(strip, (0, offset))
        offset += strip.height
    output = io.BytesIO()
    combined.save(output, format="PNG")
    if len(output.getvalue()) > MAX_BYTES:
        raise InputError("长截图超过图片上传限制，请缩小窗口后重试。")
    return CaptureResult(output.getvalue(), len(strips))
