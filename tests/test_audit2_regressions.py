"""Regressions for the findings of the second live audit (PFX2-01 to PFX2-07)."""

from __future__ import annotations

import json
import os

import pytest
from support import QUOTA_PYTHON, ScriptedTransport, case, quota_cases, quota_design
from test_dossier_cli_export import cli
from test_planner_airgap import CORE, planner_replies, raw_cases, service

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.control import service as control_service
from polyfax_agent.planner.action_card_service import assumption_ids
from polyfax_agent.schemas.errors import ToolchainFault
from polyfax_agent.toolchain import discovery

# ---- PFX2-01: TypeScript is available only where node can strip types ----------------------------------------


@pytest.fixture
def fake_node(tmp_path, monkeypatch):
    """Put a scripted `node` first on PATH. It reports `version` and refuses the type-stripping flag if asked to."""

    def install(version: str, strips: bool):
        directory = tmp_path / "bin"
        directory.mkdir(exist_ok=True)
        node = directory / "node"
        refuse = "" if strips else (
            '    --experimental-strip-types) echo "node: bad option: --experimental-strip-types" >&2; exit 9;;\n')
        node.write_text(f'#!/bin/sh\nfor arg in "$@"; do\n  case "$arg" in\n{refuse}'
                        f'    --version) echo {version}; exit 0;;\n  esac\ndone\nexit 0\n')
        node.chmod(0o755)
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
        discovery._discover.cache_clear()

    yield install
    discovery._discover.cache_clear()


def test_a_node_without_type_stripping_does_not_offer_typescript(fake_node):
    fake_node("v20.18.1", strips=False)
    reason = discovery.inventory()["unavailable_languages"]["typescript"]
    assert "Node >= 22.6" in reason and "v20.18.1" in reason
    assert "javascript" not in discovery.inventory()["unavailable_languages"]

    languages = control_service.capabilities()["languages"]
    assert not languages["typescript"]["available"] and languages["typescript"]["reason"] == reason
    assert "22.6" in languages["typescript"]["requirement"]
    assert languages["javascript"]["available"]

    discovery.require_languages(("javascript",))
    with pytest.raises(ToolchainFault) as fault:
        discovery.require_languages(("typescript",))
    assert int(fault.value.exit_code) == 7 and "Node >= 22.6" in str(fault.value)


def test_a_node_with_type_stripping_offers_typescript(fake_node):
    fake_node("v22.6.0", strips=True)
    assert "typescript" not in discovery.inventory()["unavailable_languages"]
    assert control_service.capabilities()["languages"]["typescript"]["available"]
    discovery.require_languages(("typescript",))


def test_a_typescript_design_stops_at_cycle_zero(tmp_path, fake_node):
    fake_node("v20.18.1", strips=False)
    machine = {"transitions": [["idle", "go", "busy"]]}
    design = {"title": "machine", "types": {"Move": {"state": "string", "event": "string"},
                                            "State": {"state": "string"}},
              "units": [{"name": "step", "language": "typescript", "signature": "step(Move) -> State ! E_MOVE",
                         "emitter_kind": "FSM_TRANSITION_TABLE", "emitter_spec_jcs": json.dumps(machine)}],
              "cases": [{"case_id": "c1", "unit": "step", "kind": "ok", "input_jcs": '{"event":"go","state":"idle"}',
                         "expect_jcs": '{"ok":{"state":"busy"}}'}]}
    path = tmp_path / "machine.json"
    path.write_text(json.dumps(design))
    assert cli(tmp_path, ScriptedTransport(), "run", "--design", str(path)) == 7


def test_the_planner_is_told_which_languages_this_host_has(tmp_path, fake_node):
    fake_node("v20.18.1", strips=False)
    transport = ScriptedTransport(planner=planner_replies())
    service(tmp_path, transport).draft("Check a quota.")
    user = transport.payloads[0]["messages"][1]["content"]
    section = user.split("## HOST LANGUAGES\n")[1].split("\n## ")[0]
    available = section.splitlines()[0]
    assert available.startswith("available: ") and "javascript" in available and "typescript" not in available
    assert "unavailable: typescript" in section and "Node >= 22.6" in section


# ---- PFX2-02: one input has one answer -----------------------------------------------------------------------

def _with_cases(*cases):
    return quota_design("python").model_copy(update={"cases": cases})


def _q(used, amount):
    return {"used": used, "amount": amount, "limit": 10}


def test_two_answers_for_one_input_block_the_audit():
    clash = case("check_quota", 6, "nok", _q(1, 2), {"err": "E_AMOUNT"})
    outcome = audit(_with_cases(*quota_cases(), clash))
    assert outcome.receipt.stage4_oracle_adequacy == "FAIL" and not outcome.passed
    message = next(f.message for f in outcome.findings if f.code == "CONFLICTING_ORACLE_CASE")
    assert "check_quota-1" in message and "check_quota-6" in message and message.startswith("check_quota:")


def test_one_answer_filed_as_both_ok_and_nok_blocks_the_audit():
    clash = case("check_quota", 6, "nok", _q(1, 2), {"ok": {"allowed": True, "remaining": 7}})
    assert "CONFLICTING_ORACLE_CASE" in {f.code for f in audit(_with_cases(*quota_cases(), clash)).findings}


def test_repeated_cases_do_not_count_twice():
    ok = quota_cases()[:3]
    refused = quota_cases()[3]
    repeat = refused.model_copy(update={"case_id": "check_quota-9"})
    outcome = audit(_with_cases(*ok, refused, repeat))
    codes = {f.code for f in outcome.findings}
    assert {"DUPLICATE_ORACLE_CASE", "NO_REJECTION_SCENARIO"} <= codes and not outcome.passed
    # Spelling the same number differently is still the same input.
    respelled = refused.model_copy(update={"case_id": "check_quota-9",
                                           "input_jcs": '{"limit":10.0,"amount":3.0,"used":8.0}'})
    assert "DUPLICATE_ORACLE_CASE" in {f.code for f in audit(_with_cases(*ok, refused, respelled)).findings}
    # A repeat beside enough distinct cases is harmless.
    assert audit(_with_cases(*quota_cases(), repeat)).passed


def test_a_case_that_cannot_be_canonical_is_a_finding_not_a_crash():
    odd = case("check_quota", 6, "ok", _q(1, 2), {"ok": {"allowed": True, "remaining": 7}}).model_copy(
        update={"input_jcs": '{"used":-0.0,"amount":2,"limit":10}'})
    outcome = audit(_with_cases(*quota_cases(), odd))
    assert any(f.code == "VACUOUS_ORACLE" and "canonical" in f.message for f in outcome.findings)


def _clashing_cases():
    cases = raw_cases()
    return [*cases, {**cases[0], "kind": "nok", "expect": {"err": "E_AMOUNT"}}]


def test_the_planner_repairs_conflicting_cases_before_showing_a_card(tmp_path):
    replies = planner_replies()
    replies["CASES"] = [{"cases": _clashing_cases()}, {"cases": raw_cases()}]
    transport = ScriptedTransport(planner=replies)
    card = service(tmp_path, transport).draft("Check a quota.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "CASES", "CASES"]
    assert "CONFLICTING_ORACLE_CASE" in transport.payloads[-1]["messages"][1]["content"]


def test_a_revision_repairs_conflicting_cases(tmp_path):
    fresh = {"unit": "check_quota", "kind": "ok", "input": _q(2, 2), "expect": {"ok": {"allowed": True,
                                                                                       "remaining": 6}}}
    wrong = {**fresh, "kind": "nok", "expect": {"err": "E_AMOUNT"}}
    revision = {"units": [{"name": "check_quota", "spec": CORE["spec"]}]}
    replies = planner_replies()
    replies["REVISE"] = [{**revision, "cases": [fresh, wrong]}, {**revision, "cases": [fresh]}]
    transport = ScriptedTransport(planner=replies)
    planner = service(tmp_path, transport)
    card = planner.draft("Check a quota.")
    planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest,
                    assumption_ids(planner.design(card.plan_session_id)), 1.0)
    revised = planner.revise(card.plan_session_id, {"blueprint_digest_0x07": card.blueprint_digest}, "allow it")
    assert revised.card_state == "READY_FOR_APPROVAL", revised.autospec_audit["findings"]
    assert [mode for mode, _ in transport.seen][-2:] == ["REVISE", "REVISE"]
    assert "CONFLICTING_ORACLE_CASE" in transport.payloads[-1]["messages"][1]["content"]


def test_a_supplied_design_with_conflicting_cases_is_refused(tmp_path):
    clash = case("check_quota", 6, "nok", _q(1, 2), {"err": "E_AMOUNT"})
    path = tmp_path / "design.json"
    path.write_text(_with_cases(*quota_cases(), clash).model_dump_json())
    transport = ScriptedTransport(compile={"check_quota": {"body_code": QUOTA_PYTHON}})
    # The card cannot be approved, so nothing is built and no model is called.
    assert cli(tmp_path, transport, "run", "--design", str(path), "--budget", "1") == 1
    assert not transport.seen and not (tmp_path / ".polyfax" / "runs").exists()
