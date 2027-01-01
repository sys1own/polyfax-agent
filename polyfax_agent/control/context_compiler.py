"""Epoch-pinned Block A || Block B || Block C prompt assembly.

A (protocol and contract) and B (the epoch's frozen lessons) form the cacheable prefix and do not change
inside an epoch; C is the one narrow task. Nothing volatile (clock, run id, random id) enters A or B.
"""

from __future__ import annotations

import json
import re
from typing import Any

from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.control.protocol import POLYFAX_IMMUTABLE_COMPILER_PROTOCOL
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.schemas.repeats import marked_sizes
from polyfax_agent.storage.sealing import Tag, seal_bytes

BLOCK_A_MAX, BLOCK_B_MAX, BLOCK_C_MAX, TOTAL_MAX, K_MAX = 6800, 2600, 1800, 11200, 6


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _clip(text: str, tokens: int) -> str:
    limit = int(tokens * 3.5)
    return text if len(text.encode()) <= limit else text.encode()[:limit - 16].decode("utf-8", "ignore") + " ...[cut]"


def _maybe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text[:240]


FROZEN_NOTE = ("A unit marked frozen is implemented and verified already. Call it by its signature; never write it, "
               "and do not rely on anything about it beyond its signature and summary.")


def _summary(spec: str) -> str:
    """The first sentence of a specification, for a unit that will not be written again."""
    first = re.split(r"(?<=[.!?])\s", " ".join(spec.split()), maxsplit=1)[0]
    return first if len(first) <= 160 else first[:156].rsplit(" ", 1)[0] + " ..."


def enum_record_notes(types: dict[str, dict[str, str]]) -> list[str]:
    """What a record that only wraps an enum is, for a field typed with one. A builder takes its name for a
    language enum (`TokenKind::Plus`) and does not compile."""
    nested = {name for fields in types.values() for text in fields.values() for name in re.findall(r"\w+", text)}
    notes = []
    for name, fields in types.items():
        if name not in nested or len(fields) != 1:
            continue
        (field, text), = fields.items()
        if text.startswith("enum:"):
            value = text.removeprefix("enum:").rstrip("?").split("|")[0]
            notes.append(f'{name} is a record with one string field "{field}", not an enum type: a value of it is '
                         f'compared as value.{field} == "{value}" and built by setting {field}. It has no variants.')
    return notes


def contract_text(design: BuildSpec, uids: dict[str, str],
                  approved_resolutions: tuple[dict[str, str], ...] = (), pinned: frozenset[str] = frozenset()) -> str:
    by_unit: dict[str, list[dict[str, Any]]] = {}
    for item in approved_resolutions:
        name = str(item.get("unit", ""))
        if name:
            given = _maybe_json(str(item.get("input", "")))
            sizes = marked_sizes(given)  # a repeat marker stays a marker: the builder reads its length, not its items
            by_unit.setdefault(name, []).append(
                {"input": given, "expect": _maybe_json(str(item.get("expect", ""))),
                 **({"sizes": sizes} if sizes else {})})
    units = []
    for unit in design.units:
        if unit.name in pinned:  # signature and one line: an extension grows without the contract growing with it
            units.append({"uid": uids[unit.name], "name": unit.name, "language": unit.language,
                          "signature": unit.signature, "frozen": True, "summary": _summary(unit.spec),
                          **({"callees": unit.callees} if unit.callees else {})})
            continue
        entry: dict[str, Any] = {"uid": uids[unit.name], "name": unit.name, "language": unit.language,
                                 "signature": unit.signature, "spec": unit.spec}
        for key in ("path", "preconditions", "postconditions", "invariants", "callees"):
            value = getattr(unit, key)
            if value:
                entry[key] = value
        if unit.name in by_unit:
            entry["approved_disputed_resolutions"] = by_unit[unit.name][:6]
        units.append(entry)
    payload: dict[str, Any] = {"title": design.title, "mode": design.mode, "types": design.types, "units": units}
    if notes := enum_record_notes(design.types):
        payload["type_notes"] = notes
    assumptions = [a.statement[:240] for a in design.assumptions
                   if not a.statement.startswith(("Not machine-checkable", "Errors are checked by the locked cases"))]
    if assumptions:
        payload["approved_assumptions"] = assumptions[:8]
    if any(unit.name in pinned for unit in design.units):
        payload["frozen_units"] = FROZEN_NOTE
    return _compact(payload)


def block_a_text(design: BuildSpec, uids: dict[str, str], *, repo_context: str = "",
                 approved_resolutions: tuple[dict[str, str], ...] = (), pinned: frozenset[str] = frozenset()) -> str:
    contract = "\n=== LOCKED CONTRACT ===\n" + contract_text(design, uids, approved_resolutions, pinned)
    if repo_context:
        contract += "\n=== REPOSITORY CONTEXT ===\n" + repo_context
    return POLYFAX_IMMUTABLE_COMPILER_PROTOCOL + contract


def block_a_shares(design: BuildSpec, uids: dict[str, str], *, pinned: frozenset[str] = frozenset()
                   ) -> list[tuple[str, int]]:
    """(unit name, or "types", its estimated tokens inside Block A), largest first."""
    payload = json.loads(contract_text(design, uids, pinned=pinned))
    shares = [(unit["name"], estimate_tokens(_compact(unit))) for unit in payload["units"]]
    if payload.get("types"):
        shares.append(("types", estimate_tokens(_compact(payload["types"]))))
    return sorted(shares, key=lambda share: -share[1])


def block_a_token_count(design: BuildSpec, uids: dict[str, str], *, repo_context: str = "",
                        approved_resolutions: tuple[dict[str, str], ...] = (),
                        pinned: frozenset[str] = frozenset()) -> int:
    """Exact Block A token estimate used both in Stage-1 pre-lock audit and Builder Cycle 0."""
    return estimate_tokens(block_a_text(
        design, uids, repo_context=repo_context, approved_resolutions=approved_resolutions, pinned=pinned))


class SoftwareEpochContextCompiler:
    def __init__(self, design: BuildSpec, uids: dict[str, str], *, repo_context: str = "",
                 approved_resolutions: tuple[dict[str, str], ...] = (), pinned: frozenset[str] = frozenset()):
        self._contract = (design, uids, repo_context, approved_resolutions)
        self.pinned = frozenset(pinned)  # units shown as signatures only
        self.block_a = self._block_a()
        self.epoch = 0
        self.block_b = ""
        self.lessons: list[str] = []
        self.new_epoch([])

    def _block_a(self) -> str:
        design, uids, repo_context, approved_resolutions = self._contract
        block = block_a_text(design, uids, repo_context=repo_context, approved_resolutions=approved_resolutions,
                             pinned=self.pinned)
        tokens = estimate_tokens(block)
        if tokens > BLOCK_A_MAX:
            raise PreflightError(
                f"the locked contract needs about {tokens} tokens (limit {BLOCK_A_MAX}); "
                "split the request into smaller builds")
        return block

    def expand(self, names: tuple[str, ...] | list[str]) -> None:
        """A pinned unit that has to be written again after all needs its whole contract back, in a new epoch."""
        if not self.pinned & set(names):
            return
        self.pinned -= set(names)
        self.block_a = self._block_a()
        self.new_epoch(self.lessons)

    def new_epoch(self, lessons: list[str]) -> str:
        """Roll the epoch: freeze at most K_MAX negative directives into Block B."""
        self.epoch += 1
        self.lessons = list(lessons)
        body = "".join(f"\n- {_clip(line, 300)}" for line in lessons[-K_MAX:])
        self.block_b = _clip(f"\n=== EPOCH {self.epoch} CONSTRAINTS ===" + (body or "\n- none"), BLOCK_B_MAX)
        return self.prefix_digest

    @property
    def prefix(self) -> str:
        return self.block_a + self.block_b

    @property
    def prefix_digest(self) -> str:
        return seal_bytes(Tag.CONTROL_BLOCK_AB_PREFIX_LOCK, self.prefix.encode())

    def task(self, header: str, details: dict[str, str]) -> str:
        """Block C for one call."""
        parts = [header] + [f"\n{key}:\n{_clip(value, 600)}" for key, value in details.items() if value]
        block = _clip("\n".join(parts), BLOCK_C_MAX)
        if estimate_tokens(self.prefix) + estimate_tokens(block) > TOTAL_MAX:
            raise PreflightError("prompt exceeds the total token ceiling")
        return block
