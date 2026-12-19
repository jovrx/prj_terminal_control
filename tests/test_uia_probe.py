"""UIA character units may represent a CRLF pair as one unit."""

import re
from types import SimpleNamespace

import pytest

from terminal_agent import uia_probe


@pytest.mark.parametrize("entered", ["", "typed"])
@pytest.mark.parametrize("caret_location", ["inside", "misreported", "outside"])
def test_bounded_tail_preserves_composer_and_valid_caret(entered, caret_location):
    text = "old output\r\n" * 3000 + "› Ask Codex to do anything\r\nGPT-6.1-Sol high · D:\\work"
    tokens = re.findall(r"\r\n|.", text, re.DOTALL)
    document_end = len(tokens)
    caret = document_end - len(
        "› Ask Codex to do anything\r\nGPT-6.1-Sol high · D:\\work".replace("\r\n", "\n")
    )
    caret += 2 + len(entered)
    tokens.extend([" "] * 80)
    if caret_location == "outside":
        caret = document_end + 1

    class Range:
        def __init__(self, start=0, end=None):
            self.start, self.end = start, document_end if end is None else end

        def Clone(self):
            return Range(self.start, self.end)

        def CompareEndpoints(self, endpoint, other, other_endpoint):
            other_position = other.end if other_endpoint else other.start
            # Windows Terminal can report a document end before the caret while
            # the text it returns still includes the caret's position.
            if caret_location == "misreported" and other_endpoint and other.end == document_end:
                other_position = caret - 1
            return (self.end if endpoint else self.start) - other_position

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
        GetVisibleRanges=lambda: SimpleNamespace(
            Length=1, GetElement=lambda _: Range(document_end - 200, len(tokens))
        ),
    )
    tail, offset = uia_probe.read_terminal_text(pattern)
    assert len(tail) <= 24000
    assert tail.endswith("GPT-6.1-Sol high · D:\\work")
    if caret_location == "outside":
        assert offset is None
    else:
        assert offset == tail.index("›") + 2 + len(entered)
