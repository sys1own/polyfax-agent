"""Regression tests for Planner input-cap alignment, static prompt budget, delta scoping, and fixed-value outputs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.boundaries import coverage_gaps
from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.planner import workspace_context
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.storage.state_db import StateDB


def _three_lang_design(*, with_version_postcondition: bool = False, fixed_prose: str = "") -> BuildSpec:
    spec_parse = (
        "Parse a 4-byte binary header: byte 0 is version, byte 1 is flags, bytes 2..4 are big-endian payload_len. "
        + (fixed_prose or "Reject version != 1 with E_UNSUPPORTED_VERSION and bad length with E_BAD_LEN.")
    )
    post_parse = ("output.version == 1",) if with_version_postcondition else ()
    return BuildSpec.model_validate({
        "title": "Three-language wire pipeline",
        "summary": "Rust header parser, TypeScript envelope validator, Python summary emitter.",
        "mode": "GREENFIELD",
        "types": {
            "RawHeader": {"raw_bytes": "[int]"},
            "ParsedHeader": {"version": "int", "flags": "int", "payload_len": "int"},
            "EnvelopeIn": {"header": "ParsedHeader", "body": "string"},
            "ValidatedEnvelope": {"header": "ParsedHeader", "body_len": "int"},
            "SummaryOut": {"summary_line": "string", "total_bytes": "int"},
        },
        "units": [
            {
                "name": "parse_binary_header",
                "language": "rust",
                "signature": "parse_binary_header(RawHeader) -> ParsedHeader ! E_BAD_LEN|E_UNSUPPORTED_VERSION",
                "spec": spec_parse,
                "callees": [],
                "preconditions": ["all(0 <= b <= 255 for b in input.raw_bytes)"],
                "postconditions": list(post_parse),
            },
            {
                "name": "validate_envelope",
                "language": "typescript",
                "signature": "validate_envelope(EnvelopeIn) -> ValidatedEnvelope ! E_BAD_BODY",
                "spec": "Validate envelope body length matches header.payload_len; return E_BAD_BODY otherwise.",
                "callees": [],
                "preconditions": ["input.header.version == 1", "input.header.payload_len >= 0"],
                "postconditions": ["output.header.version == 1"],
            },
            {
                "name": "emit_summary",
                "language": "python",
                "signature": "emit_summary(ValidatedEnvelope) -> SummaryOut ! E_EMPTY_BODY",
                "spec": (
                    "Emit deterministic summary line and total_bytes = 4 + body_len; "
                    "return E_EMPTY_BODY if body_len == 0."
                ),
                "callees": [],
                "preconditions": ["input.header.version == 1", "input.body_len >= 0"],
                "postconditions": [],
            },
        ],
        "cases": [],
    })


def test_static_planner_protocol_stays_under_budget_ceiling():
    est = estimate_tokens(PLANNER_PROTOCOL)
    assert est < 7500, f"PLANNER_PROTOCOL bloated to ~{est} est tokens (ceiling 7500)"
    for rule in (
        "RESERVED NAMES.",
        "NEVER SEARCH BY TRIAL",
        "constant_outputs",
        "unreachable_errors",
        "mutually recursive",
        "length * largest absolute value <= 9007199254740991",
        "OUTPUT SHAPES",
    ):
        assert rule in PLANNER_PROTOCOL


def test_three_lang_contract_with_25_cases_and_15k_vault_fits_input_cap(tmp_path: Path):
    design = _three_lang_design()
    cases = [
        {
            "case_id": f"c_{i:03d}",
            "unit": "parse_binary_header" if i < 9 else "validate_envelope" if i < 17 else "emit_summary",
            "kind": "ok" if i % 2 == 0 else "nok",
            "input_jcs": canonical_jcs({"raw_bytes": [1, i, 0, i % 10]}),
            "expect_jcs": canonical_jcs({"ok": {"version": 1, "flags": i, "payload_len": i % 10}}),
        }
        for i in range(25)
    ]
    vault_text = "unit_map_entry: fn process_record(id: i64, flags: u8) -> Result<Summary, Err>;\n" * 700
    assert estimate_tokens(vault_text) >= 14_000

    called: list[dict[str, Any]] = []

    class _StubProvider:
        cancel_event = None
        about = ""
        on_retry = None

        def call_json(self, role, system, user, shared="", label="", **kwargs):
            called.append({"role": role, "system": system, "user": user, "shared": shared, "label": label})
            return {"cases": []}

    svc = PlannerService(tmp_path, StateDB(tmp_path / "state.db"), provider_for=lambda _sid: _StubProvider())
    payload = {
        "session_id": "s_cap_ok",
        "request": (
            "Create a three-language system where Rust parses a binary header, "
            "TypeScript validates a JSON envelope over that header, and Python emits a deterministic summary."
        ),
        "reference": vault_text,
    }
    mode, sections, _ = svc._case_job(
        payload, design, ["validate_envelope"], "", cases, delta=True, think=False,
    )
    reply = svc._call(payload, mode, sections)
    assert reply == {"cases": []}
    assert len(called) == 1
    total_est = estimate_tokens(PLANNER_PROTOCOL + called[0]["shared"] + called[0]["user"])
    assert total_est < workspace_context.planner_input_cap()


def test_oversized_prompt_reports_structured_token_breakdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLYFAX_PLANNER_INPUT_CAP_TOKENS", "7000")
    assert workspace_context.planner_input_cap() == 7000

    class _UnusedProvider:
        cancel_event = None
        about = ""
        on_retry = None

        def call_json(self, *args, **kwargs):
            raise AssertionError("provider should not be called when input cap is exceeded")

    svc = PlannerService(tmp_path, StateDB(tmp_path / "state.db"), provider_for=lambda _sid: _UnusedProvider())
    payload = {
        "session_id": "s_cap_fail",
        "request": "Build a parser.",
        "reference": "x" * 10_000,
    }
    with pytest.raises(PreflightError) as exc_info:
        svc._call(payload, "CONTRACT", {"REQUEST": payload["request"]})
    msg = str(exc_info.value)
    assert "exceed the planner input cap" in msg
    assert "system ~" in msg
    assert "vault/files ~" in msg
    assert "contract/cases ~" in msg
    assert "cap 7000 tok" in msg


def test_single_unit_delta_scopes_case_notes_to_target_unit(tmp_path: Path):
    design = _three_lang_design()
    svc = PlannerService(tmp_path, StateDB(tmp_path / "state.db"))
    payload = {"session_id": "s_delta", "request": "Three language wire pipeline."}
    val_ok = {"ok": {"header": {"version": 1, "flags": 0, "payload_len": 2}, "body_len": 2}}
    existing = [
        {
            "case_id": "c_001",
            "unit": "parse_binary_header",
            "kind": "ok",
            "input_jcs": canonical_jcs({"raw_bytes": [1, 0, 0, 2]}),
            "expect_jcs": canonical_jcs({"ok": {"version": 1, "flags": 0, "payload_len": 2}}),
        },
        {
            "case_id": "c_002",
            "unit": "validate_envelope",
            "kind": "ok",
            "input_jcs": canonical_jcs({"header": {"version": 1, "flags": 0, "payload_len": 2}, "body": "ab"}),
            "expect_jcs": canonical_jcs(val_ok),
        },
        {
            "case_id": "c_003",
            "unit": "emit_summary",
            "kind": "ok",
            "input_jcs": canonical_jcs({"header": {"version": 1, "flags": 0, "payload_len": 2}, "body_len": 2}),
            "expect_jcs": canonical_jcs({"ok": {"summary_line": "v1:2", "total_bytes": 6}}),
        },
    ]
    mixed_notes = "\n".join([
        "BOUNDARY_GAP: unit parse_binary_header still needs a case where the output version is not 1",
        "BOUNDARY_GAP: unit validate_envelope still needs a case that expects the error E_BAD_BODY",
        "BOUNDARY_GAP: unit emit_summary still needs a case that expects the error E_EMPTY_BODY",
        "CASE_SCHEMA_ERROR: parse_binary_header/c_001: bad byte",
        "MISSING_ERROR_TAXONOMY: unit validate_envelope needs a nok case",
        "ORACLE_CONFLICT: emit_summary/c_003: wrong total",
    ])
    _, sections, _ = svc._case_job(
        payload, design, ["validate_envelope"], mixed_notes, existing, delta=True, think=False,
    )
    problems = sections["PROBLEMS WITH THE PREVIOUS CASES"]
    assert "validate_envelope" in sections["COVERAGE TARGETS"]
    assert "parse_binary_header" not in sections["COVERAGE TARGETS"]
    assert "emit_summary" not in sections["COVERAGE TARGETS"]
    assert "parse_binary_header" not in problems
    assert "emit_summary" not in problems
    assert "BOUNDARY_GAP:" not in problems
    assert "MISSING_ERROR_TAXONOMY: unit validate_envelope needs a nok case" in problems
    assert "parse_binary_header" not in sections["EXISTING CASES"]
    assert "emit_summary" not in sections["EXISTING CASES"]


def test_fixed_value_output_postcondition_and_prose_suppress_false_boundary_gap():
    cases_ok = [
        {"input": {"raw_bytes": [1, 0, 0, 0]}, "expect": {"ok": {"version": 1, "flags": 0, "payload_len": 0}}},
        {"input": {"raw_bytes": [1, 2, 0, 4]}, "expect": {"ok": {"version": 1, "flags": 2, "payload_len": 4}}},
        {"input": {"raw_bytes": [1, 3]}, "expect": {"err": "E_BAD_LEN"}},
        {"input": {"raw_bytes": [2, 0, 0, 0]}, "expect": {"err": "E_UNSUPPORTED_VERSION"}},
    ]
    # 1. Exact equality postcondition `output.version == 1` suppresses false output-variation gap.
    d_post = _three_lang_design(with_version_postcondition=True)
    gaps_post = coverage_gaps(
        d_post.units[0], d_post.types, "RawHeader", "ParsedHeader", ("E_BAD_LEN", "E_UNSUPPORTED_VERSION"), cases_ok,
    )
    assert not any("output version is not 1" in g for g in gaps_post), gaps_post

    # 2. Natural fixed-value wording ("only version 1 is supported") suppresses false output-variation gap.
    prose = "Only version 1 is supported; reject any other version with E_UNSUPPORTED_VERSION."
    d_prose = _three_lang_design(fixed_prose=prose)
    gaps_prose = coverage_gaps(
        d_prose.units[0], d_prose.types, "RawHeader", "ParsedHeader", ("E_BAD_LEN", "E_UNSUPPORTED_VERSION"), cases_ok,
    )
    assert not any("output version is not 1" in g for g in gaps_prose), gaps_prose

    # 3. Conditional prose ("If version == 1 ... if version == 2 ...") must NOT suppress output-variation gap.
    d_cond = _three_lang_design(fixed_prose="If version == 1 return flags as-is; if version == 2 double flags.")
    gaps_cond = coverage_gaps(
        d_cond.units[0], d_cond.types, "RawHeader", "ParsedHeader", ("E_BAD_LEN", "E_UNSUPPORTED_VERSION"), cases_ok,
    )
    assert any("output version is not 1" in g for g in gaps_cond), gaps_cond


def test_nested_input_precondition_suppresses_impossible_input_gaps():
    design = _three_lang_design(with_version_postcondition=True)
    cases = [
        {
            "input": {"header": {"version": 1, "flags": 0, "payload_len": 0}, "body": ""},
            "expect": {"ok": {"header": {"version": 1, "flags": 0, "payload_len": 0}, "body_len": 0}},
        },
        {
            "input": {"header": {"version": 1, "flags": 1, "payload_len": 2}, "body": "hi"},
            "expect": {"ok": {"header": {"version": 1, "flags": 1, "payload_len": 2}, "body_len": 2}},
        },
        {
            "input": {"header": {"version": 1, "flags": 2, "payload_len": 3}, "body": "no"},
            "expect": {"err": "E_BAD_BODY"},
        },
    ]
    gaps = coverage_gaps(
        design.units[1], design.types, "EnvelopeIn", "ValidatedEnvelope", ("E_BAD_BODY",), cases,
    )
    assert not any("header.version == 0" in g for g in gaps), gaps
    assert not any("3 different values of header.version" in g for g in gaps), gaps
    assert not any("output header.version is not 1" in g for g in gaps), gaps


def test_reported_constant_output_confirmed_immediately_even_with_other_units_open(tmp_path: Path):
    design = _three_lang_design()
    val_ok = {"ok": {"header": {"version": 1, "flags": 0, "payload_len": 0}, "body_len": 0}}
    design = BuildSpec.model_validate({
        **design.model_dump(mode="json"),
        "cases": [
            {
                "case_id": "c_001", "unit": "parse_binary_header", "kind": "ok",
                "input_jcs": canonical_jcs({"raw_bytes": [1, 0, 0, 0]}),
                "expect_jcs": canonical_jcs({"ok": {"version": 1, "flags": 0, "payload_len": 0}}),
            },
            {
                "case_id": "c_002", "unit": "parse_binary_header", "kind": "ok",
                "input_jcs": canonical_jcs({"raw_bytes": [1, 2, 0, 4]}),
                "expect_jcs": canonical_jcs({"ok": {"version": 1, "flags": 2, "payload_len": 4}}),
            },
            {
                "case_id": "c_003", "unit": "parse_binary_header", "kind": "nok",
                "input_jcs": canonical_jcs({"raw_bytes": [1]}),
                "expect_jcs": canonical_jcs({"err": "E_BAD_LEN"}),
            },
            {
                "case_id": "c_004", "unit": "parse_binary_header", "kind": "nok",
                "input_jcs": canonical_jcs({"raw_bytes": [2, 0, 0, 0]}),
                "expect_jcs": canonical_jcs({"err": "E_UNSUPPORTED_VERSION"}),
            },
            # validate_envelope intentionally missing nok case so other non-constant findings exist!
            {
                "case_id": "c_005", "unit": "validate_envelope", "kind": "ok",
                "input_jcs": canonical_jcs({"header": {"version": 1, "flags": 0, "payload_len": 0}, "body": ""}),
                "expect_jcs": canonical_jcs(val_ok),
            },
        ],
    })
    outcome = audit(design, "Three language wire pipeline", drafted=True)
    assert any("parse_binary_header" in f.message and "output version is not 1" in f.message for f in outcome.findings)
    assert any("validate_envelope" in f.message for f in outcome.findings)

    contract_calls: list[str] = []

    class _StubProvider:
        cancel_event = None
        about = ""
        on_retry = None

        def call_json(self, role, system, user, shared="", label="", **kwargs):
            contract_calls.append(user)
            data = design.model_dump(mode="json")
            data["units"][0]["spec"] = data["units"][0]["spec"].rstrip() + " version is always 1."
            return data

    svc = PlannerService(tmp_path, StateDB(tmp_path / "state.db"), provider_for=lambda _sid: _StubProvider())
    payload: dict[str, Any] = {
        "session_id": "s_const",
        "request": "Three language wire pipeline",
        "constant_reports": [("parse_binary_header", "version", "1")],
    }
    stated, audited = svc._state_constants(payload, "GREENFIELD", design, outcome, set())
    assert len(contract_calls) == 1
    assert stated is not design
    assert "version is always 1." in stated.units[0].spec
    assert not any(
        "parse_binary_header" in f.message and "output version is not 1" in f.message
        for f in audited.findings
    )
    # Other unit's non-constant gap remains cleanly reported without losing parse_binary_header's confirmation.
    assert any("validate_envelope" in f.message for f in audited.findings)
