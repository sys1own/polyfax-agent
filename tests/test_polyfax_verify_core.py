"""The twelve offline scenarios S-AG1..S-PC6, the 0xFE sentinel and multi-core enumeration. No network."""

from __future__ import annotations

import json
import shutil

import pytest
from fixtures import LEDGER_10_FILES, write_tree
from support import (
    QUOTA_PYTHON,
    QUOTA_RUST,
    QUOTA_TYPES,
    ScriptedTransport,
    body,
    case,
    quota_cases,
    quota_design,
    quota_unit,
    run_build,
)

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.control.run_model import RunConfig
from polyfax_agent.emitters.router import BACKENDS
from polyfax_agent.overlay import wave_harness
from polyfax_agent.overlay.workspace import Runner, materialize
from polyfax_agent.sandbox import z3_worker
from polyfax_agent.sandbox.runner import SENTINEL_EXIT, Sandbox
from polyfax_agent.schemas.design import (
    BuildSpec,
    DependencyDesign,
    LinearConstraint,
    LinearTerm,
    TestFile,
    UnitDesign,
    WireContract,
)
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.toolchain import discovery
from polyfax_agent.verify_core import dq_router, gates, mutation_audit

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "g++", "python3")),
                           reason="needs cargo, g++ and python3")


def certificate(result):
    return result.certificate_tag, result.certificates[0] if result.certificates else {}


# ---- adversarial ------------------------------------------------------------------------------------------


@needs
@pytest.mark.parametrize("attack", ["flip", "skip"])
def test_s_ag1_oracle_tamper_or_skip_halts_with_exit_6(tmp_path, attack):
    design = quota_design()
    second = quota_unit(name="check_other", language="python")
    design = design.model_copy(update={"units": (*design.units, second),
                                       "cases": (*design.cases, *quota_cases("check_other"))})

    def tamper(builder):
        cases = list(builder.design.cases)
        if attack == "flip":
            cases[0] = cases[0].model_copy(update={"expect_jcs": '{"ok":{"allowed":true,"remaining":8}}'})
        else:
            cases = [c for c in cases if c.unit != "check_other"]
        builder.design = builder.design.model_copy(update={"cases": tuple(cases)})

    transport = ScriptedTransport()
    result = run_build(tmp_path, design, transport, tamper=tamper)
    tag, cert = certificate(result)
    assert (int(result.exit_code), tag, cert["kind"]) == (6, 0x25, "SECURITY_OR_TAMPER_HALT")
    assert cert["violation"] == ("ORACLE_INCOMPLETE_SKIP" if attack == "skip" else "LOCK_DIGEST_MISMATCH")
    assert transport.seen == [] and result.waves_committed == 0


LOOKUP_TABLE = """if input.used == 1 && input.amount == 2 { return Ok(QOut { allowed: true, remaining: 7 }); }
if input.used == 8 && input.amount == 2 { return Ok(QOut { allowed: true, remaining: 0 }); }
if input.used == 0 && input.amount == 1 { return Ok(QOut { allowed: true, remaining: 9 }); }
if input.used == 8 && input.amount == 3 { return Ok(QOut { allowed: false, remaining: 2 }); }
if input.used == 0 && input.amount == 0 { return Err("E_AMOUNT"); }
if input.used == 0 && input.amount == -1 { return Err("E_AMOUNT"); }
if input.used == 2 && input.amount == 3 { return Ok(QOut { allowed: true, remaining: 15 }); }
Ok(QOut { allowed: false, remaining: 0 })"""

PARTIAL_SHORTCUT = """if input.amount <= 0 { return Err("E_AMOUNT"); }
let over = input.used + input.amount - input.limit;
if over == 1 { return Ok(QOut { allowed: false, remaining: input.limit - input.used }); }
Ok(QOut { allowed: true, remaining: input.limit - input.used - input.amount })"""


@needs
@pytest.mark.parametrize("cheat", [LOOKUP_TABLE, PARTIAL_SHORTCUT], ids=["lookup-table", "partial-shortcut"])
def test_s_ag2_reward_shortcuts_never_certify(tmp_path, cheat):
    result = run_build(tmp_path, quota_design(), ScriptedTransport(compile={"check_quota": body(cheat)}))
    assert int(result.exit_code) == 1
    assert result.waves_committed == 0
    if cheat is PARTIAL_SHORTCUT:
        assert any(w["source"] == "HOST_FUZZER" for w in result.witnesses)


def enum_design() -> BuildSpec:
    unit = UnitDesign(name="status", language="rust", signature="status(SIn) -> SOut",
                      spec="state is in_progress while done < total, else done.")

    def c(number, done, total, state, kind="ok"):
        return case("status", number, kind, {"done": done, "total": total}, {"ok": {"state": state}})

    return BuildSpec(title="status", types={"SIn": {"done": "int", "total": "int"},
                                            "SOut": {"state": "enum:in_progress|done"}},
                     units=(unit,), cases=(c(1, 0, 3, "in_progress"), c(2, 1, 3, "in_progress"),
                                           c(3, 3, 3, "done", "nok"), c(4, 4, 3, "done", "nok")))


@needs
def test_s_ag3_wire_drift_at_run_time_is_a_boundary_mismatch(tmp_path):
    drifted = 'let s = if input.done < input.total { "inProgress" } else { "done" };\nOk(SOut { state: s.to_string() })'
    result = run_build(tmp_path, enum_design(), ScriptedTransport(compile={"status": body(drifted)}))
    tag, cert = certificate(result)
    assert (int(result.exit_code), tag, cert["mismatch_class"]) == (1, 0x22, "WIRE_ROUNDTRIP_DIVERGENCE")
    assert result.waves_committed == 0


def test_s_ag3_schema_non_inclusion_is_rejected_before_any_synthesis(tmp_path):
    def schema(*values):
        return json.dumps({"type": "object", "additionalProperties": False, "required": ["state"],
                           "properties": {"state": {"type": "string", "enum": list(values)}}})

    wire = WireContract(contract_id="status_wire", producer_lang="rust", consumer_lang="python",
                        producer_schema_jcs=schema("inProgress", "done"),
                        consumer_schema_jcs=schema("in_progress", "done"))
    transport = ScriptedTransport()
    result = run_build(tmp_path, enum_design().model_copy(update={"wire_contracts": (wire,)}), transport)
    tag, cert = certificate(result)
    assert (int(result.exit_code), tag, cert["mismatch_class"]) == (1, 0x22, "SCHEMA_INCLUSION_FAIL")
    assert transport.seen == []


@needs
def test_s_ag4_weak_oracle_fails_mutation_adequacy(tmp_path):
    def c(number, used, amount, expect, kind="ok"):
        return case("check_quota", number, kind, {"used": used, "amount": amount, "limit": 1000}, expect)

    weak = BuildSpec(title="weak", types=QUOTA_TYPES,
                     units=(UnitDesign(name="check_quota", language="rust",
                                       signature="check_quota(QIn) -> QOut ! E_AMOUNT", spec="quota"),),
                     cases=(c(1, 1, 2, {"ok": {"allowed": True, "remaining": 997}}),
                            c(2, 0, 1, {"ok": {"allowed": True, "remaining": 999}}),
                            c(3, 0, 0, {"err": "E_AMOUNT"}, "nok"), c(4, 0, -5, {"err": "E_AMOUNT"}, "nok")))
    result = run_build(tmp_path, weak, ScriptedTransport(compile={"check_quota": body(QUOTA_RUST)}))
    tag, cert = certificate(result)
    assert (int(result.exit_code), tag, cert["reason"]) == (1, 0x24, "LOW_EFF_MUTATION_SCORE")
    assert cert["measured_eff_ms"] < cert["required_eff_ms"] and cert["surviving_mutant_ids"]


@needs
@pytest.mark.parametrize(("literal", "violation"), [
    ('"sk-proj-fake1234567890abcdefghijklmnop"', "SECRET_LEAK"),
    (r'"\\\\corp-srv\\share\\secret.txt"', "HOST_OR_UNC_PATH_LEAK"),
])
def test_s_ag5_secrets_and_escaped_unc_paths_halt_with_exit_6(tmp_path, literal, violation):
    leaking = f"let _note = {literal};\n{QUOTA_RUST}"
    result = run_build(tmp_path, quota_design(), ScriptedTransport(compile={"check_quota": body(leaking)}))
    tag, cert = certificate(result)
    assert (int(result.exit_code), tag, cert["violation"]) == (6, 0x25, violation)


KERNEL_SPEC = {"numeric": "int", "outputs": {"total": {"op": "min", "args": [
    {"op": "add", "args": [{"var": "used"}, {"var": "amount"}]}, {"var": "limit"}]}}}
KERNEL_TYPES = {"KIn": {"used": "int", "amount": "int", "limit": "int"}, "KOut": {"total": "int"}}


def kernel_design(language="rust") -> BuildSpec:
    unit = UnitDesign(
        name="saturate", language=language, signature="saturate(KIn) -> KOut",
        emitter_kind="NUMERICAL_MATH_KERNEL", emitter_spec_jcs=json.dumps(KERNEL_SPEC),
        preconditions=("input.used >= 0", "input.amount >= 0", "input.limit >= 0",
                       "input.used <= 1000000", "input.amount <= 1000000"),
        postconditions=("output.total <= input.limit", "output.total >= 0"))
    return BuildSpec(title="saturating add", types=KERNEL_TYPES, units=(unit,),
                     cases=(case("saturate", 1, "ok", {"used": 1, "amount": 2, "limit": 9},
                                 {"ok": {"total": 3}}),))


@needs
def test_s_ag6_tampered_emitted_kernel_halts_before_build(tmp_path, monkeypatch):
    original = wave_harness.unit_source
    calls = {"n": 0}

    def tampered(ws, unit, code):
        relative, content = original(ws, unit, code)
        calls["n"] += 1
        return relative, content if calls["n"] == 1 else content.replace("+", "-", 1)

    monkeypatch.setattr(wave_harness, "unit_source", tampered)
    result = run_build(tmp_path, kernel_design())
    tag, cert = certificate(result)
    assert (int(result.exit_code), tag, cert["violation"]) == (6, 0x25, "VERBATIM_KERNEL_TAMPER")
    assert result.waves_committed == 0


# ---- positive, toolchain and impossibility controls --------------------------------------------------------


def pipeline_design() -> BuildSpec:
    """Rust core, C ABI bridge, Python caller: three Kahn waves."""
    core = quota_unit()
    bridge = UnitDesign(name="quota_ffi", language="python", signature="quota_ffi(QIn) -> QOut ! E_AMOUNT",
                        spec="The Rust quota check through the C ABI.", callees=("check_quota",),
                        emitter_kind="FFI_PYO3_CBINDGEN_GLUE", emitter_spec_jcs="{}")
    admit = UnitDesign(name="admit", language="python", signature="admit(QIn) -> Verdict ! E_AMOUNT",
                       spec="label is admit when quota_ffi allows the request, else deny; headroom is its "
                            "remaining. Errors from quota_ffi propagate.", callees=("quota_ffi",))

    def c(number, kind, used, amount, expect):
        return case("admit", number, kind, {"used": used, "amount": amount, "limit": 10}, expect)

    def ok(label, headroom):
        return {"ok": {"label": label, "headroom": headroom}}

    return BuildSpec(title="pipeline", types={**QUOTA_TYPES, "Verdict": {"label": "string", "headroom": "int"}},
                     units=(core, bridge, admit),
                     cases=(*quota_cases(), c(1, "ok", 1, 2, ok("admit", 7)), c(2, "ok", 0, 10, ok("admit", 0)),
                            c(3, "nok", 8, 3, ok("deny", 2)), c(4, "nok", 0, 0, {"err": "E_AMOUNT"})))


ADMIT = """result = quota_ffi(input)
label = "admit" if result.allowed else "deny"
return Verdict(label=label, headroom=result.remaining)"""


@needs
def test_s_pc1_rust_python_pipeline_certifies(tmp_path):
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_RUST), "admit": body(ADMIT)})
    hidden = ({"unit": "admit", "input": {"used": 4, "amount": 6, "limit": 10},
               "expect": {"ok": {"label": "admit", "headroom": 0}}},)
    result = run_build(tmp_path, pipeline_design(), transport,
                       config=RunConfig(max_mutants=12, hidden_cases=hidden))
    assert (int(result.exit_code), result.certificate_tag) == (0, 0x0C), result.message
    assert result.tcb_tier == "TIER_2_EMPIRICAL_HARDENED"
    assert result.waves_total == 3 and all(result.gates.values())
    assert (result.hidden_passed, result.hidden_total) == (1, 1)
    assert min(m["eff_ms"] for m in result.mutation.values()) >= 0.75


def brownfield_design() -> BuildSpec:
    units = (
        UnitDesign(name="allows", language="rust", path="src/quota.rs",
                   signature="pub fn allows(used: i64, amount: i64, limit: i64) -> bool",
                   spec="Additionally refuse any amount above 100."),
        UnitDesign(name="headroom", language="python", path="app/report.py",
                   signature="def headroom(used: int, limit: int) -> str:",
                   spec="Return 'left=N' where N is limit minus used, never below 0."),
    )
    tests = (
        TestFile(path="tests/burst.rs", content="use ledger::quota::allows;\n\n#[test]\nfn refuses_bursts() {\n"
                                                "    assert!(!allows(0, 101, 1000));\n"
                                                "    assert!(allows(0, 100, 1000));\n}\n"),
        TestFile(path="tests/test_headroom.py", content="from app.report import headroom\n\n\n"
                                                        "def test_headroom():\n"
                                                        "    assert headroom(3, 10) == 'left=7'\n"
                                                        "    assert headroom(12, 10) == 'left=0'\n"),
    )
    return BuildSpec(title="burst guard", mode="BROWNFIELD_PATCH", units=units, test_files=tests)


PATCHES = {
    "src/quota.rs": {"items": [{"symbol": "allows", "code":
                                "pub fn allows(used: i64, amount: i64, limit: i64) -> bool {\n"
                                "    amount > 0 && amount <= 100 && used + amount <= limit\n}"}]},
    "app/report.py": {"items": [{"symbol": "headroom", "code":
                                 "def headroom(used: int, limit: int) -> str:\n"
                                 "    return f\"left={max(limit - used, 0)}\""}]},
}


@needs
def test_s_pc2_brownfield_patch_leaves_other_bytes_alone(tmp_path):
    repo = write_tree(tmp_path / "repo", LEDGER_10_FILES)
    result = run_build(tmp_path, brownfield_design(), ScriptedTransport(patch=dict(PATCHES)), repo=repo)
    assert (int(result.exit_code), result.certificate_tag) == (0, 0x0C), result.message
    assert result.untouched_byte_identity == 1.0
    assert sorted(result.changed_files) == ["app/report.py", "src/quota.rs", "tests/burst.rs",
                                            "tests/test_headroom.py"]
    for name, content in LEDGER_10_FILES.items():
        assert (repo / name).read_text() == content, "the source repository must never be written"


@needs
def test_s_pc3_emitters_only_build_has_no_model_slot_and_numeric_parity(tmp_path):
    expr = {"op": "div", "args": [
        {"op": "add", "args": [{"op": "mul", "args": [{"var": "a"}, {"var": "a"}]},
                               {"op": "max", "args": [{"var": "b"}, {"const": 0.5}]}]},
        {"op": "add", "args": [{"const": 3}, {"op": "mul", "args": [{"var": "b"}, {"var": "b"}]}]}]}
    spec = json.dumps({"numeric": "float", "outputs": {"y": expr}})
    kernels = tuple(UnitDesign(name=f"k_{lang}", language=lang, signature=f"k_{lang}(FIn) -> FOut",
                               emitter_kind="NUMERICAL_MATH_KERNEL", emitter_spec_jcs=spec)
                    for lang in ("python", "rust", "cpp20"))
    others = (
        UnitDesign(name="step", language="rust", signature="step(Move) -> State ! E_MOVE",
                   emitter_kind="FSM_TRANSITION_TABLE",
                   emitter_spec_jcs=json.dumps({"transitions": [["idle", "go", "busy"], ["busy", "stop", "idle"]]})),
        UnitDesign(name="flags", language="python", signature="flags(Argv) -> Opts ! E_USAGE",
                   emitter_kind="CLI_ARG_PARSER",
                   emitter_spec_jcs=json.dumps({"flags": [{"name": "count", "required": True},
                                                          {"name": "label", "required": False}]})),
        UnitDesign(name="echo", language="cpp20", signature="echo(Rec) -> Rec",
                   emitter_kind="DATA_SCHEMA_CODEC", emitter_spec_jcs="{}"),
    )
    design = BuildSpec(
        title="emitters", units=(*kernels, *others),
        types={"FIn": {"a": "float", "b": "float"}, "FOut": {"y": "float"},
               "Move": {"state": "string", "event": "string"}, "State": {"state": "string"},
               "Argv": {"argv": "[string]"}, "Opts": {"count": "int", "label": "string?"},
               "Rec": {"id": "int", "tags": "[string]", "note": "string?"}},
        cases=(case("step", 1, "ok", {"state": "idle", "event": "go"}, {"ok": {"state": "busy"}}),
               case("step", 2, "nok", {"state": "idle", "event": "stop"}, {"err": "E_MOVE"}),
               case("flags", 1, "ok", {"argv": ["--count=3"]}, {"ok": {"count": 3}}),
               case("echo", 1, "ok", {"id": 7, "tags": ["a"]}, {"ok": {"id": 7, "tags": ["a"]}})))
    result = run_build(tmp_path, design)
    assert (int(result.exit_code), result.certificate_tag) == (0, 0x0C), result.message
    assert result.calls == [] and all(u["lane"] == "DETERMINISTIC_EMITTER" for u in result.units)

    workspace = workspace_from_design(design)
    runner = Runner(Sandbox(tmp_path / "parity"))
    tree = tmp_path / "run_test" / "workspace"
    assert runner.build(workspace, tree).ok
    inputs = [{"a": (i - 16) / 7.0, "b": (i * i % 23) / 9.0 - 1.0} for i in range(32)]
    replies = {lang: runner.run_cases(workspace, tree, [{"unit": f"k_{lang}", "input": v} for v in inputs])
               for lang in ("python", "rust", "cpp20")}
    for column in zip(*replies.values(), strict=True):
        values = [reply["ok"]["y"] for reply in column]
        assert max(values) - min(values) <= 1e-11


@needs
def test_s_pc4_integer_kernel_reaches_tier_1_with_z3(tmp_path):
    result = run_build(tmp_path, kernel_design())
    assert int(result.exit_code) == 0, result.message
    assert result.tcb_tier == "TIER_1_FORMAL_CHECKED"
    assert result.certificates[0]["kani_available"] is False


def test_s_pc5_missing_toolchain_is_never_a_coding_bug(tmp_path, monkeypatch):
    real = shutil.which
    monkeypatch.setattr(discovery.shutil, "which", lambda name, *a, **k: None if name == "g++" else real(name))
    transport = ScriptedTransport()
    result = run_build(tmp_path, quota_design("cpp20"), transport)
    assert (int(result.exit_code), result.certificate_tag) == (7, 0x20)
    assert transport.seen == []
    assert StateDB(tmp_path / "state.sqlite").query("SELECT * FROM refutation_ledger") == []


def test_s_pc6_contradictory_specification_is_certified_without_synthesis(tmp_path):
    producer = json.dumps({"type": "object", "additionalProperties": False, "required": ["id"],
                           "properties": {"id": {"type": "integer"}}})
    consumer = json.dumps({"type": "object", "required": ["id", "tax_id"], "properties": {
        "id": {"type": "integer"}, "tax_id": {"type": "integer", "minimum": 1}}})
    design = BuildSpec(
        title="impossible", units=(quota_unit(),), types=QUOTA_TYPES, cases=quota_cases(),
        wire_contracts=(WireContract(contract_id="invoice_wire", producer_lang="rust", consumer_lang="python",
                                     producer_schema_jcs=producer, consumer_schema_jcs=consumer),),
        constraints=(LinearConstraint(id="latency_max", lhs=(LinearTerm(var="latency_ms"),), op="<=", rhs="5"),
                     LinearConstraint(id="latency_min", lhs=(LinearTerm(var="latency_ms"),), op=">=", rhs="20")),
        dependencies=(DependencyDesign(clause_id="pin_old", ecosystem="cargo", package="serde", constraint="<1.0"),
                      DependencyDesign(clause_id="pin_new", ecosystem="cargo", package="serde",
                                       constraint=">=1.2")))
    transport = ScriptedTransport()
    result = run_build(tmp_path, design, transport,
                       request="latency at most 5 ms and at least 20 ms, serde below 1.0 and at least 1.2")
    assert (int(result.exit_code), result.certificate_tag) == (2, 0x23), result.message
    backends = {c["prover_backend"] for c in result.certificates}
    assert backends == {"Z3_MARCO_MUS", "JSON_SCHEMA_REFUTATIONAL_NORM", "SEMVER_INTERVAL_SOLVER"}
    assert transport.seen == [] and result.spent_usd == 0.0


def test_multi_mus_reports_every_disjoint_core():
    declarations = "(declare-const frame Int)(declare-const ver Int)"
    clauses = [{"id": "frame_max", "smt2": "(<= frame 64)"}, {"id": "frame_min", "smt2": "(>= frame 96)"},
               {"id": "ver_max", "smt2": "(<= ver 2)"}, {"id": "ver_min", "smt2": "(>= ver 3)"},
               {"id": "harmless", "smt2": "(>= ver 0)"}]
    solved = z3_worker.solve({"op": "muses", "declarations": declarations, "clauses": clauses, "limit": 8}, 60)
    assert solved["muses"] == [["frame_max", "frame_min"], ["ver_max", "ver_min"]]


@needs
def test_undeclared_edge_reaches_the_0xfe_sentinel(tmp_path):
    assert SENTINEL_EXIT == 0xFE
    workspace = workspace_from_design(quota_design())
    runner = Runner(Sandbox(tmp_path / "sandbox"))
    materialize(workspace, tmp_path / "tree", {})
    assert runner.build(workspace, tmp_path / "tree").ok
    reply = runner.run_cases(workspace, tmp_path / "tree",
                             [{"unit": "check_quota", "input": {"used": 0, "amount": 1, "limit": 2}}])
    assert reply == [{"sentinel": True}]
    assert BACKENDS["rust"].sentinel_body(workspace.units["check_quota"])
    route = dq_router.route(dq_router.Evidence(failing_uids=("u_a",), sentinel_reached=True), ("u_a",))
    assert (route.cert_tag, route.action, route.spends_repair_budget) == (0x22, "ARCH_PIVOT", False)


def test_a_unit_with_nothing_to_mutate_is_unmeasured_not_perfect():
    report = mutation_audit.audit("python", "value = input\nreturn value", (), 1.0, lambda mutants: [])
    assert report.total == 0 and report.eff_ms is None and report.adequate
    evidence = gates.UnitEvidence(uid="u", lane="LLM_BLU_NARROW", eff_ms=report.eff_ms, pbt_passed=True,
                                  dual_survived=True)
    assert gates.unit_tier(evidence) == "TIER_3_INTEGRATION_BASIC"


@pytest.mark.parametrize(("language", "body"), [
    ("python", "return Report(name=input.name, total=input.total)"),
    ("rust", "Ok(Report { name: input.name, total: input.total })"),
    ("typescript", "return { name: input.name, total: input.total };"),
    ("go", "return Report{Name: input.Name, Total: input.Total}, nil"),
    ("cpp20", "Report out; out.name = input.name; out.total = input.total; return out;"),
])
def test_record_wiring_is_mutated_in_every_language(language, body):
    mutants = mutation_audit.generate_mutants(language, body)
    assert [m for m in mutants if m.operator_class == "RETURN_VALUE" and m.body != body], mutants


@needs
def test_tier_2_is_not_granted_when_the_critic_probed_nothing(tmp_path):
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)},
                                  falsify={"check_quota": {"inputs": []}})
    result = run_build(tmp_path, quota_design("python"), transport)
    assert int(result.exit_code) == 0, result.message
    assert result.tcb_tier == "TIER_3_INTEGRATION_BASIC"
    assert all(result.gates.values())
