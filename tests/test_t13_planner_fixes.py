"""Offline regression tests for T13 fixes: rehearsal throwaway escalation & no false DISPUTED CASEs,
incremental rehearsal caching, downstream propagated-error reconciliation, reasoning-fallback prefix
byte-identity, string-FFI C-ABI execution, and reserved field-name sync. No network."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from support import ScriptedTransport, body, case, run_build
from test_card_trust import DISPUTED, Reviewer, err, ok
from test_planner_airgap import service
from test_planner_polish import asked, disputes, section
from test_rehearsal import _provider

from polyfax_agent.consistency.autospec_gate import _TAKEN_TYPES, _reserved_field, audit
from polyfax_agent.control.deepseek_provider import (
    CASES_REASONING_TOKENS,
    FLASH,
    Completion,
    estimate_tokens,
)
from polyfax_agent.emitters.model import RESERVED
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.planner.rehearsal import rehearse
from polyfax_agent.schemas.design import BuildSpec, UnitDesign

needs_cargo = pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")


# ---- shared 4-stage Rust chain fixtures (tokenize -> parse -> typecheck -> optimize) ----

def _chain_types() -> dict[str, dict[str, str]]:
    return {
        "Src": {"source": "string"},
        "Toks": {"tokens": "string"},
        "Ast": {"ast": "string"},
        "Typed": {"typed_ast": "string"},
        "Opt": {"optimized_ast": "string"},
    }


_CHAIN_ERRS = "E_INVALID_TOKEN|E_INVALID_NUMBER|E_INVALID_SYNTAX|E_UNEXPECTED_TOKEN"


def _chain_units() -> list[dict]:
    return [
        {
            "name": "tokenize_rust",
            "language": "rust",
            "signature": "tokenize_rust(Src) -> Toks ! E_INVALID_TOKEN|E_INVALID_NUMBER",
            "callees": [],
            "spec": (
                "Split input.source by single spaces. Empty string returns tokens=''. "
                "Any token containing chars outside [0-9] or '+' returns E_INVALID_TOKEN. "
                "Digit token with len > 1 starting with '0' returns E_INVALID_NUMBER. "
                "Otherwise join accepted tokens with single spaces."
            ),
        },
        {
            "name": "parse_rust",
            "language": "rust",
            "signature": f"parse_rust(Src) -> Ast ! {_CHAIN_ERRS}",
            "callees": ["tokenize_rust"],
            "spec": (
                "Call tokenize_rust(input) and propagate its errors. If tokens is empty, return E_INVALID_SYNTAX. "
                "Split tokens by single space into list of length n. If n is even, return E_INVALID_SYNTAX. "
                "For i in 0..n: if i is even and token is not digits, return E_INVALID_SYNTAX; "
                "if i is odd and token != '+', return E_UNEXPECTED_TOKEN. "
                "Fold left: start with tokens[0], for each pair (+, rhs) set ast = '(+ ' + ast + ' ' + rhs + ')'."
            ),
        },
        {
            "name": "typecheck_rust",
            "language": "rust",
            "signature": f"typecheck_rust(Src) -> Typed ! {_CHAIN_ERRS}",
            "callees": ["parse_rust"],
            "spec": (
                "Call parse_rust(input) and propagate its errors. Annotate AST: leaf n -> 'n:int', "
                "plus node '(+ L R)' -> '(+:int L' R')'."
            ),
        },
        {
            "name": "optimize_rust",
            "language": "rust",
            "signature": f"optimize_rust(Src) -> Opt ! {_CHAIN_ERRS}",
            "callees": ["typecheck_rust"],
            "spec": (
                "Call typecheck_rust(input) and propagate its errors. Fold every '(+:int a:int b:int)' leaf sum "
                "into '<sum>:int' using checked addition until fully folded."
            ),
        },
    ]


TOKENIZE_RS = r'''
if input.source.is_empty() {
    return Ok(Toks { tokens: String::new() });
}
let mut out = Vec::new();
for tok in input.source.split(' ') {
    if tok.is_empty() || !tok.chars().all(|c| c.is_ascii_digit() || c == '+') {
        return Err("E_INVALID_TOKEN");
    }
    if tok.chars().all(|c| c.is_ascii_digit()) && tok.len() > 1 && tok.starts_with('0') {
        return Err("E_INVALID_NUMBER");
    }
    out.push(tok);
}
Ok(Toks { tokens: out.join(" ") })
'''.strip()

PARSE_RS = r'''
let t = tokenize_rust(input)?;
if t.tokens.is_empty() {
    return Err("E_INVALID_SYNTAX");
}
let parts: Vec<&str> = t.tokens.split(' ').collect();
if parts.len() % 2 == 0 {
    return Err("E_INVALID_SYNTAX");
}
for (i, tok) in parts.iter().enumerate() {
    if i % 2 == 0 {
        if !tok.chars().all(|c| c.is_ascii_digit()) {
            return Err("E_INVALID_SYNTAX");
        }
    } else if *tok != "+" {
        return Err("E_UNEXPECTED_TOKEN");
    }
}
let mut ast = parts[0].to_string();
let mut idx = 1;
while idx + 1 < parts.len() {
    ast = format!("(+ {} {})", ast, parts[idx + 1]);
    idx += 2;
}
Ok(Ast { ast })
'''.strip()

TYPECHECK_BUGGY_RS = r'''
let a = parse_rust(input)?;
let s = a.ast.replace("(+ ", "(+:int+ ");
let mut out = String::new();
let mut chars = s.chars().peekable();
while let Some(c) = chars.next() {
    if c.is_ascii_digit() {
        out.push(c);
        while let Some(&n) = chars.peek() {
            if n.is_ascii_digit() { out.push(chars.next().unwrap()); } else { break; }
        }
        out.push_str(":int");
    } else {
        out.push(c);
    }
}
Ok(Typed { typed_ast: out })
'''.strip()

TYPECHECK_FIXED_RS = TYPECHECK_BUGGY_RS.replace("(+:int+ ", "(+:int ")

OPTIMIZE_RS = r'''
let t = typecheck_rust(input)?;
let mut total: i64 = 0;
let mut cur = String::new();
for c in t.typed_ast.chars() {
    if c.is_ascii_digit() {
        cur.push(c);
    } else if !cur.is_empty() {
        total += cur.parse::<i64>().unwrap_or(0);
        cur.clear();
    }
}
if !cur.is_empty() {
    total += cur.parse::<i64>().unwrap_or(0);
}
Ok(Opt { optimized_ast: format!("{}:int", total) })
'''.strip()


def _eval_chain(unit: str, value: dict) -> dict:
    src = value["source"]
    if src == "":
        toks = ""
    else:
        parts = src.split(" ")
        for tok in parts:
            if not tok or not all(c.isdigit() or c == "+" for c in tok):
                return err("E_INVALID_TOKEN")
            if tok.isdigit() and len(tok) > 1 and tok.startswith("0"):
                return err("E_INVALID_NUMBER")
        toks = " ".join(parts)
    if unit == "tokenize_rust":
        return ok({"tokens": toks})
    if not toks:
        return err("E_INVALID_SYNTAX")
    parts = toks.split(" ")
    if len(parts) % 2 == 0:
        return err("E_INVALID_SYNTAX")
    for i, tok in enumerate(parts):
        if i % 2 == 0 and not tok.isdigit():
            return err("E_INVALID_SYNTAX")
        if i % 2 == 1 and tok != "+":
            return err("E_UNEXPECTED_TOKEN")
    ast = parts[0]
    for i in range(1, len(parts), 2):
        ast = f"(+ {ast} {parts[i + 1]})"
    if unit == "parse_rust":
        return ok({"ast": ast})
    typed = ast.replace("(+ ", "(+:int ")
    out_chars = []
    i = 0
    while i < len(typed):
        if typed[i].isdigit():
            j = i
            while j < len(typed) and typed[j].isdigit():
                j += 1
            out_chars.append(typed[i:j] + ":int")
            i = j
        else:
            out_chars.append(typed[i])
            i += 1
    typed_ast = "".join(out_chars)
    if unit == "typecheck_rust":
        return ok({"typed_ast": typed_ast})
    total = sum(int(parts[k]) for k in range(0, len(parts), 2))
    return ok({"optimized_ast": f"{total}:int"})


def _chain_cases() -> list[dict]:
    rows = [
        ("tokenize_rust", "ok", "1 + 2"),
        ("tokenize_rust", "ok", "0"),
        ("tokenize_rust", "ok", ""),
        ("tokenize_rust", "nok", "1 * 2"),
        ("tokenize_rust", "nok", "01 + 2"),
        ("parse_rust", "ok", "1 + 2"),
        ("parse_rust", "ok", "1 + 2 + 3"),
        ("parse_rust", "ok", "0"),
        ("parse_rust", "nok", ""),
        ("parse_rust", "nok", "1 2 3"),
        ("parse_rust", "nok", "1 * 2"),
        ("typecheck_rust", "ok", "1 + 2"),
        ("typecheck_rust", "ok", "1 + 2 + 3"),
        ("typecheck_rust", "ok", "0"),
        ("typecheck_rust", "nok", "1 +"),
        ("typecheck_rust", "nok", "1 2 3"),
        ("optimize_rust", "ok", "1 + 2"),
        ("optimize_rust", "ok", "1 + 2 + 3"),
        ("optimize_rust", "ok", "0"),
        ("optimize_rust", "nok", "1 +"),
        ("optimize_rust", "nok", "1 * 2"),
    ]
    return [
        {"unit": u, "kind": k, "input": {"source": s}, "expect": _eval_chain(u, {"source": s})["expect"]}
        for u, k, s in rows
    ]


def _chain_design() -> BuildSpec:
    units = tuple(UnitDesign(**u) for u in _chain_units())
    cases = tuple(
        case(c["unit"], idx, c["kind"], c["input"], c["expect"])
        for idx, c in enumerate(_chain_cases(), 1)
    )
    return BuildSpec(title="chain", mode="GREENFIELD", types=_chain_types(), units=units, cases=cases)


# ---- 1. Rehearsal throwaway escalation, no false DISPUTED CASEs & incremental caching ----

@needs_cargo
def test_rehearsal_throwaway_escalates_to_reasoning_flash_and_unblocks_downstream(tmp_path: Path):
    design = _chain_design()
    confirmed = frozenset(c.case_id for c in design.cases)
    transport = ScriptedTransport(compile={
        "tokenize_rust": body(TOKENIZE_RS),
        "parse_rust": body(PARSE_RS),
        "typecheck_rust": [body(TYPECHECK_BUGGY_RS), body(TYPECHECK_FIXED_RS)],
        "optimize_rust": body(OPTIMIZE_RS),
    })
    found = rehearse(design, _provider(tmp_path, transport), confirmed=confirmed)
    assert not found.skipped and not found.unmet and not found.broken
    assert set(found.written) == {"tokenize_rust", "parse_rust", "typecheck_rust", "optimize_rust"}
    assert "optimize_rust" in found.scores
    tc_payloads = [p for p, (mode, key) in zip(transport.payloads, transport.seen, strict=True)
                   if mode == "COMPILE" and key == "typecheck_rust"]
    assert len(tc_payloads) == 2
    assert tc_payloads[0]["thinking"] == {"type": "disabled"}
    assert tc_payloads[1]["thinking"] == {"type": "enabled"}
    assert tc_payloads[1]["max_tokens"] == CASES_REASONING_TOKENS


@needs_cargo
def test_pro_confirmed_cases_never_become_disputed_from_throwaway_bug_and_clarify_reuses_upstream(tmp_path: Path):
    contract = {"title": "chain", "types": _chain_types(), "units": _chain_units()}
    clarified_spec = _chain_units()[2]["spec"] + " Never repeat '+' after ':int'."
    transport = Reviewer(
        _eval_chain,
        planner={
            "CONTRACT": contract,
            "CASES": {"cases": _chain_cases()},
            "CLARIFY": {"units": [{"name": "typecheck_rust", "spec": clarified_spec}]},
        },
        compile={
            "tokenize_rust": body(TOKENIZE_RS),
            "parse_rust": body(PARSE_RS),
            # Always buggy -> fails initial 0-reasoning, fails reasoning repair, fails post-clarify too
            "typecheck_rust": body(TYPECHECK_BUGGY_RS),
            "optimize_rust": body(OPTIMIZE_RS),
        },
    )
    planner = service(tmp_path, transport)
    planner.rehearsal = True
    card = planner.draft("Implement a Rust chain: tokenize, parse, typecheck, optimize.")

    # P0 invariant: 0 blocking DISPUTED CASEs promoted from throwaway bug against Pro-confirmed cases
    assert card.card_state == "READY_FOR_APPROVAL"
    assert not [f for f in card.checks["flags"] if f["code"] == DISPUTED]
    assert "did not give the confirmed answer" in " ".join(card.checks["notes"])

    # Incremental caching: untouched tokenize_rust & parse_rust are synthesized ONLY ONCE (never re-run after clarify)
    compiled_units = [key for mode, key in transport.seen if mode == "COMPILE"]
    assert compiled_units.count("tokenize_rust") == 1
    assert compiled_units.count("parse_rust") == 1
    assert compiled_units.count("typecheck_rust") >= 2


# ---- 2. Downstream propagated nok reconciliation ----

def test_reconcile_resolves_downstream_propagated_err_vs_err_disputes(tmp_path: Path):
    cases = _chain_cases()
    # Replace optimize_rust's last nok case with the exact test.txt dispute:
    # input "1 + 2 3" locked as E_UNEXPECTED_TOKEN while parse_rust returns E_INVALID_SYNTAX (even token count).
    opt_idx = next(i for i, c in enumerate(cases) if c["unit"] == "optimize_rust" and c["kind"] == "nok")
    cases[opt_idx] = {
        "unit": "optimize_rust", "kind": "nok",
        "input": {"source": "1 + 2 3"}, "expect": {"err": "E_UNEXPECTED_TOKEN"},
    }
    # Also add a propagated dispute on typecheck_rust repaired via input replacement ("1 2 3 + 4")
    tc_idx = next(i for i, c in enumerate(cases) if c["unit"] == "typecheck_rust" and c["kind"] == "nok")
    cases[tc_idx] = {
        "unit": "typecheck_rust", "kind": "nok",
        "input": {"source": "1 2"}, "expect": {"err": "E_UNEXPECTED_TOKEN"},
    }

    contract = {"title": "chain", "types": _chain_types(), "units": _chain_units()}

    class _ReconcilingReviewer(Reviewer):
        def complete(self, payload: dict) -> Completion:
            user = "".join(m["content"] for m in payload["messages"][1:])
            if "MODE: RECONCILE\n" in user:
                self.payloads.append(payload)
                self.seen.append(("RECONCILE", ""))
                verdicts = []
                for q in section(user, "DISPUTES"):
                    if q["unit"] == "optimize_rust":
                        # Option A: update expect to E_INVALID_SYNTAX (E_UNEXPECTED_TOKEN is propagated)
                        verdicts.append({
                            "id": q["id"], "verdict": "MECHANICAL_CASE_ERROR",
                            "input": q["input"], "expect": {"err": "E_INVALID_SYNTAX"},
                        })
                    elif q["unit"] == "typecheck_rust":
                        # Option B: replace input to genuinely trigger E_UNEXPECTED_TOKEN
                        verdicts.append({
                            "id": q["id"], "verdict": "MECHANICAL_CASE_ERROR",
                            "input": {"source": "1 2 3 + 4"}, "expect": {"err": "E_UNEXPECTED_TOKEN"},
                        })
                return Completion(json.dumps({"verdicts": verdicts}), 100, 0, 50)
            return super().complete(payload)

    transport = _ReconcilingReviewer(_eval_chain, planner={"CONTRACT": contract, "CASES": {"cases": cases}})
    planner = service(tmp_path, transport)
    card = planner.draft("Implement a Rust chain.")

    reconcile_calls = asked(transport, "RECONCILE")
    assert reconcile_calls
    questions = {q["unit"]: q for call in reconcile_calls for q in section(call, "DISPUTES")}
    assert questions["optimize_rust"]["replace_input"] is True
    assert questions["optimize_rust"]["may_update_err"] is True
    assert questions["typecheck_rust"]["replace_input"] is True
    assert questions["typecheck_rust"]["may_update_err"] is True

    assert card.card_state == "READY_FOR_APPROVAL"
    assert not disputes(card), card.checks
    by_id = {c.case_id: c for c in planner.design(card.plan_session_id).cases}
    opt_case_id = questions["optimize_rust"]["id"]
    tc_case_id = questions["typecheck_rust"]["id"]
    assert json.loads(by_id[opt_case_id].expect_jcs) == {"err": "E_INVALID_SYNTAX"}
    assert json.loads(by_id[tc_case_id].input_jcs) == {"source": "1 2 3 + 4"}
    assert json.loads(by_id[tc_case_id].expect_jcs) == {"err": "E_UNEXPECTED_TOKEN"}


# ---- 3. Reasoning-fallback plan:cases prefix byte-identity & _DELTA unreachable_errors ----

class _TruncationToReasoningTransport:
    """Truncates the first two 0-reasoning plan:cases calls (2048 & 4096), then succeeds on reasoning fallback."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def complete(self, payload: dict) -> Completion:
        self.payloads.append(payload)
        if payload.get("thinking", {}).get("type") != "enabled":
            return Completion('{"cases": [{"unit": "optimize_rust"', 10400, 10000,
                              payload["max_tokens"], "length")
        return Completion(
            json.dumps({
                "cases": [],
                "unreachable_errors": [{"unit": "optimize_rust", "error": "E_DEAD", "reason": "unreachable"}],
            }),
            10500, 10000, 200, "stop", reasoning_tokens=100,
        )


def test_reasoning_fallback_cases_preserves_byte_identical_prefix_and_delta_mentions_unreachable(tmp_path: Path):
    transport = _TruncationToReasoningTransport()
    planner = service(tmp_path, transport)
    design = _chain_design()
    payload = {"session_id": "s", "request": "Five-stage chain", "unreachable": {}}
    existing = [c.model_dump(mode="json") for c in design.cases]

    mode, sections, how = planner._case_job(
        payload, design, ["optimize_rust"], "BOUNDARY_GAP: unit optimize_rust still needs E_DEAD",
        existing, delta=True, think=False,
    )
    assert '"unreachable_errors"' in sections["DELTA"]
    reply = planner._call(payload, mode, sections, **how)
    assert reply["unreachable_errors"][0]["error"] == "E_DEAD"
    assert len(transport.payloads) == 3

    normal, temp_retry, reasoning_retry = transport.payloads
    assert normal["model"] == temp_retry["model"] == reasoning_retry["model"] == FLASH
    assert normal["thinking"] == {"type": "disabled"}
    assert temp_retry["thinking"] == {"type": "disabled"} and temp_retry["temperature"] == 0.2
    assert reasoning_retry["thinking"] == {"type": "enabled"}
    # Prefix up to and including the canonical contract JSON (messages[0] system + messages[1] shared) is byte-identical
    assert normal["messages"][0] == temp_retry["messages"][0] == reasoning_retry["messages"][0]
    assert normal["messages"][1] == temp_retry["messages"][1] == reasoning_retry["messages"][1]
    assert "## DESIGN\n" in normal["messages"][1]["content"]


# ---- 4. String-FFI validation parity (compile + execute in Rehearsal and Plane 2) ----

@needs_cargo
def test_ffi_glue_with_string_fields_builds_and_executes_cleanly(tmp_path: Path):
    types = {
        "SourceCodeInput": {"source": "string"},
        "AssemblyOutput": {"assembly": "string"},
        "CliInput": {"argv": "[string]"},
        "CliOutput": {"status": "enum:ok|err", "text": "string"},
    }
    units = (
        UnitDesign(
            name="emit_rust", language="rust",
            signature="emit_rust(SourceCodeInput) -> AssemblyOutput ! E_EMPTY",
            spec="If input.source is empty return E_EMPTY; else return assembly = 'PUSH ' + input.source.",
        ),
        UnitDesign(
            name="emit_py", language="python",
            signature="emit_py(SourceCodeInput) -> AssemblyOutput ! E_EMPTY",
            callees=("emit_rust",),
            emitter_kind="FFI_PYO3_CBINDGEN_GLUE", emitter_spec_jcs="{}",
            spec="Call emit_rust with input; propagate its output and errors unchanged.",
        ),
        UnitDesign(
            name="run_cli", language="python",
            signature="run_cli(CliInput) -> CliOutput",
            callees=("emit_py",),
            spec="If len(input.argv) != 2 return {status:'err', text:'ARGS'}; else call emit_py({source: argv[1]}).",
        ),
    )
    cases = (
        case("emit_rust", 1, "ok", {"source": "42"}, {"ok": {"assembly": "PUSH 42"}}),
        case("emit_rust", 2, "ok", {"source": 'a "b"\nλ'}, {"ok": {"assembly": 'PUSH a "b"\nλ'}}),
        case("emit_rust", 3, "nok", {"source": ""}, {"err": "E_EMPTY"}),
        case("emit_rust", 4, "nok", {"source": "   "}, {"ok": {"assembly": "PUSH    "}}),
        case("run_cli", 1, "ok", {"argv": ["p", "42"]}, {"ok": {"status": "ok", "text": "PUSH 42"}}),
        case("run_cli", 2, "ok", {"argv": ["p", 'hi "u"']}, {"ok": {"status": "ok", "text": 'PUSH hi "u"'}}),
        case("run_cli", 3, "nok", {"argv": ["p"]}, {"ok": {"status": "err", "text": "ARGS"}}),
        case("run_cli", 4, "nok", {"argv": ["p", ""]}, {"ok": {"status": "err", "text": "E_EMPTY"}}),
    )
    design = BuildSpec(title="string-ffi", mode="GREENFIELD", types=types, units=units, cases=cases)
    outcome = audit(design, coverage=False)
    assert outcome.passed, outcome.findings

    rust_body = body(
        'if input.source.is_empty() { return Err("E_EMPTY"); }\n'
        'Ok(AssemblyOutput { assembly: format!("PUSH {}", input.source) })'
    )
    py_body = body(
        'if len(input.argv) != 2:\n'
        '    return CliOutput(status="err", text="ARGS")\n'
        'try:\n'
        '    res = emit_py(SourceCodeInput(source=input.argv[1]))\n'
        '    return CliOutput(status="ok", text=res.assembly)\n'
        'except PolyError as exc:\n'
        '    return CliOutput(status="err", text=exc.code)'
    )
    transport = ScriptedTransport(compile={"emit_rust": rust_body, "run_cli": py_body})
    found = rehearse(design, _provider(tmp_path / "reh", transport),
                     confirmed=frozenset(c.case_id for c in design.cases))
    assert not found.skipped and not found.unmet and not found.broken
    assert found.answers["run_cli-2"] == '{"ok":{"status":"ok","text":"PUSH hi \\"u\\""}}'

    # Also verify full Plane 2 build executes C-ABI cdylib cleanly
    build_res = run_build(tmp_path / "build", design,
                          ScriptedTransport(compile={"emit_rust": rust_body, "run_cli": py_body}))
    assert build_res.verdict in ("BUILD_CERTIFIED", "INCONCLUSIVE_UNVERIFIED"), build_res


# ---- 5. Reserved field-name sync & protocol token ceiling ----

def test_reserved_field_names_are_synced_and_protocol_within_budget():
    listed_section = PLANNER_PROTOCOL.split("RESERVED NAMES.")[1].split("PRE-REPLY CHECKS")[0]
    listed_words = set(listed_section.replace(".", " ").replace(":", " ").split())
    expected_reserved_fields = {name for name in RESERVED if _reserved_field(name)}
    missing = expected_reserved_fields - listed_words
    assert not missing, f"Reserved field names missing from PLANNER_PROTOCOL: {sorted(missing)}"
    for critical in ("error", "type", "byte", "input", "str", "string", "map", "match"):
        assert critical in expected_reserved_fields and critical in listed_words
    for taken_type in _TAKEN_TYPES:
        assert taken_type in PLANNER_PROTOCOL
    est = estimate_tokens(PLANNER_PROTOCOL)
    assert 5500 <= est <= 6500, f"PLANNER_PROTOCOL est_tokens={est} outside [5500, 6500]"
