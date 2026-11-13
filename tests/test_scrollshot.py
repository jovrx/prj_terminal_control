import io
import json
import subprocess
from types import SimpleNamespace

import pytest
from PIL import Image

from terminal_agent.models import RawWindow
from terminal_agent.windows import InputError, WindowsBackend


class Viewport:
    """External scrolling boundary; pixel colors encode independent historical rows."""

    def __init__(self, total=30, rows=10):
        self.total, self.rows, self.top = total, rows, total - rows
        self.moves = []
        self.restores = 0
        self.fail_capture = False
        self.fail_restore = False
        self.changed_output = False
        self.changed_size = False

    def bottom(self):
        self.restores += 1
        if self.restores > 1 and self.fail_restore:
            raise RuntimeError("restore unavailable")
        self.top = max(0, self.total - self.rows)

    def at_bottom(self):
        return self.top == max(0, self.total - self.rows)

    def at_top(self):
        return self.top == 0

    def seek_up(self, view, offset_rows):
        self.top = max(0, view.top - offset_rows)

    def page_up(self, view, overlap_rows):
        self.moves.append(self.top)
        self.top = max(0, self.top - (self.rows - overlap_rows))

    def distance_rows(self, current, older):
        return older - current

    def view(self):
        from terminal_agent.scrollshot import View

        if self.moves and self.fail_capture:
            raise RuntimeError("capture failed")
        width = 5 if self.moves and self.changed_size else 4
        image = Image.new("RGB", (width, self.rows * 2))
        for row in range(self.rows):
            for y in range(row * 2, row * 2 + 2):
                for x in range(width):
                    image.putpixel((x, y), (self.top + row, 0, 0))
        return View(
            image,
            self.top,
            self.rows,
            2.0,
            "changed" if self.moves and self.changed_output else "stable",
        )


def test_three_screens_are_chronological_without_duplicate_or_missing_rows():
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport()
    result = capture_history(viewport)
    image = Image.open(io.BytesIO(result.png))
    assert result.pages == 3
    assert image.size == (4, 48)
    assert [image.getpixel((0, y))[0] for y in range(0, 48, 2)] == list(range(6, 30))
    assert viewport.at_bottom() and viewport.restores == 2


def test_continuation_sends_only_earlier_rows_across_three_batches():
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport(total=80)
    batches = []
    cursor = None
    for _ in range(3):
        result = capture_history(viewport, cursor=cursor)
        image = Image.open(io.BytesIO(result.png))
        batches.append([image.getpixel((0, y))[0] for y in range(0, image.height, 2)])
        cursor = result.cursor
        assert result.pages == 3 and cursor and not result.reached_top
        assert viewport.at_bottom()
    assert batches == [list(range(56, 80)), list(range(35, 56)), list(range(14, 35))]


@pytest.mark.parametrize("total", [24, 45, 46])
def test_continuation_stops_at_exact_or_partial_top(total):
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport(total=total)
    results = [capture_history(viewport)]
    while results[-1].cursor:
        results.append(capture_history(viewport, cursor=results[-1].cursor))
        assert len(results) <= 3
    assert results[-1].reached_top
    rows = []
    for result in reversed(results):
        image = Image.open(io.BytesIO(result.png))
        rows.extend(image.getpixel((0, y))[0] for y in range(0, image.height, 2))
    assert rows == list(range(total))
    assert viewport.at_bottom()


@pytest.mark.parametrize("change", ["content", "size", "rows", "row_height"])
def test_stale_continuation_is_rejected_and_restores_bottom(change):
    from terminal_agent.scrollshot import HistoryChanged, capture_history

    viewport = Viewport(total=80)
    first = capture_history(viewport)
    original = viewport.view

    def changed_view():
        result = original()
        if change == "content":
            result.content_token = "new-output"
        elif change == "size":
            result.image = Image.new("RGB", (5, 20))
        elif change == "rows":
            result.rows = 9
        else:
            result.row_height = 3
        return result

    viewport.view = changed_view
    with pytest.raises(HistoryChanged, match="重新"):
        capture_history(viewport, cursor=first.cursor)
    assert viewport.at_bottom()


def test_short_history_stops_at_top_without_repeating_screen():
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport(total=14)
    result = capture_history(viewport)
    image = Image.open(io.BytesIO(result.png))
    assert result.pages == 2
    assert image.size == (4, 28)
    assert [image.getpixel((0, y))[0] for y in range(0, 28, 2)] == list(range(14))
    assert viewport.at_bottom()


def test_one_screen_history_returns_one_screen_and_restores():
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport(total=10)
    result = capture_history(viewport)
    assert result.pages == 1
    assert Image.open(io.BytesIO(result.png)).size == (4, 20)
    assert viewport.at_bottom()


@pytest.mark.parametrize("failure", ["fail_capture", "changed_output", "changed_size"])
def test_capture_failure_still_returns_to_bottom(failure):
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport()
    setattr(viewport, failure, True)
    with pytest.raises((RuntimeError, InputError)):
        capture_history(viewport)
    assert viewport.at_bottom()


def test_failed_restore_never_claims_success():
    from terminal_agent.scrollshot import RestoreError, capture_history

    viewport = Viewport()
    viewport.fail_restore = True
    with pytest.raises(RestoreError):
        capture_history(viewport)


def test_native_timeout_attempts_independent_bottom_restore(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: True
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if "--restore" not in args:
            raise subprocess.TimeoutExpired("scrollshot", 30, output=b'{"element_id":[1,2]}\n')
        return SimpleNamespace(stdout=b'{"restored": true}')

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(InputError, match="已回到底部"):
        backend.history_screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3))
    assert len(calls) == 2 and "--restore" in calls[1]


def test_native_restore_failure_is_explicit(monkeypatch):
    from terminal_agent.scrollshot import RestoreError

    backend = WindowsBackend()
    backend.validate = lambda _: True
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(
            subprocess.TimeoutExpired("probe", 1, output=b'{"element_id":[1,2]}\n')
        ),
    )
    with pytest.raises(RestoreError, match="手动.*底部"):
        backend.history_screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3))


def test_native_identity_change_never_scrolls(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: False
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("must not scroll reused HWND")
    )
    with pytest.raises(InputError, match="identity"):
        backend.history_screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))


def test_native_continuation_roundtrips_cursor_and_top_metadata(monkeypatch):
    from terminal_agent.scrollshot import capture_history

    first = capture_history(Viewport(total=80))
    backend = WindowsBackend()
    backend.validate = lambda _: True

    def run(args, **kwargs):
        assert json.loads(args[args.index("--cursor") + 1]) == first.cursor
        return SimpleNamespace(
            stdout=(
                b'{"element_id":[1,2]}\n'
                + json.dumps(
                    {"pages": 2, "restored": True, "cursor": None, "reached_top": True}
                ).encode()
                + b"\n"
                + first.png
            )
        )

    monkeypatch.setattr(subprocess, "run", run)
    result = backend.history_screenshot(
        RawWindow(1, 2, "WindowsTerminal.exe", 1, ""), cursor=first.cursor
    )
    assert result.png == first.png and result.pages == 2
    assert result.reached_top and result.cursor is None


def test_native_content_change_preserves_restart_error_without_extra_scroll(monkeypatch):
    from terminal_agent.scrollshot import HistoryChanged

    backend = WindowsBackend()
    backend.validate = lambda _: True
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(
            stdout=(b'{"element_id":[1,2]}\n{"error":"history_changed","restored":true}\n')
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(HistoryChanged, match="重新"):
        backend.history_screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""))
    assert len(calls) == 1


def test_manager_blocks_tasks_during_scroll_then_releases_guard(tmp_path):
    from terminal_agent.config import Settings
    from terminal_agent.models import Agent, Observation, ScreenState, TaskRequest
    from terminal_agent.service import Manager
    from terminal_agent.storage import Conflict, Store

    from .helpers import FakeWindows

    store = Store(tmp_path / "scroll.db")
    backend = FakeWindows()
    manager = Manager(Settings(), store, backend)
    manager.refresh()
    target = store.list_terminals()[0]["terminal_id"]
    store.observation(target, Observation(Agent.CODEX, ScreenState.READY, 0.99, "ready"))
    request = TaskRequest(agent="codex", terminal_id=target, instruction="must wait")

    def capture(window):
        with pytest.raises(Conflict, match="截图"):
            store.create_task(request)
        raise InputError("capture failed")

    backend.history_screenshot = capture
    try:
        with pytest.raises(InputError):
            manager.history_screenshot(target, "codex")
        assert store.create_task(request)[1]
    finally:
        store.close()


def test_manager_allows_busy_reserved_but_rejects_stale_and_changed_agent(tmp_path):
    from terminal_agent.config import Settings
    from terminal_agent.models import Agent, Observation, Screen, ScreenState, TaskRequest
    from terminal_agent.service import Manager
    from terminal_agent.storage import Conflict, Store

    from .helpers import FakeWindows

    store = Store(tmp_path / "blocked.db")
    backend = FakeWindows()
    captured = []
    backend.history_screenshot = lambda window: captured.append(window) or "history"
    manager = Manager(Settings(), store, backend)
    manager.refresh()
    target = store.list_terminals()[0]["terminal_id"]
    try:
        for state, text in (
            (ScreenState.BUSY, "OpenAI Codex v1\nWorking (esc to interrupt)"),
            (ScreenState.APPROVAL, "OpenAI Codex v1\nDo you want to proceed?"),
        ):
            store.observation(target, Observation(Agent.CODEX, state, 0.99, "test"))
            backend.screen = Screen(text=text)
            assert manager.history_screenshot(target, "codex") == "history"
        store.observation(target, Observation(Agent.CODEX, ScreenState.UNKNOWN, 0.99, "test"))
        backend.screen = Screen(text="unrecognized output")
        with pytest.raises(Conflict):
            manager.history_screenshot(target, "codex")
        store.observation(target, Observation(Agent.CODEX, ScreenState.READY, 0.99, "test"))
        with pytest.raises(Conflict):
            manager.history_screenshot(target, "claude")
        store.db.execute("UPDATE terminals SET updated_at='2000-01-01T00:00:00+00:00'")
        with pytest.raises(Conflict):
            manager.history_screenshot(target, "codex")
        store.observation(target, Observation(Agent.CODEX, ScreenState.READY, 0.99, "test"))
        store.create_task(TaskRequest(agent="codex", terminal_id=target, instruction="reserved"))
        backend.screen = Screen(text="OpenAI Codex v1\n›")
        assert manager.history_screenshot(target, "codex") == "history"
    finally:
        store.close()


def test_timeout_before_helper_ready_does_not_scroll_unknown_control(monkeypatch):
    backend = WindowsBackend()
    backend.validate = lambda _: True
    calls = []

    def timeout(args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired("probe", 30)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(InputError):
        backend.history_screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, "", window_token=3))
    assert len(calls) == 1


def test_manager_rechecks_current_screen_instead_of_trusting_last_sample(tmp_path):
    from terminal_agent.config import Settings
    from terminal_agent.models import Agent, Observation, Screen, ScreenState
    from terminal_agent.service import Manager
    from terminal_agent.storage import Store

    from .helpers import FakeWindows

    store = Store(tmp_path / "live-busy.db")
    backend = FakeWindows()
    manager = Manager(Settings(), store, backend)
    manager.refresh()
    target = store.list_terminals()[0]["terminal_id"]
    store.observation(target, Observation(Agent.CODEX, ScreenState.READY, 0.99, "old ready"))
    backend.screen = Screen(text="OpenAI Codex v1\nWorking (esc to interrupt)")
    backend.history_screenshot = lambda _: "history"
    try:
        assert manager.history_screenshot(target, "codex") == "history"
    finally:
        store.close()


@pytest.mark.parametrize("change", ["size", "row_height"])
def test_final_geometry_change_rejects_image_and_restores(change):
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport()
    original = viewport.view
    calls = 0

    def view():
        nonlocal calls
        calls += 1
        result = original()
        if calls == 4:
            if change == "size":
                result.image = Image.new("RGB", (5, 20))
            else:
                result.row_height = 3
        return result

    viewport.view = view
    with pytest.raises(InputError):
        capture_history(viewport)
    assert viewport.at_bottom()


def test_uia_fingerprint_covers_captured_rows_before_unchanged_24000_char_suffix(monkeypatch):
    import win32gui

    from terminal_agent.scrollshot_probe import UiaViewport

    lines = ["a" * 300 for _ in range(300)]

    class Range:
        def __init__(self):
            self.start, self.end = 0, 300

        def Clone(self):
            copy = Range()
            copy.start, copy.end = self.start, self.end
            return copy

        def MoveEndpointByRange(self, endpoint, other, other_endpoint):
            if endpoint == 0:
                self.start = other.end if other_endpoint == 1 else other.start

        def MoveEndpointByUnit(self, endpoint, unit, count):
            self.start += count if unit == 3 else int(count / 300)

        def GetText(self, limit):
            text = "\n".join(lines[max(0, self.start) : self.end])
            return text if limit == -1 else text[:limit]

        def GetBoundingRectangles(self):
            return [n for row in range(100) for n in (0, row * 2, 400, 2)]

        def CompareEndpoints(self, *args):
            return 0

    viewport = UiaViewport.__new__(UiaViewport)
    viewport.window = SimpleNamespace(hwnd=1)
    viewport.pattern = SimpleNamespace(DocumentRange=Range())
    viewport.element = SimpleNamespace(
        rectangle=lambda: SimpleNamespace(left=0, top=0, right=400, bottom=200)
    )
    viewport.visible = lambda: Range()
    png = io.BytesIO()
    Image.new("RGB", (400, 200)).save(png, format="PNG")
    monkeypatch.setattr("terminal_agent.scrollshot_probe.capture_window", lambda _: png.getvalue())
    monkeypatch.setattr(win32gui, "GetWindowRect", lambda _: (0, 0, 400, 200))
    first = viewport.view()
    lines[201] = "b" * 300  # Visible row, outside the final 24000 characters.
    second = viewport.view()
    assert first.content_token != second.content_token


@pytest.mark.parametrize("limit", ["MAX_PIXELS", "MAX_BYTES"])
def test_oversized_image_is_rejected_after_restoring_bottom(monkeypatch, limit):
    from terminal_agent import scrollshot

    viewport = Viewport()
    monkeypatch.setattr(scrollshot, limit, 1)
    with pytest.raises(InputError):
        scrollshot.capture_history(viewport)
    assert viewport.at_bottom()


def test_single_screen_cursor_starts_above_viewed_screen_and_continues():
    from terminal_agent.scrollshot import capture_history

    viewport = Viewport(total=66)
    single = capture_history(viewport, pages=1)
    first = capture_history(viewport, cursor=single.cursor)
    second = capture_history(viewport, cursor=first.cursor)

    def rows(result):
        image = Image.open(io.BytesIO(result.png))
        return [image.getpixel((0, y))[0] for y in range(0, image.height, 2)]

    assert rows(single) == list(range(56, 66))
    assert rows(first) == list(range(35, 56))
    assert rows(second) == list(range(14, 35))
    assert single.pages == 1 and first.pages == second.pages == 3
    assert viewport.at_bottom()


def test_single_screen_at_top_has_no_continuation():
    from terminal_agent.scrollshot import capture_history

    result = capture_history(Viewport(total=10), pages=1)
    assert result.pages == 1 and result.reached_top and result.cursor is None


def test_native_single_screen_roundtrips_page_limit_and_cursor(monkeypatch):
    from terminal_agent.scrollshot import capture_history

    result = capture_history(Viewport(total=66), pages=1)
    backend = WindowsBackend()
    backend.validate = lambda _: True

    def run(args, **kwargs):
        assert args[args.index("--pages") + 1] == "1"
        return SimpleNamespace(
            stdout=b'{"element_id":[1,2]}\n'
            + json.dumps(
                {
                    "pages": result.pages,
                    "restored": True,
                    "cursor": result.cursor,
                    "reached_top": result.reached_top,
                }
            ).encode()
            + b"\n"
            + result.png
        )

    monkeypatch.setattr(subprocess, "run", run)
    actual = backend.history_screenshot(RawWindow(1, 2, "WindowsTerminal.exe", 1, ""), pages=1)
    assert actual == result
