"""Capture a bounded scrollback strip, preserving real pixels and restoring bottom."""

import io
from dataclasses import dataclass

from PIL import Image

from .windows import InputError

MAX_PIXELS = 24_000_000
MAX_BYTES = 9_500_000


class RestoreError(InputError):
    pass


class HistoryChanged(InputError):
    def __init__(self):
        super().__init__("终端内容、尺寸或窗格已变化，请点击「查看截图」重新开始。")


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
    cursor: dict | None = None
    reached_top: bool = False


def restore_bottom(viewport):
    try:
        viewport.bottom()
        if not viewport.at_bottom():
            raise RuntimeError("bottom not reached")
    except Exception as exc:
        raise RestoreError("未能确认回到底部，请在电脑上手动回到底部。") from exc


def capture_history(viewport, pages=3, *, cursor=None):
    if type(pages) is not int or pages not in {1, 3}:
        raise ValueError("history capture uses one or three screens")
    strips = []
    try:
        viewport.bottom()
        first = viewport.view()
        if first.rows < 2 or first.row_height <= 0:
            raise InputError("终端可见区域过小，无法截取多屏。")
        if first.image.width * first.image.height * pages > MAX_PIXELS:
            raise InputError("终端画面过大，请缩小窗口后重试。")
        signature = {
            "content": first.content_token,
            "size": list(first.image.size),
            "rows": first.rows,
            "row_height": first.row_height,
        }
        offset = 0
        previous = first
        if cursor is not None:
            if (
                not isinstance(cursor, dict)
                or cursor.get("signature") != signature
                or type(cursor.get("offset_rows")) is not int
                or cursor["offset_rows"] < 0
            ):
                raise HistoryChanged()
            offset = cursor["offset_rows"]
            viewport.seek_up(first, offset)
            previous = viewport.view()
            if (
                previous.content_token != first.content_token
                or previous.image.size != first.image.size
                or previous.rows != first.rows
                or abs(previous.row_height - first.row_height) > 0.1
            ):
                raise HistoryChanged()
        else:
            strips.append(first.image)
        for _ in range(pages if cursor is not None else pages - 1):
            if viewport.at_top():
                break
            viewport.page_up(previous, overlap_rows=min(3, first.rows - 1))
            current = viewport.view()
            if (
                current.image.size != first.image.size
                or abs(current.row_height - first.row_height) > 0.1
                or current.rows != first.rows
                or current.content_token != first.content_token
            ):
                raise HistoryChanged()
            delta = viewport.distance_rows(current.top, previous.top)
            if delta == 0:
                break
            if not 0 < delta < first.rows:
                raise InputError("无法确认滚动距离，已停止拼接。")
            pixels = round(delta * first.row_height)
            if not 0 < pixels < current.image.height:
                raise InputError("无法确认截图接缝。")
            strips.append(current.image.crop((0, 0, current.image.width, pixels)))
            offset += delta
            previous = current
        # Detect output or resize even if it arrived during the final image capture.
        final = viewport.view()
        if (
            final.content_token != first.content_token
            or final.image.size != first.image.size
            or abs(final.row_height - first.row_height) > 0.1
            or final.rows != first.rows
        ):
            raise HistoryChanged()
        reached_top = viewport.at_top()
        next_cursor = None if reached_top else {"signature": signature, "offset_rows": offset}
        if not strips:
            raise HistoryChanged()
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
    return CaptureResult(output.getvalue(), len(strips), next_cursor, reached_top)
