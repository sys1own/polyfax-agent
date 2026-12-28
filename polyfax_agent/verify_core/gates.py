"""The eight software epistemic gates and honest TCB tiering. All eight must hold to certify."""

from __future__ import annotations

from dataclasses import dataclass

from polyfax_agent.schemas.blueprint import TcbTier
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode

GATES = ("lock", "nonvac", "pure", "fid", "active", "epistemic", "novel", "nontrivial")
_TIER_ORDER: tuple[TcbTier, ...] = ("TIER_1_FORMAL_CHECKED", "TIER_2_EMPIRICAL_HARDENED",
                                    "TIER_3_INTEGRATION_BASIC")


@dataclass(frozen=True)
class UnitEvidence:
    uid: str
    lane: str
    hash_matches: bool = True
    nonvacuous: bool = True
    eff_ms: float | None = None
    required_eff_ms: float = 0.75
    spr: float | None = None
    purity_findings: tuple[str, ...] = ()
    sentinel_present: bool = False
    exercised: bool = True
    lookup_findings: tuple[str, ...] = ()
    formal_proof_digest: str | None = None
    dual_survived: bool = False
    pbt_passed: bool = False
    artifact_digest: str | None = None  # digest of the certified source this evidence is about


@dataclass(frozen=True)
class SystemEvidence:
    units: tuple[UnitEvidence, ...]
    blueprint_digest_matches: bool
    oracle_digest_matches: bool
    frozen_core_matches: bool
    declared_cases: int
    executed_cases: int
    untouched_byte_identity: float = 1.0
    interface_parity: float = 1.0
    boundary_recall: float = 1.0
    build_passed: bool = True
    oracle_fidelity: float = 1.0
    leak_findings: tuple[str, ...] = ()
    mep_collision: bool = False
    hidden_total: int = 0
    hidden_passed: int = 0
    dual_counterexamples: int = 0
    unisolated_host: bool = False


def unit_tier(unit: UnitEvidence) -> TcbTier:
    if unit.formal_proof_digest and unit.nonvacuous:
        return "TIER_1_FORMAL_CHECKED"
    adequate = unit.lane != "LLM_BLU_NARROW" or (unit.eff_ms is not None and unit.eff_ms >= unit.required_eff_ms)
    if unit.pbt_passed and unit.dual_survived and adequate:
        return "TIER_2_EMPIRICAL_HARDENED"
    return "TIER_3_INTEGRATION_BASIC"


def system_tier(evidence: SystemEvidence) -> TcbTier:
    """The weakest unit tier, capped at Tier 3 on an unisolated host."""
    if evidence.unisolated_host or not evidence.units:
        return "TIER_3_INTEGRATION_BASIC"
    return max((unit_tier(u) for u in evidence.units), key=_TIER_ORDER.index)


def evaluate(e: SystemEvidence) -> dict[str, bool]:
    units = e.units
    return {
        "lock": e.blueprint_digest_matches and e.oracle_digest_matches and e.frozen_core_matches
        and all(u.hash_matches for u in units) and e.executed_cases == e.declared_cases
        and e.untouched_byte_identity == 1.0,
        "nonvac": all(u.nonvacuous and (u.eff_ms is None or (u.eff_ms >= u.required_eff_ms and u.spr == 1.0))
                      for u in units),
        "pure": not e.leak_findings and not any(u.purity_findings for u in units),
        "fid": e.build_passed and e.interface_parity == 1.0 and e.boundary_recall == 1.0
        and e.oracle_fidelity == 1.0,
        "active": not any(u.sentinel_present or not u.exercised or u.lookup_findings for u in units),
        "epistemic": bool(units) and all(u.artifact_digest for u in units),
        "novel": not e.mep_collision,
        "nontrivial": e.hidden_passed == e.hidden_total and e.dual_counterexamples == 0,
    }


def verdict(gates: dict[str, bool]) -> tuple[str, PolyfaxExitCode]:
    if all(gates[g] for g in GATES):
        return "BUILD_CERTIFIED", PolyfaxExitCode.BUILD_CERTIFIED
    return "INCONCLUSIVE_UNVERIFIED", PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED
