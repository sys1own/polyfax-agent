"""Refuse a resume that could only buy the same ORACLE_INADEQUACY (0x24) verdict again.

A 0x24 run stopped because its locked checks were too weak (or passed before any change), not because the code
failed them. Building against the same checks reaches the same verdict, so it is resumable only once different
checks, or a changed contract that has the unit written again, have been approved.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from polyfax_agent.storage.sealing import Tag, seal_jcs

ORACLE_INADEQUACY_TAG = 0x24
# Key of certificate.json under which a 0x24 run records the checks that were judged too weak.
JUDGED_KEY = "locked_checks_digest"
# What a locked 0x0B pack makes a build pass. Its identifiers also change with an unrelated edit of the design.
_CHECKS = ("declared_test_inventory", "unit_suite_blake3s", "pbt_suite_blake3s", "mutation_policy",
           "host_only_hidden_suite_blake3")
_OPERATOR_CLASS = re.compile(r"\s*\S+\s+([A-Z][A-Z_]+)")


def locked_checks_digest(pack: Mapping[str, Any]) -> str:
    """One digest over the cases, tests, hidden suite and mutation policy of a locked oracle pack (0x0B)."""
    return seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, {key: pack.get(key) for key in _CHECKS})


def _stored_pack(run_dir: Path) -> dict[str, Any] | None:
    try:
        found = json.loads((run_dir / "oracle_pack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _diagnostic(certificate: Mapping[str, Any]) -> str:
    found = (certificate.get("certificates") or [{}])[0]
    if found.get("reason") != "LOW_EFF_MUTATION_SCORE":
        return (f"ORACLE_INADEQUACY (0x24, {found.get('reason', 'unknown')}): the locked checks cannot tell the change "
                "from no change, so resuming would reach the same verdict. Write checks that fail before the change "
                "and approve a new card.")
    classes = Counter(match.group(1) for survivor in found.get("surviving_mutant_ids", ())
                      if (match := _OPERATOR_CLASS.match(str(survivor))))
    survivors = ", ".join(f"{name} ({count}x)" for name, count in sorted(classes.items())) or "not recorded"
    return (f"ORACLE_INADEQUACY (0x24): EffMS {found.get('measured_eff_ms', 0.0):.3f} is below the required "
            f"{found.get('required_eff_ms', 0.0):.3f}; surviving mutant operator classes: {survivors}. The locked "
            "test pack is unchanged, so resuming would pay for the same verdict. Add boundary cases that fail those "
            "mutants before building again: draft them with Enrich Oracles in the web workspace and approve that "
            "card, or add them to the design's cases and approve a new run.")


def resume_refusal(run_dir: Path, certificate: Mapping[str, Any] | None,
                   candidate: Mapping[str, Any] | None = None) -> str | None:
    """Why this run must not be resumed, or None. `candidate` is the oracle pack about to be built against;
    without one it is the pack the run has stored. Missing evidence refuses."""
    if not certificate or certificate.get("certificate_tag") != ORACLE_INADEQUACY_TAG:
        return None
    stored = _stored_pack(Path(run_dir))
    # A certificate written before the digest was recorded was judged against the pack stored beside it.
    judged = certificate.get(JUDGED_KEY) or (locked_checks_digest(stored) if stored is not None else None)
    pack = stored if candidate is None else candidate
    if judged is not None and pack is not None and locked_checks_digest(pack) != judged:
        return None
    return _diagnostic(certificate)
