"""The planner's repair of miscalculated cases, its one pass before cases, its said retries, its cached toolchain
probe and the card's decision state."""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import threading
import time

import httpx
import pytest
from support import user_text

from polyfax_agent.consistency.autospec_gate import name_problems, with_plain_names
from polyfax_agent.control.deepseek_provider import FLASH, PRO, Completion, Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner.action_card_service import design_from_reply
from polyfax_agent.planner.card_checks import DISPUTED, MISSING
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.planner.request_parts import required_languages
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.toolchain import discovery
from tests.test_card_trust import Reviewer, err, ok, quota_truth
from tests.test_planner_airgap import CORE, TYPES, planner_replies, raw_cases, service

# ---- disputed cases ---------------------------------------------------------------------------------------------

QUOTA = "Check a quota."
# No postcondition, so a case with miscalculated values passes the audit and only a second reading can notice it.
UNBOUND = {**CORE, "postconditions": []}


def quota_cases_with_a_miscalculated_input() -> list[dict]:
    """Case 1 was meant to be a granted request; its amount is wrong, so it asks for more than the limit."""
    cases = raw_cases()
    cases[0] = {**cases[0], "input": {"used": 1, "amount": 20, "limit": 10}}
    return cases


def replies(cases: list[dict], reconcile: object = None) -> dict:
    script = {"CONTRACT": {"title": "quota", "types": TYPES, "units": [UNBOUND]}, "CASES": {"cases": cases}}
    if reconcile is not None:
        script["RECONCILE"] = reconcile
    return script


def verdict(value=None, expect=None, kind="MECHANICAL_CASE_ERROR", case="check_quota-1") -> dict:
    out = {"id": case, "verdict": kind}
    if value is not None:
        out |= {"input": value, "expect": expect}
    return {"verdicts": [out]}


GRANTED = ok({"allowed": True, "remaining": 7})["expect"]
REPAIR = verdict({"used": 1, "amount": 2, "limit": 10}, GRANTED)


def asked(transport, mode: str) -> list[str]:
    return [user_text(p) for p in transport.payloads if f"MODE: {mode}\n" in user_text(p)]


def section(text: str, name: str) -> object:
    return json.loads(re.search(rf"^## {name}\n(.*)$", text, re.M).group(1))


def disputes(card) -> list[dict]:
    return [f for f in card.checks["flags"] if f["code"] == DISPUTED]


def test_a_miscalculated_case_is_repaired_and_reread_blindly(tmp_path):
    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(), REPAIR))
    said: list[str] = []
    planner = service(tmp_path, transport)
    planner.notify = lambda _, text: said.append(text)
    card = planner.draft(QUOTA)

    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.checks
    cases = {c.case_id: c for c in planner.design(card.plan_session_id).cases}
    assert json.loads(cases["check_quota-1"].input_jcs) == {"used": 1, "amount": 2, "limit": 10}
    assert cases["check_quota-1"].kind == "ok"
    assert [json.loads(c.input_jcs) for i, c in cases.items() if i != "check_quota-1"] \
        == [c["input"] for c in raw_cases()[1:]], "agreed cases are left as they were"

    [reconciling] = [p for p in transport.payloads if "MODE: RECONCILE\n" in user_text(p)]
    assert (reconciling["model"], reconciling["thinking"], reconciling["reasoning_effort"]) \
        == (FLASH, {"type": "enabled"}, "low")
    [question] = section(asked(transport, "RECONCILE")[0], "DISPUTES")
    assert question["id"] == "check_quota-1" and question["second"] == {"ok": {"allowed": False, "remaining": 9}}
    first, again = asked(transport, "REVIEW")
    assert again.startswith(first), "the re-read repeats the first reading word for word, so it is cached"
    assert section(again, "READ AGAIN") == [{"id": "check_quota-1", "unit": "check_quota",
                                             "input": {"used": 1, "amount": 2, "limit": 10}}], "no expected value shown"
    assert any("re-verifying blindly" in line for line in said)
    notes = " ".join(card.checks["notes"])
    assert "check_quota-1" in notes and "9 of 9 locked case(s)" in notes


@pytest.mark.parametrize(("answer", "why"), [
    (verdict(kind="GENUINE_SPEC_AMBIGUITY"), "the reconciler says the contract does not settle it"),
    (verdict({"used": 1, "amount": 20, "limit": 10}, ok({"allowed": False, "remaining": 9})["expect"]),
     "taking the second answer would turn an intended grant into a refusal"),
    (verdict({"used": 1, "amount": 20, "limit": 10}, err("E_AMOUNT")["expect"]),
     "an ok case may not become an error case"),
    (verdict({"used": 1, "amount": 30, "limit": 10}, GRANTED), "the second reading still disagrees"),
    (verdict({"used": 8, "amount": 2, "limit": 10}, GRANTED), "it copies another case's input"),
    (verdict({"used": -1, "amount": 2, "limit": 10}, GRANTED), "it breaks a precondition"),
    (verdict({"used": 1, "amount": 2, "limit": 10}, GRANTED, case="check_quota-2"), "it names an agreed case"),
    ({"verdicts": "none"}, "the reply holds no verdict"),
])
def test_a_dispute_that_is_not_settled_stays_as_it_was(tmp_path, answer, why):
    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(), answer))
    planner = service(tmp_path, transport)
    card = planner.draft(QUOTA)
    [flag] = disputes(card)
    assert flag["case_id"] == "check_quota-1", why
    cases = {c.case_id: c for c in planner.design(card.plan_session_id).cases}
    assert json.loads(cases["check_quota-1"].input_jcs) == {"used": 1, "amount": 20, "limit": 10}, why
    assert json.loads(cases["check_quota-2"].input_jcs) == raw_cases()[1]["input"], why
    assert len(asked(transport, "RECONCILE")) == 1, "one round, whatever it achieves"


def test_cards_without_disputes_make_no_reconciliation_call(tmp_path):
    transport = Reviewer(quota_truth, planner=replies(raw_cases()))
    assert not disputes(service(tmp_path, transport).draft(QUOTA))
    assert not asked(transport, "RECONCILE")


def test_a_miscalculated_expected_number_can_be_corrected(tmp_path):
    cases = raw_cases()
    cases[0] = {**cases[0], "expect": {"ok": {"allowed": True, "remaining": 6}}}  # 10 - 3 is 7
    fixed = verdict({"used": 1, "amount": 2, "limit": 10}, GRANTED)
    card = service(tmp_path, Reviewer(quota_truth, planner=replies(cases, fixed))).draft(QUOTA)
    assert not disputes(card), card.checks
    assert json.loads(card.oracle_preview["check_quota"]["scenarios"][0]["expect"]) == GRANTED


# ---- one pass before cases --------------------------------------------------------------------------------------

def both_languages() -> list[dict]:
    first = {"title": "quota", "types": {**TYPES, "ParserInput": {"byte": "int", "match": "int"}}, "units": [CORE]}
    mirror = {**CORE, "name": "check_quota_cpp", "language": "cpp20",
              "signature": "check_quota_cpp(QIn) -> QOut ! E_AMOUNT"}
    return [first, {"title": "quota", "types": TYPES, "units": [CORE, mirror]}]


def test_reserved_names_and_a_missing_language_go_back_in_one_call(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "unavailable_languages", dict)
    transport = Reviewer(quota_truth, planner={
        "CONTRACT": both_languages(),
        "CASES": {"cases": raw_cases() + raw_cases("check_quota_cpp")}})
    card = service(tmp_path, transport).draft("Check a quota in Rust and C++20.")
    first, second = asked(transport, "CONTRACT")
    assert "of its own: rust, cpp20." in first
    problems = second.split("## PROBLEMS TO FIX\n")[1]
    assert "ParserInput.byte is reserved" in problems and "ParserInput.match is reserved" in problems
    assert f"{MISSING}: " in problems and "no C++ unit" in problems
    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], card.autospec_audit["findings"]


def test_the_contract_prompt_lists_the_reserved_names_and_the_required_languages():
    listed = PLANNER_PROTOCOL.split("RESERVED NAMES.")[1].split("== MODE:")[0]
    for word in ("byte", "type", "match", "in", "class", "default"):
        assert re.search(rf"(?<![\w]){word}(?![\w])", listed), word
    assert "<<RESERVED>>" not in PLANNER_PROTOCOL
    assert required_languages("Design a schema codec for a packet across Rust, Python, and C++20.") \
        == ["rust", "python", "cpp20"]
    assert required_languages("Count words. Go ahead and use Rust, not Python.") == ["rust"]
    assert required_languages("A Rust linter that reads Python source files.") == ["rust"]
    assert required_languages("A rate limiter, written in Go.") == ["go"]


def test_a_reserved_name_no_longer_hides_the_later_stages():
    design = design_from_reply({"types": {"In": {"byte": "int"}, "Out": {"n": "int"}}, "units": [
        {"name": "read", "language": "rust", "signature": "read(In) -> Out ! E_BAD", "spec": "n is byte.",
         "preconditions": ["input.byte > 5", "input.byte < 3"], "postconditions": []}]}, "GREENFIELD", "t")
    assert [line.split(": ")[1].split(";")[0] for line in name_problems(design)] \
        == ["field name In.byte is reserved or malformed"]
    readable, drafted_as = with_plain_names(design)
    assert readable.units[0].preconditions == ("input.byte_renamed > 5", "input.byte_renamed < 3")
    assert drafted_as == {"byte_renamed": "byte"}


def test_common_spellings_are_read_without_a_redraft():
    design = design_from_reply({
        "types": TYPES, "units": [{**CORE, "language": "C++"}],
        "assumptions": [{"category": "TESTING", "statement": "s"}],
        "wire_contracts": [{"contract_id": "w", "producer_lang": "py", "consumer_lang": "Rust",
                            "source": "THE_USER_SAID"}]}, "GREENFIELD", "t")
    assert design.units[0].language == "cpp20"
    assert design.assumptions[0].category == "ENV_CONTRACT"
    wire = design.wire_contracts[0]
    assert (wire.producer_lang, wire.consumer_lang) == ("python", "rust")
    assert wire.source == "PLANNER_INFERRED_APPROVED", "an unknown provenance is never read as the user's"


def test_a_case_past_the_wire_range_is_left_out_not_the_whole_plan(tmp_path):
    unwritable = {"unit": "check_quota", "kind": "ok", "input": {"used": 0, "amount": 9007199254740992, "limit": 10},
                  "expect": GRANTED}
    transport = Reviewer(quota_truth, planner=replies([*raw_cases(), unwritable]))
    card = service(tmp_path, transport).draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert card.oracle_preview["check_quota"]["ok"] + card.oracle_preview["check_quota"]["nok"] == 9
    assert any("Left out 1 drafted case(s)" in note for note in card.checks["notes"]), card.checks["notes"]


def test_a_contract_holding_an_unwritable_number_is_a_retry_not_a_crash():
    contract = {"types": TYPES, "units": [{**CORE, "emitter_kind": "NUMERICAL_MATH_KERNEL",
                                           "emitter_spec": {"const": 9007199254740992}}]}
    with pytest.raises(PreflightError, match="does not fit the schema"):
        design_from_reply(contract, "GREENFIELD", "t")


def test_an_enum_declared_as_a_type_is_written_onto_its_fields():
    design = design_from_reply({"types": {"Status": "enum:OK|WARN", "Kind": ["A", "B"],
                                          "In": {"status": "Status?", "kinds": "[Kind]", "tag": "enum:Status|Kind"}},
                                "units": []}, "GREENFIELD", "t")
    assert design.types == {"In": {"status": "enum:OK|WARN?", "kinds": "[enum:A|B]", "tag": "enum:Status|Kind"}}


def test_an_error_no_input_can_cause_goes_back_to_the_contract(tmp_path):
    types = {**TYPES, "QIn": {**TYPES["QIn"]}}
    unreachable = {**UNBOUND, "signature": "check_quota(QIn) -> QOut ! E_AMOUNT|E_STATUS"}
    transport = Reviewer(quota_truth, planner={
        "CONTRACT": [{"title": "quota", "types": types, "units": [unreachable]},
                     {"title": "quota", "types": types, "units": [UNBOUND]}],
        "CASES": {"cases": raw_cases()}})
    card = service(tmp_path, transport).draft(QUOTA)
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    first, second = asked(transport, "CONTRACT")
    assert "none that returns E_STATUS" in second.split("## PROBLEMS TO FIX\n")[1]
    assert len(asked(transport, "CASES")) >= 2, "the cases are asked for again before the contract is blamed"
    assert any("no longer declares E_STATUS" in a["statement"] for a in card.assumptions)


# ---- every repeated call is said --------------------------------------------------------------------------------

class Script:
    def __init__(self, *texts):
        self.texts, self.payloads = list(texts), []

    def complete(self, payload):
        self.payloads.append(payload)
        return Completion(self.texts.pop(0), 100, 0, 50)


def provider(tmp_path, transport) -> tuple[Provider, list[tuple[str, str]]]:
    made = Provider(BudgetGovernor(StateDB(tmp_path / "db.sqlite"), "s", "planner", 1.0), transport)
    said: list[tuple[str, str]] = []
    made.on_retry = lambda label, reason: said.append((label, reason))
    return made, said


BROKEN = '{"title": "a", "units": [1 2]}'


def test_broken_syntax_is_mended_by_the_fast_model_not_drafted_again(tmp_path):
    transport = Script(BROKEN, '{"title": "a", "units": [1, 2]}')
    made, said = provider(tmp_path, transport)
    assert made.call_json("planner", "system", "MODE: CONTRACT", label="plan:contract") == {"title": "a",
                                                                                           "units": [1, 2]}
    first, mend = transport.payloads
    assert first["model"] == PRO and first["reasoning_effort"] == "low"
    assert mend["model"] == FLASH and mend["thinking"] == {"type": "disabled"}
    assert BROKEN in user_text(mend)
    assert [label for label, _ in said] == ["plan:contract"] and "not valid JSON" in said[0][1]


def test_a_mend_that_invents_content_is_refused_and_both_retries_are_said(tmp_path):
    transport = Script(BROKEN, '{"inputs": []}', '{"title": "b"}')
    made, said = provider(tmp_path, transport)
    assert made.call_json("planner", "system", "MODE: CONTRACT", label="plan:contract") == {"title": "b"}
    assert [p["model"] for p in transport.payloads] == [PRO, FLASH, PRO]
    assert transport.payloads[2]["reasoning_effort"] == "low"
    assert len(said) == 2 and "asking again" in said[1][1]


def test_a_retry_inside_the_transport_is_said(tmp_path):
    class Flaky:
        supports_progress = True

        def complete(self, payload, cancel_event=None, progress=None, counters=None):
            counters["retry"] = "DeepSeek attempt 1 of 3 failed (ReadTimeout); trying again"
            return Completion('{"a": 1}', 10, 0, 5)

    made, said = provider(tmp_path, Flaky())
    assert made.call_json("planner_cases", "s", "u", label="plan:cases") == {"a": 1}
    assert said == [("plan:cases", "DeepSeek attempt 1 of 3 failed (ReadTimeout); trying again")]


def test_a_reply_the_schema_refuses_is_mended_and_said(tmp_path):
    good = planner_replies()["CONTRACT"]
    bad = {**good, "units": [{**CORE, "security_boundary": "perhaps"}]}
    transport = Reviewer(quota_truth, planner={"CONTRACT": bad, "REPAIR": good, "CASES": {"cases": raw_cases()}})
    said: list[str] = []
    planner = service(tmp_path, transport)
    planner.notify = lambda _, text: said.append(text)
    assert planner.draft(QUOTA).card_state == "READY_FOR_APPROVAL"
    assert len(asked(transport, "CONTRACT")) == 1 and len(asked(transport, "REPAIR")) == 1
    assert any(line.startswith("plan:contract schema retry:") and "security_boundary" in line for line in said)


def test_a_reply_that_cannot_be_mended_is_redrafted_with_it_in_hand(tmp_path):
    good = planner_replies()["CONTRACT"]
    bad = {**good, "units": [{**CORE, "security_boundary": "perhaps"}]}
    transport = Reviewer(quota_truth, planner={"CONTRACT": [bad, good], "CASES": {"cases": raw_cases()}})
    said: list[str] = []
    planner = service(tmp_path, transport)
    planner.notify = lambda _, text: said.append(text)
    assert planner.draft(QUOTA).card_state == "READY_FOR_APPROVAL"
    second = asked(transport, "CONTRACT")[1]
    assert '"security_boundary": "perhaps"' in second.split("## PREVIOUS DRAFT\n")[1]
    assert "Drafting the contract again with that problem named." in said


# ---- the toolchain probe ----------------------------------------------------------------------------------------

def test_the_planner_does_not_wait_on_tools_it_does_not_need(tmp_path, monkeypatch):
    slow = tmp_path / "bin" / "stryker"
    slow.parent.mkdir()
    slow.write_text("#!/bin/sh\nsleep 4\n", encoding="utf-8")
    slow.chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow.parent}{os.pathsep}{os.environ['PATH']}")
    discovery.refresh()
    try:
        assert not discovery.languages_known()
        started = time.monotonic()
        first = discovery.unavailable_languages()
        assert time.monotonic() - started < 3.0, "an unneeded tool was waited on"
        assert discovery.languages_known()

        def refuse(*args, **kwargs):
            raise AssertionError("a cached answer ran a program")

        monkeypatch.setattr(subprocess, "run", refuse)
        started = time.monotonic()
        assert discovery.unavailable_languages() == first
        assert time.monotonic() - started < 0.05
    finally:
        discovery.refresh()


def test_the_inventory_is_cached_until_refreshed():
    discovery.refresh()
    before = discovery.inventory()
    started = time.monotonic()
    assert discovery.inventory() == before
    assert time.monotonic() - started < 0.05
    discovery.refresh()
    assert not discovery.languages_known()


# ---- the card and the deck --------------------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_browser_shows_decisions_before_ready_and_labels_the_builder_spend(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    from polyfax_agent.service.studio import Studio
    from polyfax_agent.web.app import create_app

    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(),
                                                      verdict(kind="GENUINE_SPEC_AMBIGUITY")))
    token, port = "polish-test-token", _free_port()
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
            page.goto(f"{base}/?token={token}", wait_until="networkidle")
            assert page.locator("#hud-spend").locator("xpath=..").inner_text().startswith("Build $0.0000 / ")
            page.fill("#prompt", QUOTA)
            page.click("#send")
            title = page.locator("#action-card .card-head .badge")
            title.wait_for(timeout=15000)
            pw.expect(title).to_have_text("NEEDS DECISIONS (1)")
            assert "warn" in title.get_attribute("class")
            assert page.locator("#approve-run").is_disabled()
            heading = page.locator("#action-card details.checks > summary")
            pw.expect(heading).to_have_text("Checks to decide (1)")
            page.get_by_label("Accept as it is").check()
            pw.expect(title).to_have_text("READY FOR APPROVAL")
            pw.expect(heading).to_have_text("Checks: all 1 accepted")  # nothing left "to decide" beside a ready badge
            assert "ok" in title.get_attribute("class")
            assert page.locator("#approve-run").is_enabled()
            page.get_by_label("Accept as it is").uncheck()
            pw.expect(title).to_have_text("NEEDS DECISIONS (1)")
            assert not problems, problems
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()


# ---- a locked error whose input does not cause it ---------------------------------------------------------------

PARSE = {"name": "parse", "language": "python", "signature": "parse(Src) -> Parsed ! E_EMPTY|E_MISSING_SEMICOLON",
         "spec": "Split text at whitespace into statements; none -> E_EMPTY. Every statement but the last must end "
                 "with ';' else E_MISSING_SEMICOLON. The last may omit it. count is the number of statements."}


def _parse_truth(_unit, value):
    statements = value["text"].split()
    if not statements:
        return err("E_EMPTY")
    if not all(s.endswith(";") for s in statements[:-1]):
        return err("E_MISSING_SEMICOLON")
    return ok({"count": len(statements)})


def _parse_replies(reconcile) -> dict:
    rows = [("ok", "a=1;", {"ok": {"count": 1}}), ("ok", "a=1; b=2", {"ok": {"count": 2}}),
            ("nok", "x=1", {"err": "E_MISSING_SEMICOLON"}), ("nok", " ", {"err": "E_EMPTY"}),
            ("nok", "a=1 b=2;", {"err": "E_MISSING_SEMICOLON"})]
    return {"CONTRACT": {"title": "parse", "types": {"Src": {"text": "string"}, "Parsed": {"count": "int"}},
                         "units": [PARSE]},
            "CASES": {"cases": [{"unit": "parse", "kind": kind, "input": {"text": text}, "expect": expect}
                                for kind, text, expect in rows]},
            "RECONCILE": reconcile}


def test_a_locked_error_the_input_does_not_cause_gets_an_input_that_does(tmp_path):
    repair = verdict({"text": "x=1 y=2"}, {"err": "E_MISSING_SEMICOLON"}, case="parse-3")
    transport = Reviewer(_parse_truth, planner=_parse_replies(repair))
    planner = service(tmp_path, transport)
    card = planner.draft("Parse statements.")

    [question] = section(asked(transport, "RECONCILE")[0], "DISPUTES")
    assert question["replace_input"] is True and question["second"] == {"ok": {"count": 1}}
    assert {"text": "a=1 b=2;"} in question["taken"] and {"text": "x=1"} not in question["taken"]
    _, again = asked(transport, "REVIEW")
    [reread] = section(again, "READ AGAIN")
    assert (reread["id"], reread["input"]) == ("parse-3", {"text": "x=1 y=2"}) and "expect" not in reread
    held = {c.case_id: c for c in planner.design(card.plan_session_id).cases}["parse-3"]
    assert (held.kind, json.loads(held.input_jcs), json.loads(held.expect_jcs)) \
        == ("nok", {"text": "x=1 y=2"}, {"err": "E_MISSING_SEMICOLON"})
    assert card.card_state == "READY_FOR_APPROVAL" and not disputes(card), card.checks


def test_a_disputed_result_is_not_offered_a_new_input(tmp_path):
    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(), REPAIR))
    service(tmp_path, transport).draft(QUOTA)
    [question] = section(asked(transport, "RECONCILE")[0], "DISPUTES")
    assert "replace_input" not in question and "taken" not in question
