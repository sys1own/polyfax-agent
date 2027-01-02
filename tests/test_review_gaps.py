"""A rehearsal that keeps disagreeing with a locked case puts it to the approver, and a second reading that answers
with an error the unit cannot return is asked again instead of becoming a dispute. No network."""

from __future__ import annotations

import json

import pytest
from support import ScriptedTransport, body, user_text
from test_card_trust import DISPUTED, QUOTA, Reviewer, err, ok, quota_truth
from test_planner_airgap import planner_replies, raw_cases, service
from test_rehearsal import _provider, _segments

from polyfax_agent.planner import action_card_service
from polyfax_agent.planner.action_card_service import assumption_ids
from polyfax_agent.planner.card_checks import card_flags
from polyfax_agent.planner.rehearsal import Rehearsal, rehearse
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.schemas.errors import CardError
from polyfax_agent.storage.sealing import canonical_jcs


def _approve(planner, card, accepted=()):
    return planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest,
                           assumption_ids(planner.design(card.plan_session_id)), 1.0, accepted)


def _reviews(transport):
    return [user_text(p) for p in transport.payloads if "MODE: REVIEW\n" in user_text(p)]


# ---- an answer the unit cannot return ---------------------------------------------------------------------------

def _reader(stubborn):
    """Answers the case whose amount is 0 with an undeclared code, once or every time it is asked."""
    holder: list[ScriptedTransport] = []

    def answer(unit, value):
        again = "## CANNOT RETURN" in user_text(holder[0].payloads[-1])
        if (value["used"], value["amount"]) == (0, 0) and (stubborn or not again):
            return err("E_NOPE")
        return quota_truth(unit, value)

    transport = Reviewer(answer, planner=planner_replies())
    holder.append(transport)
    return transport


def test_an_undeclared_code_is_asked_again_blind_and_raises_no_dispute(tmp_path):
    transport = _reader(stubborn=False)
    planner = service(tmp_path, transport)
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    card = planner.draft(QUOTA)

    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], said
    first, again = _reviews(transport)
    assert "## CANNOT RETURN\ncheck_quota returns no error but E_AMOUNT." in again
    [asked] = json.loads(again.split("## INPUTS\n")[1].split("\n")[0])
    assert asked["input"] == {"used": 0, "amount": 0, "limit": 10}, "only the answer at fault is asked for again"
    assert "E_NOPE" not in again and "expect_jcs" not in again, "no earlier answer and no locked value is shown"
    assert any("cannot return; asking again" in line for line in said)
    total = len(raw_cases())
    assert f"{total} of {total} locked case(s)" in " ".join(card.checks["notes"])


def test_a_code_that_stays_undeclared_is_a_dispute_without_a_second_answer_to_lock(tmp_path):
    transport = _reader(stubborn=True)
    planner = service(tmp_path, transport)
    card = planner.draft(QUOTA)
    [flag] = card.checks["flags"]
    assert flag["code"] == DISPUTED and flag["other_expect"] == ""
    assert "which check_quota cannot return" in flag["message"]
    assert sum("## CANNOT RETURN" in text for text in _reviews(transport)) == 1, "asked once more, not in a loop"
    _approve(planner, card, [flag["id"]])


def test_a_unit_that_declares_no_error_never_offers_an_error_as_the_second_answer():
    """The reported shape: a command line that writes its refusals to stdout, and a reader that answers `err`."""
    unit = UnitDesign(name="cli", language="python", signature="cli(In) -> Out", spec="Writes refusals to stdout.")
    case = OracleCase(case_id="cli-29", unit="cli", kind="nok", input_jcs='{"argv":[]}',
                      expect_jcs='{"ok":{"stdout":"E_X"}}')
    design = BuildSpec(title="cli", mode="GREENFIELD", types={"In": {"argv": "[string]"}, "Out": {"stdout": "string"}},
                       units=(unit,), cases=(case,))
    dispute = {"unit": "cli", "input_jcs": case.input_jcs, "expect_jcs": case.expect_jcs,
               "other_jcs": '{"err":"E_X"}', "other_kind": "nok"}
    flags, _ = card_flags(design, "a command line", {"disputes": [dispute]}, {}, ["cli-29"])
    [flag] = [f for f in flags if f["code"] == DISPUTED]
    assert flag["other_expect"] == "" and flag["other_kind"] == "" and "cannot return" in flag["message"]


# ---- a rehearsal that keeps disagreeing ---------------------------------------------------------------------------

def test_a_rehearsal_keeps_what_its_last_body_returned(tmp_path):
    design = _segments()
    confirmed = frozenset(c.case_id for c in design.cases)
    found = rehearse(design, _provider(tmp_path, ScriptedTransport(compile={"meets": body("return Out(hit=False)")})),
                     confirmed=confirmed)
    assert found.unmet["meets"] and set(found.instead) == set(found.unmet["meets"])
    assert all(json.loads(v) == {"ok": {"hit": False}} for v in found.instead.values())


def _wrong_case_both_readings_agree_on(tmp_path, monkeypatch, instead=True):
    """used + amount == limit is granted by the spec. The drafted case says refused, and so does the reader."""
    cases = raw_cases()
    at = next(n for n, c in enumerate(cases) if c["input"]["used"] == 8 and c["input"]["amount"] == 2)
    truth = cases[at]["expect"]
    cases[at] = {**cases[at], "kind": "nok", "expect": {"ok": {"allowed": False, "remaining": 2}}}
    identifier = f"check_quota-{at + 1}"

    def reader(unit, value):
        if (value["used"], value["amount"]) == (8, 2):
            return ok({"allowed": False, "remaining": 2}, "nok")
        return quota_truth(unit, value)

    found = Rehearsal(unmet={"check_quota": [identifier]},
                      instead={identifier: canonical_jcs(truth)} if instead else {})
    monkeypatch.setattr(action_card_service, "rehearse", lambda design, provider, **how: found)
    planner = service(tmp_path, Reviewer(reader, planner={**planner_replies(), "CASES": {"cases": cases}}))
    planner.rehearsal = True
    return planner, planner.draft(QUOTA), identifier, truth


def _expect(planner, card, identifier):
    return json.loads(next(c for c in planner.design(card.plan_session_id).cases
                           if c.case_id == identifier).expect_jcs)


def test_a_pro_confirmed_case_that_rehearsal_disagrees_on_only_warns(tmp_path, monkeypatch):
    """When both plan:cases and blind Pro plan:review agreed, a throwaway body bug never creates a DISPUTED CASE."""
    planner, card, identifier, truth = _wrong_case_both_readings_agree_on(tmp_path, monkeypatch)
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"]
    assert identifier in " ".join(card.checks["notes"])
    assert _expect(planner, card, identifier) != truth, "nothing is changed without the approver"
    approval = _approve(planner, card)
    assert approval.approval_digest


def test_an_unread_case_that_rehearsal_answers_differently_still_requires_decision(tmp_path, monkeypatch):
    """When blind Pro plan:review gave no readable answer, a rehearsal disagreement still surfaces a check to decide."""
    cases = raw_cases()
    at = next(n for n, c in enumerate(cases) if c["input"]["used"] == 8 and c["input"]["amount"] == 2)
    truth = cases[at]["expect"]
    cases[at] = {**cases[at], "kind": "nok", "expect": {"ok": {"allowed": False, "remaining": 2}}}
    identifier = f"check_quota-{at + 1}"

    def reader(unit, value):
        if (value["used"], value["amount"]) == (8, 2):
            return {"kind": "ok", "expect": {"ok": {"wrong_shape": True}}}
        return quota_truth(unit, value)

    found = Rehearsal(answers={identifier: canonical_jcs(truth)})
    monkeypatch.setattr(action_card_service, "rehearse", lambda design, provider, **how: found)
    planner = service(tmp_path, Reviewer(reader, planner={**planner_replies(), "CASES": {"cases": cases}}))
    planner.rehearsal = True
    card = planner.draft(QUOTA)
    [flag] = card.checks["flags"]
    assert flag["code"] == DISPUTED and flag["case_id"] == identifier and not flag["blocking"]
    assert "a rehearsal body written from the contract alone returns" in flag["message"]
    assert json.loads(flag["other_expect"]) == truth
    with pytest.raises(CardError, match=flag["id"]):
        _approve(planner, card)
    used = planner.correct_case(card.plan_session_id, identifier, expect=json.loads(flag["other_expect"]))
    assert not used.checks["flags"] and _expect(planner, used, identifier) == truth
    assert used.checks["resolved"][-1]["action"] == "SECOND_ANSWER"


def test_a_rehearsal_with_no_usable_answer_only_warns(tmp_path, monkeypatch):
    _, card, identifier, _ = _wrong_case_both_readings_agree_on(tmp_path, monkeypatch, instead=False)
    assert not card.checks["flags"] and identifier in " ".join(card.checks["notes"])
