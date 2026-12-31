"""A throwaway implementation, written before approval, finds what the drafted cases missed."""

from __future__ import annotations

import json

import pytest
from support import QUOTA_PYTHON, ScriptedTransport, body, case, run_build, user_text
from test_card_trust import DISPUTED, QUOTA, Reviewer, err, quota_truth
from test_planner_airgap import CORE, planner_replies, raw_cases, service

from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner import action_card_service
from polyfax_agent.planner.rehearsal import Rehearsal, rehearse
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.storage.state_db import StateDB

FIELDS = ("ax", "ay", "bx", "by", "cx", "cy", "dx", "dy")
SEGMENTS = """def side(px, py, qx, qy, rx, ry):
    return (qx - px) * (ry - py) - (qy - py) * (rx - px)
o1 = side(input.ax, input.ay, input.bx, input.by, input.cx, input.cy)
o2 = side(input.ax, input.ay, input.bx, input.by, input.dx, input.dy)
o3 = side(input.cx, input.cy, input.dx, input.dy, input.ax, input.ay)
o4 = side(input.cx, input.cy, input.dx, input.dy, input.bx, input.by)
def on(px, py, qx, qy, rx, ry):
    return min(px, qx) <= rx <= max(px, qx) and min(py, qy) <= ry <= max(py, qy)
hit = ((o1 == 0 and on(input.ax, input.ay, input.bx, input.by, input.cx, input.cy))
       or (o2 == 0 and on(input.ax, input.ay, input.bx, input.by, input.dx, input.dy))
       or (o3 == 0 and on(input.cx, input.cy, input.dx, input.dy, input.ax, input.ay))
       or (o4 == 0 and on(input.cx, input.cy, input.dx, input.dy, input.bx, input.by))
       or (((o1 > 0 and o2 < 0) or (o1 < 0 and o2 > 0)) and ((o3 > 0 and o4 < 0) or (o3 < 0 and o4 > 0))))
return Out(hit=hit)"""


def _segments() -> BuildSpec:
    """Two crossings, a miss, a touch at an end and another miss: nothing that separates the four end tests."""
    rows = [((0, 0, 4, 4, 0, 4, 4, 0), True), ((0, 0, 4, 0, 0, 1, 4, 1), False), ((0, 0, 4, 0, 4, 0, 7, 3), True),
            ((-5, 3, 0, -4, 1, 1, 6, 2), False)]
    cases = tuple(case("meets", n, "ok" if hit else "nok", dict(zip(FIELDS, at, strict=True)), {"ok": {"hit": hit}})
                  for n, (at, hit) in enumerate(rows))
    unit = UnitDesign(name="meets", language="python", signature="meets(In) -> Out",
                      spec="Whether two closed segments ab and cd share a point.")
    return BuildSpec(title="segments", mode="GREENFIELD", types={"In": {f: "int" for f in FIELDS},
                     "Out": {"hit": "bool"}}, units=(unit,), cases=cases)


def _provider(tmp_path, transport) -> Provider:
    return Provider(BudgetGovernor(StateDB(tmp_path / "ledger.sqlite"), "s", "planner", 0.5), transport)


def _score(tmp_path, design):
    result = run_build(tmp_path, design, ScriptedTransport(compile={"meets": body(SEGMENTS)}))
    return result.verdict, result.mutation["meets"]["eff_ms"]


def test_rehearsal_finds_the_inputs_that_the_drafted_cases_missed(tmp_path):
    design = _segments()
    transport = ScriptedTransport(compile={"meets": body(SEGMENTS)})
    found = rehearse(design, _provider(tmp_path, transport))
    _, attempted, told_apart = found.scores["meets"]
    assert found.cases and attempted > told_apart > 0 and not found.skipped
    asked = "".join(user_text(p) for p in transport.payloads)
    assert '"ax":-5' not in asked and "-5,3,0,-4" not in asked, "the throwaway body never sees a locked case"
    for extra in found.cases:
        assert json.loads(extra["expect_jcs"]) == {"ok": {"hit": _meets(json.loads(extra["input_jcs"]))}}

    grown = design.model_copy(update={"cases": (*design.cases, *(OracleCase(**c) for c in found.cases))})
    verdict, before = _score(tmp_path / "before", design)
    assert verdict == "INCONCLUSIVE_UNVERIFIED" and before < 0.75
    verdict, after = _score(tmp_path / "after", grown)
    assert verdict == "BUILD_CERTIFIED" and after > before


def _meets(v) -> bool:
    """The truth, by other means: clip one segment's parameter against the other in exact fractions."""
    from fractions import Fraction

    ax, ay, bx, by, cx, cy, dx, dy = (v[f] for f in FIELDS)
    rx, ry, sx, sy = bx - ax, by - ay, dx - cx, dy - cy
    den, qx, qy = rx * sy - ry * sx, cx - ax, cy - ay
    if den:
        return 0 <= Fraction(qx * sy - qy * sx, den) <= 1 and 0 <= Fraction(qx * ry - qy * rx, den) <= 1
    if (rx, ry) == (0, 0):
        rx, ry, sx, sy, qx, qy = sx, sy, rx, ry, -qx, -qy
    if (rx, ry) == (0, 0):
        return (qx, qy) == (0, 0)
    if qx * ry - qy * rx:
        return False
    length = rx * rx + ry * ry
    first, last = sorted((Fraction(qx * rx + qy * ry, length), Fraction((qx + sx) * rx + (qy + sy) * ry, length)))
    return first <= 1 and last >= 0


@pytest.mark.parametrize("unsafe", ["import os\nos.getcwd()\nreturn Out(hit=True)",
                                    "return Out(hit=open('/etc/hostname').read() == '')"])
def test_rehearsal_does_not_run_a_body_a_build_would_refuse(tmp_path, unsafe):
    found = rehearse(_segments(), _provider(tmp_path, ScriptedTransport(compile={"meets": body(unsafe)})))
    assert found.skipped == ["meets"] and not found.cases and not found.answers


def test_a_body_that_contradicts_a_confirmed_case_is_mended_once_or_left_out(tmp_path):
    design = _segments()
    confirmed = frozenset(c.case_id for c in design.cases)
    wrong = body("return Out(hit=False)")
    mended = ScriptedTransport(compile={"meets": [wrong, body(SEGMENTS)]})
    found = rehearse(design, _provider(tmp_path, mended), confirmed=confirmed)
    assert found.cases and not found.skipped
    assert "meets-1" in user_text(mended.payloads[-1]) or "hit" in user_text(mended.payloads[-1])
    assert json.loads(found.answers["meets-1"]) == {"ok": {"hit": False}}, "the first reading is what is kept"

    stubborn = ScriptedTransport(compile={"meets": wrong})
    found = rehearse(design, _provider(tmp_path / "again", stubborn), confirmed=confirmed)
    assert found.skipped == ["meets"] and not found.cases and len(stubborn.payloads) == 2
    assert "meets-0" in found.unmet["meets"]


# ---- what the planner does with it ---------------------------------------------------------------------------

def _candidate(number, value, expect):
    return {"case_id": f"check_quota-r{number}", "unit": "check_quota", "kind": "ok",
            "input_jcs": canonical_jcs(value), "expect_jcs": canonical_jcs({"ok": expect})}


def _planner(tmp_path, transport):
    planner = service(tmp_path, transport)
    planner.rehearsal = True
    return planner


def test_a_rehearsal_case_is_locked_only_when_the_second_reading_agrees(tmp_path, monkeypatch):
    right = _candidate(1, {"used": 3, "amount": 4, "limit": 9}, {"allowed": True, "remaining": 2})
    wrong = _candidate(2, {"used": 1, "amount": 1, "limit": 9}, {"allowed": True, "remaining": 1})
    monkeypatch.setattr(action_card_service, "rehearse",
                        lambda design, provider, **how: Rehearsal(cases=[right, wrong]))
    planner = _planner(tmp_path, Reviewer(quota_truth, planner=planner_replies()))
    card = planner.draft(QUOTA)
    locked = {c.case_id for c in planner.design(card.plan_session_id).cases}
    assert "check_quota-r1" in locked and "check_quota-r2" not in locked
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], "no decision is added"
    assert "check_quota-r1" in " ".join(card.checks["notes"])


def test_the_body_and_the_reader_correct_a_case_that_reconciliation_left_disputed(tmp_path, monkeypatch):
    cases = raw_cases()
    at, drafted = next((n, c) for n, c in enumerate(cases) if c["expect"].get("ok", {}).get("allowed"))
    truth = dict(drafted["expect"]["ok"])
    cases[at] = {**drafted, "expect": {"ok": {**truth, "remaining": truth["remaining"] + 1}}}
    identifier = f"check_quota-{at + 1}"
    held = []

    def throwaway(design, provider, **how):
        held.append(how["confirmed"])
        return Rehearsal(answers={identifier: canonical_jcs({"ok": truth})})

    monkeypatch.setattr(action_card_service, "rehearse", throwaway)
    transport = Reviewer(quota_truth, planner={**planner_replies(), "CASES": {"cases": cases}})
    planner = _planner(tmp_path, transport)
    card = planner.draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL"
    assert not [f for f in card.checks["flags"] if f["code"] == DISPUTED]
    assert identifier not in held[0] and len(held[0]) == len(cases) - 1, "the body is held to the confirmed cases only"
    fixed = next(c for c in planner.design(card.plan_session_id).cases if c.case_id == identifier)
    assert json.loads(fixed.expect_jcs) == {"ok": truth}


def test_the_card_says_where_a_body_written_from_the_contract_went_wrong(tmp_path, monkeypatch):
    monkeypatch.setattr(action_card_service, "rehearse",
                        lambda design, provider, **how: Rehearsal(unmet={"check_quota": ["check_quota-2"]}))
    card = _planner(tmp_path, Reviewer(quota_truth, planner=planner_replies())).draft(QUOTA)
    assert "check_quota-2" in " ".join(card.checks["notes"])
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], "a warning, not a decision"


# ---- a contract a body cannot follow is reworded --------------------------------------------------------------

CLEARER = CORE["spec"] + " An allowed request leaves limit - used - amount."
BOUNDARY_WRONG = QUOTA_PYTHON.replace("total > input.limit", "total >= input.limit")


def _reworded(tmp_path, compiled, reviewer=quota_truth, spec=CLEARER):
    contract = {**planner_replies()["CONTRACT"], "units": [{**CORE, "language": "python"}]}
    transport = Reviewer(reviewer, compile={"check_quota": compiled}, planner={
        **planner_replies(), "CONTRACT": contract, "CLARIFY": {"units": [{"name": "check_quota", "spec": spec}]}})
    planner = _planner(tmp_path, transport)
    card = planner.draft(QUOTA)
    return transport, card, planner.design(card.plan_session_id)


def test_a_spec_that_a_body_could_not_follow_is_reworded_and_proven(tmp_path):
    assert BOUNDARY_WRONG != QUOTA_PYTHON
    transport, card, design = _reworded(tmp_path, [body(BOUNDARY_WRONG), body(BOUNDARY_WRONG), body(QUOTA_PYTHON)])
    assert design.units[0].spec == CLEARER
    modes = [mode for mode, _ in transport.seen]
    at = modes.index("CLARIFY")
    assert modes[at + 1:at + 3] == ["REVIEW", "COMPILE"], "read again blind, then written again"
    asked = user_text(transport.payloads[at])
    assert '"confirmed":' in asked and '"got":' in asked
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"]
    notes = " ".join(card.checks["notes"])
    assert "Reworded the spec of check_quota" in notes and "did not give the confirmed answer" not in notes


@pytest.mark.parametrize("why", ["still cannot follow it", "the reading now disagrees"])
def test_a_rewording_that_settles_nothing_is_dropped(tmp_path, why):
    if why == "still cannot follow it":
        transport, card, design = _reworded(tmp_path, body(BOUNDARY_WRONG))
    else:
        def reader(unit, value):
            moved = any("leaves limit" in user_text(p) for p in transport_seen)
            return err("E_AMOUNT") if moved else quota_truth(unit, value)

        transport_seen: list = []
        contract = {**planner_replies()["CONTRACT"], "units": [{**CORE, "language": "python"}]}
        transport = Reviewer(reader, compile={"check_quota": [body(BOUNDARY_WRONG), body(BOUNDARY_WRONG),
                                                              body(QUOTA_PYTHON)]},
                             planner={**planner_replies(), "CONTRACT": contract,
                                      "CLARIFY": {"units": [{"name": "check_quota", "spec": CLEARER}]}})
        transport_seen = transport.payloads
        planner = _planner(tmp_path, transport)
        card = planner.draft(QUOTA)
        design = planner.design(card.plan_session_id)
    assert design.units[0].spec == CORE["spec"]
    # The body may be the one at fault, so the case is put to the approver and not changed.
    assert card.card_state == "READY_FOR_APPROVAL" and card.checks["flags"]
    assert all(f["code"] == DISPUTED and not f["blocking"] and "rehearsal body" in f["message"]
               for f in card.checks["flags"])
    notes = " ".join(card.checks["notes"])
    assert "did not give the confirmed answer" in notes and "Reworded" not in notes
    assert [mode for mode, _ in transport.seen].count("CLARIFY") == 1


def test_a_draft_with_nothing_disputed_says_nothing_about_reconciling(tmp_path):
    planner = service(tmp_path, Reviewer(quota_truth, planner=planner_replies()))
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    planner.draft(QUOTA)
    assert said and not [text for text in said if "disputed" in text.lower()]


def test_a_draft_is_rehearsed_from_its_own_contract(tmp_path):
    contract = {**planner_replies()["CONTRACT"], "units": [{**CORE, "language": "python"}]}
    transport = Reviewer(quota_truth, planner={**planner_replies(), "CONTRACT": contract},
                         compile={"check_quota": body(QUOTA_PYTHON)})
    card = _planner(tmp_path, transport).draft(QUOTA)
    modes = [mode for mode, _ in transport.seen]
    assert modes.index("REVIEW") < modes.index("COMPILE") and card.card_state == "READY_FOR_APPROVAL"
    assert not card.checks["flags"]
