"""Deterministic projection of a design into the workspace model, TaskBlueprint and its sealed ledgers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from polyfax_agent.emitters import logic
from polyfax_agent.emitters.model import Unit, Workspace, parse_signature
from polyfax_agent.emitters.router import route
from polyfax_agent.schemas.blueprint import (
    AssumptionEntry,
    AssumptionLedger,
    BoundaryContractSpec,
    DependencyConstraintSpec,
    EmitterSlotSpec,
    ExtensionLineage,
    GlobalInvariantSpec,
    LockedOraclePack,
    MutationAdequacyPolicy,
    PurityPolicy,
    SubComponentSpec,
    TaskBlueprint,
)
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.schemas.repeats import expand_text
from polyfax_agent.storage.sealing import Tag, canonical_jcs, cbir_bridge, seal_jcs

_EXT = {"rust": "rust/src/units/{}.rs", "python": "py/units/{}.py", "typescript": "ts/units/{}.ts",
        "javascript": "js/units/{}.js", "cpp20": "cpp/units/{}.cpp", "go": "go/unit_{}.go"}


def unit_uid(name: str, language: str, signature: str) -> str:
    return "u_" + seal_jcs(Tag.POLYFAX_SUBCOMPONENT_SPEC, [name, language, signature])[:10]


def lane_for(unit: UnitDesign) -> str:
    if unit.emitter_kind and unit.emitter_kind not in logic.IMPLEMENTED:
        raise PreflightError(f"UNSUPPORTED_LANGUAGE_EMITTER: {unit.emitter_kind}")
    return route(untouched=False, body=None, emitter_kind=unit.emitter_kind)


def workspace_from_design(design: BuildSpec) -> Workspace:
    """Greenfield workspace. Raises PreflightError on any dangling or malformed reference."""
    units: dict[str, Unit] = {}
    for unit in design.units:
        name, in_type, out_type, errors = parse_signature(unit.signature)
        if name != unit.name:
            raise PreflightError(f"signature name {name!r} does not match unit {unit.name!r}")
        if name in units:
            raise PreflightError(f"duplicate unit {name!r}")
        units[name] = Unit(
            unit_uid(name, unit.language, unit.signature), name, unit.language, in_type, out_type, errors,
            unit.callees, lane_for(unit), unit.emitter_kind,
            json.loads(unit.emitter_spec_jcs) if unit.emitter_spec_jcs else {}, unit.spec)
    workspace = Workspace({k: dict(v) for k, v in design.types.items()}, units)
    workspace.validate()
    for unit in units.values():
        if unit.lane == "DETERMINISTIC_EMITTER":
            logic.emit_body(workspace, unit)
    return workspace


def oracle_cases(design: BuildSpec) -> list[dict[str, Any]]:
    """The cases as they are sealed and executed: every repeat marker written out."""
    return [{"unit": c.unit, "case_id": c.case_id, "kind": c.kind, "input": expand_text(c.input_jcs),
             "expect": expand_text(c.expect_jcs)} for c in design.cases]


@dataclass(frozen=True)
class Locked:
    blueprint: TaskBlueprint
    oracle_pack: LockedOraclePack
    assumptions: AssumptionLedger
    blueprint_digest: str
    oracle_digest: str


def assumption_ledger(design: BuildSpec, uids: tuple[str, ...], approved: bool) -> AssumptionLedger:
    entries = tuple(
        AssumptionEntry(
            assumption_id="asm_" + seal_jcs(Tag.POLYFAX_ASSUMPTION_LEDGER, [a.category, a.statement])[:8],
            category=a.category, statement=a.statement[:512], default_value_jcs=a.value_jcs,
            provenance=a.provenance, affected_uids=uids, approved_by_human=approved)
        for a in design.assumptions)
    digest = seal_jcs(Tag.POLYFAX_ASSUMPTION_LEDGER, [e.statement for e in entries])
    return AssumptionLedger(ledger_id=f"ledger_{digest[:12]}", entries=entries)


def lock_design(design: BuildSpec, approval_digest: str, *, mode_tier: str = "TIER_2_EMPIRICAL_HARDENED",
                base_snapshot: str | None = None, cbir_ir_digest: str | None = None,
                hidden_suite: list[dict] | None = None, policy: MutationAdequacyPolicy | None = None,
                extension: ExtensionLineage | None = None) -> Locked:
    """Build INIT_LOCK (0x07) and the locked oracle pack (0x0B) from an approved design."""
    components: list[SubComponentSpec] = []
    contracts: list[BoundaryContractSpec] = []
    greenfield = design.mode == "GREENFIELD"
    workspace = workspace_from_design(design) if greenfield else None
    uids = {u.name: unit_uid(u.name, u.language, u.signature) for u in design.units}
    for unit in design.units:
        lane = lane_for(unit) if greenfield else "LLM_BLU_NARROW"
        signature_digest = seal_jcs(Tag.POLYFAX_SUBCOMPONENT_SPEC, unit.signature)
        slot = None
        if lane == "DETERMINISTIC_EMITTER":
            slot = EmitterSlotSpec(emitter_kind=unit.emitter_kind, spec_payload_jcs=unit.emitter_spec_jcs,
                                   emitter_version=logic.EMITTER_VERSION)
        refs = []
        for callee in unit.callees:
            contract_id = f"bc_{unit.name}_{callee}"[:48]
            refs.append(contract_id)
            if workspace is not None:
                target = workspace.units[callee]
                contracts.append(BoundaryContractSpec(
                    contract_id=contract_id,
                    transport="JSON_SCHEMA_WIRE" if target.language != unit.language else "CLI_ARGV",
                    producer_uid=uids[callee], consumer_uids=(uids[unit.name],),
                    wire_schema_format="JSON_SCHEMA_2020_12", wire_encoding="UTF8_JSON",
                    schema_payload_jcs=canonical_jcs(workspace.schema(target.out_type)),
                    assumptions_pre=(), guarantees_post=(),
                    error_mapping_jcs=canonical_jcs(list(target.errors))))
        components.append(SubComponentSpec(
            uid=uids[unit.name], module_path=unit.path or _EXT[unit.language].format(unit.name),
            symbol_name=unit.name, language=unit.language, synthesis_lane=lane,
            cbir_unit_kind="EMITTED" if lane == "DETERMINISTIC_EMITTER" else "BLU",
            signature_canonical=unit.signature,
            cbir_interface_bridge_blake3=cbir_bridge(signature_digest),
            emitter_slot=slot, preconditions=unit.preconditions, postconditions=unit.postconditions,
            invariants=unit.invariants, logic_prose=unit.spec, callees=unit.callees,
            boundary_contract_refs=tuple(refs), purity_policy=PurityPolicy()))
    cases = oracle_cases(design)
    by_unit: dict[str, list] = {}
    for case in cases:
        by_unit.setdefault(case["unit"], []).append(case)
    inventory = {name: len(found) for name, found in sorted(by_unit.items())}
    suites = {name: seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, found) for name, found in sorted(by_unit.items())}
    for test in design.test_files:
        inventory[test.path] = 1
        suites[test.path] = seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, test.content)
    design_digest = seal_jcs(Tag.POLYFAX_SYSTEM_TOPOLOGY_IR, design.model_dump(mode="json"))
    ledger = assumption_ledger(design, tuple(sorted(uids.values())), True)
    pack = LockedOraclePack(
        oracle_pack_id=f"op_{design_digest[:12]}", blueprint_ref_blake3=design_digest,
        source_of_authority="HUMAN_SUPPLIED" if any(c.authority == "HUMAN_SUPPLIED" for c in design.cases)
        or design.test_files else "SPEC_DERIVED_PRE_IMPL",
        declared_test_inventory=inventory, unit_suite_blake3s=suites, pbt_suite_blake3s={},
        mutation_policy=policy or MutationAdequacyPolicy(),
        host_only_hidden_suite_blake3=seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, hidden_suite or []))
    oracle_digest = seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, pack.model_dump(mode="json"))
    blueprint = TaskBlueprint(
        blueprint_id=f"bp_{design_digest[:12]}", mode=design.mode,
        target_languages=tuple(sorted({u.language for u in design.units})),
        base_snapshot_blake3=base_snapshot, cbir_v2_ir_blake3=cbir_ir_digest or design_digest,
        assumptions_ledger_blake3=seal_jcs(Tag.POLYFAX_ASSUMPTION_LEDGER, ledger.model_dump(mode="json")),
        boundary_ledger_blake3=seal_jcs(Tag.POLYFAX_BOUNDARY_CONTRACT_LEDGER,
                                        [c.model_dump(mode="json") for c in contracts]),
        locked_oracle_blake3=oracle_digest, components=tuple(components), boundary_contracts=tuple(contracts),
        global_invariants=tuple(
            GlobalInvariantSpec(invariant_id=c.id, natural_language=c.statement or c.id, scope_uids=())
            for c in design.constraints),
        dependency_constraints=tuple(
            DependencyConstraintSpec(ecosystem=d.ecosystem, package_name=d.package,
                                     version_constraint=d.constraint) for d in design.dependencies),
        requested_tcb_tier=mode_tier, human_approval_digest=approval_digest, extension=extension)
    return Locked(blueprint, pack, ledger, seal_jcs(Tag.POLYFAX_INIT_LOCK_BLUEPRINT,
                                                    blueprint.model_dump(mode="json")), oracle_digest)
