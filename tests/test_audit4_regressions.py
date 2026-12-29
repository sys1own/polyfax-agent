"""Regressions for the direct-builder target-coverage audit (DBX2-01 to DBX2-05). No network, no model."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess

import pytest

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.emitters import cpp_lang, logic
from polyfax_agent.emitters.router import render_unit, workspace_files
from polyfax_agent.overlay.workspace import Runner, materialize
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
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
