"""Repair loops never resend a prompt or grind on a refuted body, the architect can hand a contradiction back to
the planner, the log keeps what was expected and observed, and a dispatched card shows what was decided."""

from __future__ import annotations

import contextlib
import json
import threading
import time

import httpx
import pytest

from polyfax_agent.overlay.wave_harness import case_line, compact
from polyfax_agent.planner.action_card_service import assumption_ids
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.service.run_manager import describe
from tests.support import (
    QUOTA_PYTHON,
    QUOTA_TYPES,
    ScriptedTransport,
    body,
    case,
    quota_cases,
    quota_design,
    quota_unit,
    run_build,
)
from tests.test_card_trust import Reviewer, quota_truth
from tests.test_planner_airgap import service
from tests.test_planner_polish import QUOTA, _free_port, quota_cases_with_a_miscalculated_input, replies, verdict

ALWAYS = "return QOut(allowed=True, remaining=input.limit - input.used - input.amount)"
ALWAYS_AGAIN = "rest = input.limit - input.used\nrest = rest - input.amount\nreturn QOut(allowed=True, remaining=rest)"
# Passes the case that contradicts the contract by refusing amounts it grants, and so fails case 1.
OTHER_SIDE = 'if input.amount >= 2:\n    raise PolyError("E_AMOUNT")\n' + QUOTA_PYTHON
CLAIM = {"decision": "ESCALATE_CONTRADICTION", "case_ids": ["check_quota-1", "check_quota-10"],
         "why": "an amount of 3 cannot be refused while only amounts of zero or less are"}


def contradictory_cases(name="check_quota"):
    """Case 10 expects a refusal the contract rules out: only an amount of zero or less is refused."""
    return (*quota_cases(name), case(name, 10, "nok", {"used": 1, "amount": 3, "limit": 10}, {"err": "E_AMOUNT"}))


def contradictory() -> BuildSpec:
    return BuildSpec(title="quota", types=QUOTA_TYPES, units=(quota_unit(language="python"),),
                     cases=contradictory_cases())


def prompts(transport, mode="COMPILE") -> list[tuple[str, str]]:
    found = [tuple(m["content"] for m in p["messages"]) for p in transport.payloads]
    return [p for p in found if f"MODE: {mode}\n" in p[1]]


def kinds(result, kind) -> list[dict]:
    return [e for e in result.events if e["type"] == kind]


def modes(result) -> list[str]:
    return [e["mode"] for e in kinds(result, "mode")]


def never_twice_running(sent) -> bool:
    return all(a != b for a, b in zip(sent, sent[1:], strict=False))


def test_a_repeated_body_stops_local_repair_after_two_rejections(tmp_path):
    transport = ScriptedTransport(compile={"check_quota": body(ALWAYS)})
    result = run_build(tmp_path, quota_design("python"), transport)
    assert [e["repeat"] for e in kinds(result, "rung0_block")] == [1, 2]
    assert len(prompts(transport)) == 3 and never_twice_running(prompts(transport))
    assert "REJECTED UNRUN" in prompts(transport)[2][1] and "ARCHITECT GUIDANCE" in prompts(transport)[2][1]
    assert (result.exit_code, result.verdict) == (4, "STALLED_CIRCUIT_BREAKER"), result.message
    assert "DUAL_AUDIT_AND_INFEASIBILITY" not in modes(result) and modes(result)[-1] == "TERMINATE"


def test_a_repeated_body_stops_an_architecture_pivot_after_two_rejections(tmp_path):
    transport = ScriptedTransport(compile={"check_quota": [body(ALWAYS), body(ALWAYS_AGAIN)]})
    result = run_build(tmp_path, quota_design("python"), transport)
    assert "PRIMAL_ARCH_PIVOT" in modes(result)
    assert len(kinds(result, "rung0_block")) == 2
    assert len(prompts(transport)) == 4 and never_twice_running(prompts(transport))
    assert "DUAL_AUDIT_AND_INFEASIBILITY" not in modes(result)
    assert result.exit_code == 4


def test_an_unusable_reply_is_never_asked_for_with_the_same_prompt(tmp_path):
    transport = ScriptedTransport(compile={"check_quota": "not json"})
    result = run_build(tmp_path, quota_design("python"), transport)
    assert never_twice_running(prompts(transport)), len(prompts(transport))
    assert result.exit_code != 0 and "DUAL_AUDIT_AND_INFEASIBILITY" not in modes(result)


def test_a_contradiction_goes_back_to_the_planner_and_keeps_committed_waves(tmp_path):
    design = BuildSpec(
        title="quota", types=QUOTA_TYPES,
        units=(quota_unit("base_quota", language="python"),
               quota_unit("check_quota", language="python", callees=("base_quota",))),
        cases=(*quota_cases("base_quota"), *contradictory_cases()))
    transport = ScriptedTransport(
        compile={"base_quota": body(QUOTA_PYTHON), "check_quota": [body(QUOTA_PYTHON), body(OTHER_SIDE)]},
        analyse={"check_quota": CLAIM})
    result = run_build(tmp_path, design, transport)
    assert (result.exit_code, result.certificate_tag) == (4, 0x27), result.message
    certificate = result.certificates[0]
    assert certificate["witness_kind"] == "CONTRACT_CONFLICT"
    stated = certificate["ambiguous_contract_or_uid"]
    assert "check_quota-1" in stated and "check_quota-10" in stated
    assert len(json.loads(certificate["competing_behaviors_jcs"])) == 2
    assert result.waves_committed == 1 and certificate["origin_wave_id"] == 1
    assert [mode for mode, key in transport.seen if key == "check_quota"] == ["COMPILE", "COMPILE", "ANALYSE"]
    asked = next(p["messages"][1]["content"] for p in transport.payloads
                 if p["messages"][1]["content"].startswith("ANALYSE"))
    assert "- case check_quota-10:" in asked and "- case check_quota-1:" in asked


@pytest.mark.parametrize("claim, reason", [
    (CLAIM, "refuted 1 body"),
    ({**CLAIM, "case_ids": []}, "refuted 1 body"),
])
def test_a_contradiction_claimed_on_one_refutation_is_not_accepted(tmp_path, claim, reason):
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)}, analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), transport)
    assert result.certificate_tag != 0x27 and result.exit_code == 4, result.message
    assert reason in kinds(result, "escalation_refused")[0]["reason"]
    assert len(prompts(transport)) == 3 and never_twice_running(prompts(transport))


def test_one_body_failing_several_cases_is_still_one_refutation(tmp_path):
    claim = {**CLAIM, "case_ids": ["check_quota-1", "check_quota-2"]}
    transport = ScriptedTransport(compile={"check_quota": body(OTHER_SIDE)}, analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), transport)
    assert "refuted 1 body" in kinds(result, "escalation_refused")[0]["reason"]
    assert result.certificate_tag != 0x27


def test_a_claim_on_one_body_asks_for_a_second_before_it_can_be_accepted(tmp_path):
    claim = {**CLAIM, "case_ids": ["check_quota-10"], "contract_clause": "Reject amount <= 0 with E_AMOUNT."}
    again = "spare = input.limit\n" + QUOTA_PYTHON
    transport = ScriptedTransport(compile={"check_quota": [body(QUOTA_PYTHON), body(QUOTA_PYTHON), body(again)]},
                                  analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), transport)
    assert (result.exit_code, result.certificate_tag) == (4, 0x27), result.message
    asked = [user for role, user in prompts(transport) if "a different structure" in user]
    assert asked and "never special-case an input" in asked[0]
    assert len(kinds(result, "rung0_block")) == 1


def test_two_different_bodies_failing_one_case_the_same_way_are_two_refutations(tmp_path):
    """What a correct implementation of the contract does against a case that contradicts it."""
    claim = {**CLAIM, "case_ids": ["check_quota-10"], "contract_clause": "Reject amount <= 0 with E_AMOUNT."}
    again = QUOTA_PYTHON.replace("total = input.used + input.amount", "total = input.amount + input.used")
    again = "spare = input.limit\n" + again
    transport = ScriptedTransport(compile={"check_quota": [body(QUOTA_PYTHON), body(again)]},
                                  analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), transport)
    assert (result.exit_code, result.certificate_tag) == (4, 0x27), result.message
    asked = next(p["messages"][1]["content"] for p in transport.payloads
                 if p["messages"][1]["content"].startswith("ANALYSE"))
    assert "(2 different bodies)" in asked


@pytest.mark.parametrize("claim", [
    {**CLAIM, "case_ids": ["check_quota-10", "check_quota-5"]},  # case 5 was never seen to fail
    {**CLAIM, "case_ids": ["check_quota-10"]},  # one case and no clause it contradicts
])
def test_a_contradiction_must_name_what_was_observed(tmp_path, claim):
    transport = ScriptedTransport(compile={"check_quota": [body(QUOTA_PYTHON), body(OTHER_SIDE)]},
                                  analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), transport)
    assert kinds(result, "escalation_refused")
    assert result.certificate_tag != 0x27


def test_one_case_against_a_named_clause_is_enough_once_two_refutations_exist(tmp_path):
    claim = {**CLAIM, "case_ids": ["check_quota-10"], "contract_clause": "Reject amount <= 0 with E_AMOUNT."}
    transport = ScriptedTransport(compile={"check_quota": [body(QUOTA_PYTHON), body(OTHER_SIDE)]},
                                  analyse={"check_quota": claim})
    result = run_build(tmp_path, contradictory(), transport)
    assert (result.exit_code, result.certificate_tag) == (4, 0x27), result.message
    assert "Reject amount <= 0" in result.certificates[0]["ambiguous_contract_or_uid"]


def test_a_revised_contract_judges_a_refused_body_again(tmp_path):
    """The correct body was refuted by the contradictory case. Once that case is gone it must be accepted."""
    first = run_build(tmp_path, contradictory(), ScriptedTransport(
        compile={"check_quota": [body(QUOTA_PYTHON), body(OTHER_SIDE)]}, analyse={"check_quota": CLAIM
                                                                                 | {"contract_clause": "amounts"}}))
    assert first.certificate_tag == 0x27, first.message
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)})
    second = run_build(tmp_path, quota_design("python"), transport)
    assert (second.exit_code, second.verdict) == (0, "BUILD_CERTIFIED"), second.message
    assert not kinds(second, "rung0_block") and len(prompts(transport)) == 1


def test_the_log_keeps_expected_and_observed_on_large_inputs():
    item = {"unit": "codec", "case_id": "codec-2", "input": {"bytes": list(range(4000)), "note": "x" * 900},
            "expect": {"ok": {"status": "WARNING", "temperature": 1}}, "observed": {"err": "E_BAD_CHECKSUM"}}
    line = case_line(item)
    assert len(line) < 700 and "expected " in line and "observed " in line and "E_BAD_CHECKSUM" in line
    shown = describe({"type": "gates", "ok": False, "wave": 0, "detail": line})
    assert shown.endswith('observed {"err":"E_BAD_CHECKSUM"}')
    assert len(compact({"a": "y" * 5000, "b": [list(range(99))] * 99}, 100)) <= 110


def dispute_card(tmp_path):
    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(),
                                                      verdict(kind="GENUINE_SPEC_AMBIGUITY")))
    planner = service(tmp_path, transport)
    return planner, planner.draft(QUOTA)


@pytest.mark.parametrize("how, action", [("accept", "ACCEPTED"), ("second", "SECOND_ANSWER"),
                                         ("remove", "REMOVED")])
def test_a_dispatched_card_remembers_what_was_decided(tmp_path, how, action):
    planner, card = dispute_card(tmp_path)
    flag = card.checks["flags"][0]
    assert card.checks["resolved"] == []
    if how == "second":
        card = planner.correct_case(card.plan_session_id, flag["case_id"],
                                    expect=json.loads(flag["other_expect"]), kind=flag.get("other_kind"))
    if how == "remove":
        card = planner.correct_case(card.plan_session_id, flag["case_id"], drop=True)
    accepted = [f["id"] for f in card.checks["flags"]]
    planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest,
                    assumption_ids(planner.design(card.plan_session_id)), 1.0, accepted)
    locked = planner.card(card.plan_session_id)
    assert locked.card_state == "LOCKED_DISPATCHED"
    assert [(d["case_id"], d["action"]) for d in locked.checks["resolved"]] == [(flag["case_id"], action)]


def test_browser_shows_resolved_checks_once_dispatched(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    from polyfax_agent.service.studio import Studio
    from polyfax_agent.web.app import create_app

    transport = Reviewer(quota_truth, planner=replies(quota_cases_with_a_miscalculated_input(),
                                                      verdict(kind="GENUINE_SPEC_AMBIGUITY")))
    token, port = "pivot-test-token", _free_port()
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
            page.fill("#prompt", QUOTA)
            page.click("#send")
            page.get_by_label("Accept as it is").check()
            page.click("#approve-run")
            fold = page.locator("#action-card summary", has_text="Resolved checks (1)")
            fold.wait_for(timeout=30000)
            assert page.locator("#action-card summary", has_text="Checks to decide").count() == 0
            fold.click()
            pw.expect(page.locator("#action-card")).to_contain_text("Accepted as is")
            assert not problems, problems
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()
