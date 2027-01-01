"""Regression tests for T10 planner fixes: S1 gate, prefix cache stability, DegenerationGuard, parts filter,
single-batch plan:review (<=12 cases), and live in-flight heartbeats."""

from __future__ import annotations

import json
import time

from support import ScriptedTransport, user_text
from test_web_api_and_sse import WebTransport, events, make, new_project, planner_replies

from polyfax_agent.consistency import autospec_gate
from polyfax_agent.control.deepseek_provider import LOOPED, PRO, Completion, Provider
from polyfax_agent.control.degeneration import DegenerationGuard
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner import action_card_service, card_checks
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.storage.state_db import StateDB


def _cyclic_contract_reply() -> dict:
    return {
        "title": "Cyclic Bracket Pair",
        "summary": "Two mutually recursive bracket functions.",
        "types": {"In": {"text": "string", "max_depth": "int"}, "Out": {"ok": "bool", "depth": "int"}},
        "units": [
            {
                "name": "parse_brackets",
                "language": "rust",
                "signature": "parse_brackets(In) -> Out ! E_DEPTH",
                "spec": "Parse brackets and call validate_brackets.",
                "callees": ["validate_brackets"],
                "preconditions": ["input.max_depth >= 1"],
                "postconditions": [],
            },
            {
                "name": "validate_brackets",
                "language": "rust",
                "signature": "validate_brackets(In) -> Out ! E_DEPTH",
                "spec": "Validate brackets and call parse_brackets.",
                "callees": ["parse_brackets"],
                "preconditions": ["input.max_depth >= 1"],
                "postconditions": [],
            },
        ],
        "assumptions": [],
        "open_questions": [],
    }


def _single_unit_contract_reply() -> dict:
    return {
        "title": "Single-Unit Bracket Processor",
        "summary": "Mutually recursive parse and validate helpers encapsulated inside one Rust unit.",
        "types": {"In": {"text": "string", "max_depth": "int"}, "Out": {"valid": "bool", "depth": "int"}},
        "units": [
            {
                "name": "bracket_processor",
                "language": "rust",
                "signature": "bracket_processor(In) -> Out ! E_DEPTH|E_BAD",
                "spec": "Implement mutually recursive internal helpers parse_expr and validate_expr inside this unit. "
                        "Reject nesting depth > max_depth with E_DEPTH and unbalanced brackets with E_BAD.",
                "callees": [],
                "preconditions": ["input.max_depth >= 1", "input.max_depth <= 64"],
                "postconditions": ["output.depth >= 0", "output.depth <= input.max_depth"],
            }
        ],
        "assumptions": [
            {
                "category": "PERFORMANCE_BOUND",
                "statement": "Encapsulated mutually recursive helpers inside one Rust unit to keep the DAG acyclic.",
            }
        ],
        "open_questions": [],
    }


def test_cyclic_dependency_diagnostic_and_hard_pre_cases_s1_gate(tmp_path):
    """CYCLIC_DEPENDENCY_SCC includes single-unit remediation guidance and never falls through into plan:cases."""
    cyclic_design = action_card_service.design_from_reply(_cyclic_contract_reply(), "GREENFIELD", "cyclic")
    outcome = autospec_gate.audit(cyclic_design, "Build two mutually recursive Rust functions.", coverage=False)
    scc = [f for f in outcome.findings if f.code == "CYCLIC_DEPENDENCY_SCC"]
    assert scc, outcome.findings
    assert "mutually recursive internal helper functions" in scc[0].message
    assert "single unit" in scc[0].message

    calls: list[str] = []

    class AlwaysCyclicTransport(ScriptedTransport):
        def complete(self, payload):
            user = user_text(payload)
            mode = next(line.split("MODE: ", 1)[1].strip() for line in user.splitlines() if line.startswith("MODE: "))
            calls.append(mode)
            if mode == "CONTRACT":
                return Completion(json.dumps(_cyclic_contract_reply()), 400, 300, 120)
            raise AssertionError(f"Unexpected mode {mode} called on an S1-cyclic graph!")

    db = StateDB(tmp_path / "planner.sqlite")
    transport = AlwaysCyclicTransport()
    planner = PlannerService(
        tmp_path, db,
        provider_for=lambda sid: Provider(BudgetGovernor(db, sid, "planner", 1.50), transport),
        review=False,
    )
    card = planner.draft("Build two mutually recursive Rust bracket functions.")
    assert card.card_state in ("NEEDS_CLARIFICATION", "REFUSED")
    assert any("CYCLIC_DEPENDENCY_SCC" in f for f in card.autospec_audit["findings"])
    assert "CASES" not in calls, f"plan:cases must never run on an S1-cyclic graph: {calls}"
    assert calls and all(m == "CONTRACT" for m in calls)


def test_post_revision_cases_share_byte_identical_prefix_across_retries(tmp_path):
    """After a contract revision, plan:cases Try 1, Retry 1, and Reasoning Fallback share the exact same prefix."""
    contract_calls = 0
    case_payloads: list[dict] = []

    valid_cases = {
        "cases": [
            {"unit": "bracket_processor", "kind": "ok", "input": {"text": "()", "max_depth": 4},
             "expect": {"ok": {"valid": True, "depth": 1}}},
            {"unit": "bracket_processor", "kind": "ok", "input": {"text": "(())", "max_depth": 4},
             "expect": {"ok": {"valid": True, "depth": 2}}},
            {"unit": "bracket_processor", "kind": "ok", "input": {"text": "", "max_depth": 1},
             "expect": {"ok": {"valid": True, "depth": 0}}},
            {"unit": "bracket_processor", "kind": "nok", "input": {"text": "((()))", "max_depth": 2},
             "expect": {"err": "E_DEPTH"}},
            {"unit": "bracket_processor", "kind": "nok", "input": {"text": "(()", "max_depth": 4},
             "expect": {"err": "E_BAD"}},
        ]
    }

    class RevisionLadderTransport(ScriptedTransport):
        def complete(self, payload):
            nonlocal contract_calls
            user = user_text(payload)
            if "MODE: CONTRACT" in user:
                contract_calls += 1
                reply = _cyclic_contract_reply() if contract_calls == 1 else _single_unit_contract_reply()
                return Completion(json.dumps(reply), 500, 400, 120)
            if "MODE: CASES" in user:
                case_payloads.append(payload)
                if len(case_payloads) < 3:
                    return Completion('{"cases":[', 0, 0, 200, LOOPED, 0, "repetition_cycle")
                return Completion(json.dumps(valid_cases), 12109, 10752, 400, "stop", 100)
            raise AssertionError(f"Unexpected call: {user[:120]}")

    db = StateDB(tmp_path / "planner.sqlite")
    transport = RevisionLadderTransport()
    planner = PlannerService(
        tmp_path, db,
        provider_for=lambda sid: Provider(BudgetGovernor(db, sid, "planner", 1.50), transport),
        review=False,
    )
    planner.draft("Build two mutually recursive Rust bracket functions with depth limit.")
    assert contract_calls == 2
    assert len(case_payloads) >= 3
    first_three = case_payloads[:3]
    # System prompt and shared context message (REQUEST + canonical DESIGN) must be byte-identical across all 3 tries.
    systems = [p["messages"][0]["content"] for p in first_three]
    shareds = [p["messages"][1]["content"] for p in first_three]
    assert systems[0] == systems[1] == systems[2]
    assert shareds[0] == shareds[1] == shareds[2]
    assert "## DESIGN\n" in shareds[0] and "bracket_processor" in shareds[0]


def test_degeneration_guard_allows_nested_bracket_literals_and_catches_real_loops():
    """11 cases with nested bracket strings do not false-trigger; genuine loops still abort."""
    nested = "(" * 96 + ")" * 96  # 192 chars of repeated brackets (> 16*8 = 128)
    legit_cases = [
        {
            "unit": "bracket_processor",
            "kind": "ok" if i < 6 else "nok",
            "input": {"text": nested if i == 5 else "(" * (i + 1) + ")" * (i + 1), "max_depth": 100},
            "expect": {"ok": {"valid": True, "depth": i + 1}} if i < 6 else {"err": "E_DEPTH"},
        }
        for i in range(11)
    ]
    payload = json.dumps({"cases": legit_cases}, separators=(",", ":"))
    guard = DegenerationGuard(cases=True)
    for start in range(0, len(payload), 16):
        assert guard.feed(payload[start:start + 16]) == "", f"false trigger at {start}: {guard.reason}"

    # Genuine 8x repeated JSON case objects MUST still abort with repetition_cycle
    dup_case = json.dumps(legit_cases[0], separators=(",", ":")) + ","
    loop_json = '{"cases":[' + dup_case * 16
    g_struct = DegenerationGuard(cases=True)
    triggered = ""
    for start in range(0, len(loop_json), 16):
        triggered = g_struct.feed(loop_json[start:start + 16])
        if triggered:
            break
    assert triggered == "repetition_cycle"

    # Genuine runaway single-string flood (> 1024 repeated chars) MUST still abort
    huge_str = '{"cases":[{"unit":"u","kind":"nok","input":{"text":"' + "(" * 1500
    g_str = DegenerationGuard(cases=True)
    triggered_str = ""
    for start in range(0, len(huge_str), 32):
        triggered_str = g_str.feed(huge_str[start:start + 32])
        if triggered_str:
            break
    assert triggered_str == "repetition_cycle"

    # Whitespace flood MUST still abort
    g_ws = DegenerationGuard(cases=True)
    assert g_ws.feed('{"cases":[' + " \n" * 80) == "whitespace_flood"


def test_requested_part_missing_filters_test_phrases_and_keeps_real_missing_parts():
    """Test/oracle/stack-overflow phrases never raise REQUESTED_PART_MISSING; missing languages/reports still do."""
    design = BuildSpec(
        title="Mutually Recursive Bracket Processor",
        types={"In": {"text": "string", "max_depth": "int"}, "Out": {"valid": "bool", "depth": "int"}},
        units=(UnitDesign(
            name="bracket_processor",
            language="rust",
            signature="bracket_processor(In) -> Out ! E_DEPTH|E_BAD",
            spec="Parse and validate nested brackets via mutually recursive internal helpers.",
            preconditions=("input.max_depth >= 1",),
            postconditions=("output.depth >= 0",),
        ),),
        cases=(OracleCase(
            case_id="c1", unit="bracket_processor", kind="ok",
            input_jcs='{"max_depth":4,"text":"()"}', expect_jcs='{"ok":{"depth":1,"valid":true}}',
        ),),
    )
    req_t10 = (
        "Build two Rust functions that call each other mutually — one parses nested bracket expressions, "
        "the other validates them — so they must compile as a single dependency cycle and pass locked "
        "depth-bounded tests without stack overflow."
    )
    bogus_reply = {
        "answers": [{"id": "c1", "kind": "ok", "expect": {"ok": {"depth": 1, "valid": True}}}],
        "parts": [
            {"part": "depth-bounded tests", "quote": "pass locked depth-bounded tests", "units": []},
            {"part": "stack overflow prevention", "quote": "without stack overflow", "units": []},
        ],
    }
    cases_dicts = [c.model_dump(mode="json") for c in design.cases]
    rev = card_checks.review_results(design, cases_dicts, {}, [bogus_reply], req_t10)
    assert rev["parts"] == [], f"bogus test/safety parts were not filtered: {rev['parts']}"
    flags, _ = card_checks.card_flags(design, req_t10, rev, {}, ["c1"])
    assert not any(f["code"] == card_checks.MISSING for f in flags), flags

    # Genuine missing functional language ("across Rust and C++20") MUST still raise REQUESTED_PART_MISSING
    req_cpp = "Build a bracket parser across Rust and C++20 with locked tests."
    flags_cpp, _ = card_checks.card_flags(design, req_cpp, rev, {}, ["c1"])
    assert any(f["code"] == card_checks.MISSING and "C++" in f["message"] for f in flags_cpp), flags_cpp

    # Genuine missing functional component from second reading ("usage report") MUST still raise REQUESTED_PART_MISSING
    req_report = "Build a Rust bracket processor that also prints a usage report."
    real_missing_reply = {
        "answers": [{"id": "c1", "kind": "ok", "expect": {"ok": {"depth": 1, "valid": True}}}],
        "parts": [{"part": "usage report", "quote": "prints a usage report", "units": []}],
    }
    rev_report = card_checks.review_results(design, cases_dicts, {}, [real_missing_reply], req_report)
    assert len(rev_report["parts"]) == 1 and rev_report["parts"][0]["part"] == "usage report"


def test_eleven_cases_run_in_single_review_batch_with_low_effort(tmp_path, monkeypatch):
    """11 cases run in 1 single plan:review call with 0 plan:review:prefix warmups and reasoning_effort='low'."""
    monkeypatch.setenv("POLYFAX_PLANNER_REASONING_EFFORT", "high")
    cases = tuple(
        OracleCase(
            case_id=f"u-{i + 1}", unit="check_num", kind="ok" if i < 6 else "nok",
            input_jcs=json.dumps({"n": i + 1 if i < 6 else -(i + 1)}, separators=(",", ":")),
            expect_jcs=json.dumps({"ok": {"ok": True}} if i < 6 else {"err": "E_NEG"}, separators=(",", ":")),
        )
        for i in range(11)
    )
    design = BuildSpec(
        title="Eleven-case unit",
        types={"In": {"n": "int"}, "Out": {"ok": "bool"}},
        units=(UnitDesign(
            name="check_num", language="rust", signature="check_num(In) -> Out ! E_NEG",
            spec="Return ok=true when n > 0, else E_NEG.",
            preconditions=("input.n >= -100", "input.n <= 100"),
            postconditions=("output.ok == (input.n > 0)",),
        ),),
        cases=cases,
    )
    seen_payloads: list[dict] = []

    class SingleBatchTransport(ScriptedTransport):
        supports_prefix_cache = True

        def complete(self, payload):
            seen_payloads.append(payload)
            user = user_text(payload)
            assert "MODE: REVIEW" in user
            marker = "## INPUTS\n"
            inputs_json = user.split(marker, 1)[1].split("\n\n", 1)[0].split("\n## ", 1)[0].strip()
            questions = json.loads(inputs_json)
            answers = [
                {"id": q["id"], "kind": "ok" if q["input"]["n"] > 0 else "nok",
                 "expect": {"ok": {"ok": True}} if q["input"]["n"] > 0 else {"err": "E_NEG"}}
                for q in questions
            ]
            return Completion(json.dumps({"answers": answers, "parts": []}), 800, 600, 150)

    db = StateDB(tmp_path / "planner.sqlite")
    transport = SingleBatchTransport()
    planner = PlannerService(
        tmp_path, db,
        provider_for=lambda sid: Provider(BudgetGovernor(db, sid, "planner", 1.50), transport, planner=PRO),
        review=True,
    )
    payload = {"session_id": "plan_000000000011", "request": "Check positive integers in Rust."}
    outcome = action_card_service.audit(design, payload["request"], coverage=False)
    assert outcome.passed, outcome.findings
    planner._second_reading(payload, design, outcome, [c.case_id for c in cases])

    assert len(seen_payloads) == 1, f"Expected 1 single review call (no prefix warmup), got {len(seen_payloads)}"
    assert seen_payloads[0]["reasoning_effort"] == "low"
    assert len(payload["review"]["checked"]) == 11


def test_slow_pro_call_emits_live_in_flight_heartbeats_with_call_id(tmp_path, monkeypatch):
    """A slow Pro planner call emits in-flight heartbeat SSE events with call_id and clean done event."""
    monkeypatch.setattr("polyfax_agent.control.deepseek_provider.PULSE_SECONDS", 0.15)
    base_transport = WebTransport(planner=planner_replies())

    class SlowContractTransport(WebTransport):
        def complete(self, payload, *args, **kwargs):
            if "MODE: CONTRACT" in user_text(payload):
                time.sleep(0.45)
            return base_transport.complete(payload)

    studio, client = make(tmp_path, SlowContractTransport(planner=planner_replies()))
    try:
        pid = new_project(client)
        r = client.post("/api/v1/plan/chat", json={"project_id": pid, "message": "Check a quota."})
        assert r.status_code == 200, r.text
        rows = events(client, pid)
        heartbeats = [e for e in rows if e["type"] == "heartbeat"]
        starts = [e for e in rows if e["type"] == "planner_call" and e["data"].get("phase") == "start"]
        dones = [e for e in rows if e["type"] == "planner_call" and e["data"].get("phase") == "done"]
        assert heartbeats, "Expected live in-flight heartbeat events during slow contract call"
        assert all(e["data"].get("call_id") for e in heartbeats)
        assert {e["data"]["call_id"] for e in heartbeats} <= {e["data"]["call_id"] for e in starts}
        assert {e["data"]["call_id"] for e in starts} == {e["data"]["call_id"] for e in dones}
    finally:
        studio.close()
