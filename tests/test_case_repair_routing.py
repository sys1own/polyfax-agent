"""A case at fault is the case writer's to work out again, not a reason to redraw the contract; a coverage gap says
which values are used and how many cases close it; and a drafted replacement is reconciled or named, never dropped
without a word. No network."""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time

import httpx
import pytest
from support import ScriptedTransport, user_text
from test_card_trust import Reviewer, quota_truth
from test_planner_airgap import CORE, TYPES, raw_cases, service
from test_planner_polish import _free_port, asked, section

from polyfax_agent.consistency import boundaries
from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.control.deepseek_provider import FLASH, Completion
from polyfax_agent.planner.action_card_service import assumption_ids, design_from_reply
from polyfax_agent.schemas.design import OracleCase

NAMES = ("unit_a", "unit_b", "unit_c")
EDGE = {"used": 8, "amount": 2, "limit": 10}  # the one case where used + amount equals the limit


def contract(names=NAMES):
    return {"title": "quota", "types": TYPES, "open_questions": [], "assumptions": [],
            "units": [{**CORE, "name": n, "signature": CORE["signature"].replace("check_quota", n)} for n in names]}


def short_pack(name):
    """Every case the rubric asks for except the edge."""
    return [c for c in raw_cases(name) if c["input"] != EDGE]


def edge(name, wrong=False):
    expect = {"ok": {"allowed": False, "remaining": 0}} if wrong else {"ok": {"allowed": True, "remaining": 0}}
    return {"unit": name, "kind": "ok", "input": EDGE, "expect": expect}


def overdrawn(name, used, amount, *, right):
    """A request past the limit. Drafted wrong, it says allowed, which the postcondition forbids."""
    expect = {"allowed": False, "remaining": 10 - used} if right else {"allowed": True, "remaining": 0}
    return {"unit": name, "kind": "nok" if right else "ok", "input": {"used": used, "amount": amount, "limit": 10},
            "expect": {"ok": expect}}


class Drafter(Reviewer):
    """A scripted planner whose case writer and reconciler answer from the sections of what they are asked."""

    def __init__(self, cases, *, units=NAMES, answer=quota_truth, reconcile=None):
        super().__init__(answer, planner={"CONTRACT": contract(units)})
        self.cases, self.reconcile = cases, reconcile

    def complete(self, payload):
        user = user_text(payload)
        mode = re.search(r"^MODE: (\w+)", user, re.M).group(1)
        if mode == "CASES":
            units = re.search(r"^## UNITS\n(.*)$", user, re.M).group(1).split(", ")
            reply = self.cases(units, user)
        elif mode == "RECONCILE" and self.reconcile:
            reply = {"verdicts": [v for d in section(user, "DISPUTES") if (v := self.reconcile(d))]}
        else:
            return super().complete(payload)
        self.payloads.append(payload)
        self.seen.append((mode, "planner"))
        text = json.dumps(reply)
        return Completion(text, 900, 0, len(text) // 3)


def planner_for(tmp_path, transport):
    planner = service(tmp_path, transport)
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    return planner, said


def calls(transport, mode):
    return [p for p in transport.payloads if f"MODE: {mode}\n" in user_text(p)]


def by_id(planner, card):
    return {c.case_id: c for c in planner.design(card.plan_session_id).cases}


# ---- 1: a case at fault never redraws the contract -------------------------------------------------------------

def test_case_only_contradictions_are_recomputed_and_the_contract_is_not_redrawn(tmp_path):
    def cases(units, user):
        if "## FAILING CASES\n" in user:
            failing = section(user, "FAILING CASES")
            fixed = [overdrawn("unit_a", f["input"]["used"], f["input"]["amount"], right=True) for f in failing]
            return {"cases": [*fixed, edge("unit_a")]}
        if "## DELTA\n" not in user:  # round 1: unit_a and unit_b miss the edge, unit_c is complete
            return {"cases": [c for n in units for c in (raw_cases(n) if n == "unit_c" else short_pack(n))]}
        if units == ["unit_a"]:  # round 2: two cases with wrong arithmetic
            return {"cases": [overdrawn("unit_a", 9, 3, right=False), overdrawn("unit_a", 7, 5, right=False)]}
        asked_b = sum("## UNITS\nunit_b\n" in text for text in asked(transport, "CASES"))
        return {"cases": [] if asked_b == 0 else [edge("unit_b")]}  # round 2 leaves unit_b's gap open

    transport = Drafter(cases)
    planner, said = planner_for(tmp_path, transport)
    card = planner.draft("Check three quotas.")

    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], (card.autospec_audit, said)
    assert len(calls(transport, "CONTRACT")) == 1
    second = next(line for line in said if line.startswith("Audit round 2 of 3"))
    assert second.count("VACUOUS_ORACLE: unit_a/") == 2 and "BOUNDARY_GAP: unit unit_b" in second

    [repair] = [p for p in calls(transport, "CASES") if "## FAILING CASES\n" in user_text(p)]
    assert repair["model"] == FLASH and repair["thinking"] == {"type": "enabled"} and repair["max_tokens"] == 8192
    failing = section(user_text(repair), "FAILING CASES")
    assert [f["input"]["used"] for f in failing] == [9, 7]
    assert all(f["bad_expect"]["ok"]["allowed"] and "contradicts postcondition" in f["violates"][0] for f in failing)
    assert "## UNITS\nunit_a\n" in user_text(repair)

    held = by_id(planner, card)
    fixed = {f["case_id"]: held[f["case_id"]] for f in failing}
    assert [json.loads(c.expect_jcs)["ok"]["allowed"] for c in fixed.values()] == [False, False], "fixed in place"
    for name in NAMES:  # every case that was sound is as it was drafted
        kept = [json.loads(c.input_jcs) for c in held.values() if c.unit == name]
        assert all(c["input"] in kept for c in (raw_cases(name) if name == "unit_c" else short_pack(name)))
    assert sum(c.unit == "unit_c" for c in held.values()) == len(raw_cases("unit_c"))
    assert not any("## UNITS\nunit_c" in user_text(p) for p in calls(transport, "CASES")[2:])


def test_a_contradiction_that_survives_recomputing_goes_to_the_contract(tmp_path):
    def cases(units, user):
        if "## FAILING CASES\n" in user:
            return {"cases": []}
        wrong = overdrawn(units[0], 9, 3, right=False)
        return {"cases": [*raw_cases(units[0]), *([] if wrong_drafted else [wrong_drafted.append(1) or wrong])]}

    wrong_drafted: list[int] = []
    transport = Drafter(cases, units=("unit_a",))
    planner, _ = planner_for(tmp_path, transport)
    card = planner.draft("Check one quota.")
    assert len(calls(transport, "CONTRACT")) == 2
    modes = [mode for mode, _ in transport.seen if mode in ("CONTRACT", "CASES")]
    assert modes[:3] == ["CONTRACT", "CASES", "CASES"] and "CONTRACT" in modes[3:], "recomputed first, then redrawn"
    assert card.card_state in ("READY_FOR_APPROVAL", "NEEDS_CLARIFICATION")


# ---- 2: a gap says what is used and how many cases close it ----------------------------------------------------

def segment_design():
    types = {"SegIn": {"seg1_x1": "int", "seg1_y1": "int"}, "SegOut": {"total": "int"}}
    unit = {"name": "measure", "language": "rust", "signature": "measure(SegIn) -> SegOut ! E_A|E_B",
            "spec": "total is seg1_x1 plus seg1_y1.", "preconditions": [], "postconditions": []}
    drawn = design_from_reply({"units": [unit], "types": types}, "GREENFIELD", "measure")
    values = [(0, 0), (10, 0)]
    return drawn.model_copy(update={"cases": tuple(
        OracleCase(case_id=f"measure-{n}", unit="measure", kind="ok",
                   input_jcs=json.dumps({"seg1_x1": x, "seg1_y1": y}), expect_jcs=json.dumps({"ok": {"total": x + y}}))
        for n, (x, y) in enumerate(values, 1))})


def test_a_coverage_gap_reports_the_used_values_and_the_fewest_new_cases():
    [gap] = [f for f in audit(segment_design()).findings if f.code == "BOUNDARY_GAP"]
    assert gap.details["used_values"] == {"seg1_x1": [0, 10], "seg1_y1": [0]}
    assert gap.details["min_new_cases"] >= 2
    assert "seg1_y1 (it has 1: [0])" in gap.message and "seg1_x1 (it has 2: [0,10])" in gap.message
    assert gap.details["unit"] == "measure"


def test_the_fewest_cases_counts_refusals_that_no_one_case_can_share():
    design = segment_design()
    cases = [{"input": {"seg1_x1": v, "seg1_y1": v}, "expect": {"ok": {"total": 2 * v}}} for v in (0, 1, 2)]
    needs = boundaries.coverage_needs(design.units[0], design.types, "SegIn", "SegOut", ("E_A", "E_B", "E_C"), cases)
    assert needs["used_values"] == {} and needs["min_new_cases"] == 3
    assert boundaries.coverage_needs(design.units[0], design.types, "SegIn", "SegOut", (), cases) == {}


def test_a_delta_call_is_told_the_used_values_and_thinks(tmp_path):
    def cases(units, user):
        if "## DELTA\n" in user:
            return {"cases": [edge(units[0])]}
        return {"cases": short_pack(units[0])}

    transport = Drafter(cases, units=("unit_a",))
    planner, _ = planner_for(tmp_path, transport)
    planner.draft("Check one quota.")
    delta = next(p for p in calls(transport, "CASES") if "## DELTA\n" in user_text(p))
    assert "unit unit_a: write at least 1 new case(s)" in user_text(delta)
    assert delta["thinking"] == {"type": "enabled"} and delta["max_tokens"] == 8192, "thought shares the ceiling"


# ---- 3: a drafted replacement is reconciled, kept in part, or named ---------------------------------------------

def stranded(tmp_path, units, later, *, reconcile=None):
    """A card left short: every draft misses the edge of each of `units`, so only the button is left. `later` is the
    case writer once the button is pressed."""
    state = {"pressed": False}

    def cases(names, user):
        if state["pressed"]:
            return later(names[0], user)
        return {"cases": [] if "## DELTA\n" in user else [c for n in names for c in short_pack(n)]}

    transport = Drafter(cases, units=units, reconcile=reconcile)
    planner, said = planner_for(tmp_path, transport)
    card = planner.draft("Check the quotas.")
    assert card.card_state == "NEEDS_CLARIFICATION" and card.checks["replace"] == {"units": list(units)}, said
    state["pressed"] = True
    said.clear()
    return planner, transport, card, said


def agrees_with_the_reading(dispute):
    return {"id": dispute["id"], "verdict": "MECHANICAL_CASE_ERROR", "input": dispute["input"],
            "expect": dispute["second"]}


def test_wrong_arithmetic_is_reconciled_with_the_blind_reading_and_accepted(tmp_path):
    planner, transport, card, said = stranded(
        tmp_path, ("unit_a", "unit_b"), lambda name, _: {"cases": [edge(name, wrong=True)]},
        reconcile=agrees_with_the_reading)
    after = planner.replace_cases(card.plan_session_id)

    assert after.card_state == "READY_FOR_APPROVAL" and not after.checks["flags"], (after.autospec_audit, said)
    assert not any("BOUNDARY_GAP" in f for f in after.autospec_audit["findings"])
    for held in by_id(planner, card).values():
        if json.loads(held.input_jcs) == EDGE:
            assert json.loads(held.expect_jcs) == {"ok": {"allowed": True, "remaining": 0}}
    [reconcile] = calls(transport, "RECONCILE")
    assert reconcile["thinking"] == {"type": "enabled"}
    assert any("the reconciliation and the blind reading agree" in line for line in said)
    assert not any("none was added" in line for line in said)
    # The draft was refused, so no case had been read a second time; approval now rests on a reading of all of them.
    total = len(by_id(planner, card))
    assert f"{total} of {total} locked case(s)" in " ".join(after.checks["notes"])
    planner.approve(card.plan_session_id, after.blueprint_digest, after.assumptions_digest,
                    assumption_ids(planner.design(card.plan_session_id)), 1.0)


def test_one_unit_closing_is_kept_and_the_other_is_named(tmp_path):
    def later(name, _):
        if name == "unit_a":
            return {"cases": [edge(name)]}
        return {"cases": [short_pack(name)[0],  # held already
                          {"unit": name, "kind": "ok", "input": {"used": "8", "amount": 2, "limit": 10},
                           "expect": edge(name)["expect"]},  # not the input type
                          overdrawn(name, 9, 3, right=False)]}  # wrong, and nothing to reconcile it with

    planner, _, card, said = stranded(tmp_path, ("unit_a", "unit_b"), later)
    after = planner.replace_cases(card.plan_session_id)

    assert after.card_state == "NEEDS_CLARIFICATION" and after.checks["replace"] == {"units": ["unit_b"]}
    assert any(c.unit == "unit_a" and json.loads(c.input_jcs) == EDGE for c in by_id(planner, card).values())
    log = "\n".join(said)
    assert re.search(r"Rejected drafted case\(s\) of unit_b: duplicate input \(repeats unit_b-\d+\)", log)
    assert re.search(r"Rejected drafted case unit_b-\d+ of unit_b: schema invalid", log)
    assert re.search(r"Rejected drafted case unit_b-\d+ of unit_b: S4 postcondition mismatch", log)
    assert re.search(r"unit_b: still missing a case with used \+ amount == limit", log)
    notes = " ".join(after.checks["notes"])
    assert "Draft replacement case: Rejected drafted case" in notes, "the card says why too"


def test_a_disagreement_that_stays_open_is_a_case_to_decide_not_a_dead_end(tmp_path):
    planner, _, card, said = stranded(
        tmp_path, ("unit_a",), lambda name, _: {"cases": [{**edge(name, wrong=True), "kind": "nok"}]},
        reconcile=lambda d: {"id": d["id"], "verdict": "GENUINE_SPEC_AMBIGUITY"})
    after = planner.replace_cases(card.plan_session_id)
    [flag] = after.checks["flags"]
    assert flag["code"] == "DISPUTED_CASE" and after.card_state == "READY_FOR_APPROVAL", said
    assert json.loads(flag["other_expect"]) == {"ok": {"allowed": True, "remaining": 0}}
    used = planner.correct_case(card.plan_session_id, flag["case_id"], expect=json.loads(flag["other_expect"]))
    assert used.card_state == "READY_FOR_APPROVAL" and not used.checks["flags"]


# ---- in the browser --------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("units", "said"), [(("unit_a",), "unit_a has too few locked cases"),
                                             (("unit_a", "unit_b"), "unit_a, unit_b have too few locked cases")])
def test_the_card_notice_agrees_in_number(tmp_path, units, said):
    pw = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    from polyfax_agent.service.studio import Studio
    from polyfax_agent.web.app import create_app

    def cases(names, user):
        return {"cases": [] if "## DELTA\n" in user else [c for n in names for c in short_pack(n)]}

    transport: ScriptedTransport = Drafter(cases, units=units)
    token, port = "plural-test-token", _free_port()
    studio = Studio(tmp_path / "projects", transport=transport)
    server = uvicorn.Server(uvicorn.Config(create_app(studio, token=token), host="127.0.0.1", port=port,
                                           log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                if httpx.get(f"{base}/?token={token}", follow_redirects=False, timeout=1.0).status_code in (200, 303):
                    break
            time.sleep(0.05)
        with pw.sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as exc:
                pytest.skip(f"Chromium unavailable: {exc}")
            page = browser.new_page()
            page.goto(f"{base}/?token={token}", wait_until="networkidle")
            page.fill("#prompt", "Check the quotas.")
            page.click("#send")
            pw.expect(page.locator("#action-card")).to_contain_text(said, timeout=20000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()
