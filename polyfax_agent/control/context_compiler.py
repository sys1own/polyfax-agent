"""Epoch-pinned Block A || Block B || Block C prompt assembly.

A (protocol and contract) and B (the epoch's frozen lessons) form the cacheable prefix and do not change
inside an epoch; C is the one narrow task. Nothing volatile (clock, run id, random id) enters A or B.
"""

from __future__ import annotations

import json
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


def contract_text(design: BuildSpec, uids: dict[str, str],
                  approved_resolutions: tuple[dict[str, str], ...] = ()) -> str:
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
    assumptions = [a.statement[:240] for a in design.assumptions
                   if not a.statement.startswith(("Not machine-checkable", "Errors are checked by the locked cases"))]
    if assumptions:
        payload["approved_assumptions"] = assumptions[:8]
    return _compact(payload)


def block_a_text(design: BuildSpec, uids: dict[str, str], *, repo_context: str = "",
                 approved_resolutions: tuple[dict[str, str], ...] = ()) -> str:
    contract = "\n=== LOCKED CONTRACT ===\n" + contract_text(design, uids, approved_resolutions)
    if repo_context:
        contract += "\n=== REPOSITORY CONTEXT ===\n" + repo_context
    return POLYFAX_IMMUTABLE_COMPILER_PROTOCOL + contract


def block_a_token_count(design: BuildSpec, uids: dict[str, str], *, repo_context: str = "",
                        approved_resolutions: tuple[dict[str, str], ...] = ()) -> int:
    """Exact Block A token estimate used both in Stage-1 pre-lock audit and Builder Cycle 0."""
    return estimate_tokens(block_a_text(
        design, uids, repo_context=repo_context, approved_resolutions=approved_resolutions))


class SoftwareEpochContextCompiler:
    def __init__(self, design: BuildSpec, uids: dict[str, str], *, repo_context: str = "",
                 approved_resolutions: tuple[dict[str, str], ...] = ()):
        self.block_a = block_a_text(design, uids, repo_context=repo_context, approved_resolutions=approved_resolutions)
        tokens = estimate_tokens(self.block_a)
        if tokens > BLOCK_A_MAX:
            raise PreflightError(
                f"the locked contract needs about {tokens} tokens (limit {BLOCK_A_MAX}); "
                "split the request into smaller builds")
        self.epoch = 0
        self.block_b = ""
        self.new_epoch([])

    def new_epoch(self, lessons: list[str]) -> str:
        """Roll the epoch: freeze at most K_MAX negative directives into Block B."""
        self.epoch += 1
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
