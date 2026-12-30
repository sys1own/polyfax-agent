"""Repeat markers in locked case values, so a length limit can be tested without writing the whole input.

A design stores the marker. The host expands it wherever the value is used: the audit, the oracle pack, the
executed tests. Prompts, logs and cards show the marker, so no large literal ever reaches a model or a screen.

    {"$repeat": <value>, "count": n}                    a list of n copies of value
    {"$repeat_str": "ab", "count": n}                   the string "ab" n times over
    {"$repeat_join": "1", "sep": ",", "count": n}       n copies of "1" with "," between them

A $repeat written as an item of a list adds its copies to that list, so a header and a run read as one list:
[1, 0, {"$repeat": 7, "count": 64}] has 66 items. For a list of lists, repeat the inner list itself.

Expansion is bounded and fails closed: a marker that is malformed, nested inside another or too large is refused,
never cut down to fit. No key starting with "$repeat" can be a field name, so none is ever ordinary data.
"""

from __future__ import annotations

import json
from typing import Any

from polyfax_agent.schemas.errors import PreflightError

MAX_REPEAT_COUNT = 70_000
MAX_EXPANDED_BYTES = 256 * 1024
_SHAPES = {"$repeat": {"$repeat", "count"}, "$repeat_str": {"$repeat_str", "count"},
           "$repeat_join": {"$repeat_join", "sep", "count"}}


class RepeatError(PreflightError):
    """A repeat marker the host will not expand. `code` is the audit finding it becomes."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.detail = code, message


def _marker(value: Any) -> str:
    """The marker this object is, "" when it is ordinary data. A near miss is an error, not data."""
    if not isinstance(value, dict):
        return ""
    named = [key for key in value if isinstance(key, str) and key.startswith("$repeat")]
    if not named:
        return ""
    if len(named) != 1 or _SHAPES.get(named[0]) != set(value):
        forms = "; ".join(" with ".join(sorted(keys, key=lambda k: not k.startswith("$"))) for keys in _SHAPES.values())
        raise RepeatError("BAD_REPEAT_MARKER", f"a repeat marker has exactly these keys: {forms}; got {sorted(value)}")
    return named[0]


def has_markers(value: Any) -> bool:
    if isinstance(value, dict):
        return any(str(k).startswith("$repeat") for k in value) or any(has_markers(v) for v in value.values())
    return isinstance(value, list) and any(has_markers(v) for v in value)


def _dumped(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def expand(value: Any) -> Any:
    """`value` with every marker written out. Raises RepeatError past a bound."""
    if not has_markers(value):
        return value
    left = MAX_EXPANDED_BYTES

    def claim(size: int, count: int) -> None:
        nonlocal left
        left -= size
        if left < 0:
            raise RepeatError("REPEAT_LIMIT_EXCEEDED", f"repeating {count} times passes the {MAX_EXPANDED_BYTES} "
                                                       "byte limit on one expanded value")

    def walk(item: Any) -> Any:
        kind = _marker(item)
        if not kind:
            if isinstance(item, dict):
                return {key: walk(entry) for key, entry in item.items()}
            if not isinstance(item, list):
                return item
            items: list[Any] = []
            for entry in item:
                if _marker(entry) == "$repeat":
                    items.extend(walk(entry))
                else:
                    items.append(walk(entry))
            return items
        count = item["count"]
        if type(count) is not int or not 1 <= count <= MAX_REPEAT_COUNT:
            raise RepeatError("REPEAT_LIMIT_EXCEEDED", f"count must be an integer from 1 to {MAX_REPEAT_COUNT}, "
                                                       f"not {str(count)[:40]}")
        unit = item[kind]
        if kind == "$repeat":
            if has_markers(unit):
                raise RepeatError("BAD_REPEAT_MARKER", "a repeated value cannot hold another repeat marker")
            text = _dumped(unit)
            claim((len(text.encode()) + 1) * count, count)
            return [json.loads(text) for _ in range(count)] if isinstance(unit, (dict, list)) else [unit] * count
        separator = item.get("sep", "")
        if not isinstance(unit, str) or not unit or not isinstance(separator, str):
            raise RepeatError("BAD_REPEAT_MARKER", f"{kind} repeats a non-empty string, with a string separator")
        claim((len(unit.encode()) + len(separator.encode())) * count, count)
        return separator.join([unit] * count)

    written = walk(value)
    if len(_dumped(written).encode()) > MAX_EXPANDED_BYTES:
        raise RepeatError("REPEAT_LIMIT_EXCEEDED", f"the expanded value passes {MAX_EXPANDED_BYTES} bytes")
    return written


def expand_text(text: str) -> Any:
    """The value of one locked JSON text, markers written out."""
    return expand(json.loads(text))


def marked_sizes(value: Any) -> str:
    """The host's exact length of everything a marker builds, e.g. "len(payload)=65536". "" without markers or
    when a marker is refused."""
    found: list[str] = []

    def walk(item: Any, path: str) -> None:
        if len(found) >= 8:
            return
        try:
            kind = _marker(item)
            if kind or (isinstance(item, list) and any(_marker(entry) == "$repeat" for entry in item)):
                found.append(f"len({path or 'value'})={len(expand(item))}")
                return
        except RepeatError:
            return
        if isinstance(item, dict):
            for key, entry in item.items():
                walk(entry, f"{path}.{key}" if path else str(key))
        elif isinstance(item, list):
            for index, entry in enumerate(item):
                walk(entry, f"{path}[{index}]")

    walk(value, "")
    return ", ".join(found)
