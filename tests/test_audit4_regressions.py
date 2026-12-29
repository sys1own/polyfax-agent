"""Regressions for the direct-builder target-coverage audit (DBX2-01 to DBX2-05). No network, no model."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess

import pytest
from support import TAKE_RUST, TAKE_TYPES, TAKE_UNIT, TAKE_WEAK_CASES, ScriptedTransport, body
from test_oracle_enrichment import _weak_run

from polyfax_agent.cli import main
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.control import resume_guard
from polyfax_agent.emitters import cpp_lang, logic
from polyfax_agent.emitters.router import render_unit, workspace_files
from polyfax_agent.overlay.workspace import Runner, materialize
from polyfax_agent.planner.action_card_service import cases_from_reply
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.toolchain.discovery import language_blocker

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
