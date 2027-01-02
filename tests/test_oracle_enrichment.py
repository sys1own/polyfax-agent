"""Boundary coverage of locked packs, the air-gapped enrichment of a weak one, and the log of a resumed run."""

from __future__ import annotations

import json
import re
import shutil

import pytest
from support import (
    QUOTA_RUST,
    TAKE_BOUNDARY_CASES,
    TAKE_RUST,
    TAKE_TYPES,
    TAKE_UNIT,
    TAKE_WEAK_CASES,
    ScriptedTransport,
    _took,
    body,
    case,
    quota_cases,
    quota_design,
    quota_unit,
    run_build,
    take_replies,
    user_text,
)
from test_planner_airgap import service
from test_web_api_and_sse import WebTransport, approval, build, draft, events, make, new_project

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.control.run_model import RunConfig
from polyfax_agent.governance.budget import ledger_rows
from polyfax_agent.overlay.wave_harness import separating_input
from polyfax_agent.planner.action_card_service import add_cases, cases_from_reply, checkable, survivor_summary
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import predicates

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo and python3")

# Rust rejects this: `have` is bound without `mut` and assigned twice (E0384).
TAKE_E0384 = TAKE_RUST.replace("let have = if input.available < 0 { 0 } else { input.available };",
                               "let have;\nhave = input.available;\nif have < 0 {\n    have = 0;\n}")


def _design(unit: UnitDesign, cases: list[dict], types=TAKE_TYPES) -> BuildSpec:
    return BuildSpec(title=unit.name, types=types, units=(unit,),
                     cases=tuple(cases_from_reply({"cases": cases}, {unit.name})))


def _gaps(design: BuildSpec) -> str:
    return " | ".join(f.message for f in audit(design).findings if f.code == "BOUNDARY_GAP")


# ---- S4 ---------------------------------------------------------------------------------------------------

def test_a_pack_of_interior_values_is_refused_and_a_boundary_complete_one_is_not():
    interior = (case("check_quota", 1, "ok", {"used": 1, "amount": 2, "limit": 10},
                     {"ok": {"allowed": True, "remaining": 7}}),
                case("check_quota", 2, "ok", {"used": 2, "amount": 3, "limit": 20},
                     {"ok": {"allowed": True, "remaining": 15}}),
                case("check_quota", 3, "nok", {"used": 4, "amount": 9, "limit": 10},
                     {"ok": {"allowed": False, "remaining": 6}}),
                case("check_quota", 4, "nok", {"used": 5, "amount": 8, "limit": 11},
                     {"ok": {"allowed": False, "remaining": 6}}))
    design = quota_design().model_copy(update={"cases": interior})
    found = _gaps(design)
    for wanted in ("used + amount == limit", "amount == 0", "amount < 0", "used == 0", "limit == used",
                   "expects the error E_AMOUNT"):
        assert wanted in found, found
    # The builder re-audits a locked design on the terms it was approved on.
    assert audit(design, coverage=False).passed
    assert audit(quota_design()).passed, _gaps(quota_design())


def test_outputs_that_collapse_to_one_value_are_refused_unless_the_spec_says_so():
    ok = [c for c in quota_cases() if c.case_id in ("check_quota-2", "check_quota-4")]
    flat = tuple(case("check_quota", n, c.kind, json.loads(c.input_jcs),
                      {"ok": {"allowed": False, "remaining": 0}} if "ok" in c.expect_jcs else {"err": "E_AMOUNT"})
                 for n, c in enumerate(quota_cases(), 1))
    assert ok and "output allowed is not false" in _gaps(quota_design().model_copy(update={"cases": flat}))
    unit = quota_unit().model_copy(update={"postconditions": (), "spec": "Reject amount <= 0 with E_AMOUNT. "
                                           "allowed is always false and remaining is always 0."})
    assert "output" not in _gaps(quota_design().model_copy(update={"cases": flat, "units": (unit,)}))


def test_a_side_the_preconditions_forbid_is_not_demanded():
    unit = quota_unit().model_copy(update={
        "preconditions": ("input.used >= 1", "input.limit > input.used", "input.amount != 0"),
        "postconditions": (), "spec": "allowed iff 1 <= used <= limit."})
    found = _gaps(quota_design().model_copy(update={"units": (unit,)}))
    assert "used < 1" not in found and "used == 0" not in found and "amount == 0" not in found, found
    assert "used == limit" not in found, found  # the chain's second half, ruled out by limit > used
    assert "1 < used" not in found, found


def test_a_comparison_the_spec_spells_out_is_found():
    unit = UnitDesign(**{**TAKE_UNIT, "spec": "Refuse with E_NEG if requested < 0, with E_BIG if requested > 100. "
                                              "Granted iff requested <= available."})
    found = _gaps(_design(unit, TAKE_WEAK_CASES))
    # The sentence-ending number counts; (0, 0) already covers `requested == available`.
    assert found == "unit take still needs a case with requested == 100"
    assert not _gaps(_design(unit, TAKE_WEAK_CASES + TAKE_BOUNDARY_CASES))


def test_gaps_go_back_to_the_case_writer_which_only_adds(tmp_path):
    spec = "Refuse with E_NEG if requested < 0, with E_BIG if requested > 100. Granted iff requested <= available."
    replies = take_replies()
    replies["CONTRACT"]["units"] = [{**TAKE_UNIT, "spec": spec}]
    replies["CASES"] = [{"cases": TAKE_WEAK_CASES}, {"cases": TAKE_BOUNDARY_CASES}]
    transport = ScriptedTransport(planner=replies)
    card = service(tmp_path, transport).draft("take from a count")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    asked = [user_text(p) for p in transport.payloads]
    second = [text for text in asked if "MODE: CASES" in text][-1]
    assert "requested == 100" in second and "## EXISTING CASES" in second
    assert card.oracle_preview["take"]["ok"] + card.oracle_preview["take"]["nok"] == 13


def test_added_cases_never_replace_one_and_survivors_carry_no_line_of_the_body():
    kept = cases_from_reply({"cases": TAKE_WEAK_CASES[:2]}, {"take"})
    contrary = {**TAKE_WEAK_CASES[0], "expect": {"ok": {"granted": False, "remaining": 0}}}
    more = cases_from_reply({"cases": [contrary, TAKE_BOUNDARY_CASES[0]]}, {"take"})
    merged = add_cases(kept, more)
    assert merged[:2] == kept and len(merged) == 3
    assert len({c["case_id"] for c in merged}) == 3
    said = survivor_summary(("m005 BOUNDARY_RELATIONAL line 2: '>' -> '>='",
                             "m008 CONTRACT_GUARD_DROP line 3: 'input.available < 0' -> 'false'",
                             "m009 RETURN_VALUE line 4: 'total: have, ok: flag' -> 'total: flag, ok: have'",
                             "m011 RETURN_VALUE line 3: '0' -> '1'"))
    assert "'>' -> '>='" in said and "'0' -> '1'" in said and "switched off" in said
    for private in ("line ", "m005", "input.available", "have", "flag"):
        assert private not in said, said


# ---- enrichment, end to end -------------------------------------------------------------------------------

def _take_answer(value: dict) -> dict:
    """What TAKE_UNIT's spec says about one input."""
    if value["requested"] < 0:
        return {"err": "E_NEG"}
    if value["requested"] > 100:
        return {"err": "E_BIG"}
    have = max(value["available"], 0)
    if value["requested"] > have:
        return _took(False, have)
    return _took(True, have - value["requested"])


class TakeReader(WebTransport):
    """Answers a blind reading from the take spec. `odd` replaces the answers to the inputs that got no case yet."""

    odd: tuple = ()

    def complete(self, payload):
        user = user_text(payload)
        if re.search(r"^MODE: REVIEW$", user, re.M):
            section = user.rsplit("## INPUTS", 1)[1].split("\n##")[0]
            answers = []
            for n, q in enumerate(json.JSONDecoder().raw_decode(section.strip())[0]):
                expect = _take_answer(q["input"])
                if self.odd and q["id"].startswith("input-"):
                    expect = self.odd[n % len(self.odd)]
                answers.append({"id": q["id"], "kind": "nok" if expect and "err" in expect else "ok",
                                "expect": expect})
            self.scripts["REVIEW"] = {"planner": {"answers": answers, "parts": []}}
        return super().complete(payload)


def _weak_run(tmp_path, compile_replies, enriched=None):
    replies = take_replies() if enriched is None else take_replies(enriched)
    transport = TakeReader(planner=replies, compile={"take": compile_replies})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card, run_id = build(studio, client, project)
    view = client.get(f"/api/v1/projects/{project}").json()
    assert view["run"]["certificate_tag"] == 0x24, view["run"]["message"]
    assert view["run"]["certificates"][0]["reason"] == "LOW_EFF_MUTATION_SCORE"
    assert view["run"]["completed_waves"] == []
    assert not view["run"]["resumable"] and "ORACLE_INADEQUACY" in view["run"]["resume_blocked"]
    return transport, studio, client, project, card, run_id


def _users(transport, mode):
    return [user_text(p) for p in transport.payloads
            if re.search(rf"^MODE: {mode}$", user_text(p), re.M)]


def _resume(project, run_id, card=None, **override):
    given = {"project_id": project, "resume_run_id": run_id, "budget_cap_usd": 0.75}
    if card:
        given.update(approval(project, card), resume_run_id=run_id)
    return {**given, **override}


@needs
def test_a_weak_pack_is_enriched_approved_and_verified_without_buying_the_body_again(tmp_path):
    wrong = {"unit": "take", "kind": "ok", "input": {"available": 500, "requested": 0},
             "expect": {"ok": {"granted": False, "remaining": 0}}}  # contradicts a locked case
    broken = {"unit": "take", "kind": "ok", "input": {"available": "x", "requested": 1},
              "expect": {"ok": {"granted": True, "remaining": 0}}}
    transport, studio, client, project, first, run_id = _weak_run(
        tmp_path, body(TAKE_RUST), enriched=[wrong, broken, *TAKE_BOUNDARY_CASES])
    locked = studio.plans.planner(project).dispatched_design(first["plan_session_id"])
    # An input the run's host had refuted an earlier body on: the case writer is told it, without the answer.
    witness = {"unit_uid": workspace_from_design(locked).units["take"].uid, "source": "HOST_FUZZER",
               "input_jcs": '{"available":-7,"requested":3}', "observed_jcs": '{"ok":"SECRET-ANSWER"}',
               "violated_id": "TIMEOUT"}
    studio.store.project(project).state_db().execute(
        "INSERT INTO dual_witness_pool VALUES (?,?,?,?)", (run_id, "d1", witness["unit_uid"], json.dumps(witness)))

    weak = client.get(f"/api/v1/projects/{project}").json()["run"]["mutation"]["take"]
    separating = [json.loads(text) for text in weak["separating_inputs"]]
    assert separating and all(set(v) == {"available", "requested"} for v in separating)

    view = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={}).json()
    card = view["card"]
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    assert card["entry_flow"] == "ORACLE_ENRICHMENT" and card["blueprint_digest"] != first["blueprint_digest"]
    assert card["autospec_audit"]["receipt"]["stage4_oracle_adequacy"] == "PASS"
    enriched = studio.plans.planner(project).design(card["plan_session_id"])
    assert enriched.units == locked.units and enriched.types == locked.types
    assert enriched.cases[:len(locked.cases)] == locked.cases, "a locked case is neither altered nor removed"
    # The planner is told which kinds of change survived, and never sees the body.
    asked = _users(transport, "ENRICH")[0]
    assert "BOUNDARY_RELATIONAL" in asked and "line 2" not in asked and "input." not in asked.split("## SURVIVING")[1]
    told = asked.split("## REFUTED INPUTS")[1]
    assert '"available":-7' in told and "TIMEOUT" in told
    assert "SECRET-ANSWER" not in asked and "return Ok(" not in asked
    # Each input on which a surviving change answers differently is a locked case, with the blind reading's answer.
    held = {canonical_jcs(json.loads(c.input_jcs)): json.loads(c.expect_jcs) for c in enriched.cases}
    assert all(held[canonical_jcs(v)] == _take_answer(v) for v in separating)
    readings = [t for t in _users(transport, "REVIEW") if '"id":"input-0"' in t]
    assert len(readings) == 1 and "SECRET-ANSWER" not in readings[0] and "return Ok(" not in readings[0]
    assert card["oracle_preview"]["take"]["added"] == len(enriched.cases) - len(locked.cases)

    # Nothing is built against the new pack without its approval.
    assert client.post("/api/v1/runs", json=_resume(project, run_id)).status_code == 409
    stale = _resume(project, run_id, card, blueprint_digest=first["blueprint_digest"])
    assert client.post("/api/v1/runs", json=stale).status_code == 409

    launched = client.post("/api/v1/runs", json=_resume(project, run_id, card))
    assert launched.status_code == 200, launched.text
    studio.runs.wait(run_id)
    done = client.get(f"/api/v1/projects/{project}").json()["run"]
    assert done["verdict"] == "BUILD_CERTIFIED", done["message"]
    assert done["mutation"]["take"]["eff_ms"] >= 0.75
    assert done["progress"] > 0.5, "the verified progress is read back from the sealed summary for the top bar"
    assert done["p_impossible"] is None or 0 < done["p_impossible"] < 0.5
    assert [m for m, _ in transport.seen].count("COMPILE") == 1, "the body already built was verified, not bought"
    assert "wave_recheck" in [e["type"] for e in events(client, project)]
    assert client.get(f"/api/v1/projects/{project}/runs/{run_id}/audit").status_code == 200
    again = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={})
    assert again.status_code == 409
    studio.close()


@needs
def test_the_inputs_alone_make_a_card_when_the_case_writer_adds_nothing(tmp_path):
    transport, studio, client, project, first, run_id = _weak_run(tmp_path, body(TAKE_RUST), enriched=[])
    weak = client.get(f"/api/v1/projects/{project}").json()["run"]["mutation"]["take"]
    separating = [json.loads(text) for text in weak["separating_inputs"]]
    card = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={}).json()["card"]
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    assert card["oracle_preview"]["take"]["added"] == len({canonical_jcs(v) for v in separating})
    launched = client.post("/api/v1/runs", json=_resume(project, run_id, card))
    assert launched.status_code == 200, launched.text
    studio.runs.wait(run_id)
    done = client.get(f"/api/v1/projects/{project}").json()["run"]
    assert done["mutation"]["take"]["eff_ms"] > weak["eff_ms"], done["message"]
    studio.close()


@needs
@pytest.mark.parametrize("odd", [(None,), ({"ok": {"granted": "yes"}}, {"err": "E_OTHER"})])
def test_an_input_a_reading_cannot_answer_from_the_contract_gets_no_case(tmp_path, odd):
    transport, studio, client, project, first, run_id = _weak_run(tmp_path, body(TAKE_RUST), enriched=[])
    transport.odd = odd  # the spec is silent, or the answer is not one the unit can return
    card = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={}).json()["card"]
    assert card["card_state"] == "NEEDS_CLARIFICATION"
    assert any(f.startswith("ENRICHMENT_EMPTY") for f in card["autospec_audit"]["findings"])
    assert "got no answer that the contract gives" in json.dumps(card)
    studio.close()


@needs
def test_enrichment_that_adds_nothing_cannot_be_approved_and_the_weak_pack_cannot_be_bought_again(tmp_path):
    transport, studio, client, project, _, run_id = _weak_run(tmp_path, body(TAKE_RUST), enriched=[])
    transport.odd = (None,)
    card = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={}).json()["card"]
    assert card["card_state"] == "NEEDS_CLARIFICATION"
    assert any(f.startswith("ENRICHMENT_EMPTY") for f in card["autospec_audit"]["findings"])
    assert client.post("/api/v1/runs", json=_resume(project, run_id, card)).status_code == 409
    state = studio.store.project(project).state_db()
    billed = state.query("SELECT COUNT(*) AS n FROM billing_hash_chain")[0]["n"]
    plain = client.post("/api/v1/runs", json=_resume(project, run_id))
    assert plain.status_code == 409, plain.text
    for said in ("ORACLE_INADEQUACY", "surviving mutant operator classes", "boundary cases"):
        assert said in plain.text
    assert state.query("SELECT COUNT(*) AS n FROM billing_hash_chain")[0]["n"] == billed
    assert [m for m, _ in transport.seen].count("COMPILE") == 1, "the same pack is not bought again"
    studio.close()


@needs
def test_a_committed_body_is_repaired_when_added_cases_refute_it(tmp_path):
    """Changed locked cases re-open a committed wave: it is repaired, not reported as tampering."""
    old = QUOTA_RUST.replace("limit - input.used })", "limit - input.used.min(100) })")
    transport = ScriptedTransport(compile={"check_quota": [body(old), body(QUOTA_RUST)]})

    def pause_after_the_wave(builder):
        builder.halt_requested = lambda: "pause" if builder.completed_waves else None

    first = run_build(tmp_path, quota_design(), transport, tamper=pause_after_the_wave)
    assert first.verdict == "OPERATOR_PAUSED" and first.waves_committed == 1, first.message
    extra = case("check_quota", 90, "nok", {"used": 200, "amount": 1, "limit": 200},
                 {"ok": {"allowed": False, "remaining": 0}})
    design = quota_design().model_copy(update={"cases": (*quota_cases(), extra)})
    second = run_build(tmp_path, design, transport, config=RunConfig(budget_usd=1.0, max_mutants=16))
    assert int(second.exit_code) == 0, second.message
    kinds = [e["type"] for e in second.events]
    assert "wave_recheck" in kinds and "wave_restored" not in kinds
    assert [m for m, _ in transport.seen].count("COMPILE") == 2


# ---- the log of a resumed run -----------------------------------------------------------------------------

@needs
def test_a_resumed_run_with_a_local_repair_logs_every_call_to_the_end(tmp_path):
    # The first body is off by one in a way only the added boundary cases see, so the resume has to repair it.
    off_by_one = TAKE_RUST.replace("input.requested > 100", "input.requested > 101")
    transport, studio, client, project, _, run_id = _weak_run(
        tmp_path, [body(off_by_one), body(TAKE_E0384), body(TAKE_RUST)], enriched=TAKE_BOUNDARY_CASES)
    card = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={}).json()["card"]
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    before = events(client, project)
    assert client.post("/api/v1/runs", json=_resume(project, run_id, card)).status_code == 200
    studio.runs.wait(run_id)
    everything = events(client, project)
    ids = [e["event_id"] for e in everything]
    assert ids == list(range(1, len(ids) + 1)), "one unbroken sequence across both segments"
    assert everything[:len(before)] == before

    resumed = [e for e in everything[len(before):] if e["type"] != "heartbeat"]
    told = [(e["type"], e["data"].get("phase", e["data"].get("ok"))) for e in resumed]
    calls = [i for i, t in enumerate(told) if t[0] == "model_call"]
    assert [told[i][1] for i in calls] == ["start", "done"] * (len(calls) // 2) and len(calls) >= 4
    last_done = calls[-1]
    after_last_call = [e["type"] for e in resumed[last_done + 1:]]
    for wanted in ("terminate", "run_finished"):
        assert wanted in after_last_call, after_last_call
    compiled = max(i for i in calls if resumed[i]["data"].get("label") == "take")
    assert "gates" in [e["type"] for e in resumed[compiled + 1:]], "the repaired body's gates are logged"
    assert resumed[-1]["type"] == "run_finished" and "Sealed BUILD_DOSSIER.md" in resumed[-1]["data"]["text"]
    assert any(e["type"] == "mode" and e["data"]["mode"] == "LOCAL_REPAIR" for e in resumed)

    # Each settled charge has its start and its finish in the log.
    charges = ledger_rows(studio.store.project(project).state_db(), run_id)
    finished = [e for e in everything if e["type"] == "model_call" and e["data"]["phase"] == "done"]
    assert len(charges) == len(finished)
    assert [round(r["usd"], 8) for r in charges] == [round(e["data"]["usd"], 8) for e in finished]

    # The repair was given the diagnostic itself, not the tail of the build log.
    repair = _users(transport, "COMPILE")[-1]
    assert "error[E0384]" in repair and "assign" in repair and "-->" in repair

    cut = ids[len(before) + 2]
    tail = events(client, project, **{"last-event-id": str(cut)})
    assert [e["event_id"] for e in tail] == ids[cut:], "a reconnect gets the rest once"
    view = client.get(f"/api/v1/projects/{project}").json()
    assert view["last_event_id"] == ids[-1] == view["run"]["last_event_id"]
    studio.close()


def test_enrichment_needs_a_token_and_a_run(tmp_path):
    studio, client = make(tmp_path, ScriptedTransport(planner=take_replies()))
    project = new_project(client)
    path = f"/api/v1/projects/{project}/enrich-oracles"
    assert client.post(path, json={}, headers={"x-polyfax-token": "wrong"}).status_code == 401
    assert client.post(path, json={}).status_code == 409
    draft(client, project)
    assert client.post(path, json={}).status_code == 409
    studio.close()


# ---- drafting faults the live planner showed --------------------------------------------------------------

def test_postconditions_about_the_result_wrapper_are_read_as_about_the_result(tmp_path):
    replies = take_replies()
    replies["CASES"] = {"cases": TAKE_WEAK_CASES + TAKE_BOUNDARY_CASES}
    replies["CONTRACT"]["units"] = [{**TAKE_UNIT, "postconditions": [
        "implies(input.requested < 0, output.err == 'E_NEG')", "output.ok.remaining >= 0"]}]
    card = service(tmp_path, ScriptedTransport(planner=replies)).draft("take from a count")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    drafted = service(tmp_path, ScriptedTransport(planner=replies)).design(card.plan_session_id)
    assert drafted.units[0].postconditions == ("output.remaining >= 0",)
    assert any("Errors are checked by the locked cases" in a["statement"] for a in card.assumptions)


def test_a_redrawn_contract_leaves_no_unit_without_cases(tmp_path):
    other = {**TAKE_UNIT, "name": "give", "signature": "give(TIn) -> TOut ! E_NEG|E_BIG"}
    mine = TAKE_WEAK_CASES + TAKE_BOUNDARY_CASES
    theirs = [{**c, "unit": "give"} for c in mine]
    first = {"title": "take", "types": TAKE_TYPES, "assumptions": [], "open_questions": [],
             "units": [TAKE_UNIT, {**other, "postconditions": ["output.remaining > 10000"]}]}
    fixed = {**first, "units": [TAKE_UNIT, other]}
    transport = ScriptedTransport(planner={"CONTRACT": [first, fixed],
                                           "CASES": [{"cases": mine + theirs}, {"cases": mine + theirs}]})
    card = service(tmp_path, transport).draft("take and give")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert all(card.oracle_preview[name]["ok"] >= 2 for name in ("take", "give"))
    assert "## UNITS\ngive\n" in _users(transport, "CASES")[-1], "the unit left unchanged keeps the cases it has"


def test_a_new_shared_type_redraws_every_units_cases(tmp_path):
    first = {"title": "take", "types": TAKE_TYPES, "assumptions": [], "open_questions": [],
             "units": [{**TAKE_UNIT, "postconditions": ["output.remaining > 10000"]}]}
    wider = {**first, "types": {**TAKE_TYPES, "Spare": {"n": "int"}}, "units": [TAKE_UNIT]}
    pack = {"cases": TAKE_WEAK_CASES + TAKE_BOUNDARY_CASES}
    transport = ScriptedTransport(planner={"CONTRACT": [first, wider], "CASES": [pack, pack]})
    said: list[str] = []
    planner = service(tmp_path, transport)
    planner.notify = lambda _, text: said.append(text)
    assert planner.draft("take from a count").card_state == "READY_FOR_APPROVAL"
    # The first draw, one try at recomputing the contradicted cases, and only then the redraw under a new contract.
    drawn = _users(transport, "CASES")
    assert len(drawn) == 3 and "## FAILING CASES\n" in drawn[1] and "## FAILING CASES" not in drawn[2]
    assert len(_users(transport, "CONTRACT")) == 2
    assert said and said[0].startswith("Audit round 1 of 3 found ") and "output.remaining > 10000" in said[0]


def test_a_guarded_division_does_not_condemn_the_cases_it_does_not_apply_to():
    claim = "implies(input.rate > 0, output.wait == input.need // input.rate)"
    idle = {"need": 5, "rate": 0}
    assert not predicates.evaluate(claim, idle, {"wait": -1}), "the frozen evaluator computes both sides"
    (rewritten,), notes = checkable("wait", [claim])
    assert not notes and predicates.evaluate(rewritten, idle, {"wait": -1})
    assert predicates.evaluate(rewritten, {"need": 6, "rate": 2}, {"wait": 3})
    assert not predicates.evaluate(rewritten, {"need": 6, "rate": 2}, {"wait": 4})
    plain = "implies(input.rate == 0, output.wait == -1)"
    assert checkable("wait", [plain]) == ([plain], [])


def test_only_an_answered_difference_on_a_constant_free_input_is_handed_on():
    probes = [{"unit": "u", "input": {"n": n}} for n in (100, 2, 3, 4)]
    expected = [{"ok": {"r": 0}}] * 4
    observed = [{"ok": {"r": 1}}, {"crash": "boom"}, {"err": "E_X"}, {"ok": {"r": 0}}]
    every = {canonical_jcs(p["input"]) for p in probes}
    assert separating_input(probes, expected, observed, every) == '{"n":3}'  # shortest; not the crash
    assert separating_input(probes, expected, observed, every - {'{"n":3}'}) == '{"n":100}'
    assert separating_input(probes[1:2], expected[1:2], observed[1:2], every) is None
