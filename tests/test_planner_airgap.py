"""Action Cards, digest lock, quarantined ingestion, the air gap and escalation resume. No network."""

from __future__ import annotations

import json
import shutil

import pytest
from support import QUOTA_RUST, ScriptedTransport, body, case, quota_cases

from polyfax_agent.cli import main
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner import workspace_context as context
from polyfax_agent.planner.action_card_service import PlannerService, assumption_ids
from polyfax_agent.schemas.errors import CardError, PreflightError, SecurityError
from polyfax_agent.storage.state_db import StateDB

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo and python3")
CANARY = "PINEAPPLE-SUBMARINE-CANARY"

TYPES = {"QIn": {"used": "int", "amount": "int", "limit": "int"}, "QOut": {"allowed": "bool", "remaining": "int"},
         "Note": {"text": "string", "headroom": "int"}}
CORE = {"name": "check_quota", "language": "rust", "signature": "check_quota(QIn) -> QOut ! E_AMOUNT",
        "spec": "Reject amount <= 0 with E_AMOUNT. allowed iff used + amount <= limit.",
        "preconditions": ["input.used >= 0", "input.limit >= input.used"],
        "postconditions": ["implies(output.allowed, input.used + input.amount <= input.limit)"]}


def raw_cases(name="check_quota"):
    return [{"unit": c.unit, "kind": c.kind, "input": json.loads(c.input_jcs), "expect": json.loads(c.expect_jcs)}
            for c in quota_cases(name)]


def planner_replies(assumptions=True):
    contract = {"title": "quota", "types": TYPES, "units": [CORE], "open_questions": [],
                "assumptions": [{"category": "ERROR_SEMANTICS", "statement": "Amount is checked first."}]
                if assumptions else []}
    return {"CONTRACT": contract, "CASES": {"cases": raw_cases()}}


def service(tmp_path, transport):
    db = StateDB(tmp_path / "state.sqlite")

    def provider_for(session):
        return Provider(BudgetGovernor(db, session, "planner", 0.5), transport)

    return PlannerService(tmp_path / ".polyfax", StateDB(tmp_path / "planner.sqlite"), provider_for)


@pytest.mark.parametrize(("flow", "state"), [("INTERACTIVE_FLASH_PLANNER", "READY_FOR_APPROVAL"),
                                             ("DIRECT_TO_BUILDER", "AWAITING_ASSUMPTIONS_APPROVAL")])
def test_digest_lock_fails_closed(tmp_path, flow, state):
    planner = service(tmp_path, ScriptedTransport(planner=planner_replies()))
    card = planner.draft("quota check", flow)
    assert card.card_state == state and card.blueprint_digest and card.assumptions
    ids = [a["id"] for a in card.assumptions]

    def refused(status, *args):
        with pytest.raises(CardError) as found:
            planner.approve(card.plan_session_id, *args)
        assert found.value.http_status == status

    refused(400, None, card.assumptions_digest, ids, 1.0)
    refused(409, "f" * 64, card.assumptions_digest, ids, 1.0)
    refused(409, card.blueprint_digest, card.assumptions_digest, [], 1.0)

    design = planner.design(card.plan_session_id)
    unit = design.units[0].model_copy(update={"spec": design.units[0].spec + " Amounts above 5 are refused."})
    stale = planner.edit(card.plan_session_id, design.model_copy(update={"units": (unit,)}))
    assert stale.card_state == "STALE_EDITED" and stale.blueprint_digest is None
    refused(409, card.blueprint_digest, card.assumptions_digest, ids, 1.0)
    fresh = planner.reaudit(card.plan_session_id)
    assert fresh.blueprint_digest != card.blueprint_digest
    refused(409, card.blueprint_digest, card.assumptions_digest, ids, 1.0)
    approval = planner.approve(card.plan_session_id, fresh.blueprint_digest, fresh.assumptions_digest,
                               assumption_ids(planner.design(card.plan_session_id)), 1.0)
    assert approval.locked.blueprint.human_approval_digest == approval.approval_digest
    refused(409, fresh.blueprint_digest, fresh.assumptions_digest, ids, 1.0)


def test_infeasible_card_cannot_be_approved(tmp_path):
    bound = [{"id": "low", "lhs": [{"var": "size", "coeff": 1}], "op": ">=", "rhs": 96, "source": "USER_EXPLICIT"},
             {"id": "high", "lhs": [{"var": "size", "coeff": 1}], "op": "<=", "rhs": 64, "source": "USER_EXPLICIT"}]
    replies = {"CONTRACT": {"title": "frame", "types": {}, "units": [], "constraints": bound}}
    transport = ScriptedTransport(planner=replies)
    planner = service(tmp_path, transport)
    card = planner.draft("size at least 96 and at most 64")
    # A contradiction drawn from prose is confirmed once before it stands.
    assert card.card_state == "INFEASIBLE"
    assert [m for m, _ in transport.seen] == ["CONTRACT", "VERIFY_CONTRADICTION"]
    with pytest.raises(CardError) as found:
        planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest, [], 1.0)
    assert found.value.http_status == 422


def test_ingestion_is_quarantined_and_fails_closed(tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text("# Limits\nThe ceiling is 64 bytes.\n" + "filler words here\n" * 2000)
    found = context.ingest(tmp_path / ".polyfax", [spec])
    text, selected = context.pack(found)
    assert "64 bytes" in text and selected["spec.md"] == "outline"
    assert len(list((tmp_path / ".polyfax" / "planner_store").iterdir())) == 1
    leak = tmp_path / "leak.py"
    leak.write_text('KEY = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"\n')
    with pytest.raises(SecurityError):
        context.ingest(tmp_path / ".polyfax", [leak])
    broken = tmp_path / "api.json"
    broken.write_text("{not json")
    with pytest.raises(PreflightError):
        context.ingest(tmp_path / ".polyfax", [broken])


def test_pool_budget_is_respected(tmp_path):
    items = [context.artifact(f"m{i}.py", f"def f{i}(x):\n    return x\n" * 60, ".py") for i in range(60)]
    text, _ = context.pack(items)
    assert len(text.encode()) / 3.5 <= context.POOL_TOKENS * 1.02


def escalation_replies():
    report = {"name": "report", "language": "python", "signature": "report(QIn) -> Note ! E_AMOUNT",
              "spec": "text is ok when allowed else no; headroom is remaining. What text is used when "
                      "remaining is exactly 0 is not yet decided.", "callees": ["check_quota"]}

    def note(kind, used, amount, expect, limit=10):
        return {"unit": "report", "kind": kind, "input": {"used": used, "amount": amount, "limit": limit},
                "expect": expect}

    cases = [note("ok", 1, 2, {"ok": {"text": "ok", "headroom": 7}}),
             note("ok", 0, 1, {"ok": {"text": "ok", "headroom": 9}}),
             note("nok", 8, 3, {"ok": {"text": "no", "headroom": 2}}), note("nok", 0, 0, {"err": "E_AMOUNT"}),
             note("nok", 0, 1, {"ok": {"text": "no", "headroom": 0}}, 0),
             note("ok", 2, 3, {"ok": {"text": "ok", "headroom": 15}}, 20)]
    contract = {"title": "report", "types": TYPES, "units": [CORE, report], "assumptions": [],
                "open_questions": ["text at remaining 0"]}
    revision = {"units": [{"name": "report", "spec": "text is ok when allowed else no, except full when allowed "
                                                     "and remaining is 0; headroom is remaining."}],
                "cases": [note("ok", 8, 2, {"ok": {"text": "full", "headroom": 0}})]}
    return {"CONTRACT": contract, "CASES": {"cases": raw_cases() + cases}, "REVISE": revision}


ESCALATE = {"uid": "u", "escalation": {"witness_kind": "UNDERSPECIFIED_EDGE_CASE", "ambiguous": "text at 0",
                                       "competing_behaviors": ["ok", "full"], "minimal_repro_trace": "used=8"}}
REPORT = """r = check_quota(input)
text = "no" if not r.allowed else ("full" if r.remaining == 0 else "ok")
return Note(text=text, headroom=r.remaining)"""


@needs
def test_escalation_checkpoints_and_resumes_without_buying_wave_zero_again(tmp_path, capsys):
    transport = ScriptedTransport(planner=escalation_replies(),
                                  compile={"check_quota": body(QUOTA_RUST), "report": [ESCALATE, body(REPORT)]})

    def cli(*args) -> int:
        with pytest.raises(SystemExit) as found:
            main(["--project", str(tmp_path), *args], transport)
        return found.value.code

    request = f"Check a quota and report it. {CANARY} is only chat."
    with pytest.raises(SystemExit) as paused:
        main(["--project", str(tmp_path), "run", request, "--budget", "1"], transport)
    assert paused.value.code == 4 and not (tmp_path / ".polyfax" / "runs").exists()
    card = json.loads(_card(capsys.readouterr().out, tmp_path))
    code = cli("run", "--session", card["plan_session_id"], "--approve-blueprint", card["blueprint_digest"],
               "--approve-assumptions", card["assumptions_digest"], "--approve-all", "--budget", "1")
    assert code == 4
    run_id = next((tmp_path / ".polyfax" / "runs").iterdir()).name
    certificate = json.loads((tmp_path / ".polyfax" / "runs" / run_id / "certificate.json").read_text())
    assert certificate["certificate_tag"] == 0x27
    assert cli("audit", run_id) == 0
    capsys.readouterr()

    assert cli("resume", run_id, "--answer", "Use full when nothing remains.", "--json") == 4
    revised = json.loads(capsys.readouterr().out.split("\n  revises blueprint")[0])
    assert revised["entry_flow"] == "ESCALATION_REVISION"
    assert revised["parent_blueprint_digest"] == certificate["certificates"][0]["blueprint_digest_0x07"]
    code = cli("resume", run_id, "--approve-blueprint", revised["blueprint_digest"], "--approve-assumptions",
               revised["assumptions_digest"], "--approve-all")
    assert code == 0, capsys.readouterr().out
    assert [key for mode, key in transport.seen if mode == "COMPILE"] == ["check_quota", "report", "report"]
    builder = [p for p in transport.payloads if p["messages"][0]["content"].startswith("POLYFAX COMPILER")]
    assert builder and all(CANARY not in json.dumps(p) for p in builder)
    assert cli("verify", run_id) == 0


def _card(output: str, project) -> str:
    """The pending card as JSON, looked up by the session id printed on screen."""
    session = output.split("Action card ")[1].split()[0]
    planner = PlannerService(project / ".polyfax", StateDB(project / ".polyfax" / "planner.sqlite"))
    return planner.card(session).model_dump_json()


@needs
def test_direct_design_with_no_assumptions_needs_no_model(tmp_path):
    design = tmp_path / "d.json"
    design.write_text(json.dumps({
        "title": "echo", "types": {"Rec": {"id": "int"}},
        "units": [{"name": "echo", "language": "python", "signature": "echo(Rec) -> Rec",
                   "emitter_kind": "DATA_SCHEMA_CODEC", "emitter_spec_jcs": "{}"}],
        "cases": [json.loads(case("echo", 1, "ok", {"id": 1}, {"ok": {"id": 1}}).model_dump_json())]}))
    with pytest.raises(SystemExit) as found:
        main(["--project", str(tmp_path), "run", "--design", str(design)], ScriptedTransport())
    assert found.value.code == 0
