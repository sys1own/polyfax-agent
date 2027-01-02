"""A streamed JSON reply that has stopped saying anything new, noticed while it is still arriving.

A model that writes one item after another until its output ceiling is paid for every token and gives nothing back.
The guard reads the reply as it comes and names the loop, so the connection can be closed within a few hundred
tokens. It judges only the shape of the text, never what it says."""

from __future__ import annotations

import json
from dataclasses import dataclass

WHITESPACE_LIMIT = 128
CYCLE_MIN, CYCLE_MAX, CYCLE_REPEATS = 16, 256, 8
# Pure character runs inside a single JSON string literal (e.g. nested brackets "((((...))))") need a much longer
# repeated span before counting as a runaway loop, whereas structural JSON repetition (containing quotes or commas)
# still aborts immediately at CYCLE_MIN * CYCLE_REPEATS.
STRING_CYCLE_SPAN = 1024
CHECK_EVERY = 256
MAX_LITERAL_ITEMS = 60  # in one list of a case's input or expected value
# The case writer is asked for at most 12 cases of a unit, two units to a call.
MAX_CASES, MAX_CASES_PER_UNIT = 32, 24  # the least either ceiling is ever set to
TAIL_CHARS = 120
EXPLAINED = {
    "whitespace_flood": "it was writing only whitespace",
    "repetition_cycle": "the same text was repeating",
    "runaway_array": f"a list was being written item by item past {MAX_LITERAL_ITEMS} items",
    "runaway_cases": "case after case was being written",
}


def case_ceilings(error_counts: list[int]) -> tuple[int, int]:
    """(cases in one reply, cases of one unit) past which the case writer is running away, for a batch whose units
    declare that many error codes each. Both grow with what the batch has to cover and neither goes below the floor."""
    asked = [max(8, count + 4) for count in error_counts]
    return max(MAX_CASES, sum(asked) + 6), max(MAX_CASES_PER_UNIT, max(asked, default=0) + 6)


@dataclass
class _Frame:
    bracket: str
    valued: bool  # inside a case's "input" or "expect"
    cases: bool  # the list under "cases"
    start: int
    commas: int = 0


def _repeats(text: str) -> bool:
    end = len(text)
    for period in range(CYCLE_MIN, CYCLE_MAX + 1):
        span = period * CYCLE_REPEATS
        if span > end:
            return False
        if text[-1] != text[-1 - period]:
            continue
        unit = text[end - period:]
        if text[end - span:] != unit * CYCLE_REPEATS:
            continue
        if '"' in unit or "," in unit:
            return True
        needed = (STRING_CYCLE_SPAN + period - 1) // period
        full_span = needed * period
        if full_span <= end and text[end - full_span:] == unit * needed:
            return True
    return False


class DegenerationGuard:
    """One per attempt. `cases` adds the two rules that only make sense for a reply holding test cases."""

    def __init__(self, *, cases: bool = False, ceilings: tuple[int, int] | None = None):
        self.cases = cases
        self.max_cases, self.max_per_unit = ceilings or (MAX_CASES, MAX_CASES_PER_UNIT)
        self.text = ""
        self.reason = ""
        self._blank = 0
        self._checked = 0
        self._frames: list[_Frame] = []
        self._string: list[str] | None = None
        self._escaped = False
        self._word = ""  # the last string closed, a key if a colon follows
        self._key = ""
        self._count = 0
        self._per_unit: dict[str, int] = {}

    def feed(self, piece: str) -> str:
        """The name of the loop the reply is in, or ""."""
        if self.reason:
            return self.reason
        base = len(self.text)
        self.text += piece
        for offset, char in enumerate(piece):
            self._blank = self._blank + 1 if char in " \t\r\n" else 0
            if self._blank >= WHITESPACE_LIMIT:
                self.reason = "whitespace_flood"
            elif self.cases:
                self._read(char, base + offset)
            if self.reason:
                return self.reason
        if len(self.text) - self._checked >= CHECK_EVERY:
            self._checked = len(self.text)
            if _repeats(self.text):
                self.reason = "repetition_cycle"
        return self.reason

    def _read(self, char: str, at: int) -> None:
        if self._string is not None:
            if self._escaped:
                self._escaped = False
            elif char == "\\":
                self._escaped = True
            elif char == '"':
                self._word, self._string = "".join(self._string), None
                return
            if len(self._string) < 16:
                self._string.append(char)
            return
        top = self._frames[-1] if self._frames else None
        if char == '"':
            self._string = []
        elif char == ":":
            self._key = self._word
        elif char in "[{":
            valued = bool(top and top.valued) or self._key in ("input", "expect")
            self._frames.append(_Frame(char, valued, char == "[" and self._key == "cases", at))
            self._key = ""
        elif char in "]}" and top:
            self._frames.pop()
            if char == "}" and self._frames and self._frames[-1].cases:
                self._case(self.text[top.start:at + 1])
        elif char == "," and top:
            self._key = ""
            if top.bracket == "[":
                top.commas += 1
                if top.valued and top.commas >= MAX_LITERAL_ITEMS:
                    self.reason = "runaway_array"

    def _case(self, text: str) -> None:
        try:
            unit = str(json.loads(text).get("unit", ""))
        except (ValueError, AttributeError):
            unit = ""
        self._count += 1
        self._per_unit[unit] = self._per_unit.get(unit, 0) + 1
        if self._count > self.max_cases or self._per_unit[unit] > self.max_per_unit:
            self.reason = "runaway_cases"

    def tail(self) -> str:
        return self.text[-TAIL_CHARS:]
