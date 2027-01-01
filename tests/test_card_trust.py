"""What a card says before approval. Each observed planner failure is reproduced offline, then fixed or named.

1. a locked case with a wrong expected value;
2. postconditions that no implementation can satisfy on an input the preconditions allow;
3. a requested part left out of a design that still passes the audit;
4. planning time.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import pytest
from support import TAKE_BOUNDARY_CASES, ScriptedTransport, take_replies, user_text
from test_planner_airgap import CORE, TYPES, planner_replies, raw_cases, service
from test_web_api_and_sse import approval, draft, make, new_project

from polyfax_agent.cli import main
from polyfax_agent.consistency.satisfiability import no_output_inputs
from polyfax_agent.control.deepseek_provider import Completion, Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner.action_card_service import (
    PlannerService,
    _still_apply,
    assumption_ids,
    design_from_reply,
)
from polyfax_agent.planner.card_checks import DISPUTED, MISSING, NO_OUTPUT
from polyfax_agent.planner.request_parts import missing_parts
from polyfax_agent.schemas.errors import CardError, ProviderError
from polyfax_agent.storage.state_db import StateDB

QUOTA = "Check a quota."


class Reviewer(ScriptedTransport):
    """A scripted planner whose second reading computes each asked input with `answer(unit, input)`."""

    def __init__(self, answer, parts=(), **kwargs):
        super().__init__(**kwargs)
        self.answer, self.parts = answer, list(parts)

    def complete(self, payload):
        user = user_text(payload)
        if not re.search(r"^MODE: REVIEW$", user, re.M):
            return super().complete(payload)
        self.payloads.append(payload)
        self.seen.append(("REVIEW", "planner"))
        again = re.search(r"^## READ AGAIN\n(.*)$", user, re.M)  # a re-read answers only what changed
        asked = json.loads((again or re.search(r"^## INPUTS\n(.*)$", user, re.M)).group(1))
        answers = []
        for question in asked:
            found = self.answer(question["unit"], question["input"])
            if found is not None:
                answers.append({"id": question["id"], **found})
        text = json.dumps({"answers": answers, "parts": self.parts})
        return Completion(text, 900, 0, len(text) // 3)


def ok(expect, kind="ok"):
    return {"kind": kind, "expect": {"ok": expect}}


def err(code):
    return {"kind": "nok", "expect": {"err": code}}


def quota_truth(unit, value):
    if value["amount"] <= 0:
        return err("E_AMOUNT")
    total = value["used"] + value["amount"]
    if total > value["limit"]:
        return ok({"allowed": False, "remaining": value["limit"] - value["used"]}, "nok")
    return ok({"allowed": True, "remaining": value["limit"] - total})


def refused_where_the_spec_grants():
    """used + amount == limit is granted by the spec; the drafted case says refused."""
    cases = raw_cases()
    cases[1] = {**cases[1], "kind": "nok", "expect": {"ok": {"allowed": False, "remaining": 2}}}
    return {**planner_replies(assumptions=False), "CASES": {"cases": cases}}


def _flags(card, code):
    return [f for f in card.checks["flags"] if f["code"] == code]


def _approve(planner, card, accepted=()):
    return planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest,
                           assumption_ids(planner.design(card.plan_session_id)), 1.0, accepted)


def _modes(transport):
    return [mode for mode, _ in transport.seen]


# ---- 1: wrong expected values ----------------------------------------------------------------------------------

def test_a_wrong_expected_value_is_flagged_and_blocks_a_silent_approval(tmp_path):
    transport = Reviewer(quota_truth, planner=refused_where_the_spec_grants())
    planner = service(tmp_path, transport)
    card = planner.draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL", "the audit alone does not see it"
    [flag] = _flags(card, DISPUTED)
    assert flag["case_id"] == "check_quota-2" and json.loads(flag["other_expect"]) == {
        "ok": {"allowed": True, "remaining": 0}}
    assert card.oracle_preview["check_quota"]["scenarios"][0]["case_id"] == "check_quota-2", "shown first"
    with pytest.raises(CardError, match=flag["id"]):
        _approve(planner, card)
    assert _approve(planner, card, [flag["id"]]).approval_digest, "the approver may keep the drafted value"


def test_the_second_reading_is_not_shown_the_expected_values(tmp_path):
    transport = Reviewer(quota_truth, planner=refused_where_the_spec_grants())
    service(tmp_path, transport).draft(QUOTA)
    asked = [user_text(p) for p in transport.payloads if "MODE: REVIEW" in user_text(p)]
    assert asked
    for text in asked:
        design = json.loads(re.search(r"^## DESIGN\n(.*)$", text, re.M).group(1))
        inputs = json.loads(re.search(r"^## INPUTS\n(.*)$", text, re.M).group(1))
        assert "cases" not in design and all(set(q) == {"id", "unit", "input"} for q in inputs)
        assert "EXISTING CASES" not in text


def test_the_approver_corrects_one_case_without_a_model(tmp_path):
    transport = Reviewer(quota_truth, planner=refused_where_the_spec_grants())
    planner = service(tmp_path, transport)
    card = planner.draft(QUOTA)
    [flag] = _flags(card, DISPUTED)
    calls = len(transport.seen)
    fixed = planner.correct_case(card.plan_session_id, flag["case_id"], expect=json.loads(flag["other_expect"]))
    assert len(transport.seen) == calls
    assert fixed.card_state == "READY_FOR_APPROVAL" and not fixed.checks["flags"]
    assert fixed.blueprint_digest != card.blueprint_digest
    assert "8 of 8 locked case(s)" in " ".join(fixed.checks["notes"]), "a corrected case is no longer the planner's"
    case = planner.design(card.plan_session_id).cases[1]
    assert (case.kind, case.authority) == ("ok", "HUMAN_SUPPLIED")
    with pytest.raises(CardError, match="digest mismatch"):
        _approve(planner, card)
    assert _approve(planner, fixed)


def test_a_correction_still_passes_the_whole_audit(tmp_path):
    planner = service(tmp_path, Reviewer(quota_truth, planner=planner_replies(assumptions=False)))
    card = planner.draft(QUOTA)
    bad = planner.correct_case(card.plan_session_id, "check_quota-1", expect={"err": "E_NOPE"})
    assert bad.card_state == "NEEDS_CLARIFICATION"
    assert any("MISSING_ERROR_TAXONOMY" in f for f in bad.autospec_audit["findings"])
    dropped = planner.correct_case(card.plan_session_id, "check_quota-1", drop=True)
    assert "check_quota-1" not in [c.case_id for c in planner.design(card.plan_session_id).cases]
    assert dropped.card_state in ("READY_FOR_APPROVAL", "NEEDS_CLARIFICATION")
    for wrong in ({"expect": {"value": 1}}, {"expect": None}, {"expect": {"ok": {}}, "kind": "maybe"}):
        with pytest.raises(CardError):
            planner.correct_case(card.plan_session_id, "check_quota-2", **wrong)
    with pytest.raises(CardError):
        planner.correct_case(card.plan_session_id, "no-such-case", drop=True)


def test_a_redraft_keeps_the_approvers_correction(tmp_path):
    planner = service(tmp_path, Reviewer(quota_truth, planner=refused_where_the_spec_grants()))
    card = planner.draft(QUOTA)
    planner.correct_case(card.plan_session_id, "check_quota-2", expect={"ok": {"allowed": True, "remaining": 0}})
    again = planner.clarify(card.plan_session_id, "Keep it as it is.")
    assert again.card_state == "READY_FOR_APPROVAL" and not again.checks["flags"]
    assert planner.design(card.plan_session_id).cases[1].authority == "HUMAN_SUPPLIED"


FLAG_TYPES = {"ArgIn": {"argv": "[string]"}, "CostOut": {"cost": "float"}}
FLAG_UNIT = {"name": "read_cost", "language": "python", "signature": "read_cost(ArgIn) -> CostOut ! E_ARG",
             "spec": "argv holds --cost VALUE, where VALUE is a float. Reject a missing flag, a missing value or "
                     "text that is not a number with E_ARG.", "preconditions": [], "postconditions": []}


def test_a_float_flag_that_is_expected_to_refuse_a_float_is_flagged(tmp_path):
    def flag_case(kind, argv, expect):
        return {"unit": "read_cost", "kind": kind, "input": {"argv": argv}, "expect": expect}

    cases = [flag_case("ok", ["--cost", "1"], {"ok": {"cost": 1.0}}),
             flag_case("ok", ["--cost", "2.5"], {"ok": {"cost": 2.5}}),
             flag_case("nok", [], {"err": "E_ARG"}), flag_case("nok", ["--cost"], {"err": "E_ARG"}),
             flag_case("nok", ["--cost", "4.5"], {"err": "E_ARG"})]

    def truth(unit, value):
        argv = value["argv"]
        return ok({"cost": float(argv[1])}) if len(argv) == 2 else err("E_ARG")

    transport = Reviewer(truth, planner={"CONTRACT": {"title": "cost", "types": FLAG_TYPES, "units": [FLAG_UNIT]},
                                         "CASES": {"cases": cases}})
    card = service(tmp_path, transport).draft("Read a --cost float flag.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    [flag] = _flags(card, DISPUTED)
    assert "4.5" in flag["message"] and json.loads(flag["other_expect"]) == {"ok": {"cost": 4.5}}


def test_an_input_the_spec_does_not_settle_is_flagged(tmp_path):
    def unsure(unit, value):
        return {"kind": "ok", "expect": None} if value["amount"] == 2 and value["used"] == 1 \
            else quota_truth(unit, value)

    card = service(tmp_path, Reviewer(unsure, planner=planner_replies())).draft(QUOTA)
    [flag] = _flags(card, DISPUTED)
    assert "does not decide" in flag["message"] and not flag["other_expect"]


def test_a_second_reading_that_did_not_happen_is_said_on_the_card(tmp_path, monkeypatch):
    silent = service(tmp_path / "a", Reviewer(lambda unit, value: None, planner=planner_replies())).draft(QUOTA)
    assert not silent.checks["flags"] and "9 were not" in " ".join(silent.checks["notes"])

    class Down(Reviewer):
        def complete(self, payload):
            if "MODE: REVIEW" in user_text(payload):
                raise ProviderError("DeepSeek unreachable after retries: ConnectError")
            return super().complete(payload)

    down = service(tmp_path / "b", Down(quota_truth, planner=planner_replies())).draft(QUOTA)
    assert down.card_state == "READY_FOR_APPROVAL", "the cases already paid for are not lost"
    assert "not independently rechecked: DeepSeek unreachable" in " ".join(down.checks["notes"])

    monkeypatch.setenv("POLYFAX_PLANNER_REVIEW", "off")
    transport = Reviewer(quota_truth, planner=planner_replies())
    off = service(tmp_path / "c", transport).draft(QUOTA)
    assert "REVIEW" not in _modes(transport) and "turned off" in " ".join(off.checks["notes"])


def test_an_enrichment_card_reads_only_its_new_cases_and_alters_no_locked_one(tmp_path):
    def truth(unit, value):
        have, asked = max(value["available"], 0), value["requested"]
        if asked < 0 or asked > 100:
            return err("E_NEG" if asked < 0 else "E_BIG")
        return ok({"granted": asked <= have, "remaining": have - asked if asked <= have else have})

    wrong = [dict(c) for c in TAKE_BOUNDARY_CASES]
    wrong[0] = {**wrong[0], "expect": {"ok": {"granted": True, "remaining": 401}}}  # 500 - 100 is 400
    transport = Reviewer(truth, planner=take_replies(wrong))
    planner = service(tmp_path, transport)
    card = planner.draft("take from a count")
    assert _approve(planner, card)
    enriched = planner.enrich(card.plan_session_id, "run_1", card.blueprint_digest,
                              {"take": ("take BOUNDARY_RELATIONAL line 2: '<' -> '<='",)})
    assert enriched.card_state == "READY_FOR_APPROVAL", enriched.autospec_audit["findings"]
    [flag] = _flags(enriched, DISPUTED)
    asked = user_text(transport.payloads[-1])
    assert '"id":"take-1"' not in asked and f'"id":"{flag["case_id"]}"' in asked
    with pytest.raises(CardError, match="never alters or removes"):
        planner.correct_case(card.plan_session_id, "take-1", drop=True)
    fixed = planner.correct_case(card.plan_session_id, flag["case_id"], expect=json.loads(flag["other_expect"]))
    assert fixed.card_state == "READY_FOR_APPROVAL" and not fixed.checks["flags"]


# ---- 2: postconditions no implementation can satisfy -----------------------------------------------------------

BUCKET_TYPES = {"BIn": {"tokens_before": "int", "capacity": "int", "refill": "int"},
                "BOut": {"tokens_after": "int"}}
BUCKET_PRE = ["input.tokens_before >= 0", "input.capacity >= 0"]
BUCKET_POST = ["output.tokens_after >= input.tokens_before", "output.tokens_after <= input.capacity"]


def bucket(errors=" ! E_ARG", preconditions=BUCKET_PRE):
    spec = "tokens_after is tokens_before plus refill, never more than capacity."
    if errors:
        spec = "Reject refill < 0 with E_ARG. " + spec
    unit = {"name": "refill_bucket", "language": "rust", "signature": f"refill_bucket(BIn) -> BOut{errors}",
            "spec": spec, "preconditions": preconditions, "postconditions": BUCKET_POST}
    return {"title": "bucket", "types": BUCKET_TYPES, "units": [unit]}


def bucket_cases(errors=True):
    def one(kind, before, capacity, refill, expect):
        return {"unit": "refill_bucket", "kind": kind, "expect": expect,
                "input": {"tokens_before": before, "capacity": capacity, "refill": refill}}

    def after(n):
        return {"ok": {"tokens_after": n}}

    cases = [one("ok", 0, 0, 0, after(0)), one("ok", 0, 10, 5, after(5)), one("ok", 3, 10, 7, after(10)),
             one("nok", 3, 10, 9, after(10)), one("nok", 10, 10, 1, after(10)), one("ok", 1, 20, 2, after(3))]
    if errors:
        cases += [one("nok", 2, 10, -1, {"err": "E_ARG"}), one("nok", 0, 0, -1, {"err": "E_ARG"})]
    return {"cases": cases}


def bucket_truth(unit, value):
    if value["refill"] < 0:
        return err("E_ARG")
    return ok({"tokens_after": min(value["capacity"], value["tokens_before"] + value["refill"])})


def test_the_solver_finds_an_input_that_leaves_no_output():
    def found(preconditions, postconditions=tuple(BUCKET_POST)):
        return no_output_inputs(BUCKET_TYPES, "BIn", "BOut", tuple(preconditions), tuple(postconditions))

    witness, _ = found(BUCKET_PRE)
    assert witness and all(w["tokens_before"] > w["capacity"] for w in witness)
    none = ([], True)
    assert found([*BUCKET_PRE, "input.tokens_before <= input.capacity"]) == none
    assert found(BUCKET_PRE, ["output.tokens_after == min(input.capacity, input.tokens_before + input.refill)"]) == none
    assert found(BUCKET_PRE, [f"implies(input.tokens_before <= input.capacity, {p})" for p in BUCKET_POST]) == none
    # A product of two inputs.
    assert found(BUCKET_PRE, ["output.tokens_after >= input.tokens_before * input.refill",
                              "output.tokens_after <= input.capacity"])[0]


def test_floats_enums_and_predicates_the_solver_cannot_express():
    types = {"In": {"a": "float", "mode": "enum:x|y", "items": "[int]"}, "Out": {"b": "float"}}

    def found(preconditions, postconditions):
        return no_output_inputs(types, "In", "Out", preconditions, postconditions)

    assert found((), ("output.b >= input.a / 2", "output.b <= 10.5"))[0]
    assert found(("input.a <= 4", "input.mode == 'x'"), ("output.b >= input.a", "output.b <= 10")) == ([], True)
    # Left out of the question, so "none found" is reported as only partly checked.
    assert found(("len(input.items) <= 3",), ("output.b == len(input.items)",)) == ([], False)


def test_the_contract_is_repaired_before_any_case_is_paid_for(tmp_path):
    fixed = bucket(preconditions=[*BUCKET_PRE, "input.tokens_before <= input.capacity"])
    transport = Reviewer(bucket_truth, planner={"CONTRACT": [bucket(), fixed], "CASES": bucket_cases()})
    card = service(tmp_path, transport).draft("Refill a token bucket.")
    assert _modes(transport) == ["CONTRACT", "CONTRACT", "CASES", "REVIEW"]
    assert NO_OUTPUT in user_text(transport.payloads[1])
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.autospec_audit["findings"]


def test_an_unrepaired_postcondition_is_named_with_its_input(tmp_path):
    transport = Reviewer(bucket_truth, planner={"CONTRACT": bucket(), "CASES": bucket_cases()})
    planner = service(tmp_path, transport)
    card = planner.draft("Refill a token bucket.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    [flag] = _flags(card, NO_OUTPUT)
    assert '"tokens_before":' in flag["message"] and "accepts this input" in flag["message"]
    with pytest.raises(CardError, match=flag["id"]):
        _approve(planner, card)


def test_without_an_error_to_refuse_with_it_cannot_be_accepted(tmp_path):
    transport = ScriptedTransport(planner={"CONTRACT": bucket(errors=""), "CASES": bucket_cases(errors=False)})
    planner = service(tmp_path, transport)
    card = planner.draft("Refill a token bucket.")
    [flag] = _flags(card, NO_OUTPUT)
    assert flag["blocking"] and card.card_state == "NEEDS_CLARIFICATION"
    with pytest.raises(CardError):
        _approve(planner, card, [flag["id"]])
    # A supplied design is checked the same way, with no model.
    supplied = planner.import_design(planner.design(card.plan_session_id))
    assert supplied.card_state == "NEEDS_CLARIFICATION" and _flags(supplied, NO_OUTPUT)


def test_an_input_the_second_reading_sees_refused_is_noted_not_flagged(tmp_path):
    def refuses(unit, value):
        return err("E_ARG") if value["tokens_before"] > value["capacity"] else bucket_truth(unit, value)

    transport = Reviewer(refuses, planner={"CONTRACT": bucket(), "CASES": bucket_cases()})
    card = service(tmp_path, transport).draft("Refill a token bucket.")
    assert not _flags(card, NO_OUTPUT)
    assert any("refuses it with E_ARG" in note for note in card.checks["notes"])


# ---- 3: a requested part left out ------------------------------------------------------------------------------

CLI_REQUEST = "A Rust quota check with a Python CLI wrapper."
CLI_TYPES = {**TYPES, "ArgIn": {"argv": "[string]"}, "ArgOut": {"allowed": "bool"}}
CLI_UNIT = {"name": "quota_cli", "language": "python", "signature": "quota_cli(ArgIn) -> ArgOut ! E_ARG",
            "spec": "argv holds used, amount and limit. Ask check_quota and report allowed; a bad argv is E_ARG.",
            "callees": ["check_quota"]}


def cli_cases():
    def one(kind, argv, expect):
        return {"unit": "quota_cli", "kind": kind, "input": {"argv": argv}, "expect": expect}

    granted, refused = {"ok": {"allowed": True}}, {"ok": {"allowed": False}}
    return [one("ok", ["1", "2", "10"], granted), one("ok", ["0", "1", "9"], granted),
            one("nok", ["9", "2", "10"], refused), one("nok", [], {"err": "E_ARG"}),
            one("nok", ["x"], {"err": "E_ARG"})]


def quota_contract(*more, types=TYPES):
    return {"title": "quota", "types": types, "units": [CORE, *more]}


def test_a_missing_wrapper_is_asked_for_and_added(tmp_path):
    transport = ScriptedTransport(planner={
        "CONTRACT": [quota_contract(), quota_contract(CLI_UNIT, types=CLI_TYPES)],
        "CASES": {"cases": raw_cases() + cli_cases()}})
    card = service(tmp_path, transport).draft(CLI_REQUEST)
    assert MISSING in user_text(transport.payloads[1])
    assert [u["name"] for u in card.architecture_summary["units"]] == ["check_quota", "quota_cli"]
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.autospec_audit["findings"]


def test_a_part_still_missing_is_said_on_the_card(tmp_path):
    transport = ScriptedTransport(planner=planner_replies(assumptions=False))
    planner = service(tmp_path, transport)
    card = planner.draft("A Rust quota core behind a C ABI, called from Python.")
    assert card.card_state == "READY_FOR_APPROVAL", "the audit passes on the units there are"
    said = " | ".join(f["message"] for f in _flags(card, MISSING))
    assert "a Python unit" in said and "a C ABI bridge unit" in said and '"' in said
    with pytest.raises(CardError, match="unresolved checks"):
        _approve(planner, card)
    assert _approve(planner, card, [f["id"] for f in card.checks["flags"]])


def test_a_card_says_when_a_contract_was_only_partly_checked(tmp_path):
    contract = planner_replies()["CONTRACT"]
    unit = {**CORE, "postconditions": [*CORE["postconditions"], "len([output.remaining]) == 1"]}
    transport = ScriptedTransport(planner={**planner_replies(), "CONTRACT": {**contract, "units": [unit]}})
    card = service(tmp_path, transport).draft(QUOTA)
    assert any("only partly" in note for note in card.checks["notes"]), card.checks


def test_a_redraw_that_drops_a_unit_is_not_taken(tmp_path):
    only_wrapper = {"title": "quota", "types": CLI_TYPES, "units": [{**CLI_UNIT, "callees": []}]}
    transport = ScriptedTransport(planner={"CONTRACT": [quota_contract(), only_wrapper],
                                           "CASES": {"cases": raw_cases()}})
    card = service(tmp_path, transport).draft(CLI_REQUEST)
    assert [u["name"] for u in card.architecture_summary["units"]] == ["check_quota"] and _flags(card, MISSING)


@pytest.mark.parametrize(("request_text", "expected"), [
    ("A Rust quota check.", []),
    ("A Rust quota check with a command-line front end.", ["a command line unit"]),
    ("A Rust quota check. No CLI and no Python.", []),
    ("A Rust quota check with a CLI.\nClarification: skip the CLI", []),
    ("A Rust quota check; a CLI is not needed.", []),
    ("A quota check in Rust and Go.", []),  # "and Go" could be the verb
    ("A quota check in Go.", ["a Go unit"]),
    ("Go through the Rust quota rules.", []),
    ("A Rust quota check and a TypeScript client.", ["a TypeScript unit"]),
    ("A quota check in Rust with a CLI written in Python.", ["a Python unit", "a Python command line unit"]),
])
def test_named_parts(request_text, expected):
    design = design_from_reply(quota_contract(), "GREENFIELD", "quota")
    assert [label for label, _ in missing_parts(request_text, design)] == expected


def test_a_part_the_second_reading_names_is_flagged_only_on_the_requests_own_words(tmp_path):
    parts = [{"part": "usage report", "quote": "prints a usage report", "units": []},
             {"part": "audit log", "quote": "writes an audit log", "units": []},  # not in the request
             {"part": "check", "quote": "checks a quota", "units": ["check_quota"]}]
    transport = Reviewer(quota_truth, parts, planner=planner_replies())
    card = service(tmp_path, transport).draft("A tool that checks a quota and prints a usage report.")
    [flag] = _flags(card, MISSING)
    assert "usage report" in flag["message"]


# ---- 4: planning time ------------------------------------------------------------------------------------------

NAMES = ["check_a", "check_b", "check_c", "check_d", "check_e"]


def three_units():
    units = [{**CORE, "name": n, "signature": f"{n}(QIn) -> QOut ! E_AMOUNT"} for n in NAMES]
    return {"CONTRACT": {"title": "five", "types": TYPES, "units": units},
            "CASES": {"cases": [c for n in NAMES for c in raw_cases(n)]}}


class Gauge(Reviewer):
    """Records how many case calls were in flight together. With `meet`, each after the first waits for another."""

    def __init__(self, meet=None, **kwargs):
        super().__init__(quota_truth, **kwargs)
        self.meet, self.now, self.most, self.lock = meet, 0, 0, threading.Lock()
        self.started: list[int] = []  # how many case calls were in flight as each one began

    def complete(self, payload):
        if "MODE: CASES" not in user_text(payload):
            return super().complete(payload)
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
            self.started.append(self.now)
            first = len(self.started) == 1
        try:
            if self.meet and not first:
                self.meet.wait()
            return super().complete(payload)
        finally:
            with self.lock:
                self.now -= 1


def test_the_first_case_batch_goes_alone_and_the_rest_side_by_side(tmp_path):
    transport = Gauge(threading.Barrier(2, timeout=30), planner=three_units())
    card = service(tmp_path, transport).draft("Five quota checks.")
    assert transport.started[:2] == [1, 1], "nothing runs beside the call that writes the shared prefix"
    assert transport.most == 2 and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert [c for c in card.oracle_preview] == NAMES
    assert [mode for mode, _ in transport.seen].count("REVIEW") == 4, "45 inputs are read twelve at a time"
    assert all(card.oracle_preview[n]["ok"] + card.oracle_preview[n]["nok"] == 9 for n in NAMES)


def test_calls_go_one_at_a_time_when_the_allowance_cannot_hold_them_all(tmp_path):
    transport = Gauge(planner=three_units())
    db = StateDB(tmp_path / "state.sqlite")
    planner = PlannerService(
        tmp_path / ".polyfax", StateDB(tmp_path / "planner.sqlite"),
        lambda session: Provider(BudgetGovernor(db, session, "planner", 0.12), transport), daily_cap_usd=0.12)
    card = planner.draft("Three quota checks.")
    assert transport.most == 1 and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]


def test_a_redraw_keeps_the_cases_of_units_it_left_alone():
    other = {**CLI_UNIT, "callees": []}
    before = design_from_reply({"types": CLI_TYPES, "units": [CORE, other]}, "GREENFIELD", "t")
    cases = [{"unit": "check_quota"}, {"unit": "quota_cli"}]
    wider = {**CLI_TYPES, "ArgOut": {"allowed": "bool", "why": "string"}}
    after = design_from_reply({"types": wider, "units": [CORE, other]}, "GREENFIELD", "t")
    assert _still_apply(before, after, cases) == [{"unit": "check_quota"}]
    calling = design_from_reply(quota_contract(CLI_UNIT, types=CLI_TYPES), "GREENFIELD", "t")
    changed = design_from_reply({"types": CLI_TYPES, "units": [{**CORE, "spec": "other"}, CLI_UNIT]},
                                "GREENFIELD", "t")
    assert _still_apply(calling, changed, cases) == [], "a caller's answers rest on its callee"


# ---- the surfaces ----------------------------------------------------------------------------------------------

def test_the_command_line_shows_corrects_and_accepts_checks(tmp_path, capsys):
    transport = Reviewer(quota_truth, planner=refused_where_the_spec_grants())

    def cli(*args) -> int:
        try:
            main(["--project", str(tmp_path), *args], transport)
        except SystemExit as found:
            return found.code
        return 0

    cli("plan", QUOTA)
    shown = capsys.readouterr().out
    check = re.search(r"CHECK (chk_\w+) \[DISPUTED_CASE", shown).group(1)
    assert f"--accept-flag {check}" in shown and "--correct" in shown
    session = re.search(r"Action card (\S+)", shown).group(1)
    blueprint = re.search(r"blueprint_digest\s+(\w+)", shown).group(1)
    assumptions = re.search(r"assumptions_digest\s+(\w+)", shown).group(1)
    assert cli("run", "--session", session, "--approve-blueprint", blueprint, "--approve-assumptions", assumptions,
               "--approve-all") != 0
    assert not (Path(tmp_path) / ".polyfax" / "runs").exists()
    capsys.readouterr()
    cli("plan", "--session", session, "--correct", 'check_quota-2={"ok": {"allowed": true, "remaining": 0}}')
    after = capsys.readouterr().out
    assert "CHECK" not in after and re.search(r"blueprint_digest\s+(\w+)", after).group(1) != blueprint


def test_the_web_workspace_corrects_a_case_and_admits_only_an_answered_card(tmp_path):
    transport = Reviewer(quota_truth, planner=refused_where_the_spec_grants())
    _, client = make(tmp_path, transport)
    project = new_project(client)
    card = draft(client, project)["card"]
    [flag] = card["checks"]["flags"]
    refused = client.post("/api/v1/runs", json=approval(project, card))
    assert refused.status_code == 409 and flag["id"] in refused.json()["error"]["message"]
    answer = client.post(f"/api/v1/plan/{card['plan_session_id']}/case", json={
        "project_id": project, "case_id": flag["case_id"], "expect": json.loads(flag["other_expect"])})
    assert answer.status_code == 200, answer.text
    assert not answer.json()["card"]["checks"]["flags"]


# ---- a unit that refuses nothing ------------------------------------------------------------------------------

TOTAL_TYPES = {"TIn": {"amounts": "[int]"}, "TOut": {"total": "int"}}


_SAFE_AMOUNTS = ["len(input.amounts) <= 100", "all(abs(x) <= 1000000 for x in input.amounts)"]


def total(errors="", spec="The sum of amounts."):
    unit = {"name": "total", "language": "rust", "signature": f"total(TIn) -> TOut{errors}", "spec": spec,
            "preconditions": _SAFE_AMOUNTS, "postconditions": ["output.total == sum(input.amounts)"]}
    return {"title": "total", "types": TOTAL_TYPES, "units": [unit]}


def total_cases(*amounts, refused=()):
    cases = [{"unit": "total", "kind": "ok", "input": {"amounts": a}, "expect": {"ok": {"total": sum(a)}}}
             for a in amounts]
    cases += [{"unit": "total", "kind": "nok", "input": {"amounts": a}, "expect": {"err": "E_NEGATIVE"}}
              for a in refused]
    return {"cases": cases}


SUMS = ([], [1], [2, 3], [5, 5], [7, 0, 2])
REFUSING = total(" ! E_NEGATIVE", "Reject a negative amount with E_NEGATIVE, otherwise the sum of amounts.")


def total_truth(unit, value):
    return err("E_NEGATIVE") if min(value["amounts"], default=0) < 0 else ok({"total": sum(value["amounts"])})


def test_a_unit_that_refuses_nothing_is_given_a_rejection_the_approver_is_told_of(tmp_path):
    transport = Reviewer(total_truth, planner={
        "CONTRACT": [total(), REFUSING], "CASES": [total_cases(*SUMS, refused=([-1], [3, -2]))]})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert _modes(transport) == ["CONTRACT", "CONTRACT", "CASES", "REVIEW"]
    assert "declares no error" in user_text(transport.payloads[1])
    [added] = [a for a in card.assumptions if "refuses some input" in a["statement"]]
    for said in ("total refuses some input with E_NEGATIVE", "Reject a negative"):
        assert said in added["statement"]


class Frugal(Reviewer):
    """A case drafter that writes only what a finding calls missing, unless told that nothing earlier is kept."""

    def complete(self, payload):
        user = user_text(payload)
        if re.search(r"^MODE: CASES$", user, re.M) and f"has {len(SUMS)} and 0" in user and "still stands" not in user:
            self.payloads.append(payload)
            self.seen.append(("CASES", "planner"))
            text = json.dumps(total_cases(refused=([-1], [3, -2])))
            return Completion(text, 900, 0, len(text) // 3)
        return super().complete(payload)


# Unreadable replies: two come out of the separate allowance, the third takes the first drafting round.
ROUND_LOST = [{"units": ["not a unit"]}] * 3


def test_cases_dropped_with_the_old_contract_are_all_written_again(tmp_path):
    # One round is already gone, as in the live run, so there is none to spare.
    # Spec hints at invalid-input handling so pre-case check lets CASES run first, then round 2 redraws the contract.
    ambiguous = total(spec="The sum of amounts; invalid inputs are handled.")
    transport = Frugal(total_truth, planner={
        "CONTRACT": [*ROUND_LOST, ambiguous, REFUSING],
        "CASES": [total_cases(*SUMS), total_cases(*SUMS, refused=([-1], [3, -2]))]})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert card.oracle_preview["total"]["ok"] == len(SUMS) and card.oracle_preview["total"]["nok"] == 2


def test_a_redraft_that_returns_no_cases_keeps_the_ones_already_written(tmp_path):
    # The planner keeps the contract, and then has nothing to add to the cases.
    transport = Reviewer(total_truth, planner={"CONTRACT": total(), "CASES": [total_cases(*SUMS), {"cases": []}]})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    assert card.card_state == "NEEDS_CLARIFICATION"
    assert card.oracle_preview["total"]["ok"] == len(SUMS), card.autospec_audit["findings"]
    assert any(f"has {len(SUMS)} and 0" in f for f in card.autospec_audit["findings"])
    assert not any("refuses some input" in a["statement"] for a in card.assumptions)


# ---- an output with one value, and numbers only cases carried -------------------------------------------------

CODED_TYPES = {"TIn": {"amounts": "[int]"}, "TOut": {"total": "int", "code": "int"}}
STATED = "code is always 0"


def coded(spec="The sum of amounts, with a status code."):
    unit = {"name": "total", "language": "rust", "signature": "total(TIn) -> TOut ! E_NEGATIVE",
            "spec": "Reject a negative amount with E_NEGATIVE. " + spec, "preconditions": _SAFE_AMOUNTS,
            "postconditions": ["output.total == sum(input.amounts)"]}
    return {"title": "total", "types": CODED_TYPES, "units": [unit]}


def coded_cases(*amounts):
    cases = [{"unit": "total", "kind": "ok", "input": {"amounts": a},
              "expect": {"ok": {"total": sum(a), "code": 0}}} for a in amounts]
    cases += [{"unit": "total", "kind": "nok", "input": {"amounts": a}, "expect": {"err": "E_NEGATIVE"}}
              for a in ([-1], [3, -2])]
    return {"cases": cases}


def coded_truth(unit, value):
    found = total_truth(unit, value)
    return ok({**found["expect"]["ok"], "code": 0}) if "ok" in found["expect"] else found


def test_an_output_that_no_case_can_vary_is_stated_and_listed(tmp_path):
    # The reply that states the constant also rewrites the rest; only the sentence is taken.
    rewritten = coded(f"Now something else entirely. {STATED}.")
    transport = Reviewer(coded_truth, planner={"CONTRACT": [coded(), rewritten], "CASES": coded_cases(*SUMS)})
    planner = service(tmp_path, transport)
    card = planner.draft("Add up a batch of amounts.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert _modes(transport) == ["CONTRACT", "CASES", "CASES", "CONTRACT", "REVIEW"]  # one try at varying it
    [unit] = planner.design(card.plan_session_id).units
    assert unit.spec == coded()["units"][0]["spec"] + f" {STATED}."
    assert any(f"now says {STATED}" in a["statement"] for a in card.assumptions)


def test_a_constant_the_planner_does_not_confirm_stays_an_open_finding(tmp_path):
    transport = Reviewer(coded_truth, planner={"CONTRACT": coded(), "CASES": coded_cases(*SUMS)})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    assert card.card_state == "NEEDS_CLARIFICATION"
    assert any("output code is not 0" in f for f in card.autospec_audit["findings"])
    assert card.oracle_preview["total"]["ok"] == len(SUMS)
    assert not any("always" in a["statement"] for a in card.assumptions)


def test_a_correction_that_leaves_one_value_is_closed_by_the_replacement_button(tmp_path):
    # Drafter and second reading agree on one wrong code, so the pack varies it until the approver corrects the case.
    def misread(unit, value):
        found = coded_truth(unit, value)
        return ok({**found["expect"]["ok"], "code": 1}) if value == {"amounts": SUMS[0]} else found

    wrong = coded_cases(*SUMS)
    wrong["cases"][0]["expect"]["ok"]["code"] = 1
    transport = Reviewer(misread, planner={"CONTRACT": [coded(), coded(f"A sum. {STATED}.")], "CASES": wrong})
    planner = service(tmp_path, transport)
    card = planner.draft("Add up a batch of amounts.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    [first] = [c for c in planner.design(card.plan_session_id).cases if json.loads(c.input_jcs)["amounts"] == SUMS[0]]

    right = {"ok": {"total": sum(SUMS[0]), "code": 0}}
    stuck = planner.correct_case(card.plan_session_id, first.case_id, expect=right)
    assert stuck.card_state == "NEEDS_CLARIFICATION" and stuck.checks["replace"] == {"units": ["total"]}

    after = planner.replace_cases(card.plan_session_id)
    assert after.card_state == "READY_FOR_APPROVAL", after.autospec_audit["findings"]
    assert planner.design(card.plan_session_id).units[0].spec.endswith(f" {STATED}.")
    assert any(f"now says {STATED}" in a["statement"] for a in after.assumptions)


class Forgetful(Reviewer):
    """A case drafter that uses the request's 4.5 once, and again only when told to."""

    drawn = 0

    def complete(self, payload):
        user = user_text(payload)
        if not re.search(r"^MODE: CASES$", user, re.M):
            return super().complete(payload)
        self.drawn += 1
        self.payloads.append(payload)
        self.seen.append(("CASES", "planner"))
        big = [4.5] if self.drawn == 1 or "request's 4.5" in user else [6.0]
        refused = ([-1.0], [3.0, -2.0]) if "E_NEGATIVE" in user else ()
        text = json.dumps(total_cases([], [1.0], big, [2.0, 3.0], refused=refused))
        return Completion(text, 900, 0, len(text) // 3)


def test_a_number_of_the_request_that_only_cases_held_survives_a_redraw(tmp_path):
    types = {"TIn": {"amounts": "[float]"}, "TOut": {"total": "float"}}
    drafts = [*ROUND_LOST, *({**d, "types": types} for d in (total(), REFUSING))]
    transport = Forgetful(total_truth, planner={"CONTRACT": drafts})
    card = service(tmp_path, transport).draft("Add up a batch of amounts, such as 4.5 at once.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]


def test_a_unit_whose_cases_went_with_its_contract_gets_a_whole_set_not_only_the_gap(tmp_path):
    # total has a gap (code is always 0) and no rejection, so its contract changes. The other unit's cases stand.
    other = {**REFUSING["units"][0], "name": "again", "signature": "again(TIn) -> SOut ! E_NEGATIVE"}
    types = {**CODED_TYPES, "SOut": {"total": "int"}}
    open_total = {**coded()["units"][0], "signature": "total(TIn) -> TOut", "spec": "The sum, with a status code."}

    def draft(unit):
        return {"title": "total", "types": types, "units": [unit, other]}

    stands = [{**c, "unit": "again"} for c in total_cases(*SUMS, refused=([-1], [3, -2]))["cases"]]
    first = {"cases": coded_cases(*SUMS)["cases"][:-2] + stands}
    transport = Reviewer(lambda unit, value: (coded_truth if unit == "total" else total_truth)(unit, value),
                         planner={"CONTRACT": [draft(open_total), draft(coded(f"{STATED}.")["units"][0])],
                                  "CASES": [first, coded_cases(*SUMS)]})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    asked = [user_text(p) for p in transport.payloads]
    assert any("None of the earlier cases of total still stands" in text for text in asked)


# ---- a design the audit cannot read ---------------------------------------------------------------------------

def unreadable():
    """A reserved field name, then a unit that calls itself: each stops the audit before any case."""
    reserved = total(" ! E_NEGATIVE")
    reserved = {**reserved, "types": {**TOTAL_TYPES, "TIn": {"amounts": "[int]", "elapsed-ms": "int"}}}
    cyclic = {**REFUSING, "units": [{**REFUSING["units"][0], "callees": ["total"]}]}
    return reserved, cyclic


def test_an_unreadable_design_goes_back_before_any_case_is_paid_for(tmp_path):
    accepted_only = total_cases(*SUMS)
    transport = Reviewer(total_truth, planner={
        "CONTRACT": [*unreadable(), REFUSING],
        "CASES": [accepted_only, total_cases(*SUMS, refused=([-1], [3, -2]))]})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    # Both repairs came out of their own allowance, so a round was still there to fix the first cases.
    assert _modes(transport) == ["CONTRACT", "CONTRACT", "CONTRACT", "CASES", "CASES", "REVIEW"]
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]


def test_the_allowance_for_unreadable_designs_is_bounded(tmp_path):
    transport = Reviewer(total_truth, planner={"CONTRACT": unreadable()[1], "CASES": total_cases(*SUMS)})
    card = service(tmp_path, transport).draft("Add up a batch of amounts.")
    assert _modes(transport).count("CONTRACT") == 5 and card.card_state == "NEEDS_CLARIFICATION"


def test_spaces_between_error_codes_are_read_as_one_list():
    design = design_from_reply(total(" ! E_NEGATIVE | E_TOO_MANY"), "GREENFIELD", "t")
    assert design.units[0].signature.endswith("! E_NEGATIVE|E_TOO_MANY")
