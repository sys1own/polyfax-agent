"""The Rust engine is the single canonicalization authority and mirrors every Python contract."""

import json
import math

import pytest
from pydantic import ValidationError

from polyfax_agent.schemas import blueprint as bp
from polyfax_agent.schemas import certificates as cert
from polyfax_agent.schemas import extension as ext
from polyfax_agent.schemas.design import UnitDesign
from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.storage import sealing
from polyfax_agent.storage.sealing import Tag

H = "a" * 64


def test_tag_registry_matches_and_is_collision_free():
    engine = sealing.engine_tags()
    assert len(engine) == len(Tag) == 40
    assert {(int(t), t.name) for t in Tag} == {(t, n) for t, n in engine}
    assert len({t for t, _ in engine}) == 40
    expected = [*range(0x01, 0x10), *range(0x10, 0x1D), *range(0x20, 0x28), *range(0x30, 0x34)]
    assert sorted(t for t, _ in engine) == expected


def test_keys_sort_by_utf16_code_units():
    text = sealing.canonical_jcs({"\ue000": 1, "\U00010000": 2})
    assert text.index("\U00010000") < text.index("\ue000")


@pytest.mark.parametrize("text", [
    '{"a":1,"a":2}', '{"a":{"b":1,"b":1}}', "[-0.0]", "[9007199254740992]", "[-9007199254740992]", "[NaN]",
    "[Infinity]", "[-Infinity]", "[1e400]", "{", '{"a":1} x',
])
def test_inadmissible_json_is_refused(text):
    with pytest.raises(IntegrityError):
        sealing.canonical_jcs_text(text)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_floats_never_reach_the_engine(value):
    with pytest.raises(ValueError):
        sealing.canonical_jcs([value])


def test_seals_are_domain_separated_blake3():
    blake3 = pytest.importorskip("blake3")
    payload = sealing.canonical_jcs({"b": [1, 2], "a": "é"}).encode()
    for tag in (Tag.POLYFAX_INIT_LOCK_BLUEPRINT, Tag.POLYFAX_LOCKED_ORACLE_PACK):
        assert sealing.seal_jcs(tag, {"a": "é", "b": [1, 2]}) == blake3.blake3(bytes([tag]) + payload).hexdigest()
    assert sealing.cbir_bridge(H) == blake3.blake3(b"\x0f" + bytes.fromhex(H)).hexdigest()
    with pytest.raises(IntegrityError):
        sealing.seal_jcs(0x77, {})


def _component() -> bp.SubComponentSpec:
    return bp.SubComponentSpec(
        uid="u_0123456789", module_path="rust/src/units/f.rs", symbol_name="f", language="rust",
        synthesis_lane="DETERMINISTIC_EMITTER", cbir_unit_kind="EMITTED", signature_canonical="f(A) -> B",
        cbir_interface_bridge_blake3=H,
        emitter_slot=bp.EmitterSlotSpec(emitter_kind="NUMERICAL_MATH_KERNEL", spec_payload_jcs="{}",
                                        emitter_version="1.0"),
        required_tcb_tier="TIER_1_FORMAL_CHECKED")


def _models():
    contract = bp.BoundaryContractSpec(
        contract_id="bc_a_b", transport="PYO3_BRIDGE", producer_uid="u_0123456789",
        consumer_uids=("u_9876543210",), wire_schema_format="JSON_SCHEMA_2020_12", wire_encoding="UTF8_JSON",
        schema_payload_jcs="{}", assumptions_pre=(), guarantees_post=(), error_mapping_jcs="[]")
    ledger = bp.AssumptionLedger(ledger_id="l", entries=(bp.AssumptionEntry(
        assumption_id="asm_00000001", category="ERROR_SEMANTICS", statement="errors are codes",
        default_value_jcs="null", provenance="USER_EXPLICIT", affected_uids=(), approved_by_human=True),))
    pack = bp.LockedOraclePack(
        oracle_pack_id="op", blueprint_ref_blake3=H, source_of_authority="HUMAN_SUPPLIED",
        declared_test_inventory={"f": 4}, unit_suite_blake3s={"f": H}, pbt_suite_blake3s={},
        host_only_hidden_suite_blake3=H)
    blueprint = bp.TaskBlueprint(
        blueprint_id="bp", mode="GREENFIELD", target_languages=("rust", "cpp20"), cbir_v2_ir_blake3=H,
        assumptions_ledger_blake3=H, boundary_ledger_blake3=H, locked_oracle_blake3=H,
        components=(_component(),), boundary_contracts=(contract,), human_approval_digest=H,
        dependency_constraints=(bp.DependencyConstraintSpec(ecosystem="cargo", package_name="serde",
                                                            version_constraint="^1"),),
        global_invariants=(bp.GlobalInvariantSpec(invariant_id="i", natural_language="n", scope_uids=()),))
    changed = bp.UnitChange(name="f", change_reasons=("TYPE_CHANGED", "SPEC_REFINED"))
    lineage = bp.ExtensionLineage(
        parent_run_id="run_v1", parent_certificate_digest_0x0c=H, parent_wave_root_0x0e=H,
        parent_manifest_digest_0x15=H, revision_number=2, pinned_unit_uids={"g": H}, modified_units=(changed,),
        added_units=("h",), removed_units=("i",), recheck_units=("g",))
    delta = ext.ExtensionDelta(
        title="t", summary="s", add_types={"B": {"x": "int"}}, modify_types={"A": {"x": "int?"}},
        add_units=(UnitDesign(name="h", language="rust", signature="h(A) -> B", spec="s", callees=("g",)),),
        remove_units=("i",), open_questions=("which?",))
    summary = ext.ExtensionSummary(
        parent_run_id="run_v1", parent_certificate_digest_0x0c=H, revision_number=2, pinned=("g",),
        modified=(changed,), added=(ext.AddedUnit(name="h", language="rust", lane="LLM_BLU_NARROW"),),
        changed_types=("A",), new_contracts=("h calls g",))
    record = cert.ExtensionRecord(
        lineage=lineage, reused_units=(cert.ReusedUnit(name="g", source_digest_0x03=H, evidence_run_id="run_v1"),),
        rebuilt_pinned_units=("f",))
    return [ledger, contract, _component(), pack, blueprint,
            cert.ToolchainFaultCertificate(fault_subclass="MISSING_BINARY", command_argv=("x",),
                                           stderr_excerpt="", remediation_hint="install x"),
            cert.LocalUnitImplBugCertificate(failing_stage="STAGE_4", attributed_uids=("u",),
                                             diagnostic_fingerprint_0x0d=H, compiler_or_test_slice="s"),
            cert.BoundaryArchMismatchCertificate(contract_id="c", mismatch_class="PYO3_TYPE_MISMATCH",
                                                 producer_uid="a", consumer_uid="b", witness_payload_jcs="{}"),
            cert.SpecContradictionMusCertificate(prover_backend="Z3_MARCO_MUS", mus_clause_ids=("a",),
                                                 proof_or_derivation_jcs="{}", blueprint_digest_0x07=H),
            cert.OracleInadequacyCertificate(reason="LOW_EFF_MUTATION_SCORE", measured_spr=1.0,
                                             measured_eff_ms=0.25, required_eff_ms=0.75,
                                             surviving_mutant_ids=("m1",)),
            cert.SecurityOrTamperCertificate(violation="HOST_OR_UNC_PATH_LEAK", offending_path="p",
                                             evidence_digest=H),
            cert.EscalationWitnessCertificate(
                witness_kind="UNDERSPECIFIED_EDGE_CASE", run_id="r", blueprint_digest_0x07=H,
                ambiguous_contract_or_uid="u", origin_wave_id=1, origin_unit_uids=("u",),
                competing_behaviors_jcs="[]", minimal_repro_trace="t", preserved_wave_root_0x0e=H),
            cert.MinimalExclusionPredicate(mep_id="m", unit_uid="u", normalized_ast_hash=H, dependency_hash=H,
                                           directive="d"),
            cert.BuildCertificate(
                run_id="r", verdict="BUILD_CERTIFIED", tcb_tier="TIER_2_EMPIRICAL_HARDENED",
                blueprint_digest_0x07=H, oracle_digest_0x0b=H, frozen_core_root_0x19=H, toolchain_digest_0x18=H,
                audit_receipt_digest_0x14=H, final_wave_root_0x0e=H, sandbox_backend="HOST_SCRUBBED_RLIMIT",
                network_isolation="netns", kani_available=False, mutation_backend="m", eff_mutation_score=None,
                spr=None, dual_witness_digests_0x13=(), gate_results_jcs="{}",
                assumptions_ledger_digest_0x06=H),
            lineage, delta, summary, record, blueprint.model_copy(update={"extension": lineage})]


@pytest.mark.parametrize("model", _models(), ids=lambda m: type(m).__name__)
def test_serde_mirror_round_trips_and_is_closed(model):
    name = type(model).__name__
    dumped = model.model_dump(mode="json")
    assert json.loads(sealing.serde_roundtrip(name, model)) == json.loads(sealing.canonical_jcs(dumped))
    with pytest.raises(IntegrityError):
        sealing.serde_roundtrip(name, {**dumped, "unexpected": 1})
    with pytest.raises(ValidationError):
        type(model)(**{**dumped, "unexpected": 1})
    with pytest.raises(ValidationError):
        model.__setattr__(next(iter(type(model).model_fields)), "mutated")


@pytest.mark.parametrize("name, field, bad", [
    ("SubComponentSpec", "required_tcb_tier", "TIER_1FORMAL_CHECKED"),
    ("SubComponentSpec", "language", "cpp_20"),
    ("BoundaryContractSpec", "transport", "PY_O3_BRIDGE"),
    ("SecurityOrTamperCertificate", "violation", "OTHER"),
    ("SpecContradictionMusCertificate", "prover_backend", "PUBGRUB"),
])
def test_both_sides_reject_unknown_variants(name, field, bad):
    model = next(m for m in _models() if type(m).__name__ == name)
    dumped = {**model.model_dump(mode="json"), field: bad}
    with pytest.raises(IntegrityError):
        sealing.serde_roundtrip(name, dumped)
    with pytest.raises(ValidationError):
        type(model)(**dumped)
