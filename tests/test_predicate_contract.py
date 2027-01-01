"""A predicate the declared types rule out goes back to the contract drafter before a case is paid for, one that
cannot be computed is never read as a wrong case, and wrong cases are recomputed once before the contract itself is
looked at again."""

from __future__ import annotations

import copy
import json
import re

import pytest
from support import ScriptedTransport, user_text
from test_complete_blueprints import planner_with
from test_extension_builds import NOTE_UNIT, Project, add_note_replies
from test_planner_airgap import planner_replies

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.consistency.boundaries import coverage_gaps
from polyfax_agent.consistency.predicate_types import cannot_run, problems
from polyfax_agent.control.deepseek_provider import Completion, _loop_detail
from polyfax_agent.planner.action_card_service import checkable, design_from_reply
from polyfax_agent.planner.card_checks import faulty_cases, with_rejections_stated
from polyfax_agent.schemas.errors import ProviderError
from polyfax_agent.verify_core.leak_scanner import scan_text
from tests.test_card_trust import Reviewer, err, ok

TYPES = {"Entry": {"checksum": "int", "data": "string", "sequence": "int"}, "Ledger": {"entries": "[Entry]"},
         "AppendInput": {"data": "string", "ledger": "Ledger"}, "AppendOutput": {"ledger": "Ledger"}}
GROWS = "len(output.ledger.entries) == len(input.ledger.entries) + 1"
LAST = "output.ledger.entries[-1].sequence == len(input.ledger.entries) + 1"
SPEC = "Refuse data with a comma with E_INVALID_DATA. Otherwise add one entry with the next sequence number."


def entry(data: str, sequence: int) -> dict:
    return {"checksum": (sum(map(ord, data)) + sequence) % 1000000, "data": data, "sequence": sequence}


def design(*postconditions: str, preconditions: tuple[str, ...] = ()) -> dict:
    unit = {"name": "append_entry", "language": "python",
            "signature": "append_entry(AppendInput) -> AppendOutput ! E_INVALID_DATA", "spec": SPEC,
            "preconditions": list(preconditions), "postconditions": list(postconditions)}
    return {"title": "ledger", "types": TYPES, "units": [unit]}


def appended(data: str, before: list[str]) -> dict:
    held = [entry(d, i + 1) for i, d in enumerate(before)]
    return {"unit": "append_entry", "kind": "ok", "input": {"data": data, "ledger": {"entries": held}},
            "expect": {"ok": {"ledger": {"entries": [*held, entry(data, len(held) + 1)]}}}}


def refused(data: str) -> dict:
    return {"unit": "append_entry", "kind": "nok", "input": {"data": data, "ledger": {"entries": []}},
            "expect": {"err": "E_INVALID_DATA"}}


# The three accepted cases of the live run, and its refusals.
ACCEPTED = [("hello", []), ("A", ["x"]), ("", ["a", "b"])]
CASES = [*(appended(*a) for a in ACCEPTED), refused("a,b"), refused(",")]


def workspace():
    return workspace_from_design(design_from_reply(design(GROWS), "GREENFIELD", "ledger"))


def audited(reply: dict, cases: list[dict] = CASES):
    built = design_from_reply(reply, "GREENFIELD", "ledger")
    held = [{"unit": c["unit"], "case_id": f"append_entry-{n}", "kind": c["kind"],
             "input_jcs": json.dumps(c["input"]), "expect_jcs": json.dumps(c["expect"])}
            for n, c in enumerate(cases, 1)]
    return audit(type(built).model_validate({**built.model_dump(mode="json"), "cases": held}), "a ledger",
                 coverage=False, drafted=True)


def by_code(outcome) -> dict[str, list]:
    found: dict[str, list] = {}
    for finding in outcome.findings:
        found.setdefault(finding.code, []).append(finding)
    return found


# ---- the static check -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("predicate", "said"), [
    ("output.ledger.entries.length == input.ledger.entries.length + 1", "use len(output.ledger.entries)"),
    ("output.ledger.entries.size == 1", "use len(output.ledger.entries)"),
    ("input.data.len > 0", "use len(input.data)"),
    ("output.ledger.entries.is_empty == False", "use len(output.ledger.entries) == 0"),
    ("output.ledger.entries.len() == 1", "use len(output.ledger.entries)"),
    ("output.ledger.nonexistent == 1", "record Ledger has no field nonexistent; its fields are entries"),
    ("all(e.index > 0 for e in output.ledger.entries)", "its fields are checksum, data, sequence"),
    ("output.ledger.entries[0].seq == 1", "record Entry has no field seq"),
    ("input.data.length == 1 or True", "a string has no .length attribute"),
    ("sum(output.ledger.entries) == 1", "sum adds numbers"),
    ("len(input.ledger.entries[0].sequence) == 1", "len takes one list, string or map"),
])
def test_a_predicate_the_types_rule_out_is_named_with_its_fix(predicate, said):
    outcome = audited(design(predicate), cases=[])
    found = by_code(outcome)["INVALID_PREDICATE_SYNTAX"]
    assert found[0].stage == 2 and found[0].message.startswith("unit append_entry: postcondition ")
    assert said in found[0].message, found[0].message
    assert "VACUOUS_ORACLE" not in {f.code for f in outcome.findings if "contradicts" in f.message}


@pytest.mark.parametrize(("predicate", "said"), [
    ("len(output.ledger.entries[:-1]) == 0", "slices are not allowed"),
    ("output.ledger.entries.count(0) == 1", "predicates have no methods"),
    ("crc32(input.data) == 0", "is not a function of the predicate language"),
    ("len(range(3)) == 3", "is not a function of the predicate language"),
])
def test_what_the_evaluator_cannot_run_is_refused_by_the_check(predicate, said):
    # A drafted design lists these on the card as not enforced; the check refuses them wherever they are locked.
    assert any(said in line for line in problems(predicate, workspace(), "AppendInput", "AppendOutput"))


def test_the_length_slip_of_the_live_run_is_not_read_as_wrong_cases():
    outcome = audited(design("output.ledger.entries.length == input.ledger.entries.length + 1", LAST))
    assert list(by_code(outcome)) == ["INVALID_PREDICATE_SYNTAX"]
    assert not faulty_cases(outcome.findings)  # nothing for the case writer


def test_a_precondition_is_checked_too_and_cannot_read_the_output():
    slips = ("input.ledger.entries.length < 3", "len(output.ledger.entries) > 0")
    outcome = audited(design(GROWS, preconditions=slips))
    messages = [f.message for f in by_code(outcome)["INVALID_PREDICATE_SYNTAX"]]
    assert "use len(input.ledger.entries)" in messages[0] and "cannot read it" in messages[1]


@pytest.mark.parametrize("predicate", [
    GROWS, LAST,
    "implies(len(input.ledger.entries) > 0, input.ledger.entries[len(input.ledger.entries) - 1].sequence > 0)",
    "all(output.ledger.entries[i].sequence >= 1 for i in set(e.sequence - 1 for e in output.ledger.entries))",
    "sum(e.sequence for e in output.ledger.entries) >= max(e.sequence for e in output.ledger.entries)",
    "input.data[0] != ',' or len(input.data) == 0",
    "sorted(e.sequence for e in output.ledger.entries)[0] == 1",
    "output.ledger['entries'] == output.ledger.entries",
])
def test_what_the_evaluator_supports_is_allowed(predicate):
    assert problems(predicate, workspace(), "AppendInput", "AppendOutput") == []


def test_the_last_element_idiom_holds_on_every_accepted_case_of_the_live_run():
    assert audited(design(GROWS, LAST)).findings == []


def test_a_length_written_as_a_method_is_refused_rather_than_set_aside():
    kept, notes = checkable("u", ["output.items.len() == 1", "the items are unique"], frozenset({"items"}))
    assert kept == ["output.items.len == 1"] and len(notes) == 1


# ---- cannot be computed, against false ------------------------------------------------------------------


@pytest.mark.parametrize(("predicate", "cases", "said"), [
    ("output.ledger.entries[-1].data > 0", CASES, "TypeError"),
    ("input.ledger.entries[-1].sequence >= 0 and len(output.ledger.entries) > 0", CASES, "guard it with implies"),
    ("len(output.ledger.entries) // len(input.ledger.entries) >= 1", CASES, "divides by zero"),
])
def test_a_predicate_that_cannot_be_computed_is_a_contract_fault(predicate, cases, said):
    built = design(predicate)
    # checkable() rewrites a guarded implies; these have no guard at all.
    outcome = audited(built, cases)
    found = by_code(outcome)["PREDICATE_EVAL_ERROR"]
    assert len(found) == 1 and found[0].stage == 2 and said in found[0].message and predicate in found[0].message
    assert "VACUOUS_ORACLE" not in by_code(outcome) and not faulty_cases(outcome.findings)


def test_a_sound_predicate_still_catches_a_wrong_case():
    wrong = appended("A", ["x"])
    wrong["expect"]["ok"]["ledger"]["entries"].pop()
    outcome = audited(design(GROWS), [wrong, *CASES[2:]])
    [finding] = by_code(outcome)["VACUOUS_ORACLE"]
    assert "contradicts postcondition" in finding.message and "has len=1" in finding.message
    assert list(faulty_cases(outcome.findings)) == ["append_entry-1"]


# ---- the planner's rounds -------------------------------------------------------------------------------


class Drafter(Reviewer):
    """`contract(user, n)` and `cases(user, n)` give the replies; a case reply that is None arrives cut off."""

    def __init__(self, contract, cases):
        super().__init__(self.truth, planner={})
        self.contract, self.cases, self.count, self.asked = contract, cases, {}, []

    @staticmethod
    def truth(unit, value):
        if "," in value["data"]:
            return err("E_INVALID_DATA")
        held = value["ledger"]["entries"]
        return ok({"ledger": {"entries": [*held, entry(value["data"], len(held) + 1)]}})

    def complete(self, payload):
        user = user_text(payload)
        mode = re.search(r"^MODE: (\w+)", user, re.M).group(1)
        if mode == "REVIEW":
            return super().complete(payload)
        self.payloads.append(payload)
        if mode not in ("CONTRACT", "CASES"):
            return Completion(json.dumps({"inputs": []}), 900, 0, 20)
        repair = "## FAILING CASES\n" in user
        label = "REPAIR" if repair else mode
        self.seen.append((label, "planner"))
        self.asked.append((label, user))
        number = self.count.get(label, 0)
        self.count[label] = number + 1
        if mode == "CONTRACT":
            reply = self.contract(user, number)
        elif "## DELTA\n" in user and not repair:
            reply = {"cases": []}
        else:
            reply = self.cases(user, number)
        if reply is None:
            return Completion('{"cases": [', 900, 0, payload["max_tokens"], "length", payload["max_tokens"])
        text = json.dumps(reply)
        return Completion(text, 900, 0, len(text) // 3)

    def steps(self) -> list[str]:
        return [m for m, _ in self.seen if m in ("CONTRACT", "CASES", "REPAIR", "REVIEW")]


def all_cases(user, number):
    return {"cases": CASES}


def drafted(tmp_path, contract, cases=all_cases):
    transport = Drafter(contract, cases)
    planner, said = planner_with(tmp_path, transport)
    return transport, planner.draft("Keep a ledger that entries are appended to."), said


def test_an_invalid_predicate_goes_back_before_any_case_is_bought(tmp_path):
    bad = design("output.ledger.entries.length == input.ledger.entries.length + 1", LAST)
    transport, card, _ = drafted(tmp_path, lambda user, n: design(GROWS, LAST) if n else bad)
    assert transport.steps()[:3] == ["CONTRACT", "CONTRACT", "CASES"]
    assert "INVALID_PREDICATE_SYNTAX" in transport.asked[1][1] and "use len(output.ledger.entries)" in \
        transport.asked[1][1]
    assert "REPAIR" not in transport.steps() and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


def test_no_case_is_bought_while_the_predicate_stays_invalid_and_rounds_remain(tmp_path):
    bad = design("output.ledger.nonexistent == 1")
    transport, card, _ = drafted(tmp_path, lambda user, n: bad)
    steps = transport.steps()
    assert steps[:5] == ["CONTRACT"] * 5, steps  # two free redraws, then the three rounds
    assert card.card_state == "NEEDS_CLARIFICATION"
    assert any("INVALID_PREDICATE_SYNTAX" in f for f in card.autospec_audit["findings"])


def test_a_predicate_that_raises_goes_to_the_contract_and_no_case_is_recomputed(tmp_path):
    bad = design("output.ledger.entries[-1].data > 0")
    transport, card, _ = drafted(tmp_path, lambda user, n: design(GROWS, LAST) if n else bad)
    assert "REPAIR" not in transport.steps() and transport.steps().count("CONTRACT") == 2, transport.steps()
    assert "PREDICATE_EVAL_ERROR" in transport.asked[2][1]
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


# Wrong in the contract, not in the cases: every accepted case is right and none of them fits.
OFF_BY_ONE = "len(output.ledger.entries) == len(input.ledger.entries) + 2"


def right_cases(user, number):
    if "## FAILING CASES\n" not in user:
        return {"cases": CASES}
    failing = json.loads(re.search(r"^## FAILING CASES\n(.*)$", user, re.M).group(1))
    held = {json.dumps(c["input"], sort_keys=True): c for c in CASES}
    return {"cases": [held[json.dumps(f["input"], sort_keys=True)] for f in failing]}


@pytest.mark.parametrize("cut_off", [True, False])
def test_one_recompute_that_does_not_help_sends_the_contract_back(tmp_path, cut_off):
    def cases(user, number):
        return None if cut_off and "## FAILING CASES\n" in user else right_cases(user, number)

    transport, card, said = drafted(tmp_path, lambda user, n: design(GROWS if n else OFF_BY_ONE), cases)
    assert transport.steps() == ["CONTRACT", "CASES", "REPAIR", "CONTRACT", "CASES", "REVIEW"], said
    sent_back = transport.asked[3][1]
    assert "still do not fit the postcondition" in sent_back and OFF_BY_ONE in sent_back
    assert "Example ok case: input=" in sent_back
    assert any("sending the contract back" in s for s in said)
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


def test_a_drafter_that_keeps_the_wrong_predicate_is_asked_a_bounded_number_of_times(tmp_path):
    transport, card, _ = drafted(tmp_path, lambda user, n: design(OFF_BY_ONE), right_cases)
    steps = transport.steps()
    assert steps.count("REPAIR") == 1 and steps.count("CONTRACT") <= 4 and len(steps) < 12, steps
    assert card.card_state == "NEEDS_CLARIFICATION"


def test_a_case_that_first_fails_in_the_last_round_still_gets_its_recompute_and_the_contract(tmp_path):
    # Two rounds are spent on a predicate that raises; the off-by-one appears only with the third draft.
    def contract(user, number):
        return design("output.ledger.entries[-1].data > 0" if number < 2 else OFF_BY_ONE if number < 3 else GROWS)

    transport, card, said = drafted(tmp_path, contract, right_cases)
    assert transport.steps() == ["CONTRACT", "CASES", "CONTRACT", "CONTRACT", "CASES",  # the three rounds
                                 "REPAIR", "CONTRACT", "CASES", "REVIEW"], said  # and the two further ones
    assert any(s.startswith("Audit round 4 of 5") for s in said), said
    assert card.card_state == "READY_FOR_APPROVAL", (said, card.autospec_audit)


# ---- the assumption text --------------------------------------------------------------------------------


def test_an_added_rejection_is_summarised_in_whole_sentences():
    spec = ("Given a raw string, split it at newlines. " + "Each line is read as seq,data,checksum. " * 8
            + "A sequence that is not the next one returns E_INVALID_SEQUENCE. "
            + "A sequence above 1000000 returns E_SEQUENCE_OVERFLOW, whatever " + "else the line holds " * 20 + ".")
    reply = copy.deepcopy(planner_replies()["CONTRACT"])  # its units are shared fixtures
    reply["units"][0] |= {"spec": spec, "signature":
                          reply["units"][0]["signature"].split("!")[0] + "! E_INVALID_SEQUENCE|E_SEQUENCE_OVERFLOW"}
    built = design_from_reply(reply, "GREENFIELD", "quota")
    name = built.units[0].name
    statement = with_rejections_stated(built, {name}).assumptions[-1].statement
    assert statement.startswith(f"{name} refuses some input with E_INVALID_SEQUENCE, E_SEQUENCE_OVERFLOW;")
    assert "When: A sequence that is not the next one returns E_INVALID_SEQUENCE." in statement
    assert "Each line is read" not in statement and len(statement) < 520
    words = set(re.findall(r"[\w,']+", spec))
    tail = statement.split("When: ")[1].removesuffix(" ...")
    assert all(w in words for w in re.findall(r"[\w,']+", tail)), tail


# ---- the run record -------------------------------------------------------------------------------------


def test_the_excerpt_of_a_looping_reply_does_not_read_as_a_network_path():
    looping = Completion("\\u007f" * 60, 10, 0, 200, "stop", 0, "repetition_cycle")
    detail = _loop_detail(looping)
    assert "u007f" in detail and scan_text(detail) == []


# ---- rules the evaluator cannot run are sent back once ----------------------------------------------------

ORD = "output.ledger.entries[-1].checksum == (sum(ord(c) for c in input.data) + len(output.ledger.entries)) % 1000000"
RANGED = "all(output.ledger.entries[i].sequence == i + 1 for i in range(len(output.ledger.entries)))"
SENTENCE = "the entries are never reordered"
UNENFORCED = "Not machine-checkable, so not enforced for append_entry: "


def unenforced(card) -> list[str]:
    return [a["statement"].removeprefix(UNENFORCED) for a in card.assumptions if a["statement"].startswith(UNENFORCED)]


@pytest.mark.parametrize(("predicate", "why"), [
    (ORD, "ord is not a function"), (RANGED, "range is not a function"),
    ("len(output.ledger.entries[:-1]) == 0", "slices are not allowed"),
    ("input.data.startswith('a') == False", "predicates have no methods"),
    (GROWS, ""), (SENTENCE, ""), ("input is valid", ""), ("output.ledger.entries.len() == 1", ""),
])
def test_only_code_the_evaluator_cannot_run_is_worth_asking_again_about(predicate, why):
    found = cannot_run(predicate)
    assert why in found if why else not found, found


@pytest.mark.parametrize("predicate", [ORD, RANGED])
def test_a_rule_that_cannot_be_run_is_sent_back_and_its_rewrite_is_enforced(tmp_path, predicate):
    transport, card, said = drafted(tmp_path, lambda user, n: design(LAST) if n else design(predicate))
    assert transport.steps()[:3] == ["CONTRACT", "CONTRACT", "CASES"], said
    sent = transport.asked[1][1]
    assert repr(predicate)[:80] in sent and "Where a rule cannot be written that way" in sent
    assert UNENFORCED not in sent  # the stale note is not shown to be copied
    assert unenforced(card) == [] and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


def test_a_rule_repeated_unchanged_is_listed_and_not_sent_back_again(tmp_path):
    transport, card, said = drafted(tmp_path, lambda user, n: design(GROWS, ORD))
    assert transport.steps().count("CONTRACT") == 2, said
    assert unenforced(card) == [ORD] and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


def test_a_rule_the_redraft_drops_is_still_listed(tmp_path):
    transport, card, _ = drafted(tmp_path, lambda user, n: design(GROWS) if n else design(GROWS, ORD))
    assert unenforced(card) == [ORD] and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


def test_a_sentence_is_listed_without_a_second_draft(tmp_path):
    transport, card, _ = drafted(tmp_path, lambda user, n: design(GROWS, SENTENCE))
    assert transport.steps().count("CONTRACT") == 1 and unenforced(card) == [SENTENCE]


def test_asking_again_costs_no_drafting_round(tmp_path):
    # Sent back for ord(), then the two free redraws and the three rounds for a field that does not exist.
    transport, _, _ = drafted(tmp_path, lambda user, n: design("output.ledger.nonexistent == 1", *([ORD] if not n
                                                                                              else [])))
    assert transport.steps()[:6] == ["CONTRACT"] * 6, transport.steps()


def test_a_send_back_that_cannot_be_paid_for_keeps_the_draft(tmp_path):
    def contract(user, number):
        if number:
            raise ProviderError("the planner is unreachable")
        return design(GROWS, ORD)

    transport, card, said = drafted(tmp_path, contract)
    assert any("could not be rewritten" in s for s in said), said
    assert unenforced(card) == [ORD] and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


ASCII_NOTE = "all(ord(c) < 128 for c in output.text)"
SHORT_NOTE = "len(output.text) == 2"


@pytest.mark.parametrize(("redraft", "listed"), [([SHORT_NOTE], []), ([ASCII_NOTE], [ASCII_NOTE]), ([], [ASCII_NOTE])],
                         ids=["rewritten", "repeated", "dropped"])
def test_an_extension_is_sent_back_once_in_the_same_way(tmp_path, redraft, listed):
    project = Project(tmp_path)
    parent = project.first()
    first, second = add_note_replies()["EXTEND_CONTRACT"], add_note_replies()["EXTEND_CONTRACT"]
    first["add_units"] = [{**NOTE_UNIT, "postconditions": [ASCII_NOTE]}]
    second["add_units"] = [{**NOTE_UNIT, "postconditions": redraft}]
    transport = ScriptedTransport(planner={**add_note_replies(), "EXTEND_CONTRACT": [first, second]})
    card = project.planner(transport).draft_extension(parent, "Add a note formatter.")
    assert [m for m, _ in transport.seen].count("EXTEND_CONTRACT") == 2, card.autospec_audit
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit
    prefix = "Not machine-checkable, so not enforced for format_note: "
    statements = [a["statement"] for a in card.assumptions]
    assert [s.removeprefix(prefix) for s in statements if s.startswith(prefix)] == listed


# ---- no case is asked for that cannot exist ------------------------------------------------------------------

@pytest.mark.parametrize("predicate", [
    "implies(len(input.ledger.entries) > 0, output.ledger.entries[-1].sequence > 1)",
    "not len(input.ledger.entries) > 0 or output.ledger.entries[-1].sequence > 1",
    "len(input.data) + len(input.ledger.entries) >= 0",
])
def test_no_case_is_demanded_with_a_negative_length(predicate):
    """The guarded last-element idiom the grammar asks for once demanded a case with len(xs) < 0."""
    spec = design_from_reply(design(predicate), "GREENFIELD", "ledger").units[0]
    gaps = coverage_gaps(spec, TYPES, "AppendInput", "AppendOutput", ("E_INVALID_DATA",), CASES)
    assert not [g for g in gaps if re.search(r"len\(.*\) < 0", g)], gaps


def test_a_length_that_can_be_reached_is_still_demanded():
    spec = design_from_reply(design("implies(len(input.ledger.entries) > 0, output.ledger.entries[0].sequence == 1)"),
                             "GREENFIELD", "ledger").units[0]
    filled = [c for c in CASES if c["input"]["ledger"]["entries"]]
    gaps = coverage_gaps(spec, TYPES, "AppendInput", "AppendOutput", ("E_INVALID_DATA",), filled)
    assert "a case with len(ledger.entries) == 0" in gaps, gaps
