"""An absent optional field and a null one are one value: a unit that leaves it out has not changed the record."""

from __future__ import annotations

import random
import shutil

import pytest
from support import ScriptedTransport, body, case, run_build

from polyfax_agent.consistency.predicate_types import judge
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner.rehearsal import probe_inputs, rehearse
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import dual_falsifier, predicates

NODE = {"kind": "enum:Int|Add", "value": "int", "name": "string?", "left_index": "int?", "right_index": "int?"}
TYPES = {"ExprNode": NODE, "TypeCheckInput": {"nodes": "[ExprNode]"}, "TypeCheckOutput": {"nodes": "[ExprNode]"}}
# What a case writer spells out: every optional field, with null where it does not apply.
LEAF = {"kind": "Int", "value": 1, "name": None, "left_index": None, "right_index": None}
# What a compiled unit sends back for it.
WIRE_LEAF = {"kind": "Int", "value": 1}
INPUT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["nodes"], "properties": {"nodes": {
    "type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["kind", "value"],
                               "properties": {"kind": {"type": "string", "enum": ["Int", "Add"]},
                                              "value": {"type": "integer"}, "name": {"type": "string"},
                                              "left_index": {"type": "integer"},
                                              "right_index": {"type": "integer"}}}}}}


def _nulls(value) -> int:
    if isinstance(value, dict):
        return sum(v is None for v in value.values()) + sum(map(_nulls, value.values()))
    return sum(map(_nulls, value)) if isinstance(value, list) else 0


def test_the_host_fuzzer_leaves_out_absent_optional_fields():
    seeds = [{"nodes": [LEAF]}]
    probes = dual_falsifier.boundary_probes(INPUT_SCHEMA, seeds, [])
    assert {"nodes": [WIRE_LEAF]} in probes and not sum(map(_nulls, probes))
    rng = random.Random(1)
    assert not sum(_nulls(dual_falsifier.generate(INPUT_SCHEMA, rng)) for _ in range(200))
    rehearsed = probe_inputs(INPUT_SCHEMA, seeds, "", ())
    assert {"nodes": [WIRE_LEAF]} in rehearsed and not sum(map(_nulls, rehearsed))


@pytest.mark.parametrize("predicate", [
    "output.nodes == input.nodes", "input.nodes == output.nodes", "not (output.nodes != input.nodes)",
    "output.nodes[0] == input.nodes[0]", "input.nodes[0] in output.nodes",
    "all(output.nodes[i] == input.nodes[i] for i in [0])",
    "input.nodes[0].left_index == None", "output.nodes[0].left_index == None", "input.nodes[0].left_index == null",
    "input.nodes[0].left_index is None", 'input.nodes[0]["left_index"] == None',
    'output.nodes[0]["left_index"] == None', 'None == output.nodes[0]["left_index"]'])
def test_a_null_field_and_an_omitted_one_are_equal(predicate):
    given, answered = {"nodes": [LEAF]}, {"nodes": [WIRE_LEAF]}
    assert predicates.evaluate(predicate, given, answered)
    assert judge(predicate, given, answered) == (True, "")


@pytest.mark.parametrize("changed", [{"value": 2}, {"kind": "Add"}, {"left_index": 0}, {"name": ""}])
def test_a_changed_field_is_still_a_difference(changed):
    given, answered = {"nodes": [LEAF]}, {"nodes": [{**WIRE_LEAF, **changed}]}
    assert not predicates.evaluate("output.nodes == input.nodes", given, answered)
    assert predicates.evaluate("output.nodes != input.nodes", given, answered)


def test_a_missing_map_key_is_still_not_computable():
    assert not predicates.evaluate('input.held["k"] == 0', {"held": {}})
    assert judge('input.held["k"] == 0', {"held": {}}, None)[1]


TYPE_CHECK_RUST = """if input.nodes.is_empty() { return Err("E_EMPTY"); }
if input.nodes.iter().any(|n| n.value < 0) { return Err("E_NEGATIVE"); }
Ok(TypeCheckOutput { nodes: input.nodes })"""


def _type_check() -> BuildSpec:
    unit = UnitDesign(
        name="type_check", language="rust", signature="type_check(TypeCheckInput) -> TypeCheckOutput ! "
        "E_EMPTY|E_NEGATIVE", spec="Refuse an empty node list with E_EMPTY, then any node whose value is below zero "
        "with E_NEGATIVE. Otherwise return the nodes unchanged.", postconditions=("output.nodes == input.nodes",))
    add = {"kind": "Add", "value": 0, "name": None, "left_index": 0, "right_index": 1}
    two = [LEAF, {**LEAF, "value": 2}, add]
    rows = [("ok", [LEAF], {"ok": {"nodes": [WIRE_LEAF]}}),
            ("ok", two, {"ok": {"nodes": [dual_falsifier.drop_nulls(n) for n in two]}}),
            ("ok", [{**LEAF, "value": 0}], {"ok": {"nodes": [{"kind": "Int", "value": 0}]}}),
            ("nok", [], {"err": "E_EMPTY"}), ("nok", [{**LEAF, "value": -1}], {"err": "E_NEGATIVE"}),
            ("nok", [LEAF, {**LEAF, "value": -7}], {"err": "E_NEGATIVE"})]
    cases = tuple(case("type_check", n, kind, {"nodes": nodes}, expect)
                  for n, (kind, nodes, expect) in enumerate(rows))
    return BuildSpec(title="type check", mode="GREENFIELD", types=TYPES, units=(unit,), cases=cases)


@pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")
def test_rehearsal_and_the_builder_find_no_gap_where_rust_omits_a_null(tmp_path):
    design = _type_check()
    provider = Provider(BudgetGovernor(StateDB(tmp_path / "ledger.sqlite"), "s", "planner", 0.5),
                        ScriptedTransport(compile={"type_check": body(TYPE_CHECK_RUST)}))
    found = rehearse(design, provider, confirmed=frozenset(c.case_id for c in design.cases))
    assert not found.skipped and not found.unmet and found.gaps == {}
    result = run_build(tmp_path / "build", design, ScriptedTransport(compile={"type_check": body(TYPE_CHECK_RUST)}))
    assert result.verdict == "BUILD_CERTIFIED", result
