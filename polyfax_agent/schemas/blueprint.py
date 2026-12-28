"""Frozen Layer 0 contracts for `polyfax.blueprint.v1` (mirrored by crates/polyfax-ir/src/blueprint.rs)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TargetLang = Literal["rust", "python", "typescript", "javascript", "cpp20", "go"]
BuildMode = Literal["GREENFIELD", "BROWNFIELD_PATCH"]
TcbTier = Literal["TIER_1_FORMAL_CHECKED", "TIER_2_EMPIRICAL_HARDENED", "TIER_3_INTEGRATION_BASIC"]
SynthesisLane = Literal["VERBATIM_PINNED", "DETERMINISTIC_EMITTER", "LLM_BLU_NARROW"]
TransportKind = Literal[
    "HTTP_OPENAPI", "GRPC_PROTO", "CLI_ARGV", "C_ABI_FFI",
    "PYO3_BRIDGE", "WASM_WIT", "JSON_SCHEMA_WIRE", "SQLITE_SCHEMA",
]
WireSchemaFormat = Literal[
    "JSON_SCHEMA_2020_12", "OPENAPI_3_1", "PROTO3", "WIT_0_2",
    "C_HEADER_ABI", "PYO3_STUB", "SQLITE_DDL", "CLI_GRAMMAR_V1",
]
WireEncoding = Literal[
    "UTF8_JSON", "PROTOBUF_VARINT", "C_STRUCT_REPR_C", "WASM_CANONICAL_ABI", "SQLITE_STRICT", "ARGV_STDIO",
]
OracleAuthority = Literal[
    "SPEC_DERIVED_PRE_IMPL", "BROWNFIELD_REGRESSION", "DIFFERENTIAL_REFERENCE", "HUMAN_SUPPLIED",
]
EmitterKind = Literal[
    "DATA_SCHEMA_CODEC", "CLI_ARG_PARSER", "FSM_TRANSITION_TABLE", "NUMERICAL_MATH_KERNEL",
    "FFI_PYO3_CBINDGEN_GLUE", "WIT_COMPONENT_BINDING", "API_ROUTER_STUB", "SQLITE_MIGRATION_DAO",
]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AssumptionEntry(Frozen):
    assumption_id: str = Field(pattern=r"^asm_[0-9a-f]{8}$")
    category: Literal[
        "ERROR_SEMANTICS", "CONCURRENCY", "SCHEMA_VERSION", "PERFORMANCE_BOUND",
        "TOOLCHAIN_PIN", "ENV_CONTRACT", "SECURITY_POSTURE",
    ]
    statement: str = Field(min_length=4, max_length=512)
    default_value_jcs: str
    provenance: Literal["USER_EXPLICIT", "PLANNER_INFERRED_APPROVED", "REPO_EXTRACTED"]
    affected_uids: tuple[str, ...]
    approved_by_human: bool


class AssumptionLedger(Frozen):
    """Sealed under tag 0x06."""

    schema_version: Literal["polyfax.assumptions.v1"] = "polyfax.assumptions.v1"
    ledger_id: str
    entries: tuple[AssumptionEntry, ...]


class BoundaryContractSpec(Frozen):
    """Assume-guarantee contract at a module or language seam (ledger sealed under 0x0A)."""

    contract_id: str = Field(pattern=r"^bc_[a-z0-9_]{3,48}$")
    transport: TransportKind
    producer_uid: str = Field(pattern=r"^u_[0-9a-f]{10}$")
    consumer_uids: tuple[str, ...] = Field(min_length=1)
    wire_schema_format: WireSchemaFormat
    wire_encoding: WireEncoding
    schema_payload_jcs: str
    assumptions_pre: tuple[str, ...]
    guarantees_post: tuple[str, ...]
    error_mapping_jcs: str
    boundary_sanitization_required: bool = True


class EmitterSlotSpec(Frozen):
    emitter_kind: EmitterKind
    spec_payload_jcs: str
    emitter_version: str
    parity_reference_lang: TargetLang | None = None


class PurityPolicy(Frozen):
    allow_fs_write: bool = False
    allow_network: bool = False
    allow_subprocess: bool = False
    allow_unsafe_blocks: bool = False
    allow_dynamic_eval: bool = False
    allowed_imports: tuple[str, ...] = ()


class SubComponentSpec(Frozen):
    """One unit of the build (sealed under 0x08)."""

    uid: str = Field(pattern=r"^u_[0-9a-f]{10}$")
    module_path: str
    symbol_name: str
    language: TargetLang
    synthesis_lane: SynthesisLane
    cbir_unit_kind: Literal["BLU", "VERBATIM", "EMITTED"]
    signature_canonical: str
    cbir_interface_bridge_blake3: str
    emitter_slot: EmitterSlotSpec | None = None
    verbatim_source_blake3: str | None = None
    preconditions: tuple[str, ...] = ()
    postconditions: tuple[str, ...] = ()
    invariants: tuple[str, ...] = ()
    logic_prose: str | None = None
    callees: tuple[str, ...] = ()
    boundary_contract_refs: tuple[str, ...] = ()
    purity_policy: PurityPolicy = PurityPolicy()
    required_tcb_tier: TcbTier = "TIER_2_EMPIRICAL_HARDENED"


class MutationAdequacyPolicy(Frozen):
    enabled: bool = True
    min_eff_mutation_score: float = Field(default=0.75, ge=0.0, le=1.0)
    min_security_eff_score: float = Field(default=0.85, ge=0.0, le=1.0)
    require_spr_unity: bool = True
    max_mutants_per_unit: int = Field(default=64, ge=1, le=512)
    operator_classes: tuple[str, ...] = (
        "BOUNDARY_RELATIONAL", "ARITHMETIC_SIGN", "BOOLEAN_NEGATION",
        "RETURN_VALUE", "ERROR_PATH_BYPASS", "CONTRACT_GUARD_DROP",
    )


class LockedOraclePack(Frozen):
    """Pre-implementation locked oracle bundle (sealed under 0x0B)."""

    schema_version: Literal["polyfax.oracle_pack.v1"] = "polyfax.oracle_pack.v1"
    oracle_pack_id: str
    blueprint_ref_blake3: str
    source_of_authority: OracleAuthority
    declared_test_inventory: dict[str, int]
    unit_suite_blake3s: dict[str, str]
    pbt_suite_blake3s: dict[str, str]
    differential_oracle_specs_jcs: tuple[str, ...] = ()
    boundary_probe_specs_jcs: tuple[str, ...] = ()
    mutation_policy: MutationAdequacyPolicy = MutationAdequacyPolicy()
    ipt_perturbation_seeds: tuple[int, ...] = (101, 211, 307, 401)
    host_only_hidden_suite_blake3: str


class GlobalInvariantSpec(Frozen):
    invariant_id: str
    smt2_assertion: str | None = None
    natural_language: str
    scope_uids: tuple[str, ...]
    non_overreaction_required: bool = False


class DependencyConstraintSpec(Frozen):
    ecosystem: Literal["cargo", "pypi", "npm", "go", "cmake_vcpkg", "system_abi"]
    package_name: str
    version_constraint: str
    offline_vendored_required: bool = True


class TaskBlueprint(Frozen):
    """The Plane 1 -> Plane 2 contract locked as INIT_LOCK under tag 0x07."""

    schema_version: Literal["polyfax.blueprint.v1"] = "polyfax.blueprint.v1"
    blueprint_id: str
    mode: BuildMode
    # Empty only in a blueprint that records a certified contradiction; the audit rejects it otherwise.
    target_languages: tuple[TargetLang, ...]
    base_snapshot_blake3: str | None = None
    cbir_v2_ir_blake3: str
    assumptions_ledger_blake3: str
    boundary_ledger_blake3: str
    locked_oracle_blake3: str
    components: tuple[SubComponentSpec, ...]
    boundary_contracts: tuple[BoundaryContractSpec, ...] = ()
    global_invariants: tuple[GlobalInvariantSpec, ...] = ()
    dependency_constraints: tuple[DependencyConstraintSpec, ...] = ()
    requested_tcb_tier: TcbTier = "TIER_2_EMPIRICAL_HARDENED"
    human_approval_digest: str
