"""Audit #5 regressions (DBX3-01 to DBX3-15). No network and no model: replies are scripted."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from support import QUOTA_PYTHON, ScriptedTransport, body, case, quota_design, run_build
from test_builder_pivot import CLAIM, OTHER_SIDE, contradictory

from polyfax_agent.cli import main
from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import lane_for, workspace_from_design
from polyfax_agent.control.inner_wave_loop import salvage_inputs
from polyfax_agent.control.protocol import POLYFAX_IMMUTABLE_COMPILER_PROTOCOL
from polyfax_agent.emitters.router import BACKENDS, render_unit
from polyfax_agent.export.packager import _added_lines
from polyfax_agent.overlay.workspace import Runner, UnitCode, materialize, wire_reply
from polyfax_agent.planner.action_card_service import survivor_summary
from polyfax_agent.planner.card_checks import input_counts, review_questions, review_results
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.schemas.errors import PolyfaxExitCode, PreflightError
from polyfax_agent.service.plan_service import PlanService
from polyfax_agent.verify_core import dual_falsifier, mutation_audit
from polyfax_agent.verify_core.compare import values_equal

LANGUAGES = ("python", "rust", "cpp20", "go", "typescript", "javascript")
NEEDS_ALL = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3", "g++", "go", "node")),
                               reason="needs cargo, python3, g++, go and node")


def materialized(design: BuildSpec, root, bodies: dict[str, str | UnitCode] | None = None):
    """A built workspace: deterministic units are emitted, the others take the given body or else the sentinel."""
    workspace = workspace_from_design(design)
    code = {name: b if isinstance(b, UnitCode) else UnitCode(b) for name, b in (bodies or {}).items()}
    materialize(workspace, root / "tree", code)
    runner = Runner(Sandbox(root / "sandbox"))
    outcome = runner.build(workspace, root / "tree")
    assert outcome.ok, outcome
    return workspace, runner, root / "tree"


def placeholder_case(unit: str) -> OracleCase:
    return OracleCase(case_id="c1", unit=unit, kind="ok", input_jcs="{}", expect_jcs='{"ok":{}}')


# -- DBX3-01: the TypeScript sentinel skeleton type-checks under a real tsc --------------------------------------

def typescript_design() -> BuildSpec:
    units = (UnitDesign(name="core", language="rust", signature="core(In) -> Out ! E_NEG"),
             UnitDesign(name="label", language="typescript", signature="label(In) -> Out ! E_NEG", callees=("core",)),
             UnitDesign(name="total", language="typescript", signature="total(Out) -> Sum", callees=()))
    return BuildSpec(title="ts skeleton", types={"In": {"n": "int"}, "Out": {"v": "int"}, "Sum": {"s": "int"}},
                     units=units, cases=(placeholder_case("core"),))


def test_typescript_sentinel_ends_control_flow():
    workspace = workspace_from_design(typescript_design())
    _, content = render_unit(workspace, workspace.units["label"], None)
    assert 'process.exit(254); throw new Error("polyfax sentinel");' in content and "polyfax_sentinel:" in content


@pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("cargo") and shutil.which("node")),
                    reason="needs tsc, cargo and node")
def test_typescript_sentinel_skeleton_builds_under_real_tsc(tmp_path):
    workspace, runner, tree = materialized(typescript_design(), tmp_path)
    done = subprocess.run(["tsc", "-p", "ts/tsconfig.json"], cwd=tree, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0 and "TS2355" not in done.stdout, done.stdout
    # The sentinel still traps with its own exit status.
    reply = runner.run_cases(workspace, tree, [{"unit": "label", "input": {"n": 1}}])[0]
    assert reply == {"sentinel": True}


# -- DBX3-03: U+2028, U+2029 and U+0085 are data on the NDJSON wire ------------------------------------------------

SEPARATORS = ["a\u2028b", "a\u2029b", "a\u0085b", "\u2028\u2029\u0085"]
RELAYED = [name for name in LANGUAGES if name != "python"]


def separator_design() -> BuildSpec:
    echoes = [UnitDesign(name=f"echo_{lang}", language=lang, signature=f"echo_{lang}(Msg) -> Msg",
                         emitter_kind="DATA_SCHEMA_CODEC") for lang in LANGUAGES]
    relays = [UnitDesign(name=f"relay_{lang}", language="python", signature=f"relay_{lang}(Msg) -> Msg",
                         callees=(f"echo_{lang}",)) for lang in RELAYED]
    return BuildSpec(title="separators", types={"Msg": {"text": "string"}}, units=tuple(echoes + relays),
                     cases=(placeholder_case("echo_python"),))


@pytest.fixture(scope="module")
def separators(tmp_path_factory):
    bodies = {f"relay_{lang}": f"return echo_{lang}(input)" for lang in RELAYED}
    return materialized(separator_design(), tmp_path_factory.mktemp("separators"), bodies)


@NEEDS_ALL
def test_line_separators_round_trip_in_every_language_and_through_the_python_bridge(separators):
    workspace, runner, tree = separators
    units = [f"echo_{lang}" for lang in LANGUAGES] + [f"relay_{lang}" for lang in RELAYED]
    cases = [{"unit": unit, "input": {"text": text}} for unit in units for text in SEPARATORS]
    for item, reply in zip(cases, runner.run_cases(workspace, tree, cases), strict=True):
        assert reply == {"ok": item["input"]}, (item, reply)


@NEEDS_ALL
def test_every_dispatcher_reads_raw_line_separators_as_data(separators):
    """A bridge in another language sends these characters unescaped, so each dispatcher must not split on them."""
    workspace, runner, tree = separators
    for language in LANGUAGES:
        sent = "".join(json.dumps({"id": i, "unit": f"echo_{language}", "input": {"text": text}},
                                  ensure_ascii=False) + "\n" for i, text in enumerate(SEPARATORS))
        done = runner.launch(BACKENDS[language].run_argv(), tree, stdin=sent)
        got = [json.loads(line) for line in done.stdout.split("\n") if line]
        assert [r.get("ok") for r in got] == [{"text": text} for text in SEPARATORS], (language, done.stdout[:400])


def test_the_patch_leak_scan_reads_past_a_line_separator():
    added = _added_lines("+++ b/x\n+safe\u2028hidden_after_separator\n-gone\n".encode())
    assert added == "safe\u2028hidden_after_separator"


# -- DBX3-02: floats compare by relative error only --------------------------------------------------------------

def test_tiny_floats_are_not_all_equal():
    assert not values_equal(1e-20, 0.0)
    assert not values_equal(-3e-12, 4e-12)
    assert not values_equal(5e-13 * 2, 9e-300)
    assert not values_equal({"y": [1e-20]}, {"y": [0.0]})
    assert values_equal(1.0, 1.0 + 1e-13)
    assert values_equal(1e-20, 1e-20 * (1 + 1e-13))
    assert values_equal(1e-20, 0.0, abs_tol=1e-12)  # only when a caller asks for it


def tiny_design(expected: list[tuple[float, float, float]]) -> BuildSpec:
    spec = json.dumps({"numeric": "float", "outputs": {"y": {"op": "mul", "args": [{"var": "a"}, {"var": "b"}]}}})
    unit = UnitDesign(name="tiny_mul", language="python", signature="tiny_mul(In) -> Out",
                      emitter_kind="NUMERICAL_MATH_KERNEL", emitter_spec_jcs=spec)
    cases = tuple(case("tiny_mul", i, "ok", {"a": a, "b": b}, {"ok": {"y": y}})
                  for i, (a, b, y) in enumerate(expected))
    return BuildSpec(title="tiny", types={"In": {"a": "float", "b": "float"}, "Out": {"y": "float"}},
                     units=(unit,), cases=cases)


@pytest.mark.parametrize("wrong", [(1e-20, 1.0, 0.0), (-3e-12, 1.0, 4e-12), (5e-13, 2.0, 9e-300)])
def test_a_wrong_tiny_float_is_never_certified(tmp_path, wrong):
    result = run_build(tmp_path, tiny_design([(2.0, 3.0, 6.0), wrong]))
    assert result.exit_code != PolyfaxExitCode.BUILD_CERTIFIED and result.verdict != "BUILD_CERTIFIED"


def test_a_right_tiny_float_is_certified(tmp_path):
    result = run_build(tmp_path, tiny_design([(2.0, 3.0, 6.0), (1e-20, 1.0, 1e-20), (-3e-12, 1.0, -3e-12)]))
    assert result.exit_code == PolyfaxExitCode.BUILD_CERTIFIED, result


# -- DBX3-04: output that is not valid Unicode fails closed ------------------------------------------------------

HEAD_CUTS = {  # the first byte or UTF-16 unit of a string: half a character for anything outside ASCII or the BMP
    "cpp20": ('if (input.text.empty() || input.text[0] == \'!\') throw PolyError("E_EMPTY");\n'
              "Msg out; out.text = input.text.substr(0, 1);\n"
              "return out;"),
    "go": 'if input.Text == "" || input.Text[0] == \'!\' {\n\tvar out Msg\n\treturn out, PolyError("E_EMPTY")\n}\n'
          "return Msg{Text: input.Text[:1]}, nil",
    "javascript": 'if (!input.text) throw new PolyError("E_EMPTY");\nreturn { text: input.text.slice(0, 1) };',
    "typescript": 'if (!input.text) throw new PolyError("E_EMPTY");\nreturn { text: input.text.slice(0, 1) };',
    "python": 'if not input.text:\n    raise PolyError("E_EMPTY")\nreturn Msg(text=chr(0xD800))',
}


def head_unit(language: str) -> UnitDesign:
    return UnitDesign(name=f"head_{language}", language=language, signature=f"head_{language}(Msg) -> Msg ! E_EMPTY")


@NEEDS_ALL
def test_broken_text_is_a_schema_violation_not_a_different_answer(tmp_path):
    design = BuildSpec(title="cuts", types={"Msg": {"text": "string"}},
                       units=tuple(head_unit(name) for name in HEAD_CUTS), cases=(placeholder_case("head_go"),))
    workspace, runner, tree = materialized(design, tmp_path, {f"head_{n}": b for n, b in HEAD_CUTS.items()})
    cases = [{"unit": f"head_{n}", "input": {"text": "\U0001f680x"}} for n in HEAD_CUTS]
    for item, reply in zip(cases, runner.run_cases(workspace, tree, cases), strict=True):
        assert set(reply) == {"schema_violation"}, (item["unit"], reply)


@pytest.mark.parametrize("language", ["cpp20", "go"])
def test_a_unit_that_cuts_characters_apart_never_certifies(tmp_path, language):
    if not shutil.which("g++" if language == "cpp20" else "go"):
        pytest.skip("toolchain missing")
    name = f"head_{language}"
    cases = tuple(case(name, i, "ok" if "ok" in expect else "nok", {"text": text}, expect) for i, (text, expect) in
                  enumerate([("", {"err": "E_EMPTY"}), ("!a", {"err": "E_EMPTY"}), ("abc", {"ok": {"text": "a"}}),
                   ("xy", {"ok": {"text": "x"}})]))
    design = BuildSpec(title="cut", types={"Msg": {"text": "string"}}, units=(head_unit(language),), cases=cases)
    script = ScriptedTransport(compile={name: body(HEAD_CUTS[language])})
    result = run_build(tmp_path, design, script)
    assert result.exit_code != PolyfaxExitCode.BUILD_CERTIFIED, result
    assert "not valid UTF-8" in result.message or "SCHEMA_VIOLATION" in result.message.upper(), result.message


def test_the_harness_decodes_wire_replies_strictly():
    assert wire_reply(b'{"id":1,"ok":{"t":"\xc3\xa9"}}') == (1, {"ok": {"t": "\u00e9"}})
    assert set(wire_reply(b'{"id":1,"ok":{"t":"\xc8"}}')[1]) == {"schema_violation"}
    assert set(wire_reply(b'{"id":1,"ok":{"t":"\\ud800"}}')[1]) == {"schema_violation"}
    assert wire_reply(b'{"id":1,"ok":{"t":"\\ud83d\\ude80"}}') == (1, {"ok": {"t": "\U0001f680"}})
    assert wire_reply(b"not json") is None and wire_reply(b"[1]") is None


# -- DBX3-04: units that share one contract are compared ---------------------------------------------------------

ABS_SPEC = "If n is 0 or 13 fail with E_ZERO. Otherwise v is the absolute value of n."
ABS_RIGHT = {"rust": 'if input.n == 0 || input.n == 13 { return Err("E_ZERO"); }\nOk(Out { v: input.n.abs() })',
             "python": 'if input.n in (0, 13):\n    raise PolyError("E_ZERO")\nreturn Out(v=abs(input.n))'}
ABS_WRONG_PY = 'if input.n in (0, 13):\n    raise PolyError("E_ZERO")\nreturn Out(v=input.n)'  # wrong below zero only


def abs_design(spec_b: str = ABS_SPEC) -> BuildSpec:
    units, cases = [], []
    for name, language, spec in (("a_abs", "rust", ABS_SPEC), ("b_abs", "python", spec_b)):
        units.append(UnitDesign(name=name, language=language, signature=f"{name}(In) -> Out ! E_ZERO", spec=spec))
        cases += [case(name, i, kind, {"n": n}, expect) for i, (kind, n, expect) in enumerate(
            [("nok", 0, {"err": "E_ZERO"}), ("nok", 13, {"err": "E_ZERO"}), ("ok", 5, {"ok": {"v": 5}}),
             ("ok", 7, {"ok": {"v": 7}}), ("ok", 12, {"ok": {"v": 12}}), ("ok", 14, {"ok": {"v": 14}})])]
    return BuildSpec(title="siblings", types={"In": {"n": "int"}, "Out": {"v": "int"}}, units=tuple(units),
                     cases=tuple(cases))


def test_siblings_that_disagree_refuse_the_build(tmp_path):
    script = ScriptedTransport(compile={"a_abs": body(ABS_RIGHT["rust"]), "b_abs": body(ABS_WRONG_PY)})
    result = run_build(tmp_path, abs_design(), script)
    assert result.exit_code == PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, result
    assert "SIBLING_DIVERGENCE" in result.message, result.message


def test_a_sibling_disagreement_is_repaired_whichever_side_is_wrong(tmp_path):
    # The unit asked first is the correct one, so it answers with the same body; the other side is asked next.
    script = ScriptedTransport(compile={"a_abs": body(ABS_RIGHT["rust"]),
                                        "b_abs": [body(ABS_WRONG_PY), body(ABS_RIGHT["python"])]})
    result = run_build(tmp_path, abs_design(), script)
    assert result.exit_code == PolyfaxExitCode.BUILD_CERTIFIED, result
    asked = [key for mode, key in script.seen if mode == "COMPILE"]
    assert asked.count("a_abs") == 2 and asked.count("b_abs") == 2, asked


def test_units_with_different_contracts_are_not_compared(tmp_path):
    script = ScriptedTransport(compile={"a_abs": body(ABS_RIGHT["rust"]), "b_abs": body(ABS_WRONG_PY)})
    result = run_build(tmp_path, abs_design("If n is 0 or 13 fail with E_ZERO. Otherwise v is n itself."), script)
    assert result.exit_code == PolyfaxExitCode.BUILD_CERTIFIED, result


# -- DBX3-07: a string's length counts code points ---------------------------------------------------------------

LIMITS = {
    "python": 'if len(input.text) > 200:\n    raise PolyError("E_LONG")\nreturn input',
    "rust": 'if input.text.chars().count() > 200 { return Err("E_LONG"); }\nOk(input)',
    "cpp20": "std::size_t n = 0;\nfor (unsigned char b : input.text) n += (b & 0xC0) != 0x80;\n"
             'if (n > 200) throw PolyError("E_LONG");\nreturn input;',
    "go": UnitCode('if utf8.RuneCountInString(input.Text) > 200 {\n\tvar out Msg\n\treturn out, PolyError("E_LONG")\n}'
                   "\nreturn input, nil", ("unicode/utf8",)),
    "typescript": 'if ([...input.text].length > 200) throw new PolyError("E_LONG");\nreturn input;',
    "javascript": 'if ([...input.text].length > 200) throw new PolyError("E_LONG");\nreturn input;',
}


@NEEDS_ALL
def test_the_stated_length_idioms_count_an_emoji_once_in_every_language(tmp_path):
    units = tuple(UnitDesign(name=f"limit_{n}", language=n, signature=f"limit_{n}(Msg) -> Msg ! E_LONG")
                  for n in LIMITS)
    design = BuildSpec(title="limits", types={"Msg": {"text": "string"}}, units=units,
                       cases=(placeholder_case("limit_go"),))
    workspace, runner, tree = materialized(design, tmp_path, {f"limit_{n}": b for n, b in LIMITS.items()})
    cases = [{"unit": f"limit_{n}", "input": {"text": "\U0001f680" * size}} for n in LIMITS for size in (101, 200, 201)]
    for item, reply in zip(cases, runner.run_cases(workspace, tree, cases), strict=True):
        long = len(item["input"]["text"]) > 200
        assert reply == ({"err": "E_LONG"} if long else {"ok": item["input"]}), (item["unit"], reply.keys())
    for idiom in ("len(s)", "s.chars().count()", "[...s].length", "utf8.RuneCountInString(s)", "(b & 0xC0) != 0x80"):
        assert idiom in POLYFAX_IMMUTABLE_COMPILER_PROTOCOL, idiom


def test_the_fuzzer_pool_holds_astral_and_line_separator_strings():
    for wanted in ("\U0001f680", "\U0001f680" * 4, "a\u2028b", "a\u2029b", "a\u0085b"):
        assert wanted in dual_falsifier._STRINGS, wanted


# -- DBX3-15: a mutant that only crashed is named apart from one no case noticed ---------------------------------

def test_crash_only_mutants_are_told_apart_and_scored_as_before():
    source = ('if input.n < 0:\n    raise PolyError("E_NEG")\nif input.n > 10:\n    return Out(v=10)\n'
              "return Out(v=input.n + 1)")
    outcomes: list[str] = []

    def evaluate(mutants):
        outcomes.extend(["crash_kill", "survived"] + ["contract_kill"] * (len(mutants) - 2))
        return outcomes

    report = mutation_audit.audit("python", source, ("E_NEG",), 1.0, evaluate)
    assert report.total > 2 and report.crash_only_kills == 1
    assert report.eff_ms == round((report.total - 2) / report.total, 6)
    assert [s.endswith(mutation_audit.CRASH_ONLY) for s in report.survivors] == [True, False]
    text = mutation_audit.survivor_report(report.survivors)
    assert text.startswith("survivors: ") and "; crash-only, not counted: " in text
    assert report.survivors[0].split()[0] in text.split("crash-only, not counted: ")[1]
    plain = survivor_summary([s.removesuffix(mutation_audit.CRASH_ONLY) for s in report.survivors])
    assert survivor_summary(report.survivors) == plain


# -- DBX3-05: a repair that only adds an import is a new body ----------------------------------------------------

GO_LABEL = ('if input.N < 0 {\n\treturn Out{}, PolyError("E_NEG")\n}\n'
            'return Out{Label: "n=" + strconv.FormatInt(input.N, 10)}, nil')


@pytest.mark.skipif(not shutil.which("go"), reason="go missing")
def test_adding_only_the_missing_import_is_compiled(tmp_path):
    cases = tuple(case("label", i, kind, {"n": n}, expect) for i, (kind, n, expect) in enumerate(
        [("ok", 1, {"ok": {"label": "n=1"}}), ("ok", 0, {"ok": {"label": "n=0"}}),
         ("ok", 250, {"ok": {"label": "n=250"}}), ("nok", -1, {"err": "E_NEG"}), ("nok", -7, {"err": "E_NEG"})]))
    unit = UnitDesign(name="label", language="go", signature="label(In) -> Out ! E_NEG",
                      spec='If n < 0 fail E_NEG. label is "n=" followed by n.')
    design = BuildSpec(title="label", types={"In": {"n": "int"}, "Out": {"label": "string"}}, units=(unit,),
                       cases=cases)
    script = ScriptedTransport(compile={"label": [body(GO_LABEL), body(GO_LABEL, ("strconv",))]})
    result = run_build(tmp_path, design, script)
    assert result.exit_code == PolyfaxExitCode.BUILD_CERTIFIED, result.message
    assert not [e for e in result.events if e["type"] == "rung0_block"]


# -- DBX3-06: a contradiction is recognised however the architect writes the ids ---------------------------------

SAME_SIDE_AGAIN = "spare = input.limit\n" + QUOTA_PYTHON  # another body that fails only the impossible case


@pytest.mark.parametrize("claim, second", [
    (CLAIM, OTHER_SIDE),
    ({**CLAIM, "case_ids": ["case check_quota-10", "case check_quota-1"]}, OTHER_SIDE),
    ({**CLAIM, "case_ids": ['"check_quota-10"', 'id="check_quota-1"']}, OTHER_SIDE),
    ({**CLAIM, "case_ids": [" case_id=check_quota-10 ", "'check_quota-1'"]}, OTHER_SIDE),
    ({**CLAIM, "case_ids": [], "contract_clause": "Reject amount <= 0 with E_AMOUNT."}, SAME_SIDE_AGAIN),
])
def test_every_shape_of_contradiction_claim_reaches_the_planner(tmp_path, claim, second):
    script = ScriptedTransport(compile={"check_quota": [body(QUOTA_PYTHON), body(second)]},
                               analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), script)
    assert (result.exit_code, result.certificate_tag) == (4, 0x27), result.message


def test_a_clause_with_no_single_universal_case_is_not_enough(tmp_path):
    # The two bodies fail different cases, so no one case stands against the clause.
    claim = {**CLAIM, "case_ids": [], "contract_clause": "Reject amount <= 0 with E_AMOUNT."}
    script = ScriptedTransport(compile={"check_quota": [body(QUOTA_PYTHON), body(OTHER_SIDE)]},
                               analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), script)
    assert result.certificate_tag != 0x27 and result.exit_code != 4, result.message


def test_a_clause_on_one_refuted_body_is_still_refused(tmp_path):
    claim = {**CLAIM, "case_ids": [], "contract_clause": "Reject amount <= 0 with E_AMOUNT."}
    script = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)}, analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), script)
    assert result.certificate_tag != 0x27 and result.exit_code == 1, result.message


# -- DBX3-08: a large intermediate is not an error, and probes reach the top of the safe range -------------------

MAX = 9007199254740991
CLAMP_RIGHT = ('if input.a < 0 || input.b < 0 || input.cap < 0 { return Err("E_NEG"); }\n'
               "let sum = input.a as i128 + input.b as i128;\n"
               "Ok(Out { total: sum.min(input.cap as i128) as i64, clamped: sum > input.cap as i128 })")
CLAMP_PANICS = CLAMP_RIGHT.replace("let sum =", "let _scale = input.a.checked_mul(input.b).unwrap();\nlet sum =")


def clamp_design() -> BuildSpec:
    values = [(1, 2, 10, 3, False), (5, 5, 10, 10, False), (9, 9, 10, 10, True), (0, 0, 0, 0, False),
              (3, 0, 100, 3, False)]
    cases = [case("clamp", i, "ok", {"a": a, "b": b, "cap": cap}, {"ok": {"total": t, "clamped": c}})
             for i, (a, b, cap, t, c) in enumerate(values)]
    cases += [case("clamp", 10 + i, "nok", {"a": a, "b": b, "cap": cap}, {"err": "E_NEG"})
              for i, (a, b, cap) in enumerate([(-1, 2, 3), (1, -2, 3), (1, 2, -1)])]
    unit = UnitDesign(name="clamp", language="rust", signature="clamp(In) -> Out ! E_NEG",
                      spec="If a, b or cap is negative fail with E_NEG. total = min(a + b, cap); "
                           "clamped = (a + b > cap).")
    return BuildSpec(title="clamp", types={"In": {"a": "int", "b": "int", "cap": "int"},
                                           "Out": {"total": "int", "clamped": "bool"}},
                     units=(unit,), cases=tuple(cases))


def test_the_builder_protocol_asks_for_wide_intermediates_and_honest_error_codes():
    for wanted in ("i128", "__int128", "BigInt", "math/big", "never return a code whose stated meaning does not apply"):
        assert wanted in POLYFAX_IMMUTABLE_COMPILER_PROTOCOL, wanted


@pytest.mark.skipif(not shutil.which("cargo"), reason="cargo missing")
def test_a_near_maximum_clamp_is_certified_and_answers_the_cap(tmp_path):
    result = run_build(tmp_path, clamp_design(), ScriptedTransport(compile={"clamp": body(CLAMP_RIGHT)}))
    assert result.exit_code == PolyfaxExitCode.BUILD_CERTIFIED, result.message
    workspace, runner, tree = materialized(clamp_design(), tmp_path / "again", {"clamp": CLAMP_RIGHT})
    reply = runner.run_cases(workspace, tree, [{"unit": "clamp", "input": {"a": MAX, "b": 1, "cap": 5}}])[0]
    assert reply == {"ok": {"total": 5, "clamped": True}}


@pytest.mark.skipif(not shutil.which("cargo"), reason="cargo missing")
def test_an_overflow_that_shows_only_near_the_maximum_is_not_certified(tmp_path):
    result = run_build(tmp_path, clamp_design(), ScriptedTransport(compile={"clamp": body(CLAMP_PANICS)}))
    assert result.exit_code != PolyfaxExitCode.BUILD_CERTIFIED, result.message
    assert any(e["type"] == "near_max_probe" for e in result.events)


# -- DBX3-09: the second reader is given counts the host computed ------------------------------------------------

def test_a_miscounted_csv_case_is_put_beside_its_real_field_count():
    unit = UnitDesign(name="parse", language="python", signature="parse(In) -> Out ! E_LIMIT",
                      spec="Fail with E_LIMIT when the row has more than 100 comma-separated fields. n is the count.")
    row = ",".join(["1"] * 99)
    locked = {"case_id": "parse-1", "unit": "parse", "input_jcs": json.dumps({"row": row}),
              "expect_jcs": '{"err":"E_LIMIT"}'}
    design = BuildSpec(title="csv", types={"In": {"row": "string"}, "Out": {"n": "int"}}, units=(unit,),
                       cases=(placeholder_case("parse"),))
    question = review_questions(design, ["parse"], [locked], {})[0]
    assert question["counts"] == {"row": {"chars": 197, "comma_fields": 99}} and "expect" not in question
    assert "never count by eye" in PLANNER_PROTOCOL
    review = review_results(design, [locked], {}, [{"answers": [
        {"id": "parse-1", "kind": "ok", "expect": {"ok": {"n": 99}}}]}], "count the fields")
    assert [d["expect_jcs"] for d in review["disputes"]] == ['{"err":"E_LIMIT"}']


def test_input_counts_cover_lists_lines_and_code_points():
    counts = input_counts({"items": ["\U0001f680\U0001f680", "a;b"], "text": "a,b\nc\n", "n": 3})
    assert counts["items"] == {"len": 2} and counts["items[0]"] == {"chars": 2}
    assert counts["items[1]"] == {"chars": 3, "semicolon_fields": 2}
    assert counts["text"] == {"chars": 6, "lines": 2, "comma_fields": [2, 1]} and "n" not in counts


# -- DBX3-10: a cut-off critic reply is salvaged, or asked for once more -----------------------------------------

CUT_WHOLE = '{"inputs": [{"used": 1, "amount": 2, "limit": 10}, {"used": 2, "amo'
CUT_EMPTY = '{"inputs": [{"used": 111111111111111111111'
GOOD = {"inputs": [{"used": 1, "amount": 2, "limit": 10}, {"used": 9, "amount": 9, "limit": 10}]}


def test_only_complete_objects_are_salvaged():
    assert salvage_inputs(CUT_WHOLE) == [{"used": 1, "amount": 2, "limit": 10}]
    assert salvage_inputs(CUT_EMPTY) == [] and salvage_inputs("no json") == []
    assert salvage_inputs('{"inputs": [12, "x", {"a": 1}, {"a": ') == [{"a": 1}]


@pytest.mark.parametrize("replies, asked, proposed", [([CUT_WHOLE], 1, 1), ([CUT_EMPTY, GOOD], 2, 2)])
def test_a_cut_off_critic_reply_still_runs_the_critic(tmp_path, replies, asked, proposed):
    script = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)}, falsify={"check_quota": list(replies)})
    result = run_build(tmp_path, quota_design("python"), script)
    assert result.exit_code == PolyfaxExitCode.BUILD_CERTIFIED, result.message
    assert [e["proposed"] for e in result.events if e["type"] == "dual"] == [proposed]
    assert not [e for e in result.events if e["type"] == "dual_skipped"]
    assert [mode for mode, _ in script.seen].count("FALSIFY") == asked


# -- DBX3-11: a value the wire refuses, written by the user, is bad input ----------------------------------------

def negative_zero_design() -> BuildSpec:
    return tiny_design([(2.0, 3.0, 6.0), (-0.0, 1.0, 0.0)])


@pytest.mark.parametrize("flag", ["--design", "--hidden-cases", "--examples"])
def test_negative_zero_from_the_user_exits_5_with_json(tmp_path, capsys, flag):
    good = tmp_path / "design.json"
    good.write_text(tiny_design([(2.0, 3.0, 6.0), (1.0, 1.0, 1.0)]).model_dump_json())
    argv = ["--project", str(tmp_path), "run", "--design", str(good), "--json"]
    bad = tmp_path / "bad.json"
    if flag == "--design":
        bad.write_text(negative_zero_design().model_dump_json())
        argv[4] = str(bad)
    else:
        bad.write_text('[{"unit": "tiny_mul", "kind": "ok", "input": {"a": -0.0, "b": 1}, "expect": {"ok": {"y": 0}}}]')
        argv += [flag, str(bad)]
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == PolyfaxExitCode.PREFLIGHT_OR_INTERNAL_ERROR == 5
    said = json.loads(capsys.readouterr().out)
    assert said["exit_code"] == 5 and "negative zero" in said["error"]["message"]


def test_the_web_import_refuses_negative_zero_as_bad_input():
    with pytest.raises(PreflightError, match="negative zero"):
        PlanService._validate(negative_zero_design().model_dump(mode="json"))


# -- DBX3-12: an emitter spec error has its own code -------------------------------------------------------------

def test_a_wrong_flag_default_is_an_invalid_emitter_spec():
    flags = [{"name": "count", "required": False, "default": True}]
    unit = UnitDesign(name="opts", language="python", signature="opts(Argv) -> Opts ! E_USAGE",
                      emitter_kind="CLI_ARG_PARSER", emitter_spec_jcs=json.dumps({"flags": flags}))
    design = BuildSpec(title="f", types={"Argv": {"argv": "[string]"}, "Opts": {"count": "int"}}, units=(unit,))
    found = [f for f in audit(design).findings if f.stage == 1]
    assert [f.code for f in found] == ["INVALID_EMITTER_SPEC"]
    assert "an int within the wire range" in found[0].message and "a int" not in found[0].message


# -- DBX3-13: the README names only the routes a build can take --------------------------------------------------

def test_no_unit_of_a_design_takes_a_verbatim_lane():
    units = [UnitDesign(name="f", language="rust", signature="f(In) -> Out"),
             UnitDesign(name="f", language="rust", signature="f(In) -> Out", emitter_kind="NUMERICAL_MATH_KERNEL")]
    assert [lane_for(u) for u in units] == ["LLM_BLU_NARROW", "DETERMINISTIC_EMITTER"]
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert "Left alone" not in readme and "one of two routes" in readme


# -- DBX3-14: an unbounded integer kernel is refused before anything is built ------------------------------------

def product_design(preconditions: tuple[str, ...]) -> BuildSpec:
    spec = json.dumps({"numeric": "int", "outputs": {"y": {"op": "mul", "args": [{"var": "a"}, {"var": "b"}]}}})
    unit = UnitDesign(name="product", language="rust", signature="product(In) -> Out",
                      emitter_kind="NUMERICAL_MATH_KERNEL", emitter_spec_jcs=spec, preconditions=preconditions)
    return BuildSpec(title="product", types={"In": {"a": "int", "b": "int"}, "Out": {"y": "int"}}, units=(unit,),
                     cases=(case("product", 0, "ok", {"a": 2, "b": 3}, {"ok": {"y": 6}}),
                            case("product", 1, "ok", {"a": 4, "b": 5}, {"ok": {"y": 20}})))


def test_an_unbounded_product_kernel_is_refused_at_preflight(tmp_path):
    found = [f for f in audit(product_design(())).findings if f.code == "WIRE_RANGE_OVERFLOW_UNHANDLED"]
    assert len(found) == 1 and found[0].stage == 3 and "bound the input domains in preconditions" in found[0].message
    result = run_build(tmp_path, product_design(()), ScriptedTransport())
    assert result.exit_code != PolyfaxExitCode.BUILD_CERTIFIED


def test_a_bounded_product_kernel_passes_preflight():
    bounded = tuple(f"input.{n} {op}" for n in ("a", "b") for op in (">= 0", "<= 1000000"))
    assert not [f for f in audit(product_design(bounded)).findings if f.code == "WIRE_RANGE_OVERFLOW_UNHANDLED"]
