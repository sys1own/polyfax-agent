"""A second reading is held to the unit's output type, a case written twice is locked once, a rehearsed refusal is
tagged as one, and a dispute is settled only by two independent agreements. No network."""

from __future__ import annotations

import json
import shutil

import pytest
from support import ScriptedTransport, body, case, user_text
from test_card_trust import DISPUTED, QUOTA, Reviewer, err, ok, quota_truth
from test_planner_airgap import planner_replies, raw_cases, service
from test_rehearsal import _planner, _provider
from test_web_api_and_sse import draft, events, make, new_project, quota_transport

from polyfax_agent.consistency.autospec_gate import audit, without_repeats
from polyfax_agent.control.deepseek_provider import pulse_text
from polyfax_agent.planner import action_card_service
from polyfax_agent.planner.card_checks import Shapes, output_shape
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.planner.rehearsal import Rehearsal, _kind, rehearse
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.storage.sealing import canonical_jcs

needs = pytest.mark.skipif(not shutil.which("python3"), reason="needs python3")

TYPES = {"State": {"count": "int"}, "TruncateInput": {"state": "State", "keep": "int"},
         "TruncateOutput": {"state": "State"}}
TRUNCATE = {"name": "simulate_truncation", "language": "python",
            "signature": "simulate_truncation(TruncateInput) -> TruncateOutput ! E_KEEP",
            "spec": "Reject keep < 0 with E_KEEP. Return the new state, whose count is the smaller of state.count "
                    "and keep.",
            "preconditions": ["input.state.count >= 0"],
            "postconditions": ["output.state.count <= input.state.count"]}


def _drafted(count, keep):
    value = {"state": {"count": count}, "keep": keep}
    expect = {"err": "E_KEEP"} if keep < 0 else {"ok": {"state": {"count": min(count, keep)}}}
    return {"unit": TRUNCATE["name"], "kind": "nok" if keep < 0 else "ok", "input": value, "expect": expect}


ROWS = [(3, 2), (1, 5), (4, 0), (2, 2), (0, 0), (0, 3), (2, -1), (1, -2)]


def _truncation(answer, cases=None):
    contract = {"title": "truncate", "types": TYPES, "units": [TRUNCATE], "open_questions": [], "assumptions": []}
    return Reviewer(answer, planner={"CONTRACT": contract,
                                     "CASES": {"cases": cases or [_drafted(*row) for row in ROWS]}})


def _inner(unit, value):
    """The reported shape: the values are right and the one field that holds them is left out."""
    if value["keep"] < 0:
        return err("E_KEEP")
    return ok({"count": min(value["state"]["count"], value["keep"])})


def _asked(transport, mode):
    return [user_text(p) for p in transport.payloads if f"MODE: {mode}\n" in user_text(p)]


def _design(**types) -> BuildSpec:
    unit = UnitDesign(**{**TRUNCATE, "preconditions": (), "postconditions": ()})
    return BuildSpec(title="truncate", mode="GREENFIELD", types={**TYPES, **types}, units=(unit,), cases=())


# ---- the answer is read as the unit's output type ------------------------------------------------------------

def test_the_second_reader_is_told_the_exact_top_level_fields(tmp_path):
    shape = ('simulate_truncation -> TruncateOutput { state: State }; every ok reply is {"ok": {"state": ..}}')
    assert output_shape(_design(), "simulate_truncation") == shape
    transport = _truncation(_inner)
    service(tmp_path, transport).draft(QUOTA)
    assert f"## OUTPUT SHAPES\n{shape}\n" in _asked(transport, "REVIEW")[0]
    assert "OUTPUT SHAPES" in PLANNER_PROTOCOL


def test_a_left_out_wrapper_is_agreement_not_a_dispute(tmp_path):
    transport = _truncation(_inner)
    card = service(tmp_path, transport).draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL", (card.autospec_audit["findings"], card.checks)
    assert not card.checks["flags"]
    assert len(_asked(transport, "REVIEW")) == 1 and not _asked(transport, "RECONCILE")
    assert f"{len(ROWS)} of {len(ROWS)} locked case(s)" in " ".join(card.checks["notes"])


@pytest.mark.parametrize(("given", "read"), [
    ({"count": 2}, {"state": {"count": 2}}),
    ({"state": {"state": {"count": 2}}}, {"state": {"count": 2}}),
    ({"state": {"count": 2}}, {"state": {"count": 2}}),
])
def test_only_the_one_field_name_is_put_right(given, read):
    assert Shapes(_design()).read("simulate_truncation", {"ok": given}) == ({"ok": read}, "")


@pytest.mark.parametrize("given", [{"total": 2}, {"state": {"total": 2}}, {"state": {"count": "2"}}, 2])
def test_anything_else_is_not_an_answer(given):
    expect, fault = Shapes(_design()).read("simulate_truncation", {"ok": given})
    assert expect == {"ok": given} and fault


def test_a_record_of_two_fields_is_never_rearranged():
    design = _design(TruncateOutput={"state": "State", "dropped": "int"})
    assert Shapes(design).read("simulate_truncation", {"ok": {"count": 2}})[1]


def test_an_answer_of_another_shape_is_asked_again_and_never_offered(tmp_path):
    def answer(unit, value):
        if (value["state"]["count"], value["keep"]) == (3, 2):
            return ok({"total": 2})
        return _inner(unit, value)

    transport = _truncation(answer)
    card = service(tmp_path, transport).draft(QUOTA)
    first, again = _asked(transport, "REVIEW")
    assert "An ok value was not a simulate_truncation output" in again and '{"ok": {"state": ..}}' in again
    [asked] = json.loads(again.split("## INPUTS\n")[1].split("\n")[0])
    assert asked["input"]["keep"] == 2 and '"total": 2' not in again, "only that input, and no earlier answer"
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.checks
    assert "no answer of the declared output type" in " ".join(card.checks["notes"])
    assert not _asked(transport, "RECONCILE")


def test_a_rehearsal_that_differs_from_an_unread_case_is_still_shown(tmp_path, monkeypatch):
    def answer(unit, value):
        return ok({"total": 2}) if (value["state"]["count"], value["keep"]) == (3, 2) else _inner(unit, value)

    other = canonical_jcs({"ok": {"state": {"count": 3}}})
    monkeypatch.setattr(action_card_service, "rehearse",
                        lambda design, provider, **how: Rehearsal(answers={"simulate_truncation-1": other}))
    card = _planner(tmp_path, _truncation(answer)).draft(QUOTA)
    [flag] = [f for f in card.checks["flags"] if f["code"] == DISPUTED]
    said = flag["message"]
    assert "gave no answer of the declared output type" in said and "after being shown" not in said


# ---- a case written twice is locked once ---------------------------------------------------------------------

def _locked(identifier, data, expect, authority="SPEC_DERIVED_PRE_IMPL"):
    return {"case_id": identifier, "unit": "append", "kind": "nok" if "err" in expect else "ok",
            "input_jcs": canonical_jcs({"data": data}), "expect_jcs": canonical_jcs(expect), "authority": authority}


LONG = {"$repeat_str": "a", "count": 65}


def test_repeats_are_one_case_however_they_are_written():
    refusal = {"err": "E_DATA_TOO_LONG"}
    cases = [_locked("append-1", LONG, refusal), _locked("append-2", LONG, refusal),
             _locked("append-3", "a" * 65, refusal), _locked("append-4", LONG, refusal),
             _locked("append-5", "ab", {"ok": {"length": 2}})]
    kept, dropped = without_repeats(cases)
    assert [c["case_id"] for c in kept] == ["append-1", "append-5"]
    assert dropped == [f"append-{n} repeats append-1" for n in (2, 3, 4)]


def test_the_case_a_person_supplied_is_the_one_kept():
    cases = [_locked("append-1", "ab", {"ok": {"length": 2}}),
             _locked("mine", "ab", {"ok": {"length": 2}}, "HUMAN_SUPPLIED")]
    assert [c["case_id"] for c in without_repeats(cases)[0]] == ["mine"]


def test_two_answers_for_one_input_are_not_repeats_and_still_fail(tmp_path):
    cases = [_locked("append-1", LONG, {"err": "E_DATA_TOO_LONG"}),
             _locked("append-2", "a" * 65, {"ok": {"length": 65}})]
    assert without_repeats(cases)[0] == cases
    unit = UnitDesign(name="append", language="python", signature="append(In) -> Out ! E_DATA_TOO_LONG",
                      spec="Reject data longer than 64 with E_DATA_TOO_LONG; else return its length.")
    design = BuildSpec(title="append", mode="GREENFIELD", types={"In": {"data": "string"}, "Out": {"length": "int"}},
                       units=(unit,), cases=tuple(cases))
    assert "CONFLICTING_ORACLE_CASE" in {f.code for f in audit(design).findings}


def test_a_first_draft_with_repeats_locks_each_once(tmp_path):
    transport = ScriptedTransport(planner={**planner_replies(), "CASES": {"cases": raw_cases() * 3}})
    planner = service(tmp_path, transport)
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    card = planner.draft(QUOTA)
    assert len(planner.design(card.plan_session_id).cases) == len(raw_cases())
    assert any("Left out exact repeat(s)" in line for line in said)


# ---- a refusal found by rehearsal is tagged as one -----------------------------------------------------------

VERIFY = UnitDesign(name="verify_ledger", language="python", signature="verify_ledger(In) -> Out",
                    spec="valid is true iff every seq is one more than the one before it; else reason is seq_gap.")


@pytest.mark.parametrize(("expect", "signature", "kind"), [
    ({"ok": {"reason": "seq_gap", "valid": False}}, "v(In) -> Out", "nok"),
    ({"ok": {"ok": False}}, "v(In) -> Out", "nok"),
    ({"ok": {"reason": "", "valid": True}}, "v(In) -> Out", "ok"),
    ({"ok": {"valid": False}}, "v(In) -> Out ! E_BAD", "ok"),
    ({"err": "E_BAD"}, "v(In) -> Out ! E_BAD", "nok"),
    ({"ok": {"truncated": False}}, "v(In) -> Out", "ok"),
])
def test_the_kind_of_a_rehearsed_case(expect, signature, kind):
    unit = UnitDesign(name="v", language="python", signature=signature, spec="s")
    assert _kind(unit, canonical_jcs(expect)) == kind


@needs
def test_a_rehearsed_verdict_of_no_is_a_nok_case(tmp_path):
    design = BuildSpec(
        title="verify", mode="GREENFIELD", types={"In": {"seqs": "[int]"}, "Out": {"valid": "bool"}}, units=(VERIFY,),
        cases=(case("verify_ledger", 1, "ok", {"seqs": []}, {"ok": {"valid": True}}),
               case("verify_ledger", 2, "ok", {"seqs": [1, 2]}, {"ok": {"valid": True}})))
    written = """for at in range(1, len(input.seqs)):
    if input.seqs[at] != input.seqs[at - 1] + 1:
        return Out(valid=False)
return Out(valid=True)"""
    found = rehearse(design, _provider(tmp_path, ScriptedTransport(compile={"verify_ledger": body(written)})))
    refusals = [c for c in found.cases if json.loads(c["expect_jcs"]) == {"ok": {"valid": False}}]
    assert refusals and {c["kind"] for c in refusals} == {"nok"}, found


# ---- a dispute settles only on two independent agreements -----------------------------------------------------

def _settling(tmp_path, monkeypatch, *, second_look_agrees=True, body_agrees=True, verdict=None):
    """check_quota-1 is drafted right, and the reader gets it wrong until the rehearsal has run."""
    drafted = raw_cases()[0]
    truth = drafted["expect"]
    wrong, third = ({"ok": {**truth["ok"], "remaining": truth["ok"]["remaining"] + n}} for n in (1, 2))
    rehearsed: list[bool] = []

    def reader(unit, value):
        if value == drafted["input"] and not (rehearsed and second_look_agrees):
            return {"kind": "ok", "expect": wrong}
        return quota_truth(unit, value)

    def throwaway(design, provider, **how):
        rehearsed.append(True)
        return Rehearsal(answers={"check_quota-1": canonical_jcs(truth if body_agrees else third)})

    monkeypatch.setattr(action_card_service, "rehearse", throwaway)
    replies = planner_replies()
    if verdict:
        replies["RECONCILE"] = {"cases": [], "verdicts": [{"id": "check_quota-1", "verdict": verdict}]}
    transport = Reviewer(reader, planner=replies)
    card = _planner(tmp_path, transport).draft(QUOTA)
    return card, [f for f in card.checks["flags"] if f["code"] == DISPUTED], transport


def test_the_body_and_a_further_reading_settle_a_dispute(tmp_path, monkeypatch):
    card, disputes, transport = _settling(tmp_path, monkeypatch)
    assert card.card_state == "READY_FOR_APPROVAL" and not disputes, card.checks
    last = _asked(transport, "REVIEW")[-1]
    asked = last.split("## READ AGAIN\n" if "## READ AGAIN\n" in last else "## INPUTS\n")[1].split("\n")[0]
    assert all("expect" not in question for question in json.loads(asked)), "the further reading is blind"
    assert "Settled 1 disputed case(s)" in " ".join(card.checks["notes"])


@pytest.mark.parametrize("how", [{"second_look_agrees": False}, {"body_agrees": False},
                                 {"verdict": "GENUINE_SPEC_AMBIGUITY"}])
def test_anything_short_of_that_stays_with_the_approver(tmp_path, monkeypatch, how):
    card, disputes, _ = _settling(tmp_path, monkeypatch, **how)
    assert len(disputes) == 1, card.checks


# ---- the log says which call is which ------------------------------------------------------------------------

def test_every_planner_line_names_its_unit_or_batch(tmp_path):
    studio, client = make(tmp_path, quota_transport())
    with client:
        project = new_project(client)
        draft(client, project)
        rows = events(client, project)
    studio.close()
    calls = [e["data"] for e in rows if e["type"] == "planner_call"]
    started = [d["text"] for d in calls if d["phase"] == "start"]
    finished = [d["text"] for d in calls if d["phase"] == "done"]
    assert any(t.startswith("Planner model call started (plan:cases: check_quota, ") for t in started), started
    assert any(t.startswith("Planner model call started (plan:review [1/1: check_quota], ") for t in started), started
    assert any(t.startswith("Planner model call finished (plan:review [1/1: check_quota]): ") for t in finished)
    ids = {d["call_id"] for d in calls if d["phase"] in ("start", "done")}
    assert len(ids) == len(started), "one id for each call, on its start and its finish"
    assert len([e["event_id"] for e in rows]) == len({e["event_id"] for e in rows})
    assert pulse_text("plan:review", "reasoning", 5, about="[2/4: verify_ledger]").startswith(
        "Planner reasoning (plan:review [2/4: verify_ledger], ")
