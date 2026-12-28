"""Deterministic emitters across Rust, Python, TypeScript, JavaScript, C++20 and Go. No network, no model."""

from __future__ import annotations

import json
import shutil

import pytest

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.emitters.router import render_unit, route, workspace_files
from polyfax_agent.overlay.workspace import Runner, materialize
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.toolchain.discovery import inventory

LANGUAGES = ("python", "rust", "cpp20", "go", "typescript", "javascript")
TOOLS = ("cargo", "python3", "g++", "go", "node")
pytestmark = pytest.mark.skipif(not all(shutil.which(t) for t in TOOLS), reason=f"needs {', '.join(TOOLS)}")

KERNEL = {"numeric": "float", "outputs": {"y": {"op": "div", "args": [
    {"op": "add", "args": [{"op": "mul", "args": [{"var": "a"}, {"var": "a"}]},
                           {"op": "max", "args": [{"var": "b"}, {"const": 0.5}]}]},
    {"op": "add", "args": [{"const": 3}, {"op": "mul", "args": [{"var": "b"}, {"var": "b"}]}]}]}}}
TYPES = {
    "Inner": {"label": "string", "weight": "float"},
    "Rec": {"id": "int", "name": "string", "ok": "bool", "kind": "enum:alpha|beta_2", "items": "[Inner]",
            "scores": "map<int>", "note": "string?"},
    "FIn": {"a": "float", "b": "float"}, "FOut": {"y": "float"},
    "Move": {"state": "string", "event": "string"}, "State": {"state": "string"},
    "Argv": {"argv": "[string]"}, "Opts": {"count": "int", "label": "string?"},
}
EMITTERS = {
    "echo": ("DATA_SCHEMA_CODEC", "echo_{}(Rec) -> Rec", {}),
    "kernel": ("NUMERICAL_MATH_KERNEL", "kernel_{}(FIn) -> FOut", KERNEL),
    "step": ("FSM_TRANSITION_TABLE", "step_{}(Move) -> State ! E_MOVE",
             {"transitions": [["idle", "go", "busy"], ["busy", "stop", "idle"]]}),
    "flags": ("CLI_ARG_PARSER", "flags_{}(Argv) -> Opts ! E_USAGE",
              {"flags": [{"name": "count", "required": True}, {"name": "label", "required": False}]}),
}
# UTF-16 ordering, escapes, non-BMP text, int53 limits and an absent optional field.
RECORDS = [
    {"id": 9007199254740991, "name": "plain", "ok": True, "kind": "alpha", "items": [], "scores": {}},
    {"id": -9007199254740991, "name": "q\"uote \\ back\nline\ttab \u0001", "ok": False, "kind": "beta_2",
     "items": [{"label": "é ü 中 \U0001f600 ", "weight": 0.1}, {"label": "", "weight": -2.5}],
     "scores": {"\ue000": 1, "\U00010000": 2, "a": 3, "Z": 4}, "note": "present"},
    {"id": 0, "name": "", "ok": False, "kind": "alpha", "items": [{"label": "x", "weight": 1e-7}],
     "scores": {"k": -1}},
]
NUMBERS = [{"a": (i - 16) / 7.0, "b": (i * i % 23) / 9.0 - 1.0} for i in range(32)]


def design() -> BuildSpec:
    units = tuple(
        UnitDesign(name=f"{stem}_{lang}", language=lang, signature=signature.format(lang), emitter_kind=kind,
                   emitter_spec_jcs=json.dumps(spec))
        for lang in LANGUAGES for stem, (kind, signature, spec) in EMITTERS.items())
    return BuildSpec(title="five languages", types=TYPES, units=units, cases=(OracleCase(
        case_id="c1", unit="step_python", kind="ok", input_jcs='{"event":"go","state":"idle"}',
        expect_jcs='{"ok":{"state":"busy"}}'),))


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("five")
    workspace = workspace_from_design(design())
    files = dict(workspace_files(workspace))
    for unit in workspace.units.values():
        assert route(untouched=False, body=None, emitter_kind=unit.emitter_kind) == "DETERMINISTIC_EMITTER"
        from polyfax_agent.emitters import logic

        relative, content = render_unit(workspace, unit, logic.emit_body(workspace, unit))
        files[relative] = content
    materialize(workspace, root / "tree", files)
    runner = Runner(Sandbox(root / "sandbox"))
    outcome = runner.build(workspace, root / "tree")
    assert outcome.ok, outcome
    return workspace, runner, root / "tree"


def replies(built, stem, inputs):
    workspace, runner, tree = built
    return {lang: runner.run_cases(workspace, tree, [{"unit": f"{stem}_{lang}", "input": v} for v in inputs])
            for lang in LANGUAGES}


def test_wire_records_round_trip_to_identical_canonical_json(built):
    answered = replies(built, "echo", RECORDS)
    for number, record in enumerate(RECORDS):
        expected = canonical_jcs({"ok": record})
        for language, got in answered.items():
            assert canonical_jcs(got[number]) == expected, (language, number, got[number])


def test_numeric_kernel_agrees_to_1e_minus_11_on_32_points(built):
    answered = replies(built, "kernel", NUMBERS)
    for point, column in zip(NUMBERS, zip(*answered.values(), strict=True), strict=True):
        values = [reply["ok"]["y"] for reply in column]
        a, b = point["a"], point["b"]
        assert max(abs(v - (a * a + max(b, 0.5)) / (3 + b * b)) for v in values) <= 1e-11


def test_state_tables_and_argument_parsers_agree(built):
    moves = [{"state": s, "event": e} for s in ("idle", "busy", "off") for e in ("go", "stop", "")]
    argvs = [{"argv": v} for v in (["--count=3"], ["--count", "4", "--label", "x y"], ["--count=-2", "--label="],
                                   [], ["--count"], ["--count=3", "--other"], ["--count=abc"], ["stray"])]
    for stem, inputs in (("step", moves), ("flags", argvs)):
        answered = replies(built, stem, inputs)
        for number, value in enumerate(inputs):
            seen = {lang: json.dumps(got[number]) for lang, got in answered.items()}
            assert len({canonical_jcs(json.loads(s)) for s in seen.values()}) == 1, (stem, value, seen)


def test_typescript_and_optional_tools_are_reported_honestly():
    found = inventory()
    for name in ("tsc", "go", "kani", "mutmut"):
        assert (name in found["tools"]) is (shutil.which(name) is not None), name
    assert len(found["digest_0x18"]) == 64
