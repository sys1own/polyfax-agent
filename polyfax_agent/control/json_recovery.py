"""Four-tier JSON decoding for model output. A failure earns no progress and is simply retried."""

from __future__ import annotations

import json
import re
from typing import Any


class JsonRecoveryError(ValueError):
    pass


def _strict(text: str) -> Any:
    return json.loads(text, parse_constant=_no_constants)


def _no_constants(value: str) -> None:
    raise ValueError(f"non-JSON constant {value}")


def _outer_object(text: str) -> str:
    start = text.find("{")
    if start < 0:
        raise ValueError("no object")
    depth, in_string, escaped = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if not depth:
                return text[start:index + 1]
    raise ValueError("unterminated object")


def _escape_control_characters(text: str) -> str:
    """Escape raw newlines and tabs that appear inside string literals."""
    out: list[str] = []
    in_string, escaped = False, False
    for char in text:
        if in_string and not escaped and char in "\n\r\t":
            out.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[char])
            continue
        out.append(char)
        if escaped:
            escaped = False
        elif char == "\\" and in_string:
            escaped = True
        elif char == '"':
            in_string = not in_string
    return "".join(out)


def decode_json_4tier(text: str) -> tuple[dict[str, Any], int]:
    """Return (object, tier). Tiers: strict, unfenced, outermost object, control-character repair."""
    unfenced = re.sub(r"^\s*```[a-zA-Z]*\s*\n|\n\s*```\s*$", "", text.strip())
    attempts = (
        lambda: _strict(text),
        lambda: _strict(unfenced),
        lambda: _strict(_outer_object(unfenced)),
        lambda: _strict(_outer_object(_escape_control_characters(unfenced))),
    )
    problem: Exception | None = None
    for tier, attempt in enumerate(attempts, 1):
        try:
            value = attempt()
        except ValueError as exc:
            problem = exc
            continue
        if isinstance(value, dict):
            return value, tier
        problem = ValueError("top level is not an object")
    raise JsonRecoveryError(f"unrecoverable JSON: {problem}")


def salvage_items(text: str, key: str) -> list[dict[str, Any]]:
    """The complete objects at the start of the list under `key` in a reply that never finished. Reading stops at the
    first one that is not whole, so nothing is guessed or closed for the writer."""
    found = re.search(rf'"{re.escape(key)}"\s*:\s*\[', text)
    if not found:
        return []
    decoder = json.JSONDecoder(parse_constant=_no_constants)
    items: list[dict[str, Any]] = []
    at = found.end()
    while True:
        while at < len(text) and text[at] in " \t\r\n,":
            at += 1
        try:
            value, at = decoder.raw_decode(text, at)
        except ValueError:
            return items
        if not isinstance(value, dict):
            return items
        items.append(value)
