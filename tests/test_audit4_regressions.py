"""Regressions for the direct-builder target-coverage audit (DBX2-01 to DBX2-05). No network, no model."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import zipfile

import pytest
from support import TAKE_RUST, TAKE_TYPES, TAKE_UNIT, TAKE_WEAK_CASES, ScriptedTransport, body
from test_oracle_enrichment import _weak_run

from polyfax_agent.cli import main
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.control import resume_guard
from polyfax_agent.emitters import cpp_lang, ffi, logic
from polyfax_agent.emitters.router import render_unit, workspace_files
from polyfax_agent.overlay.workspace import Runner, materialize
from polyfax_agent.planner.action_card_service import cases_from_reply
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.toolchain.discovery import language_blocker
from polyfax_agent.verify_core import ast_guard

LANGUAGES = ("python", "rust", "cpp20", "go", "typescript", "javascript")
AVAILABLE = tuple(name for name in LANGUAGES if language_blocker(name) is None)


def build_emitted(root, design: BuildSpec):
    """Materialise a design whose units all come from deterministic emitters, and build it."""
    workspace = workspace_from_design(design)
    files = dict(workspace_files(workspace))
    for unit in workspace.units.values():
        relative, content = render_unit(workspace, unit, logic.emit_body(workspace, unit))
        files[relative] = content
    materialize(workspace, root / "tree", files)
    runner = Runner(Sandbox(root / "sandbox"))
    outcome = runner.build(workspace, root / "tree")
    assert outcome.ok, outcome
    return workspace, runner, root / "tree"


def bits(value: float) -> bytes:
    return struct.pack(">d", value)


# ---- DBX2-01: the C++20 wire runtime and subnormal floats --------------------------------------------------

PROBE = r'''#include <iostream>
#include "pfjson.hpp"
int main() {
    std::string line;
    while (std::getline(std::cin, line)) {
        try {
            std::string out;
            pfj::dump(pfj::parse(line), out);
            std::cout << "ok " << out << "\n";
        } catch (const std::exception& e) {
            std::cout << "refused " << e.what() << "\n";
        }
    }
}
'''
FINITE = ("1e-308", "-1e-308", "5e-324", "-5e-324", "2.2250738585072014e-308", "1e-400", "1e308", "-1e308",
          "1.7976931348623157e308", "-0.0", "0.0", "0.1", "1E+3")
REFUSED = ("1e309", "-1e309", "12abc", "1.5abc", "1e", "0x1.8p1", "+1.5", "-inf", "nan", "", "[1.0,]")


@pytest.mark.skipif(not shutil.which("g++"), reason="needs g++")
def test_cpp_runtime_reads_every_finite_double_and_refuses_the_rest(tmp_path):
    (tmp_path / "pfjson.hpp").write_text(cpp_lang.PFJSON)
    (tmp_path / "probe.cpp").write_text(PROBE)
    subprocess.run(["g++", "-std=c++20", "-O0", "-Wall", "-Werror", "-o", "probe", "probe.cpp"], cwd=tmp_path,
                   check=True, capture_output=True)
    done = subprocess.run([str(tmp_path / "probe")], input="".join(f"{t}\n" for t in (*FINITE, *REFUSED)),
                          capture_output=True, text=True, check=True)
    replies = done.stdout.splitlines()
    for token, reply in zip(FINITE, replies, strict=False):
        assert reply.startswith("ok "), (token, reply)
        assert bits(float(reply[3:])) == bits(float(token)), (token, reply)
    for token, reply in zip(REFUSED, replies[len(FINITE):], strict=True):
        assert reply.startswith("refused"), (token, reply)


EXTREMES = (1e-308, -1e-308, 5e-324, 1e308, -1e308, -0.0, 0.0)


def test_subnormal_and_extreme_floats_round_trip_in_every_language(tmp_path):
    units = tuple(UnitDesign(name=f"echo_{lang}", language=lang, signature=f"echo_{lang}(Num) -> Num",
                             emitter_kind="DATA_SCHEMA_CODEC", emitter_spec_jcs="{}") for lang in AVAILABLE)
    workspace, runner, tree = build_emitted(tmp_path, BuildSpec(title="floats", types={"Num": {"x": "float"}},
                                                                units=units))
    for lang in AVAILABLE:
        replies = runner.run_cases(workspace, tree, [{"unit": f"echo_{lang}", "input": {"x": v}} for v in EXTREMES])
        for value, reply in zip(EXTREMES, replies, strict=True):
            assert "ok" in reply, (lang, value, reply)
            got = float(reply["ok"]["x"])
            # Go writes negative zero as `-0` and JavaScript as `0`; both equal zero on the wire. Every other value
            # keeps its exact bits, and Python, Rust and C++ keep the sign of zero too.
            if lang in ("go", "typescript", "javascript") and value == 0:
                assert got == 0, (lang, value, reply)
            else:
                assert bits(got) == bits(value), (lang, value, reply)


# ---- DBX2-05: an ORACLE_INADEQUACY run is not bought twice -------------------------------------------------

needs_build = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")),
                                 reason="needs cargo and python3")


def _rows(state: StateDB) -> int:
    return state.query("SELECT COUNT(*) AS n FROM billing_hash_chain")[0]["n"]


def _refused_with_the_reason(message: str) -> None:
    for said in ("ORACLE_INADEQUACY (0x24)", "EffMS", "is below the required", "surviving mutant operator classes",
                 "Add boundary cases"):
        assert said in message, message


@needs_build
def test_cli_resume_of_a_weak_pack_is_refused_before_any_spend(tmp_path, capsys):
    design = BuildSpec(title="take", types=TAKE_TYPES, units=(UnitDesign(**TAKE_UNIT),),
                       cases=tuple(cases_from_reply({"cases": TAKE_WEAK_CASES}, {"take"})))
    (tmp_path / "design.json").write_text(design.model_dump_json())
    project = tmp_path / "project"

    def cli_exit(transport, *args) -> int:
        with pytest.raises(SystemExit) as found:
            main(["--project", str(project), *args], transport)
        return found.value.code

    assert cli_exit(ScriptedTransport(compile={"take": body(TAKE_RUST)}),
                    "run", "--design", str(tmp_path / "design.json")) == 1
    run_dir = next((project / ".polyfax" / "runs").iterdir())
    certificate = json.loads((run_dir / "certificate.json").read_text())
    assert certificate["certificate_tag"] == 0x24 and certificate["locked_checks_digest"]
    state = StateDB(project / ".polyfax" / "state.sqlite")
    billed, sealed = _rows(state), (run_dir / "run_manifest.json").read_bytes()
    assert billed
    capsys.readouterr()

    again = ScriptedTransport(compile={"take": body(TAKE_RUST)})
    assert cli_exit(again, "resume", run_dir.name) == 5
    _refused_with_the_reason("".join(capsys.readouterr()))
    assert again.seen == [] and _rows(state) == billed
    assert (run_dir / "run_manifest.json").read_bytes() == sealed, "the refused run keeps its seal"


@needs_build
def test_web_resume_of_a_weak_pack_is_refused_and_never_offered(tmp_path):
    transport, studio, client, project, _, run_id = _weak_run(tmp_path, body(TAKE_RUST))
    state = studio.store.project(project).state_db()
    billed, called = _rows(state), len(transport.seen)

    with pytest.raises(ServiceError) as refused:
        studio.runs._resume(project, run_id, None, None, [], 0.75, [])
    assert refused.value.http_status == 409
    _refused_with_the_reason(str(refused.value))
    response = client.post("/api/v1/runs", json={"project_id": project, "resume_run_id": run_id,
                                                 "budget_cap_usd": 0.75})
    assert response.status_code == 409
    _refused_with_the_reason(response.text)
    assert _rows(state) == billed and len(transport.seen) == called and not studio.runs.active_run(project)

    view = studio.store.run_view(project, run_id)
    assert view["resumable"] is False
    _refused_with_the_reason(view["resume_blocked"])
    assert studio.store.card(project)["resumable"] is False
    studio.close()


def _pack(suite: str) -> dict:
    return {"oracle_pack_id": "op_" + suite, "unit_suite_blake3s": {"take": suite}, "declared_test_inventory": {},
            "mutation_policy": {}, "host_only_hidden_suite_blake3": "h", "pbt_suite_blake3s": {}}


def test_only_different_locked_checks_reopen_a_weak_run(tmp_path):
    certificate = {"certificate_tag": 0x24, "certificates": [{
        "reason": "LOW_EFF_MUTATION_SCORE", "measured_eff_ms": 11 / 21, "required_eff_ms": 0.85,
        "surviving_mutant_ids": ["m001 BOUNDARY_RELATIONAL line 2: '>' -> '>='", "m002 RETURN_VALUE line 3: x"]}]}
    assert resume_guard.resume_refusal(tmp_path, certificate), "no stored pack: there is nothing to compare"
    (tmp_path / "oracle_pack.json").write_text(json.dumps(_pack("weak")))
    said = resume_guard.resume_refusal(tmp_path, certificate)
    assert "EffMS 0.524 is below the required 0.850" in said
    assert "BOUNDARY_RELATIONAL (1x), RETURN_VALUE (1x)" in said and "line 2" not in said
    # A pack that differs only in its identifiers holds the same checks.
    assert resume_guard.resume_refusal(tmp_path, certificate, {**_pack("weak"), "oracle_pack_id": "op_other"})
    assert resume_guard.resume_refusal(tmp_path, certificate, _pack("enriched")) is None
    # An enriched resume that died before judging the new pack leaves the old certificate beside it.
    judged = {**certificate, "locked_checks_digest": resume_guard.locked_checks_digest(_pack("weak"))}
    (tmp_path / "oracle_pack.json").write_text(json.dumps(_pack("enriched")))
    assert resume_guard.resume_refusal(tmp_path, judged) is None
    assert resume_guard.resume_refusal(tmp_path, {"certificate_tag": 0x21}) is None
    assert resume_guard.resume_refusal(tmp_path, None) is None


# ---- DBX2-04: CLI_ARG_PARSER switches and defaulted flags --------------------------------------------------

# Quotes, a backslash, control characters, NUL and text outside ASCII: each language must write it as a literal.
AWKWARD = "q\"uo'te \\ tab\t line\n nul\x00 bell\x07 del\x7f é中\U0001f600 ${x} \ufeff\u202e"
CLI_TYPES = {
    "Argv": {"argv": "[string]"},
    "Opts": {"verbose": "bool", "force": "bool?", "color": "bool", "timeout": "int", "low": "int", "tag": "string",
             "odd": "string", "limit": "int?", "note": "string?", "name": "string"},
}
CLI_FLAGS = [
    {"name": "verbose", "required": False}, {"name": "force"}, {"name": "color", "required": False, "default": True},
    {"name": "timeout", "required": False, "default": 30}, {"name": "low", "default": -9007199254740991},
    {"name": "tag", "required": False, "default": "default"}, {"name": "odd", "required": False, "default": AWKWARD},
    {"name": "limit", "required": False}, {"name": "note", "required": False}, {"name": "name", "required": True},
]
DEFAULTS = {"verbose": False, "force": False, "color": True, "timeout": 30, "low": -9007199254740991,
            "tag": "default", "odd": AWKWARD, "name": "x"}
REFUSAL = {"err": "E_USAGE"}


def _parsed(**given) -> dict:
    return {"ok": {**DEFAULTS, **given}}


CLI_CASES = [
    (["--name", "x"], _parsed()),
    (["--verbose", "--name", "x"], _parsed(verbose=True)),  # the switch leaves the next flag alone
    (["--name", "x", "--verbose"], _parsed(verbose=True)),
    (["--force", "--color", "--verbose", "--name=x"], _parsed(force=True, verbose=True)),
    (["--name", "x", "--timeout", "5", "--tag", "a b"], _parsed(timeout=5, tag="a b")),
    (["--timeout=0", "--low=7", "--tag=", "--name=x", "--odd", "plain"],
     _parsed(timeout=0, low=7, tag="", odd="plain")),
    (["--name", "x", "--limit", "-3", "--note=--verbose"], _parsed(limit=-3, note="--verbose")),
    (["--name", "--verbose"], _parsed(name="--verbose")),  # a value flag still takes whatever follows it
    ([], REFUSAL),
    (["--verbose"], REFUSAL),
    (["--verbose", "true", "--name", "x"], REFUSAL),
    (["--verbose=true", "--name", "x"], REFUSAL),
    (["--verbose=", "--name", "x"], REFUSAL),
    (["--verbose", "--verbose", "--name", "x"], REFUSAL),
    (["--name", "x", "--timeout"], REFUSAL),
    (["--name", "x", "--timeout", "4.5"], REFUSAL),
    (["--name", "x", "--timeout", "--verbose"], REFUSAL),
    (["--name", "x", "--timeout", "1", "--timeout", "1"], REFUSAL),
    (["--name", "x", "--other"], REFUSAL),
    (["--name", "x", "stray"], REFUSAL),
]


def cli_design(flags=CLI_FLAGS, types=CLI_TYPES, languages=AVAILABLE) -> BuildSpec:
    units = tuple(UnitDesign(name=f"opts_{lang}", language=lang, signature=f"opts_{lang}(Argv) -> Opts ! E_USAGE",
                             emitter_kind="CLI_ARG_PARSER", emitter_spec_jcs=json.dumps({"flags": flags}))
                  for lang in languages)
    cases = tuple(OracleCase(case_id=f"{u.name}-{n}", unit=u.name, kind="nok" if expect == REFUSAL else "ok",
                             input_jcs=json.dumps({"argv": argv}), expect_jcs=json.dumps(expect))
                  for u in units for n, (argv, expect) in enumerate(CLI_CASES))
    return BuildSpec(title="flags", types=types, units=units, cases=cases)


def test_switches_and_defaults_parse_identically_in_every_language(tmp_path):
    workspace, runner, tree = build_emitted(tmp_path, cli_design())
    for lang in AVAILABLE:
        replies = runner.run_cases(workspace, tree, [{"unit": f"opts_{lang}", "input": {"argv": argv}}
                                                     for argv, _ in CLI_CASES])
        for (argv, expect), reply in zip(CLI_CASES, replies, strict=True):
            assert reply == expect, (lang, argv, reply)


@needs_build
def test_a_switch_and_default_build_certifies_audits_and_replays(tmp_path, capsys):
    (tmp_path / "design.json").write_text(cli_design().model_dump_json())
    project = tmp_path / "project"

    def cli_exit(*args) -> int:
        with pytest.raises(SystemExit) as found:
            main(["--project", str(project), *args], ScriptedTransport())
        return found.value.code

    assert cli_exit("run", "--design", str(tmp_path / "design.json")) == 0, capsys.readouterr()
    run_id = next((project / ".polyfax" / "runs").iterdir()).name
    capsys.readouterr()
    assert cli_exit("audit", run_id) == 0
    assert cli_exit("verify", run_id) == 0
    total = len(CLI_CASES) * len(AVAILABLE)
    assert f'"passed": {total}' in capsys.readouterr().out


@pytest.mark.parametrize(("output", "flag", "said"), [
    ("int", {"default": True}, '"default" must be an int'),
    ("int", {"default": "30"}, '"default" must be an int'),
    ("int", {"default": 2**53}, "within the wire range"),
    ("bool", {"default": 1}, '"default" must be a bool'),
    ("string", {"default": 5}, '"default" must be a string'),
    ("int", {"required": False}, 'needs a "?" output type or a "default"'),
    ("string", {"required": False, "default": None}, 'needs a "?" output type or a "default"'),
    ("int?", {"required": True}, "a required flag has a plain output type"),
    ("int", {"required": True, "default": 1}, 'a flag with a "default" is not required'),
    ("bool", {"required": True}, "never required"),
    ("int", {"required": "no"}, '"required" must be true or false'),
    ("float", {}, "bool, int or string"),
])
def test_a_flag_that_cannot_always_fill_its_field_is_refused(output, flag, said):
    design = BuildSpec(title="f", types={"Argv": {"argv": "[string]"}, "Opts": {"x": output}}, units=(
        UnitDesign(name="opts", language="python", signature="opts(Argv) -> Opts ! E_USAGE",
                   emitter_kind="CLI_ARG_PARSER", emitter_spec_jcs=json.dumps({"flags": [{"name": "x", **flag}]})),))
    with pytest.raises(PreflightError) as refused:
        workspace_from_design(design)
    assert said in str(refused.value)


# ---- DBX2-02: an exported FFI archive builds in one documented step -----------------------------------------


def ffi_design() -> BuildSpec:
    add = {"numeric": "int", "outputs": {"y": {"op": "add", "args": [{"var": "a"}, {"var": "b"}]}}}
    units = (UnitDesign(name="add_rust", language="rust", signature="add_rust(In) -> Out",
                        emitter_kind="NUMERICAL_MATH_KERNEL", emitter_spec_jcs=json.dumps(add),
                        preconditions=("input.a >= -1000", "input.a <= 1000", "input.b >= -1000", "input.b <= 1000")),
             UnitDesign(name="add_py", language="python", signature="add_py(In) -> Out", callees=("add_rust",),
                        emitter_kind="FFI_PYO3_CBINDGEN_GLUE", emitter_spec_jcs="{}"))
    values = ((1, 2), (0, 0), (-5, 3), (1000, 1000), (-1000, -1000), (7, -7))
    cases = tuple(OracleCase(case_id=f"{u.name}-{n}", unit=u.name, kind="ok" if n % 2 else "nok",
                             input_jcs=json.dumps({"a": a, "b": b}), expect_jcs=json.dumps({"ok": {"y": a + b}}))
                  for u in units for n, (a, b) in enumerate(values))
    return BuildSpec(title="ffi", types={"In": {"a": "int", "b": "int"}, "Out": {"y": "int"}}, units=units,
                     cases=cases)


@needs_build
def test_an_exported_ffi_archive_builds_and_runs_in_one_step(tmp_path, capsys):
    (tmp_path / "design.json").write_text(ffi_design().model_dump_json())
    project = tmp_path / "project"

    def cli_exit(*args) -> int:
        with pytest.raises(SystemExit) as found:
            main(["--project", str(project), *args], ScriptedTransport())
        return found.value.code

    assert cli_exit("run", "--design", str(tmp_path / "design.json")) == 0, capsys.readouterr()
    run_id = next((project / ".polyfax" / "runs").iterdir()).name
    assert cli_exit("export", run_id, "--mode", "archive", "--out", str(tmp_path / "out.zip")) == 0
    clean = tmp_path / "cleanroom"
    with zipfile.ZipFile(tmp_path / "out.zip") as archive:
        archive.extractall(clean)
        for name in archive.namelist():
            text = archive.read(name).decode("utf-8", "replace")
            assert str(tmp_path) not in text and "/home/" not in text, name
    assert cli_exit("audit", str(clean)) == 0

    workspace = clean / "workspace"
    command = json.loads((clean / "run_manifest.json").read_text())["workspace_build"]["command"]
    assert command == ffi.SHELL_BUILD and command in (workspace / "BUILD.md").read_text()
    assert not (workspace / "bin" / "libpfx.so").exists()

    def ask(a: int, b: int) -> dict:
        line = json.dumps({"id": 1, "unit": "add_py", "input": {"a": a, "b": b}}) + "\n"
        done = subprocess.run([sys.executable, "py/dispatch.py"], cwd=workspace, input=line, capture_output=True,
                              text=True, check=True, env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
        return json.loads(done.stdout)

    unbuilt = ask(1, 1)
    assert "not built yet" in unbuilt["crash"] and "rustc --edition 2021" in unbuilt["crash"], unbuilt
    subprocess.run(command, shell=True, cwd=workspace, check=True, capture_output=True)
    for a, b in ((40, 2), (-999, 998), (123, 456)):  # not among the locked cases
        assert ask(a, b)["ok"] == {"y": a + b}


# ---- DBX2-03: <cfloat> is a pure C++20 header --------------------------------------------------------------


def test_cpp_purity_allows_cfloat_and_still_refuses_files_and_the_environment():
    body = "Out out; out.y = input.x > DBL_MAX / 2 ? DBL_MAX : input.x * 2; return out;"
    for name in ("cfloat", "<cfloat>"):
        assert ast_guard.purity_violations("cpp20", body, (name,)) == []
    for name in ("fstream", "<fstream>", "cstdlib", "<cstdlib>", "cstdio", "filesystem", "thread"):
        found = ast_guard.purity_violations("cpp20", body, ("cfloat", name))
        assert len(found) == 1 and found[0].startswith("escape:"), (name, found)
    assert ast_guard.purity_violations("cpp20", "#include <cfloat>\n" + body)[0].startswith("escape:")
