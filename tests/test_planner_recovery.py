"""Getting a card out of the corner a removed case puts it in, repairs that only add, one cached contract prefix
across the planner's stages, and log lines that say what is true."""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time

import httpx
import pytest
from support import user_text

from polyfax_agent.control.deepseek_provider import FLASH
from polyfax_agent.planner.action_card_service import _clip, _findings_line
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.schemas.errors import CardError
from polyfax_agent.service.plan_service import PlanService
from tests.test_card_trust import Reviewer, err, ok, quota_truth
from tests.test_planner_airgap import planner_replies, raw_cases, service
from tests.test_planner_polish import (
    QUOTA,
    REPAIR,
    _free_port,
    asked,
    quota_cases_with_a_miscalculated_input,
    replies,
    section,
    verdict,
)


def two_rejections() -> list[dict]:
    """The quota pack with just two rejecting cases, both refused amounts: check_quota-5 (0) and check_quota-8 (-1)."""
    cases = raw_cases()
    for index in (3, 5, 6):
        cases[index] = {**cases[index], "kind": "ok"}
    return cases


def rejection(used: int, expect: dict | None = None) -> dict:
    return {"unit": "check_quota", "kind": "nok", "input": {"used": used, "amount": 0, "limit": 10},
            "expect": expect or {"err": "E_AMOUNT"}}


def drafting(tmp_path, *case_replies):
    script = {**planner_replies(), "CASES": [{"cases": two_rejections()}, *({"cases": r} for r in case_replies)]}
    transport = Reviewer(quota_truth, planner=script)
    planner = service(tmp_path, transport)
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    card = planner.draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.checks
    return planner, transport, card, said


def cases_of(planner, card) -> dict:
    return {c.case_id: c for c in planner.design(card.plan_session_id).cases}


# ---- removing a case the audit needs ----------------------------------------------------------------------------

def test_removing_a_needed_case_without_replacement_calls_no_model_and_offers_one(tmp_path):
    planner, transport, card, _ = drafting(tmp_path)
    calls = len(transport.payloads)
    after = planner.correct_case(card.plan_session_id, "check_quota-5", drop=True)
    assert after.card_state == "NEEDS_CLARIFICATION" and len(transport.payloads) == calls
    assert any("NO_REJECTION_SCENARIO" in f for f in after.autospec_audit["findings"])
    assert after.checks["replace"] == {"units": ["check_quota"]}


def test_removing_a_needed_case_with_replacement_draws_only_what_is_missing(tmp_path):
    planner, transport, card, said = drafting(tmp_path, [rejection(1)])
    before = cases_of(planner, card)
    calls = len(transport.payloads)
    after = planner.correct_case(card.plan_session_id, "check_quota-5", drop=True, replace_if_needed=True)

    assert after.card_state == "READY_FOR_APPROVAL" and not after.checks["flags"] and "replace" not in after.checks
    cases = cases_of(planner, card)
    assert sum(c.kind == "nok" for c in cases.values()) == 2 and sum(c.kind == "ok" for c in cases.values()) == 7
    assert {i: c for i, c in cases.items() if i in before} == {i: c for i, c in before.items() if i != "check_quota-5"}
    [new] = [i for i in cases if i not in before]
    assert new != "check_quota-5", "a removed case's id is not handed to another"

    drawn, read = transport.payloads[calls:]
    assert drawn["model"] == FLASH and "MODE: CASES\n" in user_text(drawn)
    sent = user_text(drawn)
    assert "## DELTA\n" in sent and "## UNITS\ncheck_quota\n" in sent
    assert section(user_text(read), "INPUTS") == [
        {"id": new, "unit": "check_quota", "input": {"used": 1, "amount": 0, "limit": 10}}], "only the new one, blind"
    assert any("Added replacement case" in line for line in said)
    planner.approve(card.plan_session_id, after.blueprint_digest, after.assumptions_digest,
                    [a["id"] for a in after.assumptions], 1.0)


@pytest.mark.parametrize(("offered", "why", "reason"), [
    (rejection(0), "it is the input the approver removed", "still missing 1 nok case(s)"),
    (rejection(1, err("E_NOPE")["expect"]), "the audit refuses it", "refused by the audit (E_NOPE is not declared"),
])
def test_a_replacement_that_is_not_verified_is_not_added(tmp_path, offered, why, reason):
    planner, _, card, said = drafting(tmp_path, [offered])
    after = planner.correct_case(card.plan_session_id, "check_quota-5", drop=True, replace_if_needed=True)
    assert after.card_state == "NEEDS_CLARIFICATION" and after.checks["replace"], why
    assert len(cases_of(planner, card)) == 8, why
    assert any("none was added" in line for line in said), why
    assert any(reason in line for line in said), (why, said)
    assert any(note.startswith("Draft replacement case: ") for note in after.checks["notes"]), "the card says why"


def test_a_replacement_the_blind_reading_disputes_is_put_to_the_approver(tmp_path):
    drafted = rejection(1, ok({"allowed": False, "remaining": 9})["expect"])
    planner, _, card, said = drafting(tmp_path, [drafted])
    after = planner.correct_case(card.plan_session_id, "check_quota-5", drop=True, replace_if_needed=True)
    [flag] = after.checks["flags"]
    assert after.card_state == "READY_FOR_APPROVAL" and flag["code"] == "DISPUTED_CASE"
    assert json.loads(flag["other_expect"]) == {"err": "E_AMOUNT"} and len(cases_of(planner, card)) == 9
    assert json.loads(cases_of(planner, card)[flag["case_id"]].expect_jcs) == drafted["expect"]
    assert any("blind review disagreed" in line for line in said)
    with pytest.raises(CardError, match=flag["id"]):
        planner.approve(card.plan_session_id, after.blueprint_digest, after.assumptions_digest,
                        [a["id"] for a in after.assumptions], 1.0)
    fixed = planner.correct_case(card.plan_session_id, flag["case_id"], expect={"err": "E_AMOUNT"})
    assert fixed.card_state == "READY_FOR_APPROVAL" and not fixed.checks["flags"]


def test_a_removal_the_audit_can_spare_makes_no_call(tmp_path):
    planner, transport, card, _ = drafting(tmp_path)
    calls = len(transport.payloads)
    after = planner.correct_case(card.plan_session_id, "check_quota-1", drop=True, replace_if_needed=True)
    assert after.card_state == "READY_FOR_APPROVAL" and len(transport.payloads) == calls
    with pytest.raises(CardError):
        planner.replace_cases(card.plan_session_id)


def test_a_disputed_case_says_whether_removing_it_breaks_coverage(tmp_path):
    cases = raw_cases()
    cases[4] = {**cases[4], "kind": "ok", **ok({"allowed": True, "remaining": 10})}  # amount 0, locked as granted
    cases[0] = quota_cases_with_a_miscalculated_input()[0]
    transport = Reviewer(quota_truth, planner=replies(cases, verdict(kind="GENUINE_SPEC_AMBIGUITY")))
    card = service(tmp_path, transport).draft(QUOTA)
    impact = {f["case_id"]: (f["drop_would_break_s4"], f["drop_gap"]) for f in card.checks["flags"]}
    assert impact == {"check_quota-1": (False, ""), "check_quota-5": (True, "BOUNDARY_GAP")}


# ---- repairs that only add --------------------------------------------------------------------------------------

@pytest.mark.parametrize("returns", ["only the new case", "every case again"])
def test_too_few_rejections_are_repaired_by_adding_not_redrawing(tmp_path, returns):
    short = [c for c in two_rejections() if c["input"] != {"used": 0, "amount": -1, "limit": 10}]
    missing = {"unit": "check_quota", "kind": "nok", "input": {"used": 0, "amount": -1, "limit": 10},
               "expect": {"err": "E_AMOUNT"}}
    second = [missing] if returns == "only the new case" else [*short, missing]
    transport = Reviewer(quota_truth, planner={**planner_replies(), "CASES": [{"cases": short}, {"cases": second}]})
    planner = service(tmp_path, transport)
    card = planner.draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit
    assert [(c.kind, json.loads(c.input_jcs)) for c in planner.design(card.plan_session_id).cases] \
        == [(c["kind"], c["input"]) for c in [*short, missing]]
    first, follow_up = asked(transport, "CASES")
    assert "## DELTA" not in first and "## DELTA\n" in follow_up and "## EXISTING CASES\n" in follow_up
    assert len(asked(transport, "CONTRACT")) == 1


def test_the_case_and_contract_instructions_bound_lists_and_sums():
    # Twelve, not fewer: a command line of eight coordinates is nine `argv` items.
    assert "A list of data in a case input holds at most\n12 elements written out" in PLANNER_PROTOCOL
    assert "An argument list is exactly as long as the command line it tests" in PLANNER_PROTOCOL
    assert "NEVER SEARCH BY TRIAL" in PLANNER_PROTOCOL
    assert "6 to 8 high-signal cases" in PLANNER_PROTOCOL
    assert "length * largest absolute value <= 9007199254740991" in PLANNER_PROTOCOL
    assert "keep it at most 5" in PLANNER_PROTOCOL, "a count limit with an error code must be testable"


# ---- one contract prefix for every stage ------------------------------------------------------------------------

def test_every_stage_on_a_contract_opens_with_the_same_bytes(tmp_path):
    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(), REPAIR))
    service(tmp_path, transport).draft(QUOTA)
    stages = [asked(transport, "CASES")[0], *asked(transport, "REVIEW")[:1], asked(transport, "RECONCILE")[0],
              asked(transport, "REVIEW")[1]]
    assert len(stages) == 4
    end = re.compile(r"\A(.*?^## DESIGN\n[^\n]*\n\n)MODE: ", re.M | re.S)
    prefixes = [end.match(text).group(1) for text in stages]
    assert len(set(prefixes)) == 1
    assert prefixes[0].startswith(f"## REQUEST\n{QUOTA}\n\n## DESIGN\n{{"), "nothing about the stage comes first"
    on_contract = [p for p in transport.payloads if "## DESIGN\n" in user_text(p)]
    assert {p["messages"][0]["content"] for p in on_contract} == {PLANNER_PROTOCOL}


# ---- what the log says ------------------------------------------------------------------------------------------

def test_a_card_with_open_checks_is_not_announced_as_ready(tmp_path):
    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(),
                                                      verdict(kind="GENUINE_SPEC_AMBIGUITY")))
    card = service(tmp_path, transport).draft(QUOTA)
    said = PlanService._announce(card)
    assert said["text"] == "Action card ready for review: NEEDS_DECISIONS (1 check(s) to decide)"
    assert said["decisions"] == 1 and "READY_FOR_APPROVAL" not in said["text"]
    clean = service(tmp_path / "clean", Reviewer(quota_truth, planner=planner_replies())).draft(QUOTA)
    assert PlanService._announce(clean)["text"] == "Action card ready: READY_FOR_APPROVAL"


def test_findings_are_never_cut_inside_a_word():
    payload = json.dumps({"transactions": [{"amount": 9007199254740991, "description": "x"}] * 6},
                         separators=(",", ":"))
    findings = [f"NO_OUTPUT_POSSIBLE: unit summarize_ledger: the preconditions allow the input {payload} and no output "
                "satisfies all of its postconditions. Exclude such inputs with a precondition, have the spec refuse "
                "them with a declared error and write each affected postcondition as implies(<accepted>, ...)."] * 8
    line = _findings_line(findings)
    assert len(line) < 800 and "Exclude such inputs" not in line and line.endswith("more)")
    assert line.startswith("NO_OUTPUT_POSSIBLE: unit summarize_ledger:") and "and no output satisfies" in line
    words = "declared error and write each affected postcondition " * 40
    clipped = _clip(words, 900)
    assert len(clipped) <= 900 and clipped.endswith(" ...") and clipped[:-4].split()[-1] in words.split()


# ---- in the browser ---------------------------------------------------------------------------------------------

def test_browser_replaces_a_removed_case_and_recovers_a_short_card(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    from polyfax_agent.service.studio import Studio
    from polyfax_agent.web.app import create_app

    disputed = two_rejections()  # amount 0 is locked as refused with a wrong result, so it is disputed
    disputed[4] = {**disputed[4], **ok({"allowed": True, "remaining": 10}), "kind": "nok"}
    negative = {**rejection(1), "input": {"used": 1, "amount": -2, "limit": 10}}
    script = {**planner_replies(), "RECONCILE": verdict(kind="GENUINE_SPEC_AMBIGUITY", case="check_quota-5"),
              "CASES": [{"cases": disputed}, {"cases": [rejection(1)]}, {"cases": [negative]}]}
    transport = Reviewer(quota_truth, planner=script)
    token, port = "recovery-test-token", _free_port()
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
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            problems: list[str] = []
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
            page.goto(f"{base}/?token={token}", wait_until="networkidle")
            page.fill("#prompt", QUOTA)
            page.click("#send")
            title = page.locator("#action-card .card-head .badge")
            pw.expect(title).to_have_text("NEEDS DECISIONS (1)", timeout=15000)
            pw.expect(page.locator("#log-box")).to_contain_text("NEEDS_DECISIONS (1 check(s) to decide)")
            assert "Action card ready: READY_FOR_APPROVAL" not in page.locator("#log-box").inner_text()

            page.get_by_role("button", name="Remove & replace").click()
            pw.expect(title).to_have_text("READY FOR APPROVAL", timeout=15000)
            assert page.locator("#approve-run").is_enabled()

            # A removal from the case list leaves the unit short: the card itself offers the way back.
            page.locator("#action-card details:has(.scenario)").first.evaluate("node => { node.open = true; }")
            row = page.locator("#action-card .scenario", has_text='"amount":-1')
            row.get_by_role("button", name="Remove").click()
            pw.expect(title).to_have_text("NEEDS CLARIFICATION", timeout=15000)
            page.locator("#draft-replacement").click()
            pw.expect(title).to_have_text("READY FOR APPROVAL", timeout=15000)
            assert not problems, problems
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()
