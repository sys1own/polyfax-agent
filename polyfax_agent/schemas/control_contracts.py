"""Layer 3-4 sealed records."""

from __future__ import annotations

from typing import Literal

from polyfax_agent.schemas.blueprint import Frozen


class AutoSpecAuditReceipt(Frozen):
    """Tag 0x14."""

    schema_version: Literal["polyfax.autospec_audit.v1"] = "polyfax.autospec_audit.v1"
    blueprint_digest_0x07: str
    stage1_structural: str
    stage2_boundaries: str
    stage3_z3_consistency: str
    stage4_oracle_adequacy: str
    stage5_assumptions_pinned: str
    findings: tuple[str, ...] = ()


class DualFalsifierWitness(Frozen):
    """Tag 0x13. A counterexample the host has replayed itself."""

    schema_version: Literal["polyfax.dual_witness.v1"] = "polyfax.dual_witness.v1"
    unit_uid: str
    source: Literal["HOST_FUZZER", "LLM_DUAL_CRITIC"]
    input_jcs: str
    observed_jcs: str
    violated_id: str


class ProgressReceipt(Frozen):
    """Tag 0x33."""

    turn: int
    event: str
    wave_best: float
    gate_best: float
    dual_best: float
    refutation_credit: float
    progress: float
    delta: float


class DuhemQuineWitness(Frozen):
    """Tag 0x31."""

    fault_class: str
    stage: str
    unit_uids: tuple[str, ...]
    slice: str
