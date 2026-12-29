"""Offline regressions for wire-range S2/S3 realizability, Stage-5 diagnostics/escalation, pre-case validation,
disputed-case propagation, and multi-language wire boundaries (Rust, Python, C++20, Go, TypeScript, JavaScript).
"""

from __future__ import annotations

import json
import shutil

import pytest
from support import ScriptedTransport, body, case, run_build
from test_card_trust import QUOTA, Reviewer, _approve, _flags, quota_truth, refused_where_the_spec_grants
from test_planner_airgap import service

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.consistency.satisfiability import no_output_inputs, wire_overflow_witnesses
from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler, contract_text
from polyfax_agent.control.protocol import POLYFAX_IMMUTABLE_COMPILER_PROTOCOL
from polyfax_agent.control.run_model import RunConfig
from polyfax_agent.docs_writer.dossier import render_dossier
from polyfax_agent.emitters.model import WIRE_INT_MAX, WIRE_INT_MIN, Unit, violations
from polyfax_agent.emitters.router import render_unit, workspace_files
from polyfax_agent.overlay.wave_harness import refutation
from polyfax_agent.overlay.workspace import Runner, UnitCode, materialize
from polyfax_agent.planner.card_checks import DISPUTED
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.control_contracts import DualFalsifierWitness
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.storage.sealing import canonical_jcs

LANGUAGES = ("python", "rust", "cpp20", "go", "typescript", "javascript")
TOOLS = ("cargo", "python3", "g++", "go", "node")
needs_all_langs = pytest.mark.skipif(not all(shutil.which(t) for t in TOOLS), reason=f"needs {', '.join(TOOLS)}")
needs_rust = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo, python3")


# ---- 1. S2/S3 wire-range overflow detection (scalar & bounded list aggregates) --------------------------------


def _tx_types() -> dict[str, dict[str, str]]:
    return {
        "Tx": {"amount_cents": "int", "date": "string", "description": "string"},
        "SummaryIn": {"errors": "[string]", "transactions": "[Tx]"},
        "SummaryOut": {"count": "int", "total_cents": "int"},
    }


def _tx_design(*, signature: str = "summarize_transactions(SummaryIn) -> SummaryOut",
               spec: str = "Return count and total_cents of transactions.",
               preconditions: tuple[str, ...] = (),
               postconditions: tuple[str, ...] = (
                   "output.total_cents == sum(t.amount_cents for t in input.transactions)",
               )) -> BuildSpec:
    unit = UnitDesign(
        name="summarize_transactions", language="rust", signature=signature,
        spec=spec, preconditions=preconditions, postconditions=postconditions,
    )
    return BuildSpec(title="ledger", types=_tx_types(), units=(unit,))


def test_wire_overflow_catches_unbounded_scalar_sum_and_product():
    types = {"Pair": {"a": "int", "b": "int"}, "Total": {"value": "int"}}

    # Unbounded scalar addition: exceeds 2^53 - 1 on allowed wire inputs.
    sum_witnesses = wire_overflow_witnesses(types, "Pair", "Total", (), ("output.value == input.a + input.b",))
    assert sum_witnesses and all(abs(w["a"] + w["b"]) > WIRE_INT_MAX for w in sum_witnesses)

    # Unbounded scalar multiplication: exceeds 2^53 - 1 on allowed wire inputs.
    mul_witnesses = wire_overflow_witnesses(types, "Pair", "Total", (), ("output.value == input.a * input.b",))
    assert mul_witnesses and all(abs(w["a"] * w["b"]) > WIRE_INT_MAX for w in mul_witnesses)

    # Bounded inputs keep outputs safely inside wire range.
    bounded = ("input.a >= -1000000", "input.a <= 1000000", "input.b >= -1000000", "input.b <= 1000000")
    assert wire_overflow_witnesses(types, "Pair", "Total", bounded, ("output.value == input.a + input.b",)) == []
    assert wire_overflow_witnesses(types, "Pair", "Total", bounded, ("output.value == input.a * input.b",)) == []


def test_wire_overflow_catches_unbounded_list_aggregate_in_pre_lock_audit():
    # Unconditional ok (no declared errors) -> rejected pre-lock with WIRE_RANGE_OVERFLOW_UNHANDLED.
    unhandled = audit(_tx_design(), coverage=False)
    assert any(f.code == "WIRE_RANGE_OVERFLOW_UNHANDLED" and "summarize_transactions" in f.message
               for f in unhandled.findings), unhandled.findings

    # Unrelated declared error (e.g. only for input.errors != []) with no overflow rule -> still rejected pre-lock!
    unrelated_err = audit(_tx_design(
        signature="summarize_transactions(SummaryIn) -> SummaryOut ! E_VALIDATION",
        spec="Reject with E_VALIDATION if errors is non-empty; otherwise return count and total_cents.",
    ), coverage=False)
    assert any(f.code == "WIRE_RANGE_OVERFLOW_UNHANDLED" for f in unrelated_err.findings), unrelated_err.findings

    # Bounded inputs -> accepted (no WIRE_RANGE_OVERFLOW_UNHANDLED).
    bounded = audit(_tx_design(
        preconditions=("len(input.transactions) <= 1000",
                       "all(abs(t.amount_cents) <= 1000000000 for t in input.transactions)"),
    ), coverage=False)
    assert not any(f.code == "WIRE_RANGE_OVERFLOW_UNHANDLED" for f in bounded.findings), bounded.findings

    # Explicit overflow error code -> accepted (no WIRE_RANGE_OVERFLOW_UNHANDLED).
    explicit_err = audit(_tx_design(
        signature="summarize_transactions(SummaryIn) -> SummaryOut ! E_VALIDATION|E_OVERFLOW",
        spec="Reject with E_VALIDATION if errors is non-empty; return E_OVERFLOW if total_cents "
             "exceeds ±9007199254740991.",
    ), coverage=False)
    assert not any(f.code == "WIRE_RANGE_OVERFLOW_UNHANDLED" for f in explicit_err.findings), explicit_err.findings

    # no_output_inputs also reports the concrete 2-element witness.
    witnesses, complete = no_output_inputs(
        _tx_types(), "SummaryIn", "SummaryOut", (),
        ("output.total_cents == sum(t.amount_cents for t in input.transactions)",))
    assert witnesses and not complete
    assert abs(sum(t["amount_cents"] for t in witnesses[0]["transactions"])) > WIRE_INT_MAX


# ---- 2. Enriched SCHEMA_VIOLATION diagnostics & compiler protocol ---------------------------------------------


def test_schema_violation_refutation_injects_wire_bounds_and_native_width_warnings():
    unit = Unit("u_sum", "summarize", "rust", "SummaryIn", "SummaryOut", errors=("E_VALIDATION", "E_OVERFLOW"))
    int_witness = DualFalsifierWitness(
        unit_uid="u_sum", source="LLM_DUAL_CRITIC",
        input_jcs='{"transactions":[{"amount_cents":9007199254740991},{"amount_cents":9007199254740991}]}',
        observed_jcs='{"schema_violation":"int out of wire range at SummaryOut.total_cents: 18014398509481982"}',
        violated_id="SCHEMA_VIOLATION",
    )
    msg = refutation(int_witness, (), unit=unit)
    for token in ("-9007199254740991", "9007199254740991", "WIRE_INT_MIN", "WIRE_INT_MAX",
                  "i64::checked_add", "E_VALIDATION, E_OVERFLOW"):
        assert token in msg, (token, msg)

    float_witness = DualFalsifierWitness(
        unit_uid="u_ratio", source="LLM_DUAL_CRITIC",
        input_jcs='{"num":1e308,"den":1e-308}',
        observed_jcs='{"schema_violation":"non-finite float at RatioOut.value: inf"}',
        violated_id="SCHEMA_VIOLATION",
    )
    fmsg = refutation(float_witness, (), unit=Unit("u_ratio", "ratio", "python", "In", "Out", errors=("E_RANGE",)))
    assert "finite" in fmsg and "NaN" in fmsg and "E_RANGE" in fmsg

    # Compiler protocol documents exact wire bounds, native-width traps, and WIRE_INT constants.
    for token in ("9007199254740991", "WIRE_INT_MIN", "WIRE_INT_MAX", "i64::checked_add",
                  "std::int64_t", "int64", "NaN"):
        assert token in POLYFAX_IMMUTABLE_COMPILER_PROTOCOL, token


# ---- 3. Pre-case validation (DANGLING_SYMBOL_REF, WIRE_RANGE_OVERFLOW_UNHANDLED, NO_REJECTION_SCENARIO) ------


def test_pre_case_contract_validation_prevents_wasted_plan_cases(tmp_path):
    types = {"In": {"a": "int", "b": "int"}, "Out": {"total": "int"}}
    dangling = {
        "title": "sum", "types": types,
        "units": [{"name": "add_pair", "language": "rust", "signature": "add_pair(MissingType) -> Out ! E_OVERFLOW",
                   "spec": "Return a + b or E_OVERFLOW."}],
    }
    overflow_unhandled = {
        "title": "sum", "types": types,
        "units": [{"name": "add_pair", "language": "rust", "signature": "add_pair(In) -> Out",
                   "spec": "Return a + b.", "preconditions": [],
                   "postconditions": ["output.total == input.a + input.b"]}],
    }
    clean = {
        "title": "sum", "types": types,
        "units": [{"name": "add_pair", "language": "rust", "signature": "add_pair(In) -> Out ! E_OVERFLOW",
                   "spec": "Return a + b; return E_OVERFLOW if the sum is outside "
                           "[-9007199254740991, 9007199254740991].",
                   "preconditions": [], "postconditions": ["output.total == input.a + input.b"]}],
    }
    cases = {"cases": [
        {"unit": "add_pair", "kind": "ok", "input": {"a": 0, "b": 0}, "expect": {"ok": {"total": 0}}},
        {"unit": "add_pair", "kind": "ok", "input": {"a": 1, "b": 2}, "expect": {"ok": {"total": 3}}},
        {"unit": "add_pair", "kind": "ok", "input": {"a": -5, "b": 10}, "expect": {"ok": {"total": 5}}},
        {"unit": "add_pair", "kind": "nok", "input": {"a": WIRE_INT_MAX, "b": 1}, "expect": {"err": "E_OVERFLOW"}},
        {"unit": "add_pair", "kind": "nok", "input": {"a": WIRE_INT_MIN, "b": -1}, "expect": {"err": "E_OVERFLOW"}},
    ]}

    def truth(unit, value):
        total = value["a"] + value["b"]
        if abs(total) > WIRE_INT_MAX:
            return {"kind": "nok", "expect": {"err": "E_OVERFLOW"}}
        return {"kind": "ok", "expect": {"ok": {"total": total}}}

    transport = Reviewer(truth, planner={"CONTRACT": [dangling, overflow_unhandled, clean], "CASES": [cases]})
    card = service(tmp_path, transport).draft("Add two integers safely.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    modes = [m for m, _ in transport.seen]
    # Both DANGLING_SYMBOL_REF and WIRE_RANGE_OVERFLOW_UNHANDLED were repaired BEFORE a single CASES call ran!
    assert modes == ["CONTRACT", "CONTRACT", "CONTRACT", "CASES", "REVIEW"], modes
    assert "DANGLING_SYMBOL_REF" in transport.payloads[1]["messages"][1]["content"]
    assert "WIRE_RANGE_OVERFLOW_UNHANDLED" in transport.payloads[2]["messages"][1]["content"]


# ---- 4. Disputed-case resolution propagation to Builder Block A -----------------------------------------------


def test_approved_disputed_case_resolutions_flow_into_builder_context(tmp_path):
    # Path A: accepted via accepted_flag_ids
    transport = Reviewer(quota_truth, planner=refused_where_the_spec_grants())
    planner = service(tmp_path / "a", transport)
    card = planner.draft(QUOTA)
    [flag] = _flags(card, DISPUTED)
    accepted_approval = _approve(planner, card, [flag["id"]])
    assert len(accepted_approval.approved_resolutions) == 1
    res = accepted_approval.approved_resolutions[0]
    assert res["unit"] == "check_quota" and '"used":8' in res["input"]
    uids = {u.name: f"u_{u.name}" for u in accepted_approval.design.units}
    block_a = SoftwareEpochContextCompiler(
        accepted_approval.design, uids, approved_resolutions=accepted_approval.approved_resolutions).block_a
    assert "approved_disputed_resolutions" in block_a and res["expect"] in block_a

    # Path B: resolved via correct_case()
    transport_b = Reviewer(quota_truth, planner=refused_where_the_spec_grants())
    planner_b = service(tmp_path / "b", transport_b)
    card_b = planner_b.draft(QUOTA)
    [flag_b] = _flags(card_b, DISPUTED)
    fixed = planner_b.correct_case(card_b.plan_session_id, flag_b["case_id"], expect=json.loads(flag_b["other_expect"]))
    corrected_approval = _approve(planner_b, fixed)
    assert len(corrected_approval.approved_resolutions) == 1
    assert json.loads(corrected_approval.approved_resolutions[0]["expect"]) == {"ok": {"allowed": True, "remaining": 0}}
    text = contract_text(corrected_approval.design, uids, corrected_approval.approved_resolutions)
    assert "approved_disputed_resolutions" in text


# ---- 5. Stage-5 escalation handoff & per-attempt failure diagnostics ------------------------------------------


def _sum_design(*, with_overflow_err: bool = True) -> BuildSpec:
    sig = "add_pair(Pair) -> Total ! E_OVERFLOW" if with_overflow_err else "add_pair(Pair) -> Total"
    spec = (
        "Return total = a + b. Return E_OVERFLOW if a + b is outside [-9007199254740991, 9007199254740991]."
        if with_overflow_err else "Return total = a + b."
    )
    unit = UnitDesign(
        name="add_pair", language="rust", signature=sig, spec=spec,
        postconditions=("output.total == input.a + input.b",),
    )
    cases = [
        case("add_pair", 1, "ok", {"a": 0, "b": 0}, {"ok": {"total": 0}}),
        case("add_pair", 2, "ok", {"a": 1, "b": 2}, {"ok": {"total": 3}}),
        case("add_pair", 3, "ok", {"a": -5, "b": 8}, {"ok": {"total": 3}}),
        case("add_pair", 4, "ok", {"a": 10, "b": -4}, {"ok": {"total": 6}}),
    ]
    if with_overflow_err:
        cases += [
            case("add_pair", 5, "nok", {"a": 2000000000, "b": 0}, {"ok": {"total": 2000000000}}),
            case("add_pair", 6, "nok", {"a": -2000000000, "b": 0}, {"ok": {"total": -2000000000}}),
        ]
    else:
        cases += [
            case("add_pair", 5, "nok", {"a": 0, "b": -1}, {"ok": {"total": -1}}),
            case("add_pair", 6, "nok", {"a": -1, "b": -2}, {"ok": {"total": -3}}),
        ]
    return BuildSpec(
        title="add_pair",
        types={"Pair": {"a": "int", "b": "int"}, "Total": {"total": "int"}},
        units=(unit,),
        cases=tuple(cases),
    )


RUST_NAIVE_SUM = """let total = input.a.checked_add(input.b).ok_or("E_OVERFLOW")?;
Ok(Total { total })"""



def naive_again(number: int) -> str:
    """The same wrong behaviour in different code: a repeat of the very same body is refused unrun."""
    return f"""let extra = {number} - {number};
let total = input.a.checked_add(input.b + extra).ok_or("E_OVERFLOW")?;
Ok(Total {{ total }})"""


RUST_SAFE_SUM = """let sum = (input.a as i128) + (input.b as i128);
if sum < (WIRE_INT_MIN as i128) || sum > (WIRE_INT_MAX as i128) {
    return Err("E_OVERFLOW");
}
Ok(Total { total: sum as i64 })"""

ESCALATION_REPLY = {
    "uid": "u_add",
    "escalation": {
        "witness_kind": "CONTRACT_CONFLICT",
        "ambiguous": "overflow handling",
        "competing_behaviors": ["err", "clamp"],
        "minimal_repro_trace": "a=9007199254740991,b=9007199254740991",
    },
}


@needs_rust
def test_stage5_escalation_retries_empty_translator_reply_and_certifies(tmp_path):
    """Attempt 1 & 2 fail Stage-5 SCHEMA_VIOLATION; attempt 3 escalates to role1_architect -> role2_translator,
    which first emits a rejected escalation JSON (no body_code) and then valid wire-safe code on the bounded retry."""
    design = _sum_design(with_overflow_err=True)
    # Initial wave compile uses naive i64::checked_add (passes all small cases, fails critic's 2^53-1 + 2^53-1).
    # Stage-5 repair: attempt 1 naive -> fails, attempt 2 naive -> fails,
    # attempt 3: architect -> translator returns ESCALATION_REPLY, then bounded retry returns RUST_SAFE_SUM!
    transport = ScriptedTransport(
        compile={"add_pair": [body(RUST_NAIVE_SUM), body(naive_again(1)), body(naive_again(2)),
                              ESCALATION_REPLY, body(RUST_SAFE_SUM)]},
        falsify={"add_pair": {"inputs": [{"a": WIRE_INT_MAX, "b": WIRE_INT_MAX}]}},
        analyse={"add_pair": {"diagnosis": "i64::checked_add allows 2^54-2 which exceeds WIRE_INT_MAX.",
                              "approach": "1. Sum in i128. 2. Check against WIRE_INT_MIN..=WIRE_INT_MAX."}},
    )
    result = run_build(tmp_path, design, transport, config=RunConfig(max_mutants=6, fuzz_seeds=(101,)))
    assert (int(result.exit_code), result.certificate_tag) == (0, 0x0C), result.message
    repairs = [e for e in result.events if e["type"] == "repair_attempt"]
    assert len(repairs) == 3
    assert [r["role"] for r in repairs] == ["role3_compiler", "role3_compiler", "role2_translator"]
    assert repairs[0]["category"] == "schema_violation"
    assert repairs[2]["ok"] is True and repairs[2]["category"] == "ok"
    # Verify role1_architect actually received the enriched wire bounds and prior attempt summary.
    analyse_prompts = [p["messages"][1]["content"] for p in transport.payloads
                       if p["messages"][1]["content"].startswith("ANALYSE")]
    assert len(analyse_prompts) == 1
    assert "WIRE_INT_MAX" in analyse_prompts[0] and "PRIOR ATTEMPTS" in analyse_prompts[0]


@needs_rust
def test_stage5_repeated_schema_violation_attributes_0x22_and_logs_per_attempt_diagnostics(tmp_path):
    """When all 3 Stage-5 repair attempts still hit SCHEMA_VIOLATION, emit 0x22 WIRE_ROUNDTRIP_DIVERGENCE
    with per-attempt failure breakdown rather than blindly blaming LOCAL_UNIT_IMPL_BUG (0x21)."""
    design = _sum_design(with_overflow_err=True)
    transport = ScriptedTransport(
        compile={"add_pair": [body(RUST_NAIVE_SUM), body(naive_again(1)), body(naive_again(2)), body(naive_again(3))]},
        falsify={"add_pair": {"inputs": [{"a": WIRE_INT_MAX, "b": WIRE_INT_MAX}]}},
        analyse={"add_pair": {"diagnosis": "still naive", "approach": "keep trying"}},
    )
    result = run_build(tmp_path, design, transport, config=RunConfig(max_mutants=6, fuzz_seeds=(101,)))
    assert int(result.exit_code) == 1
    assert result.certificate_tag == 0x22, result.certificates
    assert result.certificates[0]["mismatch_class"] == "WIRE_ROUNDTRIP_DIVERGENCE"
    assert "attempt 1 (role3_compiler): schema_violation" in result.message
    assert "attempt 3 (role2_translator): schema_violation" in result.message
    repairs = [e for e in result.events if e["type"] == "repair_attempt"]
    assert len(repairs) == 3 and all(not r["ok"] for r in repairs)

    # Confirm BUILD_DOSSIER.md renders the Stage-5 repair attempts table.
    from polyfax_agent.storage.state_db import StateDB
    run_dir = tmp_path / result.run_id
    dossier = render_dossier(run_dir, result, StateDB(tmp_path / "state.sqlite"))
    assert "## Stage-5 repair attempts" in dossier and "role2_translator" in dossier


# ---- 6. Multi-language wire-range & finite-float boundary checks (all 6 languages) ----------------------------


@needs_all_langs
def test_all_six_languages_enforce_wire_int_and_finite_float_boundaries(tmp_path):
    types = {
        "IntIn": {"a": "int", "b": "int"},
        "IntOut": {"total": "int"},
        "FltIn": {"a": "float", "b": "float"},
        "FltOut": {"y": "float"},
    }
    int_bodies = {
        "python": (
            "assert WIRE_INT_MAX == 9007199254740991 and WIRE_INT_MIN == -9007199254740991\n"
            "return IntOut(total=input.a + input.b)"
        ),
        "rust": "let _ = (WIRE_INT_MIN, WIRE_INT_MAX);\nOk(IntOut { total: input.a + input.b })",
        "cpp20": "(void)WIRE_INT_MIN; (void)WIRE_INT_MAX;\nIntOut out; out.total = input.a + input.b; return out;",
        "go": "_ = WIRE_INT_MIN; _ = WIRE_INT_MAX\nreturn IntOut{Total: input.A + input.B}, nil",
        "typescript": "void WIRE_INT_MIN; void WIRE_INT_MAX;\nreturn { total: input.a + input.b };",
        "javascript": "void WIRE_INT_MIN; void WIRE_INT_MAX;\nreturn { total: input.a + input.b };",
    }
    flt_bodies = {
        "python": "return FltOut(y=input.a / input.b if input.b != 0 else float('nan'))",
        "rust": "Ok(FltOut { y: input.a / input.b })",
        "cpp20": "FltOut out; out.y = input.a / input.b; return out;",
        "go": "return FltOut{Y: input.A / input.B}, nil",
        "typescript": "return { y: input.a / input.b };",
        "javascript": "return { y: input.a / input.b };",
    }
    units = []
    codes = {}
    for lang in LANGUAGES:
        units.append(UnitDesign(name=f"add_{lang}", language=lang, signature=f"add_{lang}(IntIn) -> IntOut"))
        units.append(UnitDesign(name=f"div_{lang}", language=lang, signature=f"div_{lang}(FltIn) -> FltOut"))
        codes[f"add_{lang}"] = UnitCode(int_bodies[lang])
        codes[f"div_{lang}"] = UnitCode(flt_bodies[lang])
    design = BuildSpec(title="wire_6lang", types=types, units=tuple(units))
    ws = workspace_from_design(design)
    tree = tmp_path / "tree"
    materialize(ws, tree, codes)
    runner = Runner(Sandbox(tmp_path / "sandbox"))
    built = runner.build(ws, tree)
    assert built.ok, built

    # Exact safe boundary ±(2^53 - 1) succeeds across all 6 languages; ±2^53 returns schema_violation.
    int_cases = [
        {"a": WIRE_INT_MAX, "b": 0},
        {"a": WIRE_INT_MIN, "b": 0},
        {"a": WIRE_INT_MAX, "b": 1},
        {"a": WIRE_INT_MIN, "b": -1},
    ]
    for lang in LANGUAGES:
        replies = runner.run_cases(ws, tree, [{"unit": f"add_{lang}", "input": v} for v in int_cases])
        assert replies[0] == {"ok": {"total": WIRE_INT_MAX}}, (lang, replies[0])
        assert replies[1] == {"ok": {"total": WIRE_INT_MIN}}, (lang, replies[1])
        assert "schema_violation" in replies[2], (lang, replies[2])
        assert "schema_violation" in replies[3], (lang, replies[3])

    # Finite float succeeds; NaN (0/0) and +Inf (1/0 or 1e308/1e-10) return schema_violation across all 6 languages.
    flt_cases = [
        {"a": 6.0, "b": 2.0},
        {"a": 0.0, "b": 0.0},
        {"a": 1.0, "b": 0.0},
        {"a": 1e308, "b": 1e-10},
    ]
    for lang in LANGUAGES:
        replies = runner.run_cases(ws, tree, [{"unit": f"div_{lang}", "input": v} for v in flt_cases])
        assert "ok" in replies[0] and abs(replies[0]["ok"]["y"] - 3.0) < 1e-9, (lang, replies[0])
        assert "schema_violation" in replies[1], (lang, "NaN", replies[1])
        assert "schema_violation" in replies[2], (lang, "Inf", replies[2])
        assert "schema_violation" in replies[3], (lang, "overflow Inf", replies[3])

    # Host schema violations() also rejects NaN/Inf.
    assert violations(float("nan"), {"type": "number"})
    assert violations(float("inf"), {"type": "number"})
    assert violations(float("-inf"), {"type": "number"})
    assert not violations(1e308, {"type": "number"})
    assert canonical_jcs({"v": WIRE_INT_MAX}) == f'{{"v":{WIRE_INT_MAX}}}'
    assert render_unit(ws, ws.units["add_rust"], int_bodies["rust"])[0].endswith(".rs")
    assert workspace_files(ws)
