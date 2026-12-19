"""Normalize terminal text without losing the original result semantics.

Windows Terminal exposes text as Unicode through UI Automation, but the text can
still contain VT control sequences and carriage-return redraws emitted by CLI
programs.  This module keeps those concerns separate from Agent state detection
and produces plain text suitable for result summaries and chat channels.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class DecodedText:
    text: str
    encoding: str
    replacement_chars: int
    confidence: float


@dataclass(frozen=True)
class NormalizedText:
    text: str
    ansi_sequences: int = 0
    control_characters: int = 0


@dataclass(frozen=True)
class ResultPresentation:
    text: str
    language: str = "text"
    preview: str = ""


_PROTOCOL_TAG = re.compile(
    r"^\s*</?(?:analysis|thinking|tool_call|tool_result|function_call|function_result)\s*>\s*$",
    re.IGNORECASE,
)
_PROTOCOL_BLOCK = re.compile(
    r"<(?P<tag>analysis|thinking|tool_call|function_call)(?:\s[^>]*)?>.*?</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_CODE_FENCE = re.compile(r"^\s*```(?:[A-Za-z0-9_+.-]+)?\s*$")
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\n(.*)\n```", re.IGNORECASE | re.DOTALL)
_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],:]|[^\s{}\[\],:"]+')


def _finish_line(lines, line):
    value = "".join(line).rstrip()
    lines.append(value)
    line.clear()


def normalize_terminal_text(value: str) -> NormalizedText:
    """Remove VT controls and apply basic terminal redraw semantics.

    The parser intentionally handles common CSI and OSC sequences without
    attempting to emulate a full terminal.  Unknown escape sequences are
    consumed as controls and never leak into user-facing text.
    """

    if not value:
        return NormalizedText("")

    lines: list[str] = []
    line: list[str] = []
    column = 0
    state = "normal"
    ansi_sequences = 0
    control_characters = 0
    csi = ""
    index = 0

    def write(character: str):
        nonlocal column
        while len(line) < column:
            line.append(" ")
        if column == len(line):
            line.append(character)
        else:
            line[column] = character
        column += 1

    def erase_line(mode: int):
        if mode == 2:
            line.clear()
            return
        if mode == 1:
            del line[: min(column + 1, len(line))]
            return
        del line[column:]

    while index < len(value):
        character = value[index]
        index += 1

        if state == "esc":
            ansi_sequences += 1
            if character == "[":
                state = "csi"
                csi = ""
            elif character == "]":
                state = "osc"
            elif character == "\\":
                state = "normal"
            else:
                state = "normal"
            continue

        if state == "osc":
            if character == "\x07":
                state = "normal"
            elif character == "\x1b":
                state = "osc_esc"
            continue

        if state == "osc_esc":
            state = "normal" if character == "\\" else "osc"
            continue

        if state == "csi":
            if "@" <= character <= "~":
                parameters = csi.lstrip("?")
                values = []
                for part in parameters.split(";") if parameters else []:
                    try:
                        values.append(int(part or "0"))
                    except ValueError:
                        values.append(0)
                command = character
                amount = values[0] if values and values[0] else 1
                if command == "G":
                    column = max(0, amount - 1)
                elif command == "C":
                    column += amount
                elif command == "D":
                    column = max(0, column - amount)
                elif command == "K":
                    erase_line(values[0] if values else 0)
                elif command == "J" and values and values[0] == 2:
                    line.clear()
                    column = 0
                state = "normal"
            else:
                csi += character
            continue

        if character == "\x1b":
            state = "esc"
            continue
        if character == "\n":
            _finish_line(lines, line)
            column = 0
            continue
        if character == "\r":
            column = 0
            continue
        if character == "\b":
            column = max(0, column - 1)
            continue
        if character in {"\t", "\x07"}:
            if character == "\t":
                write("\t")
            continue
        if ord(character) < 32 or ord(character) == 127:
            control_characters += 1
            continue
        write(character)

    if line or not lines:
        _finish_line(lines, line)
    while lines and not lines[-1]:
        lines.pop()
    return NormalizedText("\n".join(lines), ansi_sequences, control_characters)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-JSON constant: {value}")


def _is_json_document(text: str) -> bool:
    if not text.lstrip().startswith(("{", "[")):
        return False
    try:
        json.loads(text, parse_int=str, parse_float=str, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return False
    return True


def _indent_json(text: str) -> str:
    """Change whitespace between tokens without rewriting keys, strings or numbers."""
    parts = []
    depth = length = 0
    limit = max(16000, len(text))
    previous = ""
    for match in _JSON_TOKEN.finditer(text):
        token = match[0]
        prefix = ""
        if token in ("}", "]"):
            depth -= 1
            if previous not in ("{", "["):
                prefix = "\n" + "  " * depth
        elif previous in ("{", "[", ","):
            prefix = "\n" + "  " * depth
        elif previous == ":":
            prefix = " "
        length += len(prefix) + len(token)
        if length > limit:
            return text
        parts.extend((prefix, token))
        if token in ("{", "["):
            depth += 1
        previous = token
    return "".join(parts)


def present_result_text(text: str, *, truncated: bool | None = False) -> ResultPresentation:
    language = "text"
    if not truncated and _is_json_document(text):
        text = _indent_json(text)
        language = "json"
    lines = text.split("\n", 8)
    preview = "\n".join(lines[:8])[:600].rstrip() if len(lines) > 8 or len(text) > 600 else ""
    return ResultPresentation(text, language, preview)


def clean_result_text(value: str) -> str:
    """Return readable plain text for task summaries and chat messages."""

    normalized = normalize_terminal_text(value).text
    candidate = normalized.strip()
    if fence := _JSON_FENCE.fullmatch(candidate):
        candidate = fence[1].strip()
    if _is_json_document(candidate):
        return candidate

    normalized = _PROTOCOL_BLOCK.sub("", normalized)
    output: list[str] = []
    for line in normalized.splitlines():
        if _PROTOCOL_TAG.fullmatch(line):
            continue
        if _CODE_FENCE.fullmatch(line):
            continue
        line = _MARKDOWN_LINK.sub(r"\1 (\2)", line)
        line = _BOLD.sub(r"\1", line)
        line = _ITALIC.sub(r"\1", line)
        output.append(line.rstrip())
    while output and not output[-1]:
        output.pop()
    while output and not output[0]:
        output.pop(0)
    text = "\n".join(output)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return unicodedata.normalize("NFC", text)


def decode_bytes(value: bytes, preferred: str | None = None) -> DecodedText:
    """Decode subprocess or hook bytes with an explicit confidence score."""

    candidates = []
    if preferred:
        candidates.append(preferred)
    candidates.extend(
        ["utf-8-sig", "utf-8"] if value.startswith(b"\xef\xbb\xbf") else ["utf-8", "utf-8-sig"]
    )
    candidates.extend(["gb18030", "cp936"])
    seen = set()
    ranked = []
    for order, encoding in enumerate(candidates):
        if encoding in seen:
            continue
        seen.add(encoding)
        try:
            text = value.decode(encoding, errors="strict")
        except UnicodeDecodeError:
            continue
        replacement_chars = text.count("\ufffd")
        control_count = sum(1 for char in text if ord(char) < 32 and char not in "\r\n\t")
        printable = sum(1 for char in text if char.isprintable() or char in "\r\n\t")
        score = printable / max(len(text), 1) - control_count / max(len(text), 1)
        if encoding == "utf-8-sig" and value.startswith(b"\xef\xbb\xbf"):
            score += 0.02
        ranked.append((score, -replacement_chars, -order, encoding, text))
    if not ranked:
        text = value.decode("utf-8", errors="replace")
        return DecodedText(text, "utf-8", text.count("\ufffd"), 0.0)
    score, _, _, encoding, text = max(ranked)
    confidence = max(0.0, min(1.0, score))
    return DecodedText(text, encoding, text.count("\ufffd"), confidence)
