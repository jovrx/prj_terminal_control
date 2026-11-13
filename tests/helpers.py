# A small PNG fixture; no real desktop or terminal is captured in unit tests.
import base64

from terminal_agent.models import RawWindow, Screen

TEST_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aRZkAAAAASUVORK5CYII="
)


class FakeWindows:
    def __init__(self, text="OpenAI Codex v1\n›"):
        self.window = RawWindow(10, 100, "WindowsTerminal.exe", 1.0, "Codex")
        self.windows = [self.window]
        self.screen = Screen(text=text)
        self.sent = []
        self.fail_send = False
        self.fail_screenshot = False
        self.screenshots = []

    def enumerate(self):
        return self.windows

    def capture(self, window):
        if window not in self.windows:
            raise RuntimeError("window disappeared")
        return self.screen

    def send(self, window, text, guard, *, detector_rules=None):
        if not guard(self.capture(window)):
            raise RuntimeError("input guard rejected current screen")
        if self.fail_send:
            raise RuntimeError("focus lost")
        self.sent.append(text)

    def screenshot(self, window):
        if self.fail_screenshot:
            raise RuntimeError("window screenshot unavailable")
        self.screenshots.append(window)
        return TEST_PNG


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds
