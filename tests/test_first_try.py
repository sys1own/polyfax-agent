"""What makes a draft buildable the first time: plain records that copy, and cases that vary what they test."""

from __future__ import annotations

import shutil

import pytest
from support import QUOTA_RUST, ScriptedTransport, body, quota_design, run_build

from polyfax_agent.consistency.boundaries import coverage_gaps
from polyfax_agent.emitters.model import Unit, Workspace
from polyfax_agent.emitters.rust_lang import types_module
from polyfax_agent.schemas.design import UnitDesign

needs = pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")


def test_only_records_of_numbers_and_bools_derive_copy():
    types = {"Point": {"x": "int", "y": "int?"}, "Seg": {"a": "Point", "b": "Point", "open": "bool"},
             "Tagged": {"at": "Point", "name": "string"}, "Path": {"points": "[Point]"}, "Outer": {"inner": "Tagged"},
             "Kind": {"k": "enum:a|b"}}
    source = types_module(Workspace(types, {"f": Unit("u", "f", "rust", "Seg", "Point")}))
    derives = {line.split()[2]: before for before, line in zip(source.splitlines(), source.splitlines()[1:],
                                                              strict=False) if line.startswith("pub struct")}
    assert {name for name, line in derives.items() if "Copy" in line} == {"Point", "Seg"}


@needs
def test_a_body_may_use_a_plain_record_again_after_passing_it_on(tmp_path):
    moved = "let first = input;\n" + QUOTA_RUST  # `input` is used after the move
    result = run_build(tmp_path, quota_design(), ScriptedTransport(compile={"check_quota": body(moved)}))
    assert result.verdict == "BUILD_CERTIFIED", result.message


TRIANGLES = {"Tri": {"ax": "int", "bx": "int"}, "In": {"items": "[Tri]", "names": "[string]"},
             "Out": {"total": "int"}}


def _gaps(*inputs):
    unit = UnitDesign(name="area", language="rust", signature="area(In) -> Out", spec="Sum the items.")
    cases = [{"input": value, "expect": {"ok": {"total": n}}} for n, value in enumerate(inputs)]
    return [g for g in coverage_gaps(unit, TRIANGLES, "In", "Out", (), cases) if "some item" in g]


def test_a_number_inside_a_list_that_no_case_makes_non_zero_is_a_gap():
    origin = {"items": [{"ax": 0, "bx": 1}], "names": []}
    assert _gaps(origin, {"items": [{"ax": 0, "bx": 2}, {"ax": 0, "bx": 3}], "names": []}) == [
        "a case where some item of items has ax other than 0 (it is 0 in every case)"]
    assert _gaps(origin, {"items": [{"ax": 4, "bx": 2}], "names": []}) == []
    assert _gaps({"items": [], "names": []}) == [], "no item at all is the length checks' business"
