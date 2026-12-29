"""Audit #5 regressions (DBX3-01 to DBX3-15). No network and no model: replies are scripted."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.emitters.router import BACKENDS, render_unit
from polyfax_agent.export.packager import _added_lines
from polyfax_agent.overlay.workspace import Runner, UnitCode, materialize
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign

LANGUAGES = ("python", "rust", "cpp20", "go", "typescript", "javascript")
NEEDS_ALL = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3", "g++", "go", "node")),
                               reason="needs cargo, python3, g++, go and node")


def materialized(design: BuildSpec, root, bodies: dict[str, str] | None = None):
    """A built workspace: deterministic units are emitted, the others take the given body or else the sentinel."""
    workspace = workspace_from_design(design)
    materialize(workspace, root / "tree", {name: UnitCode(body) for name, body in (bodies or {}).items()})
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
    for case, reply in zip(cases, runner.run_cases(workspace, tree, cases), strict=True):
        assert reply == {"ok": case["input"]}, (case, reply)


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
