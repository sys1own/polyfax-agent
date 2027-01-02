"""A request for dependent stages, an oversized contract, the room a thinking case call gets, and one review after a
rehearsal. No network."""

from __future__ import annotations

import json
import re

import pytest
from support import ScriptedTransport, body, user_text
from test_card_trust import Reviewer, quota_truth
from test_planner_airgap import CORE, TYPES, planner_replies, raw_cases, service
from test_state_contract_gap import APPEND, CHECKING, ONE, REFUSING, _entry, _in, _planned, _raw_cases
from test_state_contract_gap import needs as needs_toolchain

from polyfax_agent.consistency.autospec_gate import (
    states_call,
    topology_mismatch,
    topology_note,
    uncalled,
    wave_count,
)
from polyfax_agent.control.deepseek_provider import (
    CASES_REASONING_TOKENS,
    FLASH,
    PLANNER_PRO_RETRY_TOKENS,
    PLANNER_PRO_TOKENS,
    Completion,
    Provider,
    estimate_tokens,
)
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner import action_card_service
from polyfax_agent.planner.action_card_service import audit, design_from_reply
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.planner.rehearsal import Rehearsal
from polyfax_agent.planner.request_parts import missing_parts
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.storage.state_db import StateDB

STAGES = ("check_one", "check_two", "check_three", "check_four", "check_five", "check_report")
FIVE_WAVES = ("Implement a five-stage quota pipeline where each stage depends on the previous, so the planner must "
              "schedule a five-wave DAG.")


def _contract(chained: bool) -> dict:
    units = []
    for number, name in enumerate(STAGES):
        callees = [STAGES[number - 1]] if chained and 0 < number < 5 else []
        spec = " ".join([*(f"First call {callee}." for callee in callees), CORE["spec"]])
        units.append({**CORE, "name": name, "signature": CORE["signature"].replace("check_quota", name),
                      "spec": spec, "callees": callees})
    return {"title": "quota", "types": TYPES, "units": units, "open_questions": [], "assumptions": []}


def _design(chained: bool):
    return design_from_reply(_contract(chained), "GREENFIELD", "quota")


def _listed_only() -> dict:
    """Every entry the chained contract has, with no spec that calls it."""
    contract = _contract(True)
    for unit in contract["units"]:
        unit["spec"] = CORE["spec"]
    return contract


@pytest.mark.parametrize("request_text", [
    FIVE_WAVES, "a multi-wave build", "plan a 3-wave DAG", "the units form a dependency chain",
    "Each stage depends on the one before it."])
def test_a_flat_design_for_a_staged_request_is_a_mismatch(request_text):
    assert "TOPOLOGY_MISMATCH" in topology_mismatch(_design(False), request_text)
    assert not topology_mismatch(_design(True), request_text) and wave_count(_design(True)) == 5
    assert "Kahn waves = 1" in topology_note(_design(False), request_text)


def test_a_request_that_names_no_stages_may_be_flat():
    assert not topology_mismatch(_design(False), "Check five quotas.") and wave_count(_design(False)) == 1
    assert not topology_note(_design(False), "Check five quotas.")
    assert "in 5 waves" not in topology_note(_design(True), FIVE_WAVES)


class Staged(Reviewer):
    """A planner that draws the given contracts in turn, and cases for whichever units it is asked about."""

    def __init__(self, *contracts):
        super().__init__(quota_truth)
        self.contracts = list(contracts)

    def complete(self, payload):
        user = user_text(payload)
        mode = re.search(r"^MODE: (\w+)", user, re.M).group(1)
        if mode == "REVIEW":
            return super().complete(payload)
        self.payloads.append(payload)
        self.seen.append((mode, "planner"))
        if mode == "CONTRACT":
            reply = self.contracts.pop(0) if len(self.contracts) > 1 else self.contracts[0]
        elif mode == "CASES":
            units = re.search(r"^## UNITS\n(.*)$", user, re.M).group(1).split(", ")
            reply = {"cases": [c for name in units for c in raw_cases(name)]}
        else:
            reply = {}
        text = json.dumps(reply)
        return Completion(text, 900, 0, len(text) // 3)


def _modes(transport) -> list[str]:
    return [mode for mode, _ in transport.seen]


def test_a_flat_draft_goes_back_before_any_case_is_paid_for(tmp_path):
    transport = Staged(_contract(False), _contract(True))
    planner = service(tmp_path, transport)
    card = planner.draft(FIVE_WAVES)
    modes = _modes(transport)
    assert modes[:3] == ["CONTRACT", "CONTRACT", "CASES"], modes
    assert "TOPOLOGY_MISMATCH" in user_text(transport.payloads[1])
    assert wave_count(planner.design(card.plan_session_id)) == 5
    assert card.card_state == "READY_FOR_APPROVAL", (card.autospec_audit["findings"], card.checks)
    assert not any("Kahn waves" in note for note in card.checks["notes"])


def test_a_draft_that_stays_flat_is_asked_once_and_the_card_says_so(tmp_path):
    transport = Staged(_contract(False))
    card = service(tmp_path, transport).draft(FIVE_WAVES)
    assert _modes(transport).count("CONTRACT") == 2 and card.card_state == "READY_FOR_APPROVAL"
    assert any("Kahn waves = 1" in note for note in card.checks["notes"])


@pytest.mark.parametrize("spec", [
    "Call tokenize(input); if it returns an error, return that error.", "First calls `tokenize` on the source.",
    "ast = tokenize(input).", "Invoke the upstream unit tokenize.", "Pass the source to tokenize.",
    "tokenize is called first.", "Apply tokenize to input.source."])
def test_a_spec_that_states_the_call_counts(spec):
    assert states_call(spec, "tokenize")


@pytest.mark.parametrize("spec", [
    "Given the tokens produced by tokenize, parse them.", "Do not call tokenize.", "tokenize is never called here.",
    "Recall tokenize rules.", "Call tokenize_rust first.", "Parse input.tokens by recursive descent."])
def test_a_spec_that_only_mentions_or_omits_the_unit_does_not(spec):
    assert not states_call(spec, "tokenize")


def test_entries_no_spec_calls_do_not_make_a_chain():
    design = design_from_reply(_listed_only(), "GREENFIELD", "quota")
    assert wave_count(design) == 5 and wave_count(design, called_only=True) == 1
    assert uncalled(design)[0] == ("check_two", "check_one") and len(uncalled(design)) == 4
    assert "check_two -> check_one" in topology_mismatch(design, FIVE_WAVES)
    assert "Kahn waves = 1" in topology_note(design, FIVE_WAVES)
    assert not topology_mismatch(design, "Check five quotas.") and not topology_note(design, "Check five quotas.")


def test_one_uncalled_entry_is_enough_even_where_other_calls_are_real():
    contract = _contract(True)
    contract["units"][2]["spec"] = CORE["spec"]
    design = design_from_reply(contract, "GREENFIELD", "quota")
    assert uncalled(design) == [("check_three", "check_two")]
    assert "check_three -> check_two" in topology_mismatch(design, FIVE_WAVES)
    assert "Kahn waves = 3" in topology_note(design, FIVE_WAVES)


def test_a_flat_draft_and_then_uncalled_entries_are_each_sent_back_once(tmp_path):
    transport = Staged(_contract(False), _listed_only(), _contract(True))
    planner = service(tmp_path, transport)
    card = planner.draft(FIVE_WAVES)
    assert _modes(transport)[:4] == ["CONTRACT", "CONTRACT", "CONTRACT", "CASES"], _modes(transport)
    assert "check_two -> check_one" in user_text(transport.payloads[2])
    assert not uncalled(planner.design(card.plan_session_id))
    assert not any("Kahn waves" in note for note in card.checks["notes"])


def test_entries_that_stay_uncalled_are_asked_once_and_the_card_says_so(tmp_path):
    transport = Staged(_listed_only())
    card = service(tmp_path, transport).draft(FIVE_WAVES)
    assert _modes(transport).count("CONTRACT") == 2 and card.card_state == "READY_FOR_APPROVAL"
    assert any("never called in the spec" in note for note in card.checks["notes"])


def test_an_oversized_contract_says_by_how_much_and_where():
    contract = _contract(True)
    for number, unit in enumerate(contract["units"]):
        unit["spec"] = f"{CORE['spec']} " + "Rule detail to keep. " * (100 + 60 * number)
    outcome = audit(design_from_reply(contract, "GREENFIELD", "quota"), coverage=False)
    [found] = [f.message for f in outcome.findings if f.code == "CONTRACT_TOO_LARGE_FOR_BLOCK_A"]
    used, limit, over = map(int, re.search(r"about (\d+) Block A tokens \(limit (\d+), over by (\d+)\)",
                                           found).groups())
    assert over == used - limit > 0
    assert int(re.search(r"trim at least ~(\d+) tokens", found).group(1)) >= over + 100
    named = re.findall(r"(check_\w+) \(~(\d+) tok\)", found)
    assert [name for name, _ in named] == ["check_report", "check_five", "check_four"]
    assert [int(n) for _, n in named] == sorted((int(n) for _, n in named), reverse=True)
    assert re.search(r"types ~\d+ tok", found)


def test_the_static_prompt_stays_compact_and_states_the_new_rules():
    assert 5500 <= estimate_tokens(PLANNER_PROTOCOL) <= 6500
    said = " ".join(PLANNER_PROTOCOL.split())
    for rule in ('Kahn waves come only from "callees"', "No recursive types", "never bare Eof",
                 "optional (name: string?)", "every non-optional field"):
        assert rule in said, rule


@pytest.mark.parametrize("budget", [0.5, 0.0065])
def test_a_thinking_case_call_gets_the_whole_ceiling_or_what_the_budget_leaves(tmp_path, budget):
    transport = ScriptedTransport(planner={"CASES": {"cases": []}})
    governor = BudgetGovernor(StateDB(tmp_path / "ledger.sqlite"), "s", "planner", budget)
    Provider(governor, transport).call_json("planner_cases", "sys", "MODE: CASES", max_tokens=4096, reasoning=True)
    sent = transport.payloads[0]["max_tokens"]
    assert transport.payloads[0]["model"] == FLASH
    if budget > 0.1:
        assert sent == CASES_REASONING_TOKENS == 8192
    else:
        assert 4096 <= sent < 8192


@needs_toolchain
def test_the_case_drawn_after_a_tightening_has_room_to_think(tmp_path):
    reply = {"units": [{"name": "append_entries", "errors": ["E_CORRUPT"], "spec": REFUSING}]}
    corrupt = [("nok", _in([1], _entry(1, [5], 4)), {"err": "E_CORRUPT"}),
               ("nok", _in([1], ONE, _entry(2, [3], 9)), {"err": "E_CORRUPT"})]
    transport, _, _, _ = _planned(tmp_path, reply, [body(APPEND), body(CHECKING)],
                                  [{"cases": _raw_cases()}, {"cases": _raw_cases(corrupt)}])
    modes = [mode for mode, _ in transport.seen]
    asked = transport.payloads[modes.index("TIGHTEN") + 1]
    assert "## DELTA" in user_text(asked) and asked["max_tokens"] == 8192
    assert asked["thinking"] == {"type": "enabled"}


# ---- one review after a rehearsal ------------------------------------------------------------------------------

class Wavering(Reviewer):
    """Reads two drafted cases wrongly the first time, and as the spec says when asked again."""

    WRONG = ((1, 2), (8, 2))

    def __init__(self):
        self.again = False
        super().__init__(self._read, planner=planner_replies())

    def _read(self, unit, value):
        if not self.again and (value["used"], value["amount"]) in self.WRONG:
            return {"kind": "ok", "expect": {"ok": {"allowed": False, "remaining": 1}}}
        return quota_truth(unit, value)

    def complete(self, payload):
        self.again = "## READ AGAIN\n" in user_text(payload)
        return super().complete(payload)


def test_new_and_disputed_cases_share_one_review_after_a_rehearsal(tmp_path, monkeypatch):
    values = [{"used": 3, "amount": 4, "limit": 9}, {"used": 2, "amount": 2, "limit": 7},
              {"used": 4, "amount": 5, "limit": 30}, {"used": 6, "amount": 1, "limit": 12}]
    new = [{"case_id": f"check_quota-r{n}", "unit": "check_quota", "kind": "ok", "input_jcs": canonical_jcs(value),
            "expect_jcs": canonical_jcs(quota_truth("check_quota", value)["expect"])}
           for n, value in enumerate(values, 1)]

    def rehearsed(design, provider, **how):
        answers = {c.case_id: c.expect_jcs for c in design.cases
                   if (json.loads(c.input_jcs)["used"], json.loads(c.input_jcs)["amount"]) in Wavering.WRONG}
        assert len(answers) == 2
        return Rehearsal(cases=new, answers=answers)

    monkeypatch.setattr(action_card_service, "rehearse", rehearsed)
    transport = Wavering()
    planner = service(tmp_path, transport)
    planner.rehearsal = True
    card = planner.draft("Check a quota.")
    again = [user_text(p) for p in transport.payloads if "## READ AGAIN\n" in user_text(p)]
    assert len(again) == 1, "one call for the new inputs and the disputes together"
    assert len(json.loads(re.search(r"^## READ AGAIN\n(.*)$", again[0], re.M).group(1))) == 6
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.checks
    notes = " ".join(card.checks["notes"])
    assert "found 4 input(s)" in notes and "Settled 2 disputed case(s)" in notes


STAGED_WITH_CLI = ("Implement a five-stage quota pipeline where each stage depends on the previous, plus a Python CLI "
                   "finalizer, so the planner must schedule a five-wave DAG.")


def _with_cli() -> dict:
    """The chained contract, plus the Python unit that reads the command line."""
    contract = _contract(True)
    contract["types"] = {**contract["types"], "Argv": {"argv": "[string]"}, "Line": {"text": "string"}}
    contract["units"].append({
        "name": "cli_finalize", "language": "python", "signature": "cli_finalize(Argv) -> Line ! E_USAGE",
        "spec": "Read argv. Fewer than two arguments -> E_USAGE; else text is the second.", "callees": []})
    return contract


def test_a_missing_part_goes_back_in_the_same_repair_as_the_structural_findings(tmp_path):
    flawed = _contract(False)
    flawed["units"][0]["postconditions"] = ["all(output.remaining >= 0 for i in range(0, 1))"]
    transport = Staged(flawed, _with_cli())
    said: list[str] = []
    planner = service(tmp_path, transport)
    planner.notify = lambda _session, text: said.append(text)
    planner.draft(STAGED_WITH_CLI)
    assert _modes(transport)[:3] == ["CONTRACT", "CONTRACT", "CASES"], _modes(transport)
    asked = user_text(transport.payloads[1]).split("## PROBLEMS TO FIX\n")[1]
    assert "range" in asked and "TOPOLOGY_MISMATCH" in asked and "no Python command line unit" in asked, asked
    assert sum("REQUESTED_PART_MISSING" in line for line in said) == 1, said


def test_a_missing_part_is_quoted_in_whole_words():
    design = _design(True)
    [(label, quote)] = [found for found in missing_parts(STAGED_WITH_CLI, design) if "Python" in found[0]
                        and "command" in found[0]]
    assert label == "a Python command line unit" and "Python CLI" in quote
    words = STAGED_WITH_CLI.split()
    assert all(word in words for word in quote.split()), quote
    assert quote in " ".join(words)


def test_a_contract_of_dependent_units_gets_the_larger_ceiling_on_its_first_try(tmp_path):
    for number, (request, ceiling) in enumerate(((FIVE_WAVES, PLANNER_PRO_RETRY_TOKENS),
                                                 ("Check one quota.", PLANNER_PRO_TOKENS))):
        transport = Staged(_contract(True))
        service(tmp_path / str(number), transport).draft(request)
        first = transport.payloads[0]
        assert first["max_tokens"] == ceiling and first["reasoning_effort"] == "low"


def test_a_reply_cut_off_at_the_larger_ceiling_is_still_asked_for_again(tmp_path):
    class Cut:
        def __init__(self):
            self.payloads = []

        def complete(self, payload):
            self.payloads.append(payload)
            if len(self.payloads) == 1:
                return Completion("", 100, 0, payload["max_tokens"], "length", payload["max_tokens"])
            return Completion('{"ok":1}', 100, 0, 5)

    transport = Cut()
    provider = Provider(BudgetGovernor(StateDB(tmp_path / "ledger.sqlite"), "s", "planner", 1.0), transport)
    assert provider.call_json("planner", "system", "MODE: CONTRACT", max_tokens=PLANNER_PRO_RETRY_TOKENS) == {"ok": 1}
    assert [p["max_tokens"] for p in transport.payloads] == [PLANNER_PRO_RETRY_TOKENS, PLANNER_PRO_RETRY_TOKENS + 8192]


def _fanned() -> dict:
    """Five stages that stand alone, all called by one sixth unit: two waves, not five."""
    contract = _contract(False)
    contract["units"][5] |= {"callees": list(STAGES[:5]),
                             "spec": " ".join([*(f"Call {c}." for c in STAGES[:5]), CORE["spec"]])}
    return contract


def test_fewer_waves_than_the_request_names_are_sent_back_once(tmp_path):
    design = design_from_reply(_fanned(), "GREENFIELD", "quota")
    assert wave_count(design, called_only=True) == 2 and not uncalled(design)
    assert "5-wave DAG, but these callees make 2" in topology_mismatch(design, FIVE_WAVES)
    assert not topology_mismatch(design, "Each stage depends on the one before it."), "no count is named"
    transport = Staged(_fanned(), _contract(True))
    planner = service(tmp_path, transport)
    card = planner.draft(FIVE_WAVES)
    assert _modes(transport)[:3] == ["CONTRACT", "CONTRACT", "CASES"], _modes(transport)
    assert "callees make 2" in user_text(transport.payloads[1])
    assert wave_count(planner.design(card.plan_session_id)) == 5
    assert not any("Kahn waves" in note for note in card.checks["notes"])
