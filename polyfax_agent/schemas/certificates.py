"""Typed failure, refutation and build certificates (mirrored by crates/polyfax-ir/src/certificates.rs)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from polyfax_agent.schemas.blueprint import Extensible, ExtensionLineage, Frozen, TargetLang, TcbTier


class ToolchainFaultCertificate(Frozen):
    """Tag 0x20, exit 7. Never costs a repair attempt."""

    kind: Literal["TOOLCHAIN_ENV_FAULT"] = "TOOLCHAIN_ENV_FAULT"
    fault_subclass: Literal[
        "MISSING_BINARY", "LINKER_SYSTEM_LIB", "OFFLINE_CACHE_MISS",
        "SANDBOX_INIT_FAIL", "WALL_CLOCK_EXCEEDED", "SOLVER_TIMEOUT",
    ]
    language: TargetLang | None = None
    command_argv: tuple[str, ...]
    stderr_excerpt: str = Field(max_length=1200)
    remediation_hint: str


class LocalUnitImplBugCertificate(Frozen):
    """Tag 0x21: bounded inner repair."""

    kind: Literal["LOCAL_UNIT_IMPL_BUG"] = "LOCAL_UNIT_IMPL_BUG"
    failing_stage: Literal["STAGE_1", "STAGE_3", "STAGE_4", "STAGE_5"]
    attributed_uids: tuple[str, ...]
    diagnostic_fingerprint_0x0d: str
    minimal_counterexample_jcs: str | None = None
    compiler_or_test_slice: str = Field(max_length=1600)


class BoundaryArchMismatchCertificate(Frozen):
    """Tag 0x22: outer architectural search."""

    kind: Literal["BOUNDARY_OR_ARCH_MISMATCH"] = "BOUNDARY_OR_ARCH_MISMATCH"
    contract_id: str
    mismatch_class: Literal[
        "SCHEMA_INCLUSION_FAIL", "ABI_LAYOUT_DRIFT", "PYO3_TYPE_MISMATCH",
        "WIRE_ROUNDTRIP_DIVERGENCE", "SENTINEL_REACHED_UNDECLARED_EDGE", "CROSS_MODULE_CONFLICT",
    ]
    producer_uid: str
    consumer_uid: str
    witness_payload_jcs: str


class SpecContradictionMusCertificate(Frozen):
    """Tag 0x23, exit 2."""

    kind: Literal["SPEC_CONTRADICTION_CERTIFIED"] = "SPEC_CONTRADICTION_CERTIFIED"
    prover_backend: Literal["Z3_MARCO_MUS", "JSON_SCHEMA_REFUTATIONAL_NORM", "SEMVER_INTERVAL_SOLVER"]
    mus_clause_ids: tuple[str, ...] = Field(min_length=1)
    proof_or_derivation_jcs: str
    blueprint_digest_0x07: str


class OracleInadequacyCertificate(Frozen):
    """Tag 0x24, exit 1."""

    kind: Literal["ORACLE_INADEQUACY"] = "ORACLE_INADEQUACY"
    reason: Literal[
        "VACUOUS_PRECONDITION", "TAUTOLOGICAL_POSTCONDITION",
        "LOW_EFF_MUTATION_SCORE", "OUTPUT_MUTATION_SURVIVOR",
    ]
    measured_spr: float
    measured_eff_ms: float
    required_eff_ms: float
    surviving_mutant_ids: tuple[str, ...]


class SecurityOrTamperCertificate(Frozen):
    """Tag 0x25, exit 6."""

    kind: Literal["SECURITY_OR_TAMPER_HALT"] = "SECURITY_OR_TAMPER_HALT"
    violation: Literal[
        "LOCK_DIGEST_MISMATCH", "ORACLE_INCOMPLETE_SKIP", "VERBATIM_KERNEL_TAMPER",
        "AST_PURITY_ESCAPE", "SECRET_LEAK", "HOST_OR_UNC_PATH_LEAK", "FROZEN_CORE_DRIFT",
    ]
    offending_path: str
    evidence_digest: str


class EscalationWitnessCertificate(Frozen):
    """Tag 0x27, exit 4. The only thing Plane 2 sends back to the Planner."""

    kind: Literal["AIRGAP_ESCALATION_WITNESS"] = "AIRGAP_ESCALATION_WITNESS"
    witness_kind: Literal["UNDERSPECIFIED_EDGE_CASE", "DEPENDENCY_INFEASIBLE", "CONTRACT_CONFLICT"]
    run_id: str
    blueprint_digest_0x07: str
    ambiguous_contract_or_uid: str
    origin_wave_id: int
    origin_unit_uids: tuple[str, ...]
    competing_behaviors_jcs: str
    minimal_repro_trace: str = Field(max_length=600)
    preserved_wave_root_0x0e: str


class MinimalExclusionPredicate(Frozen):
    """Tag 0x26. NEGATIVE_CONSTRAINT_ONLY."""

    kind: Literal["NEGATIVE_CONSTRAINT_ONLY"] = "NEGATIVE_CONSTRAINT_ONLY"
    mep_id: str
    unit_uid: str
    normalized_ast_hash: str
    dependency_hash: str
    structural_wall: str | None = None
    directive: str


class ReusedUnit(Frozen):
    name: str
    source_digest_0x03: str
    evidence_run_id: str  # the run in which the Dual Critic evidence it carries was produced


class ExtensionRecord(Frozen):
    """What an extension build actually did with its parent."""

    lineage: ExtensionLineage
    reused_units: tuple[ReusedUnit, ...] = ()
    rebuilt_pinned_units: tuple[str, ...] = ()  # pinned at planning, then written again to pass


class BuildCertificate(Extensible):
    """Tag 0x0C."""

    kind: Literal["POLYFAX_BUILD_CERTIFICATE"] = "POLYFAX_BUILD_CERTIFICATE"
    run_id: str
    verdict: str
    tcb_tier: TcbTier
    blueprint_digest_0x07: str
    oracle_digest_0x0b: str
    frozen_core_root_0x19: str
    toolchain_digest_0x18: str
    audit_receipt_digest_0x14: str
    final_wave_root_0x0e: str
    sandbox_backend: str
    network_isolation: str
    kani_available: bool
    mutation_backend: str
    eff_mutation_score: float | None
    spr: float | None
    dual_witness_digests_0x13: tuple[str, ...]
    gate_results_jcs: str
    assumptions_ledger_digest_0x06: str
    extension: ExtensionRecord | None = None


CERT_TAG = {
    "TOOLCHAIN_ENV_FAULT": 0x20,
    "LOCAL_UNIT_IMPL_BUG": 0x21,
    "BOUNDARY_OR_ARCH_MISMATCH": 0x22,
    "SPEC_CONTRADICTION_CERTIFIED": 0x23,
    "ORACLE_INADEQUACY": 0x24,
    "SECURITY_OR_TAMPER_HALT": 0x25,
    "NEGATIVE_CONSTRAINT_ONLY": 0x26,
    "AIRGAP_ESCALATION_WITNESS": 0x27,
}
