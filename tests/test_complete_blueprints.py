"""A short request ends in a complete card that waits for approval, and a card is never stranded on the planner's
own slips: an output that can only have one value is stated, and wrong cases are repaired under their own ids."""

from __future__ import annotations

import json
import re

import pytest
from support import user_text
from test_planner_airgap import planner_replies, service

from polyfax_agent.consistency.autospec_gate import audit, evaluated_terms
from polyfax_agent.control.deepseek_provider import CASES_REASONING_TOKENS, FLASH, Completion, Provider
from polyfax_agent.governance.budget import BudgetGovernor, Pricing
from polyfax_agent.planner.action_card_service import cases_from_reply, design_from_reply
from polyfax_agent.planner.language_preflight import names_a_goal
from polyfax_agent.schemas.errors import CardError
from polyfax_agent.storage.state_db import StateDB
from tests.test_card_trust import Reviewer, err, ok, quota_truth
from tests.test_web_api_and_sse import approval, draft, make, new_project

LEDGER_TYPES = {"LIn": {"seqs": "[int]"}, "LOut": {"valid": "bool", "entry_count": "int"}}
COUNTS = "implies(output.valid, output.entry_count == len(input.seqs))"
SPEC = "Refuse numbers that are not 1, 2, 3 and so on with E_SEQ. Otherwise report valid and how many there are."
CONSTANT = "valid is always true"
REQUEST = "Check that the entries of a ledger are numbered from one."
GOOD = [[], [1], [1, 2], [1, 2, 3]]
BAD = [[2], [1, 3], [0], [1, 1]]


def ledger(spec: str = SPEC, **extra) -> dict:
    unit = {"name": "verify_ledger", "language": "rust", "signature": "verify_ledger(LIn) -> LOut ! E_SEQ",
            "spec": spec, "preconditions": ["len(input.seqs) <= 3",
                                            "all(x >= 0 and x <= 1000 for x in input.seqs)"],
            "postconditions": [COUNTS]}
    return {"title": "ledger", "types": LEDGER_TYPES, "units": [unit], **extra}


def accepted(seqs: list[int], count: int | None = None) -> dict:
    expect = {"ok": {"valid": True, "entry_count": len(seqs) if count is None else count}}
    return {"unit": "verify_ledger", "kind": "ok", "input": {"seqs": seqs}, "expect": expect}


def refused(seqs: list[int]) -> dict:
    return {"unit": "verify_ledger", "kind": "nok", "input": {"seqs": seqs}, "expect": {"err": "E_SEQ"}}


def sound() -> dict:
    return {"cases": [*map(accepted, GOOD), *map(refused, BAD)]}


def truth(unit, value):
    seqs = value["seqs"]
    if seqs != list(range(1, len(seqs) + 1)):
        return err("E_SEQ")
    return ok({"valid": True, "entry_count": len(seqs)})


class Scripted(Reviewer):
    """`cases(user_text)` and `contract(user_text, call_number)` compute the replies; the second reading is exact."""

    def __init__(self, cases, contract=None, answer=truth):
        super().__init__(answer, planner={})
        self.cases, self.contract, self.contracts = cases, contract or (lambda user, n: ledger()), 0

    def complete(self, payload):
        user = user_text(payload)
        mode = re.search(r"^MODE: (\w+)", user, re.M).group(1)
        if mode == "REVIEW":
            return super().complete(payload)
        self.payloads.append(payload)
        self.seen.append((mode, "planner"))
        if mode == "CASES":
            reply = self.cases(user)
        elif mode == "CONTRACT":
            reply = self.contract(user, self.contracts)
            self.contracts += 1
        else:
            reply = {"inputs": []}
        text = json.dumps(reply)
        return Completion(text, 900, 0, len(text) // 3)

    def modes(self) -> list[str]:
        return [m for m, _ in self.seen if m in ("CONTRACT", "CASES", "REVIEW")]


def confirming(user: str, number: int) -> dict:
    """The drafter answers the question about a one-valued output; every other time it returns its contract."""
    return ledger(f"{SPEC} {CONSTANT}.") if "add the sentence" in user else ledger()


def planner_with(tmp_path, transport):
    planner = service(tmp_path, transport)
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    return planner, said


def assert_stated(planner, card):
    assert card.card_state == "READY_FOR_APPROVAL", (card.autospec_audit["findings"], card.checks)
    assert planner.design(card.plan_session_id).units[0].spec.endswith(f" {CONSTANT}.")
    assert any(CONSTANT in a["statement"] for a in card.assumptions)


def test_the_constant_is_asked_about_after_wrong_cases_hid_it(tmp_path):
    """The live failure: wrong arithmetic, a contract sent back, and only then the one-valued output."""
    repairs, draws = [], []

    def cases(user):
        if "## FAILING CASES\n" in user:
            failing = json.loads(re.search(r"^## FAILING CASES\n(.*)$", user, re.M).group(1))
            repairs.append(failing)
            return {"cases": [accepted(f["input"]["seqs"], 7) for f in failing]}
        if "## DELTA\n" in user:
            return {"cases": []}
        draws.append(user)
        count = None if len(draws) > 1 else 7
        return {"cases": [*[accepted(s, count) for s in GOOD], *map(refused, BAD)]}

    def contract(user, number):
        return confirming(user, number) if number else ledger()

    transport = Scripted(cases, contract)
    planner, said = planner_with(tmp_path, transport)
    card = planner.draft(REQUEST)

    assert_stated(planner, card)
    assert len(repairs) == 1 and len(draws) == 2
    assert "Asking whether an output that no case could vary has only one value." in said
    assert "REVIEW" in transport.modes() and transport.modes()[-1] == "REVIEW"
    assert transport.modes().count("CONTRACT") == 3  # drafted, sent the postcondition, asked about the constant


def test_a_case_writer_that_reports_a_constant_needs_no_second_try(tmp_path):
    def cases(user):
        if "## DELTA\n" in user:
            return {"cases": [], "constant_outputs": [{"unit": "verify_ledger", "field": "valid", "value": True}]}
        return {"cases": [*map(accepted, GOOD), *map(refused, BAD)]}

    # The first reply reports nothing, so one delta call is made; its report ends the asking for cases.
    transport = Scripted(cases, confirming)
    planner, said = planner_with(tmp_path, transport)
    card = planner.draft(REQUEST)
    assert_stated(planner, card)
    assert transport.modes() == ["CONTRACT", "CASES", "CASES", "CONTRACT", "REVIEW"], said


def test_a_constant_reported_with_the_first_cases_is_asked_about_at_once(tmp_path):
    def cases(user):
        return {**sound(), "constant_outputs": [{"field": "output.valid", "value": True}]}

    transport = Scripted(cases, confirming)
    planner, _ = planner_with(tmp_path, transport)
    assert_stated(planner, planner.draft(REQUEST))
    assert transport.modes() == ["CONTRACT", "CASES", "CONTRACT", "REVIEW"]


def test_the_approver_can_confirm_a_constant_the_planner_would_not(tmp_path):
    transport = Scripted(lambda user: sound() if "## DELTA\n" not in user else {"cases": []})
    planner, _ = planner_with(tmp_path, transport)
    card = planner.draft(REQUEST)
    assert card.card_state == "NEEDS_CLARIFICATION" and card.checks["constants_only"]
    assert card.checks["constants"] == [{"unit": "verify_ledger", "field": "valid", "value": "true"}]
    assert "REVIEW" not in transport.modes()

    with pytest.raises(CardError) as wrong:
        planner.confirm_constant(card.plan_session_id, "verify_ledger", "valid", "false")
    assert wrong.value.http_status == 409

    after = planner.confirm_constant(card.plan_session_id, "verify_ledger", "valid", "true")
    assert_stated(planner, after)
    assert transport.modes()[-1] == "REVIEW" and not after.checks["flags"]
    assert any("You confirmed" in a["statement"] and a["provenance"] == "USER_EXPLICIT" for a in after.assumptions)
    assert after.blueprint_digest != card.blueprint_digest
    assert any("locked case(s) the planner wrote were read a second time" in n for n in after.checks["notes"])
    with pytest.raises(CardError):  # nothing is left to confirm
        planner.confirm_constant(after.plan_session_id, "verify_ledger", "valid", "true")


def test_recomputed_cases_keep_their_ids_and_hear_what_the_predicate_gave(tmp_path):
    offered = []

    def cases(user):
        if "## FAILING CASES\n" in user:
            failing = json.loads(re.search(r"^## FAILING CASES\n(.*)$", user, re.M).group(1))
            offered.append(failing)
            # Four replacements with other inputs, all still wrong.
            return {"cases": [accepted([n, n + 1, n + 2], 9) for n in range(4, 8)]}
        if "## DELTA\n" in user:
            return {"cases": []}
        return {"cases": [*[accepted(s, 7) for s in GOOD], *map(refused, BAD)]}

    transport = Scripted(cases, lambda user, n: ledger())
    planner, said = planner_with(tmp_path, transport)
    planner.draft(REQUEST)

    targets = [f["case_id"] for f in offered[0]]
    assert targets == ["verify_ledger-1", "verify_ledger-2", "verify_ledger-3", "verify_ledger-4"]
    first = [m for line in said[:16] if (m := re.match(r"Rejected drafted case (\S+) of verify_ledger", line))]
    assert [m.group(1) for m in first][:4] == targets, said
    violates = offered[0][2]["violates"][0]
    assert "output.entry_count=7" in violates and "input.seqs has len=2" in violates and "output.valid=true" in violates


def test_each_unit_numbers_its_own_cases():
    reply = {"cases": [accepted([1]), {**accepted([1]), "unit": "other"}, accepted([1, 2])]}
    assert [c["case_id"] for c in cases_from_reply(reply, {"verify_ledger", "other"})] == [
        "verify_ledger-1", "other-1", "verify_ledger-2"]


def test_a_contradiction_names_the_values_the_predicate_saw():
    seen = evaluated_terms(COUNTS, {"seqs": [1, 2]}, {"valid": True, "entry_count": 1})
    assert "output.entry_count=1" in seen and "input.seqs has len=2" in seen and "output.valid=true" in seen
    assert evaluated_terms("all(x > 0 for x in input.seqs)", {"seqs": [0]}, {}) == "input.seqs has len=1"
    design = design_from_reply(ledger(), "GREENFIELD", "t")
    wrong = cases_from_reply({"cases": [accepted([1, 2], 1)]}, {"verify_ledger"})
    design = type(design).model_validate({**design.model_dump(mode="json"), "cases": wrong})
    [finding] = [f for f in audit(design).findings if "contradicts" in f.message]
    assert "where output.valid=true, output.entry_count=1, input.seqs has len=2" in finding.message


# ---- reasoning room ---------------------------------------------------------------------------------------------

class Sink:
    def __init__(self):
        self.seen = []

    def complete(self, payload):
        self.seen.append(payload)
        return Completion("{}", 100, 0, 10)


@pytest.mark.parametrize("cap", [1.0, 0.007])
def test_a_reasoning_repair_of_several_cases_asks_for_room_it_can_pay_for(tmp_path, cap):
    sink = Sink()
    governor = BudgetGovernor(StateDB(tmp_path / "s.sqlite"), "run", "planner", cap, Pricing.load())
    Provider(governor, sink).call_json("planner_cases", "sys", "user", max_tokens=CASES_REASONING_TOKENS,
                                       reasoning=True)
    asked = sink.seen[0]["max_tokens"]
    assert CASES_REASONING_TOKENS == 8192 and sink.seen[0]["model"] == FLASH
    assert asked == 8192 if cap == 1.0 else 4096 <= asked < 8192


def test_repairing_two_cases_with_thought_starts_at_8192(tmp_path):
    def cases(user):
        if "## FAILING CASES\n" in user:
            failing = json.loads(re.search(r"^## FAILING CASES\n(.*)$", user, re.M).group(1))
            return {"cases": [accepted(f["input"]["seqs"]) for f in failing]}
        if "## DELTA\n" in user:
            return {"cases": []}
        return {"cases": [accepted([], 5), accepted([1], 5), *map(accepted, GOOD[2:]), *map(refused, BAD)]}

    transport = Scripted(cases, confirming)
    planner, _ = planner_with(tmp_path, transport)
    planner.draft(REQUEST)
    [repair] = [p for p in transport.payloads if "## FAILING CASES\n" in user_text(p)]
    assert repair["thinking"] == {"type": "enabled"} and repair["max_tokens"] == 8192


# ---- a short request --------------------------------------------------------------------------------------------

def test_a_short_request_gets_a_complete_card_that_waits_for_approval(tmp_path):
    transport = Reviewer(quota_truth, planner=planner_replies(assumptions=False))
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card = draft(client, project, "Build a token-bucket rate limiter.")["card"]

    assert card["card_state"] == "READY_FOR_APPROVAL" and card["blueprint_digest"]
    assert any("names no language" in a["statement"] and "Rust" in a["statement"] for a in card["assumptions"])
    for body, status in (({"blueprint_digest": None}, 400), ({"blueprint_digest": "f" * 64}, 409),
                         ({"approved_assumption_ids": []}, 409)):
        response = client.post("/api/v1/runs", json=approval(project, card, **body))
        assert response.status_code == status, response.text
    assert client.get(f"/api/v1/projects/{project}").json().get("runs") in ([], None)
    assert not any(m == "COMPILE" for m, _ in transport.seen)


def test_a_named_language_is_not_listed_as_a_choice(tmp_path):
    transport = Reviewer(quota_truth, planner=planner_replies(assumptions=False))
    card = service(tmp_path, transport).draft("Check a quota in Rust.")
    assert not any("names no language" in a["statement"] for a in card.assumptions)


def test_the_planner_instructions_ask_for_complete_drafts():
    from polyfax_agent.planner.protocol import PLANNER_PROTOCOL

    for said in ("never answer it with questions first", "constant_outputs", "no_software_goal",
                 "Never give an output a field that can only ever hold one value"):
        assert said in " ".join(PLANNER_PROTOCOL.split()) or said in PLANNER_PROTOCOL


NOTHING = {"no_software_goal": True, "open_questions": ["What should be built?"],
           "clarification_chips": ["A rate limiter"]}


def test_a_request_with_nothing_to_build_is_the_one_that_gets_a_question(tmp_path):
    transport = Scripted(lambda user: {"cases": []}, lambda user, n: NOTHING)
    planner, _ = planner_with(tmp_path, transport)
    card = planner.draft("qwerty asdf hello")
    assert card.card_state == "NEEDS_CLARIFICATION" and card.open_questions == ("What should be built?",)
    assert card.autospec_audit["findings"] == [] and card.clarification_chips == ("A rate limiter",)
    assert transport.modes() == ["CONTRACT"], "no case is paid for"


def test_a_software_goal_is_drafted_even_when_the_planner_wants_to_ask(tmp_path):
    def contract(user, n):
        return NOTHING if n == 0 else ledger(f"{SPEC} {CONSTANT}.")

    transport = Scripted(lambda user: sound(), contract)
    planner, said = planner_with(tmp_path, transport)
    card = planner.draft("Build a ledger checker.")
    assert card.card_state == "READY_FOR_APPROVAL", (card.autospec_audit["findings"], said)
    assert transport.modes().count("CONTRACT") == 2


@pytest.mark.parametrize(("text", "goal"), [
    ("Build a rate limiter.", True), ("make me a cache with eviction", True), ("I need a config parser", True),
    ("Create a crash-resilient ledger", True), ("hello there", False), ("asdf qwerty", False),
    ("make it", False),
])
def test_what_counts_as_something_to_build(text, goal):
    assert names_a_goal(text) is goal


# ---- the web -----------------------------------------------------------------------------------------------------

def test_the_confirm_button_has_an_endpoint_and_a_plain_message(tmp_path):
    transport = Scripted(lambda user: sound() if "## DELTA\n" not in user else {"cases": []})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    view = draft(client, project, REQUEST)
    card = view["card"]
    assert card["card_state"] == "NEEDS_CLARIFICATION"
    chat = client.get(f"/api/v1/projects/{project}").json()["chat"]
    said = next(m["text"] for m in reversed(chat) if m["role"] == "planner")
    assert "BOUNDARY_GAP" not in said and "valid = true" in said

    url = f"/api/v1/plan/{card['plan_session_id']}/confirm-constant"
    body = {"project_id": project, "unit": "verify_ledger", "field": "valid", "value": "true"}
    assert client.post(url, json={**body, "value": "false"}).status_code == 409
    done = client.post(url, json=body)
    assert done.status_code == 200, done.text
    assert done.json()["card"]["card_state"] == "READY_FOR_APPROVAL"
    script = (__import__("pathlib").Path(__file__).resolve().parents[1] / "polyfax_agent/static/app.js").read_text()
    assert "confirm-constant" in script and "Refine this draft (optional)" in script
