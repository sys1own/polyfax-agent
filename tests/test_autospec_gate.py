"""Stage 3: a unit whose preconditions admit no input is a certified contradiction, not a Tier 3 build."""

from __future__ import annotations

import json

import pytest
from support import ScriptedTransport
from test_planner_airgap import CORE, planner_replies, service

from polyfax_agent.cli import main
from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.schemas.design import BuildSpec, TestFile, UnitDesign

TYPES = {"In": {"x": "int", "scale": "float", "name": "string", "on": "bool"}, "Out": {"y": "int"}}


def greenfield(*preconditions: str) -> BuildSpec:
    unit = UnitDesign(name="f", language="python", signature="f(In) -> Out", preconditions=preconditions)
    return BuildSpec(title="t", types=TYPES, units=(unit,))


def patch(*preconditions: str) -> BuildSpec:
    unit = UnitDesign(name="f", language="python", path="app.py", signature="def f(x):", preconditions=preconditions)
    return BuildSpec(title="t", mode="BROWNFIELD_PATCH", units=(unit,),
                     test_files=(TestFile(path="tests/test_f.py", content="def test_f():\n    pass\n"),))


@pytest.mark.parametrize(("preconditions", "core"), [
    (("input.x >= 10", "input.x <= 5"), ("f.pre1", "f.pre2")),
    (("input.x >= 10 and input.x <= 5",), ("f.pre1.1", "f.pre1.2")),
    (("input.x > 0", "input.x >= 10", "input.name != 'a'", "input.x <= 5"), ("f.pre2", "f.pre4")),
    (("input.scale > 5", "input.scale < 3"), ("f.pre1", "f.pre2")),
    (("input.on", "not input.on"), ("f.pre1", "f.pre2")),
    (("input.x // 3 > 5", "input.x < 2"), ("f.pre1", "f.pre2")),
])
def test_contradictory_preconditions_are_certified_with_their_minimal_core(preconditions, core):
    outcome = audit(greenfield(*preconditions))
    assert outcome.infeasible and outcome.receipt.stage3_z3_consistency == "INFEASIBLE"
    assert [c.clause_ids for c in outcome.contradictions] == [core]
    assert outcome.contradictions[0].backend == "Z3_MARCO_MUS"


def test_a_repository_patch_is_checked_too():
    outcome = audit(patch("input.x >= 10", "input.x <= 5"))
    assert [c.clause_ids for c in outcome.contradictions] == [("f.pre1", "f.pre2")]
    # Without declared types a value may be a float: 5 < x < 6 has one.
    assert not audit(patch("input.x > 5", "input.x < 6")).infeasible


@pytest.mark.parametrize("preconditions", [
    ("input.x >= 1", "input.x <= 5"),
    ("input.name == 'a'", "input.name != 'a'"),  # text is not lowered, so nothing is claimed about it
    ("input.x * input.x > 3", "input.x < 2"),  # nor a product of inputs
    ("input.x // input.x > 0",),
    ("input.x", "input.x > 1"),  # truthiness of a number
    ("input.on == 1",),
    ("input.scale + 1 > input.scale",),
])
def test_satisfiable_and_inexpressible_preconditions_pass_stage_3(preconditions):
    for design in (greenfield(*preconditions), patch(*preconditions)):
        outcome = audit(design)
        assert not outcome.infeasible and outcome.receipt.stage3_z3_consistency == "PASS"


def test_a_planner_draft_contradiction_on_invented_numbers_is_repaired_not_certified():
    design = greenfield("input.x >= 10", "input.x <= 5")
    drafted = audit(design, "Double a number.", drafted=True)
    assert not drafted.infeasible
    assert "CONTRADICTORY_PRECONDITIONS" in [f.code for f in drafted.findings]
    assert audit(design, "x is at least 10 and at most 5", drafted=True).infeasible
    assert audit(design).infeasible  # a structured design states its own numbers


def test_run_on_a_design_with_contradictory_preconditions_exits_2_without_building(tmp_path, capsys):
    path = tmp_path / "design.json"
    path.write_text(greenfield("input.x >= 10", "input.x <= 5").model_dump_json())
    transport = ScriptedTransport()
    with pytest.raises(SystemExit) as found:
        main(["--project", str(tmp_path), "run", "--design", str(path), "--json"], transport)
    assert found.value.code == 2 and transport.seen == []
    out = capsys.readouterr().out
    result = json.loads(out[out.index('{\n  "run_id"'):])
    assert result["verdict"] == "SPEC_INFEASIBILITY_CERTIFIED" and result["spent_usd"] == 0
    assert result["certificates"][0]["mus_clause_ids"] == ["f.pre1", "f.pre2"]


def drafted_with(tmp_path, verify: dict):
    replies = planner_replies()
    replies["CONTRACT"] = {**replies["CONTRACT"], "units": [
        {**CORE, "preconditions": ["input.used >= 10", "input.used <= 5"]}]}
    transport = ScriptedTransport(planner={**replies, "VERIFY_CONTRADICTION": verify})
    card = service(tmp_path, transport).draft("used is at least 10 and at most 5: check a quota.")
    return card, [mode for mode, _ in transport.seen]


def test_a_stated_contradiction_in_prose_is_certified_after_one_check(tmp_path):
    card, asked = drafted_with(tmp_path, {"disjoint_clause_ids": []})
    assert card.card_state == "INFEASIBLE" and asked == ["CONTRACT", "VERIFY_CONTRADICTION"]


def test_a_drafting_slip_in_preconditions_is_corrected_by_that_check(tmp_path):
    fixed = {"disjoint_clause_ids": [], "units": [{
        "name": "check_quota", "spec": "used is at least 10 in one case and at most 5 in the other.",
        "preconditions": ["input.used >= 0", "input.limit >= input.used"]}]}
    card, asked = drafted_with(tmp_path, fixed)
    assert card.card_state != "INFEASIBLE" and "VERIFY_CONTRADICTION" in asked
