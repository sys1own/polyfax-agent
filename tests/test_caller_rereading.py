"""A caller's locked cases are written against its callee's answers. When the approver changes one, the callers'
cases are read again with that answer, and what no longer agrees is listed on the card."""

from __future__ import annotations

import json
import re

from support import user_text
from test_card_trust import Reviewer, _flags
from test_planner_airgap import service

from polyfax_agent.planner.card_checks import DISPUTED
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign


def _unit(name: str, callees: tuple[str, ...] = ()) -> UnitDesign:
    spec = f"Return n plus one. Call {callees[0]} for it." if callees else "Return n plus one."
    return UnitDesign(name=name, language="python", signature=f"{name}(In) -> Out", spec=spec, callees=callees)


def _case(unit: str, n: int, r: int, authority: str = "SPEC_DERIVED_PRE_IMPL") -> OracleCase:
    return OracleCase(case_id=f"{unit}-{n}", unit=unit, kind="ok", authority=authority,
                      input_jcs=json.dumps({"n": n}, separators=(",", ":")),
                      expect_jcs=json.dumps({"ok": {"r": r}}, separators=(",", ":")))


DESIGN = BuildSpec(
    title="t", types={"In": {"n": "int"}, "Out": {"r": "int"}},
    units=(_unit("base"), _unit("middle", ("base",)), _unit("top", ("middle",)), _unit("alone")),
    cases=(_case("base", 5, 6), _case("middle", 5, 6), _case("top", 5, 6), _case("top", 7, 8, "HUMAN_SUPPLIED"),
           _case("alone", 5, 6)))


def _planner(tmp_path):
    transport = Reviewer(lambda unit, value: {"kind": "ok", "expect": {"ok": {"r": value["n"] + 2}}})
    planner = service(tmp_path, transport)
    return planner, transport, planner.import_design(DESIGN).plan_session_id


def test_every_caller_is_read_again_with_the_approvers_answer(tmp_path):
    planner, transport, session = _planner(tmp_path)
    assert planner.rereads(session, "base-5") and not planner.rereads(session, "alone-5")
    assert not transport.seen
    card = planner.correct_case(session, "base-5", expect={"ok": {"r": 7}})
    [asked] = [user_text(p) for p in transport.payloads]
    assert 'Decision: unit base, given {"n":5}, answers {"ok":{"r":7}}.' in asked
    questions = json.loads(re.search(r"^## INPUTS\n(.*)$", asked, re.M).group(1))
    assert sorted(q["id"] for q in questions) == ["middle-5", "top-5"], "callers of callers, not the user's own"
    assert sorted(f["case_id"] for f in _flags(card, DISPUTED)) == ["middle-5", "top-5"]
    assert "base is called by" not in " ".join(card.checks["notes"])
    assert "Now disagreeing and listed with the checks: 2." in " ".join(card.checks["notes"])


def test_nothing_is_read_when_no_answer_of_a_callee_changed(tmp_path):
    planner, transport, session = _planner(tmp_path)
    planner.correct_case(session, "base-5", expect={"ok": {"r": 6}})  # the same answer, now the approver's
    planner.correct_case(session, "alone-5", expect={"ok": {"r": 9}})  # nothing calls it
    planner.correct_case(session, "base-5", drop=True)
    assert not transport.seen


def test_without_a_second_reading_the_card_names_what_to_check(tmp_path):
    planner, transport, session = _planner(tmp_path)
    planner.review = False
    card = planner.correct_case(session, "base-5", expect={"ok": {"r": 7}})
    assert not transport.seen
    assert "base is called by middle, top" in " ".join(card.checks["notes"])
