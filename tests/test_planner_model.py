"""Plane 1 on the reasoning model: routing, payloads, ceilings, progress, the cached prefix and background jobs."""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from support import QUOTA_RUST, ScriptedTransport, body, quota_design
from test_planner_airgap import planner_replies

from polyfax_agent import cli
from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.control import deepseek_provider
from polyfax_agent.control.deepseek_provider import (
    FLASH,
    PRO,
    ROLE_MODEL,
    Completion,
    DeepSeekTransport,
    Provider,
    planner_model,
)
from polyfax_agent.governance.budget import PLANNER_DAILY_USD, BudgetGovernor, planner_daily_cap
from polyfax_agent.planner.action_card_service import design_from_reply
from polyfax_agent.planner.context_vault import ContextVault
from polyfax_agent.schemas.errors import BudgetExhausted, PreflightError, ProviderError
from polyfax_agent.service.studio import Studio
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8000"
HEADERS = {"x-polyfax-token": "t"}
needs_rust = pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.delenv("POLYFAX_PLANNER_MODEL", raising=False)
    monkeypatch.delenv("POLYFAX_PLANNER_DAILY_CAP_USD", raising=False)


def provider(tmp_path, transport, cap=1.5, **kwargs) -> tuple[StateDB, Provider]:
    db = StateDB(tmp_path / "ledger.sqlite")
    return db, Provider(BudgetGovernor(db, "plan_x", "planner", cap), transport, **kwargs)


def open_holds(db) -> set[str]:
    rows = db.query("SELECT hold_id, kind FROM billing_hash_chain")
    held = {r["hold_id"] for r in rows if r["kind"] == "HOLD"}
    return held - {r["hold_id"] for r in rows if r["kind"] != "HOLD"}


class Replying:
    """Answers every call the same way and keeps what was sent."""

    def __init__(self, *replies: Completion):
        self.replies, self.payloads = list(replies), []

    def complete(self, payload):
        self.payloads.append(payload)
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


GOOD = Completion('{"ok": 1}', 100, 0, 50)
CUT = Completion("", 100, 0, 16384, "length", 16384)  # all of the ceiling went on reasoning


# ---- routing -------------------------------------------------------------------------------------------------

def test_the_planner_defaults_to_pro_and_the_builder_stays_on_flash(monkeypatch):
    assert planner_model() == PRO == "deepseek-v4-pro"
    assert ROLE_MODEL["role3_compiler"] == FLASH == ROLE_MODEL["role2_translator"]
    monkeypatch.setenv("POLYFAX_PLANNER_MODEL", FLASH)
    assert planner_model() == FLASH and planner_model(PRO) == PRO, "a flag wins over the environment"


def test_the_daily_allowance_is_configurable_and_fails_closed(monkeypatch):
    assert planner_daily_cap() == PLANNER_DAILY_USD == 1.50
    monkeypatch.setenv("POLYFAX_PLANNER_DAILY_CAP_USD", "3")
    assert planner_daily_cap() == 3.0 and planner_daily_cap(0.25) == 0.25
    for bad in ("free", "0", "-1", "nan", "1001"):
        monkeypatch.setenv("POLYFAX_PLANNER_DAILY_CAP_USD", bad)
        with pytest.raises(PreflightError):
            planner_daily_cap()


def test_the_studio_reports_the_model_and_refuses_an_unpriced_one(tmp_path, monkeypatch):
    studio = Studio(tmp_path / "a", transport=ScriptedTransport())
    caps = studio.capabilities()
    assert (caps["planner_model"], caps["builder_model"], caps["planner_daily_usd"]) == (PRO, FLASH, 1.50)
    studio.close()
    monkeypatch.setenv("POLYFAX_PLANNER_MODEL", FLASH)
    studio = Studio(tmp_path / "b", transport=ScriptedTransport(), planner_daily_cap_usd=2)
    assert (studio.capabilities()["planner_model"], studio.capabilities()["planner_daily_usd"]) == (FLASH, 2)
    studio.close()
    with pytest.raises(PreflightError, match="no price for model"):
        Studio(tmp_path / "c", transport=ScriptedTransport(), planner_model="deepseek-unknown")


@pytest.mark.parametrize(("flags", "environment", "expected"), [
    ((), None, PRO), ((), FLASH, FLASH), (("--planner-model", FLASH), None, FLASH),
    (("--planner-model", PRO), FLASH, PRO)])
def test_the_command_line_chooses_the_planner_model(tmp_path, monkeypatch, flags, environment, expected):
    if environment:
        monkeypatch.setenv("POLYFAX_PLANNER_MODEL", environment)
    transport = ScriptedTransport(planner=planner_replies())
    with pytest.raises(SystemExit) as done:
        cli.main(["--project", str(tmp_path), "plan", "Check a quota.", *flags], transport)
    assert done.value.code == 0
    contract_models = {p["model"] for p in transport.payloads if "MODE: CONTRACT" in p["messages"][1]["content"]}
    cases_models = {p["model"] for p in transport.payloads if "MODE: CASES" in p["messages"][1]["content"]}
    assert contract_models == {expected}
    assert cases_models == {FLASH}
    for command in ("plan", "run", "resume", "serve"):
        options = {o for p in cli.cli.commands[command].params for o in p.opts}
        assert {"--planner-model", "--cases-model", "--planner-daily-cap"} <= options, command


def test_an_unknown_model_or_a_bad_cap_stops_before_any_spend(tmp_path):
    transport = ScriptedTransport(planner=planner_replies())
    for flags in (("--planner-model", "gpt-nothing"), ("--planner-daily-cap", "0")):
        with pytest.raises(SystemExit) as done:
            cli.main(["--project", str(tmp_path), "plan", "Check a quota.", *flags], transport)
        assert done.value.code != 0 and not transport.payloads


# ---- payloads and ceilings -----------------------------------------------------------------------------------

def test_a_pro_planner_call_thinks_and_a_flash_one_does_not(tmp_path):
    transport = Replying(GOOD)
    _, pro = provider(tmp_path, transport)
    pro.call("planner", "s", "u")
    _, flash = provider(tmp_path, transport, planner=FLASH)
    flash.call("planner", "s", "u")
    thinking, plain = transport.payloads
    assert (thinking["model"], thinking["thinking"], thinking["max_tokens"]) == (PRO, {"type": "enabled"}, 16384)
    assert "temperature" not in thinking and thinking["reasoning_effort"] == "low"
    assert thinking["response_format"] == {"type": "json_object"}
    assert (plain["model"], plain["thinking"], plain["temperature"], plain["max_tokens"]) == (
        FLASH, {"type": "disabled"}, 0.0, 4096)


def test_the_reasoning_effort_can_be_raised_but_not_misspelled(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYFAX_PLANNER_REASONING_EFFORT", "high")
    transport = Replying(GOOD)
    provider(tmp_path, transport)[1].call("planner", "s", "u")
    assert transport.payloads[0]["reasoning_effort"] == "high"
    monkeypatch.setenv("POLYFAX_PLANNER_REASONING_EFFORT", "medium")
    with pytest.raises(PreflightError, match="low, high, max"):
        provider(tmp_path, transport)


def test_a_reply_cut_off_while_reasoning_is_asked_again_with_24576(tmp_path):
    transport = Replying(CUT, GOOD)
    db, pro = provider(tmp_path, transport)
    assert pro.call_json("planner", "s", "u", label="plan:contract") == {"ok": 1}
    assert [p["max_tokens"] for p in transport.payloads] == [16384, 24576]
    assert [c.reasoning_tokens for c in pro.calls] == [16384, 0] and not open_holds(db)


def test_the_reasoning_ceiling_shrinks_to_what_the_budget_covers(tmp_path):
    transport = Replying(GOOD)
    db, pro = provider(tmp_path, transport, cap=0.04)  # 16384 output tokens would reserve about 0.065
    assert pro.call("planner", "s", "u") == {"ok": 1}
    assert 6144 <= transport.payloads[0]["max_tokens"] < 16384
    assert pro.governor.available("planner") >= 0 and not open_holds(db)


def test_below_the_reasoning_floor_nothing_is_sent(tmp_path):
    transport = Replying(GOOD)
    db, pro = provider(tmp_path, transport, cap=0.02)
    with pytest.raises(BudgetExhausted):
        pro.call("planner", "s", "u")
    assert not transport.payloads and db.query("SELECT COUNT(*) AS n FROM billing_hash_chain")[0]["n"] == 0


def test_a_settled_call_is_priced_at_the_cached_rate_for_the_cached_part(tmp_path):
    db, pro = provider(tmp_path, Replying(Completion('{"ok": 1}', 20_000, 19_000, 1000)))
    pro.call("planner", "s", "u")
    assert pro.calls[-1].usd == pytest.approx((1000 * 1.32 + 19_000 * 0.044 + 1000 * 3.96) / 1e6)
    assert not open_holds(db)


@pytest.mark.parametrize("failure", [ProviderError("down"), KeyboardInterrupt()])
def test_a_failed_or_interrupted_call_leaves_no_hold(tmp_path, failure):
    class Failing:
        def complete(self, payload):
            raise failure

    db, pro = provider(tmp_path, Failing())
    pro.pulse, pro.pulse_seconds = lambda *_: None, 0.05
    with pytest.raises(type(failure)):
        pro.call("planner", "s", "u")
    assert not open_holds(db)


# ---- the stream ----------------------------------------------------------------------------------------------

def stream_of(*chunks) -> DeepSeekTransport:
    text = ": keep-alive\n\n" + "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    transport = DeepSeekTransport("http://model.invalid", api_key="unused")
    transport._client = httpx.Client(base_url="http://model.invalid",
                                     transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text)))
    return transport


def delta(**fields):
    return {"choices": [{"delta": fields, "finish_reason": None}]}


def test_reasoning_text_is_never_part_of_the_reply(tmp_path):
    transport = stream_of(
        delta(role="assistant", content=None, reasoning_content=""),
        delta(content=None, reasoning_content='Perhaps {"ok": 0}? No.'),
        delta(content='```json\n{"ok"', reasoning_content=None), delta(content=": 7}\n```"),
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 1633, "prompt_cache_hit_tokens": 1536, "completion_tokens": 90,
                                  "completion_tokens_details": {"reasoning_tokens": 60}}})
    stages: list[str] = []
    done = transport.complete({"model": PRO}, progress=stages.append)
    assert done.text == '```json\n{"ok": 7}\n```' and (done.cached_tokens, done.reasoning_tokens) == (1536, 60)
    assert stages[0] == "reasoning" and stages[-1] == "writing"
    _, pro = provider(tmp_path, transport)
    assert pro.call("planner", "s", "u") == {"ok": 7}


def test_the_read_limit_is_per_chunk_and_an_attempt_outlasts_a_long_reasoning_call():
    transport = DeepSeekTransport("https://model.invalid", api_key="unused")
    limits = transport._client.timeout
    assert (limits.connect, limits.read) == (15.0, 120.0) and transport.deadline >= 600


# ---- progress ------------------------------------------------------------------------------------------------

class Slow(ScriptedTransport):
    def __init__(self, seconds, **kwargs):
        super().__init__(**kwargs)
        self.seconds = seconds

    def complete(self, payload):
        time.sleep(self.seconds)
        return super().complete(payload)


def test_a_long_call_reports_itself_and_a_broken_reporter_loses_nothing(tmp_path):
    class Held:
        def complete(self, payload):
            time.sleep(0.4)
            return GOOD

    db, pro = provider(tmp_path, Held())
    seen: list[tuple[str, str]] = []

    def report(label, stage, seconds):
        seen.append((label, deepseek_provider.pulse_text(label, stage, seconds)))
        raise OSError("disk full")

    pro.pulse, pro.pulse_seconds = report, 0.1
    assert pro.call("planner", "s", "u", label="plan:contract") == {"ok": 1}
    assert len(seen) >= 2 and seen[0][1].startswith("Planner reasoning (plan:contract, ")
    assert deepseek_provider.pulse_text("plan:cases", "reasoning", 15.2) == \
        "Planner drafting locked oracles (plan:cases, 15s)..."
    assert not open_holds(db)


def test_planning_publishes_heartbeats_into_the_project_log(tmp_path, monkeypatch):
    monkeypatch.setattr(deepseek_provider, "PULSE_SECONDS", 0.1)
    studio, client = web(tmp_path, Slow(0.4, planner=planner_replies()))
    project = client.post("/api/v1/projects", json={}).json()["project_id"]
    assert client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."}).is_success
    lines = [json.loads(line[6:]) for line in client.get(
        f"/api/v1/projects/{project}/events", params={"follow": False}).text.splitlines()
        if line.startswith("data: ")]
    texts = [e["data"]["text"] for e in lines]
    assert "Planner is drafting the contract. Nothing is being built." in texts
    assert any(e["type"] == "heartbeat" and e["data"]["text"].startswith("Planner reasoning (plan:contract,")
               for e in lines)
    assert any(t.startswith("Planner model call started (plan:contract, deepseek-v4-pro)") for t in texts)
    studio.close()


# ---- proxy-safe planning -------------------------------------------------------------------------------------

def web(tmp_path, transport) -> tuple[Studio, TestClient]:
    studio = Studio(tmp_path / "projects", transport=transport)
    return studio, TestClient(create_app(studio, token="t"), base_url=BASE, headers=HEADERS)


def collect(client, job_id, seconds=30):
    deadline = time.monotonic() + seconds
    while True:
        response = client.get(f"/api/v1/plan/jobs/{job_id}")
        if response.status_code != 202:
            return response
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_an_asynchronous_plan_answers_at_once_and_is_collected_later(tmp_path, monkeypatch):
    monkeypatch.setattr("polyfax_agent.web.app.JOB_WAIT_SECONDS", 0.05)
    release = threading.Event()

    class Held(ScriptedTransport):
        def complete(self, payload):
            assert release.wait(20)
            return super().complete(payload)

    studio, client = web(tmp_path, Held(planner=planner_replies()))
    project = client.post("/api/v1/projects", json={}).json()["project_id"]
    began = time.monotonic()
    started = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."},
                          headers={"Prefer": "respond-async"})
    assert started.status_code == 202 and started.json()["job_state"] == "running"
    assert time.monotonic() - began < 5
    job = started.json()["job_id"]
    assert client.get(f"/api/v1/plan/jobs/{job}").status_code == 202
    release.set()
    done = collect(client, job)
    assert done.status_code == 200 and done.json()["card"]["card_state"] == "READY_FOR_APPROVAL"
    assert client.get("/api/v1/plan/jobs/nothing").status_code == 404
    assert client.get(f"/api/v1/plan/jobs/{job}", headers={"x-polyfax-token": "wrong"}).status_code == 401
    studio.close()


def test_a_job_that_fails_answers_as_the_request_would_have(tmp_path):
    class Down:
        def complete(self, payload):
            raise ProviderError("DeepSeek HTTP 500")

    studio, client = web(tmp_path, Down())
    project = client.post("/api/v1/projects", json={}).json()["project_id"]
    turn = {"project_id": project, "message": "Check a quota."}
    plain = client.post("/api/v1/plan/chat", json=turn)
    job = client.post("/api/v1/plan/chat", json=turn, headers={"Prefer": "respond-async"}).json()["job_id"]
    later = collect(client, job)
    assert (later.status_code, later.json()) == (plain.status_code, plain.json()) and plain.status_code == 502
    studio.close()


def test_closing_the_server_abandons_a_running_plan_and_releases_its_hold(tmp_path):
    started = threading.Event()

    class Stuck:
        def complete(self, payload):
            started.set()
            time.sleep(30)

    studio, client = web(tmp_path, Stuck())
    project = client.post("/api/v1/projects", json={}).json()["project_id"]
    client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."},
                headers={"Prefer": "respond-async"})
    assert started.wait(10)
    began = time.monotonic()
    studio.close()
    assert time.monotonic() - began < 8
    assert not open_holds(studio.store.project(project).state_db())


# ---- the cached prefix and the air gap -----------------------------------------------------------------------

SPEC = "# Quota protocol\n\nAmounts are integer micro-units. CANARY_WIRE_TABLE: E_AMOUNT is checked first.\n"
MAP = "## ledger\nfn settle(amount: u64) -> u64  // CANARY_REPO_MAP\n"


def with_context(tmp_path, monkeypatch, transport):
    studio, client = web(tmp_path, transport)
    project = client.post("/api/v1/projects", json={}).json()["project_id"]
    assert client.post(f"/api/v1/projects/{project}/uploads",
                       files={"file": ("protocol_spec.md", SPEC.encode())}).is_success
    # Two active maps, listed in the opposite order to their ids.
    maps = [{"vault_id": "v_bbbbbbbbbbbb", "owner_repo": "octo/second", "commit_sha": "b" * 40,
             "active_in_planner": True}, {"vault_id": "v_aaaaaaaaaaaa", "owner_repo": "octo/first",
                                          "commit_sha": "a" * 40, "active_in_planner": True}]
    monkeypatch.setattr(ContextVault, "items", lambda self: maps)
    monkeypatch.setattr(ContextVault, "spec", lambda self, vault_id: MAP)
    return studio, client, project


def test_every_planner_call_of_a_session_opens_with_the_same_bytes(tmp_path, monkeypatch):
    first = {**planner_replies()["CONTRACT"], "open_questions": ["Is zero allowed?"]}
    replies = {**planner_replies(), "CONTRACT": [first, planner_replies()["CONTRACT"]]}
    transport = ScriptedTransport(planner=replies)
    studio, client, project = with_context(tmp_path, monkeypatch, transport)
    view = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."}).json()
    session = view["card"]["plan_session_id"]
    assert client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Zero is allowed.",
                                                  "session_id": session}).is_success
    users = [p["messages"][1]["content"] for p in transport.payloads]
    assert {p["messages"][0]["content"] for p in transport.payloads} == {transport.payloads[0]["messages"][0][
        "content"]}, "the instructions never change"
    modes = [u.split("MODE: ", 1)[1].split("\n", 1)[0] for u in users]
    assert modes.count("CONTRACT") >= 2 and "CASES" in modes
    prefixes = {u.split("## REQUEST\n" if "## DESIGN\n" in u.split("MODE: ")[0] else "MODE: ", 1)[0] for u in users}
    assert len(prefixes) == 1, "contract, cases and the follow-up turn share one prefix"
    prefix = prefixes.pop()
    assert "CANARY_WIRE_TABLE" in prefix and prefix.index("octo/first") < prefix.index("octo/second")
    assert prefix.index("## WORKSPACE") < prefix.index("## REFERENCE REPOSITORIES")
    assert session not in prefix and project not in prefix
    studio.close()


@needs_rust
def test_documents_stay_in_plane_1_and_the_builder_uses_flash(tmp_path, monkeypatch):
    transport = ScriptedTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
    studio, client, project = with_context(tmp_path, monkeypatch, transport)
    card = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."}).json()["card"]
    planned = len(transport.payloads)
    launched = client.post("/api/v1/runs", json={
        "project_id": project, "session_id": card["plan_session_id"], "blueprint_digest": card["blueprint_digest"],
        "assumptions_digest": card["assumptions_digest"], "budget_cap_usd": 0.75,
        "approved_assumption_ids": [a["id"] for a in card["assumptions"]]})
    assert launched.is_success, launched.text
    studio.runs.wait(launched.json()["run_id"])
    builder = transport.payloads[planned:]
    assert builder and {p["model"] for p in builder} == {FLASH}
    assert {p["model"] for p in transport.payloads[:planned]
            if "MODE: CONTRACT" in p["messages"][1]["content"]} == {PRO}
    assert {p["model"] for p in transport.payloads[:planned]
            if "MODE: CASES" in p["messages"][1]["content"]} == {FLASH}
    sent = json.dumps(builder)
    for secret in ("CANARY_WIRE_TABLE", "CANARY_REPO_MAP", "protocol_spec", "MODE: CONTRACT"):
        assert secret not in sent
    studio.close()


# ---- codes a document names ----------------------------------------------------------------------------------

def test_a_code_spelled_err_can_be_declared_and_a_wrong_one_is_redrawn_in_the_cases(tmp_path):
    """The live planner took ERR_ codes from an attached specification: they were refused as malformed, and a case
    naming an undeclared code was reported to the contract drafter only, so no cases were ever rewritten."""
    renamed = json.loads(json.dumps(planner_replies()).replace("E_", "ERR_"))
    wrong = json.loads(json.dumps(renamed["CASES"]).replace("ERR_AMOUNT", "ERR_OTHER"))
    transport = ScriptedTransport(planner={**renamed, "CASES": [wrong, renamed["CASES"]]},
                                  compile={"check_quota": body(QUOTA_RUST.replace("E_", "ERR_"))})
    studio, client = web(tmp_path, transport)
    project = client.post("/api/v1/projects", json={}).json()["project_id"]
    card = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."}).json()["card"]
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    assert "ERR_AMOUNT" in card["architecture_summary"]["units"][0]["signature"]
    asked = [p["messages"][1]["content"] for p in transport.payloads if "MODE: CASES" in p["messages"][1]["content"]]
    assert len(asked) == 2 and "ERR_OTHER is not declared; the signature of check_quota declares" in asked[1]
    log = client.get(f"/api/v1/projects/{project}/events", params={"follow": False}).text
    assert "Audit round 1 of 3 found" in log
    if shutil.which("cargo"):
        launched = client.post("/api/v1/runs", json={
            "project_id": project, "session_id": card["plan_session_id"],
            "blueprint_digest": card["blueprint_digest"], "assumptions_digest": card["assumptions_digest"],
            "approved_assumption_ids": [a["id"] for a in card["assumptions"]], "budget_cap_usd": 0.75})
        run_id = launched.json()["run_id"]
        studio.runs.wait(run_id)
        run = client.get(f"/api/v1/projects/{project}/runs/{run_id}").json()
        assert run["verdict"] == "BUILD_CERTIFIED", run["message"]
    studio.close()


# ---- what one audit round says ------------------------------------------------------------------------------

def test_too_few_refusals_and_untested_boundaries_are_reported_in_the_same_round():
    """Live, the gate listed boundaries only once the case count passed, by which time no revision round was left."""
    design = quota_design()
    only_ok = tuple(c for c in design.cases if c.kind == "ok")[:2]
    codes = [f.code for f in audit(design.model_copy(update={"cases": only_ok})).findings]
    assert "NO_REJECTION_SCENARIO" in codes and "BOUNDARY_GAP" in codes, codes


def test_a_signature_spelled_without_the_unit_name_is_that_units_signature():
    reply = planner_replies()["CONTRACT"]
    reply = {**reply, "units": [{**reply["units"][0], "signature": "quota(QIn) -> QOut ! E_AMOUNT"}]}
    assert design_from_reply(reply, "GREENFIELD", "t").units[0].signature.startswith("check_quota(QIn)")


def test_a_list_field_written_as_a_json_list_is_read_as_one():
    """Live, this one slip had the contract redrawn twice, and the compact retry left a requested unit out."""
    reply = planner_replies()["CONTRACT"]
    reply = {**reply, "types": {**reply["types"], "Argv": {"argv": ["string"], "rows": [["int"]]}}}
    assert design_from_reply(reply, "GREENFIELD", "t").types["Argv"] == {"argv": "[string]", "rows": "[[int]]"}


# ---- names ---------------------------------------------------------------------------------------------------

def test_no_surface_still_calls_the_planner_by_its_old_model():
    files = [ROOT / "README.md", *(ROOT / "polyfax_agent").rglob("*.py"), *(ROOT / "polyfax_agent/static").iterdir()]
    for path in files:
        if path.suffix not in (".md", ".py", ".js", ".html", ".css"):
            continue
        text = path.read_text(encoding="utf-8")
        for stale in ("Flash Planner", "Flash planner", "Plan with Flash", "with Flash", "Flash is", "Flash drafts"):
            assert stale not in text, f"{path.name}: {stale}"
    page = (ROOT / "polyfax_agent/static/index.html").read_text(encoding="utf-8")
    assert 'data-compose="chat" class="active">Planner</button>' in page and 'id="planner-model"' in page
