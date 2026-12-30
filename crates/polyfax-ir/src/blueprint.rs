//! Closed-world Serde mirror of `polyfax_agent/schemas/blueprint.py`.
//! Every enum variant carries an explicit rename so digit-containing names cannot drift.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TargetLang {
    #[serde(rename = "rust")]
    Rust,
    #[serde(rename = "python")]
    Python,
    #[serde(rename = "typescript")]
    Typescript,
    #[serde(rename = "javascript")]
    Javascript,
    #[serde(rename = "cpp20")]
    Cpp20,
    #[serde(rename = "go")]
    Go,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum BuildMode {
    #[serde(rename = "GREENFIELD")]
    Greenfield,
    #[serde(rename = "BROWNFIELD_PATCH")]
    BrownfieldPatch,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TcbTier {
    #[serde(rename = "TIER_1_FORMAL_CHECKED")]
    Tier1FormalChecked,
    #[serde(rename = "TIER_2_EMPIRICAL_HARDENED")]
    Tier2EmpiricalHardened,
    #[serde(rename = "TIER_3_INTEGRATION_BASIC")]
    Tier3IntegrationBasic,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum SynthesisLane {
    #[serde(rename = "VERBATIM_PINNED")]
    VerbatimPinned,
    #[serde(rename = "DETERMINISTIC_EMITTER")]
    DeterministicEmitter,
    #[serde(rename = "LLM_BLU_NARROW")]
    LlmBluNarrow,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TransportKind {
    #[serde(rename = "HTTP_OPENAPI")]
    HttpOpenapi,
    #[serde(rename = "GRPC_PROTO")]
    GrpcProto,
    #[serde(rename = "CLI_ARGV")]
    CliArgv,
    #[serde(rename = "C_ABI_FFI")]
    CAbiFfi,
    #[serde(rename = "PYO3_BRIDGE")]
    Pyo3Bridge,
    #[serde(rename = "WASM_WIT")]
    WasmWit,
    #[serde(rename = "JSON_SCHEMA_WIRE")]
    JsonSchemaWire,
    #[serde(rename = "SQLITE_SCHEMA")]
    SqliteSchema,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum OracleAuthority {
    #[serde(rename = "SPEC_DERIVED_PRE_IMPL")]
    SpecDerivedPreImpl,
    #[serde(rename = "BROWNFIELD_REGRESSION")]
    BrownfieldRegression,
    #[serde(rename = "DIFFERENTIAL_REFERENCE")]
    DifferentialReference,
    #[serde(rename = "HUMAN_SUPPLIED")]
    HumanSupplied,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ChangeReason {
    #[serde(rename = "SPEC_REFINED")]
    SpecRefined,
    #[serde(rename = "SIGNATURE_CHANGED")]
    SignatureChanged,
    #[serde(rename = "NEW_ERROR_CODE")]
    NewErrorCode,
    #[serde(rename = "CALLEE_ADDED")]
    CalleeAdded,
    #[serde(rename = "TYPE_CHANGED")]
    TypeChanged,
    #[serde(rename = "AFFECTED_DOWNSTREAM")]
    AffectedDownstream,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct UnitChange {
    pub name: String,
    pub change_reasons: Vec<ChangeReason>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct ExtensionLineage {
    pub schema_version: String,
    pub parent_run_id: String,
    pub parent_certificate_digest_0x0c: String,
    pub parent_wave_root_0x0e: String,
    pub parent_manifest_digest_0x15: String,
    pub revision_number: u32,
    pub pinned_unit_uids: BTreeMap<String, String>,
    pub modified_units: Vec<UnitChange>,
    pub added_units: Vec<String>,
    pub removed_units: Vec<String>,
    pub recheck_units: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct AssumptionEntry {
    pub assumption_id: String,
    pub category: String,
    pub statement: String,
    pub default_value_jcs: String,
    pub provenance: String,
    pub affected_uids: Vec<String>,
    pub approved_by_human: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct AssumptionLedger {
    pub schema_version: String,
    pub ledger_id: String,
    pub entries: Vec<AssumptionEntry>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct BoundaryContractSpec {
    pub contract_id: String,
    pub transport: TransportKind,
    pub producer_uid: String,
    pub consumer_uids: Vec<String>,
    pub wire_schema_format: String,
    pub wire_encoding: String,
    pub schema_payload_jcs: String,
    pub assumptions_pre: Vec<String>,
    pub guarantees_post: Vec<String>,
    pub error_mapping_jcs: String,
    pub boundary_sanitization_required: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct PurityPolicy {
    pub allow_fs_write: bool,
    pub allow_network: bool,
    pub allow_subprocess: bool,
    pub allow_unsafe_blocks: bool,
    pub allow_dynamic_eval: bool,
    pub allowed_imports: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct EmitterSlotSpec {
    pub emitter_kind: String,
    pub spec_payload_jcs: String,
    pub emitter_version: String,
    pub parity_reference_lang: Option<TargetLang>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct SubComponentSpec {
    pub uid: String,
    pub module_path: String,
    pub symbol_name: String,
    pub language: TargetLang,
    pub synthesis_lane: SynthesisLane,
    pub cbir_unit_kind: String,
    pub signature_canonical: String,
    pub cbir_interface_bridge_blake3: String,
    pub emitter_slot: Option<EmitterSlotSpec>,
    pub verbatim_source_blake3: Option<String>,
    pub preconditions: Vec<String>,
    pub postconditions: Vec<String>,
    pub invariants: Vec<String>,
    pub logic_prose: Option<String>,
    pub callees: Vec<String>,
    pub boundary_contract_refs: Vec<String>,
    pub purity_policy: PurityPolicy,
    pub required_tcb_tier: TcbTier,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MutationAdequacyPolicy {
    pub enabled: bool,
    pub min_eff_mutation_score: f64,
    pub min_security_eff_score: f64,
    pub require_spr_unity: bool,
    pub max_mutants_per_unit: u32,
    pub operator_classes: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LockedOraclePack {
    pub schema_version: String,
    pub oracle_pack_id: String,
    pub blueprint_ref_blake3: String,
    pub source_of_authority: OracleAuthority,
    pub declared_test_inventory: BTreeMap<String, u32>,
    pub unit_suite_blake3s: BTreeMap<String, String>,
    pub pbt_suite_blake3s: BTreeMap<String, String>,
    pub differential_oracle_specs_jcs: Vec<String>,
    pub boundary_probe_specs_jcs: Vec<String>,
    pub mutation_policy: MutationAdequacyPolicy,
    pub ipt_perturbation_seeds: Vec<u64>,
    pub host_only_hidden_suite_blake3: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct GlobalInvariantSpec {
    pub invariant_id: String,
    pub smt2_assertion: Option<String>,
    pub natural_language: String,
    pub scope_uids: Vec<String>,
    pub non_overreaction_required: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct DependencyConstraintSpec {
    pub ecosystem: String,
    pub package_name: String,
    pub version_constraint: String,
    pub offline_vendored_required: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct TaskBlueprint {
    pub schema_version: String,
    pub blueprint_id: String,
    pub mode: BuildMode,
    pub target_languages: Vec<TargetLang>,
    pub base_snapshot_blake3: Option<String>,
    pub cbir_v2_ir_blake3: String,
    pub assumptions_ledger_blake3: String,
    pub boundary_ledger_blake3: String,
    pub locked_oracle_blake3: String,
    pub components: Vec<SubComponentSpec>,
    pub boundary_contracts: Vec<BoundaryContractSpec>,
    pub global_invariants: Vec<GlobalInvariantSpec>,
    pub dependency_constraints: Vec<DependencyConstraintSpec>,
    pub requested_tcb_tier: TcbTier,
    pub human_approval_digest: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub extension: Option<ExtensionLineage>,
}
