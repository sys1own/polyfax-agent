"""Regressions for the findings of the second live audit (PFX2-01 to PFX2-07)."""

from __future__ import annotations

import ast
import json
import os
import re
import threading
from pathlib import Path

import httpx
import pytest
from support import QUOTA_PYTHON, ScriptedTransport, case, quota_cases, quota_design
from test_dossier_cli_export import cli
from test_planner_airgap import CORE, planner_replies, raw_cases, service

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.control import service as control_service
from polyfax_agent.control.deepseek_provider import FLASH, Completion, DeepSeekTransport, Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner.action_card_service import assumption_ids
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import ProviderError, ToolchainFault
from polyfax_agent.storage.state_db import StateDB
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
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "CASES", "CASES", "REVIEW"]
    assert "CONFLICTING_ORACLE_CASE" in transport.payloads[-2]["messages"][1]["content"]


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


# ---- PFX2-03: a reply cut off at the token ceiling ------------------------------------------------------------

CUT = '{"cases": [{"unit": "check_quota", "kind": "ok", "inp'


class Truncating(ScriptedTransport):
    """Cuts off the first `times` replies of one mode, as the API does at max_tokens."""

    def __init__(self, mode, times=1, **kwargs):
        super().__init__(**kwargs)
        self.mode, self.times = mode, times

    def complete(self, payload):
        if self.times and re.search(rf"^MODE: {self.mode}$", payload["messages"][1]["content"], re.M):
            self.times -= 1
            self.payloads.append(payload)
            self.seen.append((self.mode, "cut"))
            return Completion(CUT, 500, 0, payload["max_tokens"], "length")
        return super().complete(payload)


def _asked(tmp_path, transport, cap=0.5):
    db = StateDB(tmp_path / "ledger.sqlite")
    # The fast model's ceilings; the reasoning model's are covered in test_planner_model.py.
    return db, Provider(BudgetGovernor(db, "plan_x", "planner", cap), transport, planner=FLASH)


def _dangling(db):
    rows = db.query("SELECT hold_id, kind FROM billing_hash_chain")
    held = {r["hold_id"] for r in rows if r["kind"] == "HOLD"}
    return held - {r["hold_id"] for r in rows if r["kind"] != "HOLD"}


def test_a_cut_off_reply_is_asked_for_again_with_more_room(tmp_path):
    transport = Truncating("CASES", planner={"CASES": {"cases": raw_cases()}})
    db, provider = _asked(tmp_path, transport)
    assert provider.call_json("planner", "system", "MODE: CASES", label="plan:cases")["cases"]
    assert [p["max_tokens"] for p in transport.payloads] == [4096, 8192]
    assert "compact" in transport.payloads[1]["messages"][1]["content"]
    assert [c.diagnostic for c in provider.calls] == ["TRUNCATED_JSON", ""]
    assert not _dangling(db)


def test_a_reply_cut_off_twice_is_named_and_not_repeated(tmp_path):
    transport = Truncating("CASES", times=9)
    db, provider = _asked(tmp_path, transport)
    with pytest.raises(ProviderError, match="TRUNCATED_JSON.*8192"):
        provider.call_json("planner", "system", "MODE: CASES", label="plan:cases")
    assert len(transport.payloads) == 2 and not _dangling(db)


def test_the_larger_ceiling_stays_within_the_budget(tmp_path):
    transport = Truncating("CASES", planner={"CASES": {"cases": raw_cases()}})
    db, provider = _asked(tmp_path, transport, cap=0.012)
    assert provider.call_json("planner", "system", "MODE: CASES")
    assert 4096 < transport.payloads[1]["max_tokens"] < 8192
    assert provider.governor.available("planner") >= 0 and not _dangling(db)


def test_no_retry_when_the_budget_cannot_cover_a_longer_reply(tmp_path):
    transport = Truncating("CASES", times=9)
    db, provider = _asked(tmp_path, transport, cap=0.009)
    with pytest.raises(ProviderError, match="TRUNCATED_JSON.*budget"):
        provider.call_json("planner", "system", "MODE: CASES")
    assert len(transport.payloads) == 1 and not _dangling(db)


def test_a_planner_card_survives_one_cut_off_reply(tmp_path):
    transport = Truncating("CASES", planner=planner_replies())
    card = service(tmp_path, transport).draft("Check a quota.")
    assert card.card_state == "READY_FOR_APPROVAL"
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "CASES", "CASES", "REVIEW"]


def test_a_streamed_reply_keeps_its_finish_reason():
    chunks = [{"choices": [{"delta": {"content": "{"}, "finish_reason": None}]},
              {"choices": [{"delta": {}, "finish_reason": "length"}]},
              {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4}}]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    transport = DeepSeekTransport("http://model.invalid", api_key="unused")
    transport._client = httpx.Client(base_url="http://model.invalid",
                                     transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)))
    done = transport.complete({"model": "deepseek-flash"}, threading.Event())
    assert (done.finish_reason, done.completion_tokens) == ("length", 4)


# ---- PFX2-04: two sides of a boundary that the planner drafted apart ------------------------------------------

def _record(kind, **extra):
    return {"type": "object", "properties": {"verdict": {"type": kind, **extra}}, "required": ["verdict"]}


def _contract(producer, consumer, **more):
    base = planner_replies()["CONTRACT"]
    wire = {"contract_id": "verdict_wire", "producer_lang": "rust", "consumer_lang": "python",
            "producer_schema": producer, "consumer_schema": consumer}
    return {**base, "wire_contracts": [wire], **more}


SPLIT = _contract(_record("string"), _record("integer"))
ALIGNED = _contract(_record("string"), _record("string"), wire_schemas_stated_by_request=False)


def _drafted(tmp_path, contracts, request="Check a quota and report the verdict.", **replies):
    transport = ScriptedTransport(planner={**planner_replies(), "CONTRACT": contracts, **replies})
    planner = service(tmp_path, transport)
    return planner, planner.draft(request), transport


def test_the_planners_own_mismatch_is_repaired_on_a_shared_type(tmp_path):
    _, card, transport = _drafted(tmp_path, [SPLIT, ALIGNED])
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "CONTRACT", "CASES", "REVIEW"]
    asked = transport.payloads[1]["messages"][1]["content"]
    assert "WIRE CONTRACT CONFLICT verdict_wire" in asked and "$.verdict" in asked


@pytest.mark.parametrize("second", [
    {**SPLIT, "wire_schemas_stated_by_request": True},
    {**ALIGNED, "wire_schemas_stated_by_request": True},
    {k: v for k, v in ALIGNED.items() if k != "wire_schemas_stated_by_request"},  # unclear: fail closed
])
def test_a_stated_or_unclear_wire_contradiction_stays_certified(tmp_path, second):
    _, card, transport = _drafted(tmp_path, [SPLIT, second])
    assert card.card_state == "INFEASIBLE"
    assert card.autospec_audit["contradictions"][0]["backend"] == "JSON_SCHEMA_REFUTATIONAL_NORM"
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "CONTRACT"]


def test_a_redraft_that_loses_a_stated_value_is_not_accepted(tmp_path):
    stated = _contract(_record("string", enum=["ok", "warn"]), _record("string", enum=["pass", "fail"]))
    dropped = _contract(_record("string", enum=["ok", "warn"]), _record("string", enum=["ok", "warn"]),
                        wire_schemas_stated_by_request=False)
    _, card, _ = _drafted(tmp_path, [stated, dropped],
                          "The Rust side sends a verdict of ok or warn; Python accepts only pass or fail.")
    assert card.card_state == "INFEASIBLE"


def test_a_mismatch_the_planner_never_fixes_ends_infeasible_after_the_bounded_rounds(tmp_path):
    stubborn = {**SPLIT, "wire_schemas_stated_by_request": False}
    _, card, transport = _drafted(tmp_path, [SPLIT, stubborn])
    assert card.card_state == "INFEASIBLE"
    assert [mode for mode, _ in transport.seen] == ["CONTRACT"] * 3


def test_a_numeric_contradiction_is_not_sent_for_wire_repair(tmp_path):
    bounds = [{"id": "low", "lhs": [{"var": "used"}], "op": ">=", "rhs": "80", "source": "USER_EXPLICIT"},
              {"id": "high", "lhs": [{"var": "used"}], "op": "<=", "rhs": "64", "source": "USER_EXPLICIT"}]
    _, card, transport = _drafted(tmp_path, [{**SPLIT, "constraints": bounds}], "used >= 80 and used <= 64 at once",
                                  VERIFY_CONTRADICTION={"disjoint_clause_ids": []})
    assert card.card_state == "INFEASIBLE"
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "VERIFY_CONTRADICTION"]


def test_a_supplied_contradictory_design_is_certified_without_a_model(tmp_path):
    wire = {"contract_id": "verdict_wire", "producer_lang": "rust", "consumer_lang": "python",
            "producer_schema_jcs": json.dumps(_record("string")),
            "consumer_schema_jcs": json.dumps(_record("integer"))}
    design = quota_design("python").model_dump(mode="json")
    path = tmp_path / "design.json"
    path.write_text(BuildSpec.model_validate({**design, "wire_contracts": [wire]}).model_dump_json())
    transport = ScriptedTransport()
    assert cli(tmp_path, transport, "run", "--design", str(path), "--budget", "1") == 2
    assert not transport.seen


# ---- PFX2-07: tests never depend on an activated environment --------------------------------------------------

def test_no_test_spawns_the_cli_from_path():
    for path in Path(__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant):
                assert node.elts[0].value != "polyfax", f"{path.name}:{node.lineno}: use sys.executable -m"
