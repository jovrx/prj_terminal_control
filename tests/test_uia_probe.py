"""UIA character units may represent a CRLF pair as one unit."""

import re
from types import SimpleNamespace

import pytest

from terminal_agent import uia_probe


@pytest.mark.parametrize("entered", ["", "typed"])
def test_bounded_tail_keeps_composer_and_exact_caret_after_crlf_expansion(entered):
    text = "old output\r\n" * 3000 + "› Ask Codex to do anything\r\nGPT-6.1-Sol high · D:\\work"
    tokens = re.findall(r"\r\n|.", text, re.DOTALL)
    caret = len(tokens) - len(
        "› Ask Codex to do anything\r\nGPT-6.1-Sol high · D:\\work".replace("\r\n", "\n")
    )
    caret += 2 + len(entered)

    class Range:
        def __init__(self, start=0, end=None):
            self.start, self.end = start, len(tokens) if end is None else end

        def Clone(self):
            return Range(self.start, self.end)

        def CompareEndpoints(self, endpoint, other, other_endpoint):
            return (self.end if endpoint else self.start) - (
                other.end if other_endpoint else other.start
            )

        def MoveEndpointByRange(self, endpoint, other, other_endpoint):
            value = other.end if other_endpoint else other.start
            if endpoint:
                self.end = value
            else:
                self.start = value

        def MoveEndpointByUnit(self, endpoint, unit, count):
            self.start = max(0, self.start + count)

        def GetText(self, limit):
            value = "".join(tokens[self.start : self.end])
            return value if limit == -1 else value[:limit]

    pattern = SimpleNamespace(
        DocumentRange=Range(),
        GetSelection=lambda: SimpleNamespace(Length=1, GetElement=lambda _: Range(caret, caret)),
    )
    tail, offset = uia_probe.read_terminal_text(pattern)
    assert len(tail) <= 24000
    assert tail.endswith("GPT-6.1-Sol high · D:\\work")
    assert offset == tail.index("›") + 2 + len(entered)
