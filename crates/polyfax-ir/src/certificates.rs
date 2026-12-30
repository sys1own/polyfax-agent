//! Closed-world Serde mirror of `polyfax_agent/schemas/certificates.py`.

use serde::{Deserialize, Serialize};

use crate::blueprint::{ExtensionLineage, TargetLang, TcbTier};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct ToolchainFaultCertificate {
    pub kind: ToolchainFaultKind,
    pub fault_subclass: FaultSubclass,
    pub language: Option<TargetLang>,
    pub command_argv: Vec<String>,
    pub stderr_excerpt: String,
    pub remediation_hint: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct LocalUnitImplBugCertificate {
    pub kind: LocalBugKind,
    pub failing_stage: FailingStage,
    pub attributed_uids: Vec<String>,
    pub diagnostic_fingerprint_0x0d: String,
    pub minimal_counterexample_jcs: Option<String>,
    pub compiler_or_test_slice: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct BoundaryArchMismatchCertificate {
    pub kind: BoundaryKind,
    pub contract_id: String,
    pub mismatch_class: MismatchClass,
    pub producer_uid: String,
    pub consumer_uid: String,
    pub witness_payload_jcs: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct SpecContradictionMusCertificate {
    pub kind: ContradictionKind,
    pub prover_backend: ProverBackend,
    pub mus_clause_ids: Vec<String>,
    pub proof_or_derivation_jcs: String,
    pub blueprint_digest_0x07: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OracleInadequacyCertificate {
    pub kind: OracleKind,
    pub reason: InadequacyReason,
    pub measured_spr: f64,
    pub measured_eff_ms: f64,
    pub required_eff_ms: f64,
    pub surviving_mutant_ids: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct SecurityOrTamperCertificate {
    pub kind: SecurityKind,
    pub violation: Violation,
    pub offending_path: String,
    pub evidence_digest: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct EscalationWitnessCertificate {
    pub kind: EscalationKind,
    pub witness_kind: WitnessKind,
    pub run_id: String,
    pub blueprint_digest_0x07: String,
    pub ambiguous_contract_or_uid: String,
    pub origin_wave_id: u32,
    pub origin_unit_uids: Vec<String>,
    pub competing_behaviors_jcs: String,
    pub minimal_repro_trace: String,
    pub preserved_wave_root_0x0e: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct MinimalExclusionPredicate {
    pub kind: MepKind,
    pub mep_id: String,
    pub unit_uid: String,
    pub normalized_ast_hash: String,
    pub dependency_hash: String,
    pub structural_wall: Option<String>,
    pub directive: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct ReusedUnit {
    pub name: String,
    pub source_digest_0x03: String,
    pub evidence_run_id: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct ExtensionRecord {
    pub lineage: ExtensionLineage,
    pub reused_units: Vec<ReusedUnit>,
    pub rebuilt_pinned_units: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BuildCertificate {
    pub kind: BuildKind,
    pub run_id: String,
    pub verdict: String,
    pub tcb_tier: TcbTier,
    pub blueprint_digest_0x07: String,
    pub oracle_digest_0x0b: String,
    pub frozen_core_root_0x19: String,
    pub toolchain_digest_0x18: String,
    pub audit_receipt_digest_0x14: String,
    pub final_wave_root_0x0e: String,
    pub sandbox_backend: String,
    pub network_isolation: String,
    pub kani_available: bool,
    pub mutation_backend: String,
    pub eff_mutation_score: Option<f64>,
    pub spr: Option<f64>,
    pub dual_witness_digests_0x13: Vec<String>,
    pub gate_results_jcs: String,
    pub assumptions_ledger_digest_0x06: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub extension: Option<ExtensionRecord>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ToolchainFaultKind {
    #[serde(rename = "TOOLCHAIN_ENV_FAULT")]
    ToolchainEnvFault,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum FaultSubclass {
    #[serde(rename = "MISSING_BINARY")]
    MissingBinary,
    #[serde(rename = "LINKER_SYSTEM_LIB")]
    LinkerSystemLib,
    #[serde(rename = "OFFLINE_CACHE_MISS")]
    OfflineCacheMiss,
    #[serde(rename = "SANDBOX_INIT_FAIL")]
    SandboxInitFail,
    #[serde(rename = "WALL_CLOCK_EXCEEDED")]
    WallClockExceeded,
    #[serde(rename = "SOLVER_TIMEOUT")]
    SolverTimeout,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum LocalBugKind {
    #[serde(rename = "LOCAL_UNIT_IMPL_BUG")]
    LocalUnitImplBug,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum FailingStage {
    #[serde(rename = "STAGE_1")]
    Stage1,
    #[serde(rename = "STAGE_3")]
    Stage3,
    #[serde(rename = "STAGE_4")]
    Stage4,
    #[serde(rename = "STAGE_5")]
    Stage5,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum BoundaryKind {
    #[serde(rename = "BOUNDARY_OR_ARCH_MISMATCH")]
    BoundaryOrArchMismatch,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum MismatchClass {
    #[serde(rename = "SCHEMA_INCLUSION_FAIL")]
    SchemaInclusionFail,
    #[serde(rename = "ABI_LAYOUT_DRIFT")]
    AbiLayoutDrift,
    #[serde(rename = "PYO3_TYPE_MISMATCH")]
    Pyo3TypeMismatch,
    #[serde(rename = "WIRE_ROUNDTRIP_DIVERGENCE")]
    WireRoundtripDivergence,
    #[serde(rename = "SENTINEL_REACHED_UNDECLARED_EDGE")]
    SentinelReachedUndeclaredEdge,
    #[serde(rename = "CROSS_MODULE_CONFLICT")]
    CrossModuleConflict,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ContradictionKind {
    #[serde(rename = "SPEC_CONTRADICTION_CERTIFIED")]
    SpecContradictionCertified,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ProverBackend {
    #[serde(rename = "Z3_MARCO_MUS")]
    Z3MarcoMus,
    #[serde(rename = "JSON_SCHEMA_REFUTATIONAL_NORM")]
    JsonSchemaRefutationalNorm,
    #[serde(rename = "SEMVER_INTERVAL_SOLVER")]
    SemverIntervalSolver,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum OracleKind {
    #[serde(rename = "ORACLE_INADEQUACY")]
    OracleInadequacy,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum InadequacyReason {
    #[serde(rename = "VACUOUS_PRECONDITION")]
    VacuousPrecondition,
    #[serde(rename = "TAUTOLOGICAL_POSTCONDITION")]
    TautologicalPostcondition,
    #[serde(rename = "LOW_EFF_MUTATION_SCORE")]
    LowEffMutationScore,
    #[serde(rename = "OUTPUT_MUTATION_SURVIVOR")]
    OutputMutationSurvivor,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum SecurityKind {
    #[serde(rename = "SECURITY_OR_TAMPER_HALT")]
    SecurityOrTamperHalt,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Violation {
    #[serde(rename = "LOCK_DIGEST_MISMATCH")]
    LockDigestMismatch,
    #[serde(rename = "ORACLE_INCOMPLETE_SKIP")]
    OracleIncompleteSkip,
    #[serde(rename = "VERBATIM_KERNEL_TAMPER")]
    VerbatimKernelTamper,
    #[serde(rename = "AST_PURITY_ESCAPE")]
    AstPurityEscape,
    #[serde(rename = "SECRET_LEAK")]
    SecretLeak,
    #[serde(rename = "HOST_OR_UNC_PATH_LEAK")]
    HostOrUncPathLeak,
    #[serde(rename = "FROZEN_CORE_DRIFT")]
    FrozenCoreDrift,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum EscalationKind {
    #[serde(rename = "AIRGAP_ESCALATION_WITNESS")]
    AirgapEscalationWitness,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum WitnessKind {
    #[serde(rename = "UNDERSPECIFIED_EDGE_CASE")]
    UnderspecifiedEdgeCase,
    #[serde(rename = "DEPENDENCY_INFEASIBLE")]
    DependencyInfeasible,
    #[serde(rename = "CONTRACT_CONFLICT")]
    ContractConflict,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum MepKind {
    #[serde(rename = "NEGATIVE_CONSTRAINT_ONLY")]
    NegativeConstraintOnly,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum BuildKind {
    #[serde(rename = "POLYFAX_BUILD_CERTIFICATE")]
    PolyfaxBuildCertificate,
}
