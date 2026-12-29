"""Regression tests for hybrid Plane 1 routing, S1-S3 pre-cases gate, surgical case pruning,
real-time planner SSE heartbeats, and live Top-Bar Planner spend HUD updates."""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from support import ScriptedTransport
from test_planner_airgap import planner_replies

from polyfax_agent import cli
from polyfax_agent.control import deepseek_provider
from polyfax_agent.control.deepseek_provider import (
    FLASH,
    PRO,
    Completion,
    Provider,
    cases_model,
)
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.service.studio import Studio
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.web.app import create_app

BASE = "http://127.0.0.1:8000"
HEADERS = {"x-polyfax-token": "t"}


def _planner(tmp_path: Path, transport, *, model: str | None = None, cases: str | None = None,
             review: bool = False) -> PlannerService:
    db = StateDB(tmp_path / "state.sqlite")

    def provider_for(session_id: str) -> Provider:
        return Provider(BudgetGovernor(db, session_id, "planner", 1.5), transport, planner=model, cases=cases)

    return PlannerService(tmp_path / ".polyfax", StateDB(tmp_path / "planner.sqlite"), provider_for,
                          model=model, cases_model=cases, review=review)


def _codec_contract(*, with_max_length: bool = False, include_wrapper: bool = False) -> dict:
    types = {
        "PacketIn": {"packet_type": "enum:Heartbeat|Data|Command", "version": "int", "payload": "string"},
        "PacketOut": {"size": "int"},
    }
    units = [{
        "name": "codec_rust",
        "language": "rust",
        "signature": "codec_rust(PacketIn) -> PacketOut ! E_VERSION|E_PAYLOAD",
        "spec": "Reject version != 1 with E_VERSION. Reject empty payload with E_PAYLOAD. Return len(payload).",
        "preconditions": [],
        "postconditions": [],
    }]
    if include_wrapper:
        units.append({
            "name": "codec_python",
            "language": "python",
            "signature": "codec_python(PacketIn) -> PacketOut ! E_VERSION|E_PAYLOAD",
            "callees": ["codec_rust"],
            "spec": "Call codec_rust and propagate its result or error unchanged.",
            "preconditions": [],
            "postconditions": [],
        })
    payload_schema: dict = {"type": "string", "minLength": 0}
    if with_max_length:
        payload_schema["maxLength"] = 256  # unsupported by schema_prover -> AMBIGUOUS_WIRE_ENCODING
    wire_schema = {
        "type": "object",
        "properties": {
            "packet_type": {"type": "string", "enum": ["Heartbeat", "Data", "Command"]},
            "version": {"type": "integer"},
            "payload": payload_schema,
        },
        "required": ["packet_type", "version", "payload"],
        "additionalProperties": False,
    }
    return {
        "title": "Telemetry packet codec",
        "types": types,
        "units": units,
        "wire_contracts": [{
            "contract_id": "telemetry_packet_binary",
            "producer_lang": "rust",
            "consumer_lang": "python",
            "source": "PLANNER_INFERRED_APPROVED",
            "producer_schema": wire_schema,
            "consumer_schema": wire_schema,
        }],
        "open_questions": [],
        "assumptions": [],
    }


def _codec_cases(unit: str = "codec_rust", *, extra_invalid_enum: bool = False) -> list[dict]:
    items = [
        {"unit": unit, "kind": "ok", "input": {"packet_type": "Heartbeat", "version": 1, "payload": "a"},
         "expect": {"ok": {"size": 1}}},
        {"unit": unit, "kind": "ok", "input": {"packet_type": "Data", "version": 1, "payload": "hello"},
         "expect": {"ok": {"size": 5}}},
        {"unit": unit, "kind": "ok", "input": {"packet_type": "Command", "version": 1, "payload": "go"},
         "expect": {"ok": {"size": 2}}},
        {"unit": unit, "kind": "nok", "input": {"packet_type": "Heartbeat", "version": 0, "payload": "a"},
         "expect": {"err": "E_VERSION"}},
        {"unit": unit, "kind": "nok", "input": {"packet_type": "Data", "version": 2, "payload": "a"},
         "expect": {"err": "E_VERSION"}},
        {"unit": unit, "kind": "nok", "input": {"packet_type": "Command", "version": 1, "payload": ""},
         "expect": {"err": "E_PAYLOAD"}},
    ]
    if extra_invalid_enum:
        items.append({
            "unit": unit, "kind": "nok",
            "input": {"packet_type": "InvalidType", "version": 1, "payload": "a"},
            "expect": {"err": "E_VERSION"},
        })
    return items


# ---- 1. Pre-cases S1-S3 contract gate (catches maxLength before any plan:cases call) -------------------------

def test_pre_cases_gate_catches_unsupported_schema_keyword_before_cases(tmp_path):
    transport = ScriptedTransport(planner={
        "CONTRACT": [_codec_contract(with_max_length=True), _codec_contract(with_max_length=False)],
        "CASES": {"cases": _codec_cases("codec_rust")},
    })
    planner = _planner(tmp_path, transport, review=False)
    card = planner.draft("Build a telemetry packet codec.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit
    modes = [mode for mode, _ in transport.seen]
    assert modes == ["CONTRACT", "CONTRACT", "CASES"], modes
    second_contract_user = transport.payloads[1]["messages"][1]["content"]
    assert "maxLength" in second_contract_user and "AMBIGUOUS_WIRE_ENCODING" in second_contract_user


# ---- 2. Surgical invalid-extra case pruning (no extra LLM round, passing units untouched) --------------------

def test_surgical_pruning_drops_schema_invalid_extra_case_without_recalling_llm(tmp_path):
    transport = ScriptedTransport(planner={
        "CONTRACT": _codec_contract(with_max_length=False, include_wrapper=True),
        "CASES": {"cases": _codec_cases("codec_rust") + _codec_cases("codec_python", extra_invalid_enum=True)},
    })
    planner = _planner(tmp_path, transport, review=False)
    card = planner.draft("Build a cross-language telemetry packet codec.")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit
    modes = [mode for mode, _ in transport.seen]
    # Single CONTRACT + single CASES batch: zero wasted revision rounds!
    assert modes == ["CONTRACT", "CASES"], modes
    assert any("Dropped 1 schema-invalid extra case" in n and "codec_python" in n
               for n in card.checks.get("notes", [])), card.checks


# ---- 3. Hybrid role split & effort bounding ------------------------------------------------------------------

def test_hybrid_role_split_and_cases_model_override_bounds_effort(tmp_path, monkeypatch):
    monkeypatch.delenv("POLYFAX_PLANNER_MODEL", raising=False)
    monkeypatch.delenv("POLYFAX_CASES_MODEL", raising=False)
    monkeypatch.delenv("POLYFAX_PLANNER_REASONING_EFFORT", raising=False)

    assert cases_model() == FLASH
    transport = ScriptedTransport(planner=planner_replies())
    with pytest.raises(SystemExit) as done:
        cli.main(["--project", str(tmp_path / "default"), "plan", "Check a quota."], transport)
    assert done.value.code == 0
    contract_p = [p for p in transport.payloads if "MODE: CONTRACT" in p["messages"][1]["content"]]
    cases_p = [p for p in transport.payloads if "MODE: CASES" in p["messages"][1]["content"]]
    assert contract_p and contract_p[0]["model"] == PRO and contract_p[0]["reasoning_effort"] == "low"
    assert cases_p and cases_p[0]["model"] == FLASH and cases_p[0]["thinking"] == {"type": "disabled"}
    assert cases_p[0]["temperature"] == 0.0 and cases_p[0]["response_format"] == {"type": "json_object"}

    # Even if user overrides --cases-model deepseek-v4-pro while planner effort is high, cases stays bounded at low.
    monkeypatch.setenv("POLYFAX_PLANNER_REASONING_EFFORT", "high")
    override_transport = ScriptedTransport(planner=planner_replies())
    with pytest.raises(SystemExit) as done2:
        cli.main(["--project", str(tmp_path / "override"), "plan", "Check a quota.",
                  "--cases-model", PRO], override_transport)
    assert done2.value.code == 0
    c_pro = [p for p in override_transport.payloads if "MODE: CONTRACT" in p["messages"][1]["content"]][0]
    k_pro = [p for p in override_transport.payloads if "MODE: CASES" in p["messages"][1]["content"]][0]
    assert c_pro["model"] == PRO and c_pro["reasoning_effort"] == "high"
    assert k_pro["model"] == PRO and k_pro["reasoning_effort"] == "low"


# ---- 4. Live SSE heartbeats & planner_budget_update on reserve, settle, and TRUNCATED_JSON abort -------------

def test_planner_budget_updates_emit_on_reserve_settle_and_truncated_abort(tmp_path, monkeypatch):
    monkeypatch.setattr(deepseek_provider, "PULSE_SECONDS", 0.08)

    class TruncatingContract:
        def complete(self, payload):
            time.sleep(0.22)
            return Completion("", 1200, 0, 16384, "length", 16384)

    studio = Studio(tmp_path / "projects", transport=TruncatingContract(), planner_daily_cap_usd=1.5)
    client = TestClient(create_app(studio, token="t"), base_url=BASE, headers=HEADERS)
    try:
        project = client.post("/api/v1/projects", json={}).json()["project_id"]
        resp = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."})
        assert resp.status_code >= 400 and "TRUNCATED_JSON" in resp.text

        raw = client.get(f"/api/v1/projects/{project}/events", params={"follow": False}).text
        events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
        types = [e["type"] for e in events]
        assert "plan_initiated" in types
        assert "heartbeat" in types
        assert "planner_budget_update" in types
        assert "plan_failed" in types

        budget_events = [e["data"] for e in events if e["type"] == "planner_budget_update"]
        assert any(b["planner_reserved_usd"] > 0 for b in budget_events), "reserve hold should be broadcast live"
        assert budget_events[-1]["planner_spent_usd"] > 0, "settled USD must be > 0 even after TRUNCATED_JSON abort"
        assert budget_events[-1]["planner_reserved_usd"] == 0.0

        # Project view on reload matches exact SQLite-reconciled settled spend.
        view = client.get(f"/api/v1/projects/{project}").json()
        assert view["planner_spent_usd"] == pytest.approx(budget_events[-1]["planner_spent_usd"])
        assert view["planner_spent_today"] == pytest.approx(budget_events[-1]["planner_spent_usd"])
    finally:
        studio.close()


# ---- 5. Playwright browser test: mid-plan live logs & Top-Bar Planner spend HUD update -----------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_browser_shows_live_planner_logs_and_spend_mid_plan(tmp_path, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(deepseek_provider, "PULSE_SECONDS", 0.2)
    monkeypatch.setattr("polyfax_agent.web.app.JOB_WAIT_SECONDS", 0.3)

    contract_done = threading.Event()
    release_cases = threading.Event()
    replies = planner_replies()

    class StagedTransport:
        def complete(self, payload):
            user = payload["messages"][1]["content"]
            if "MODE: CONTRACT" in user:
                time.sleep(0.55)
                contract_done.set()
                return Completion(json.dumps(replies["CONTRACT"]), 2000, 0, 5000, "stop", 2000)
            if "MODE: CASES" in user:
                assert release_cases.wait(15), "browser never observed mid-plan HUD update"
                return Completion(json.dumps(replies["CASES"]), 2000, 1500, 400, "stop", 0)
            return Completion(json.dumps({"answers": [], "parts": []}), 500, 400, 50, "stop", 0)

    port = _free_port()
    token = "hud-test-token"
    studio = Studio(tmp_path / "projects", transport=StagedTransport(), planner_daily_cap_usd=1.5)
    app = create_app(studio, token=token)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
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
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page_errors: list[str] = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(f"{base}/?token={token}", wait_until="networkidle")
            page.fill("#prompt", "Check a quota.")
            page.click("#send")

            # Wait until CONTRACT settles (while CASES is still blocked!) and verify live logs + non-zero HUD spend.
            assert contract_done.wait(10)
            page.wait_for_function(
                "() => { const t = document.getElementById('spend-readout')?.textContent || ''; "
                "return t.includes('Planner $0.0') && !t.startsWith('Planner $0.00 /'); }",
                timeout=8000,
            )
            mid_spend = page.locator("#spend-readout").inner_text()
            mid_log = page.locator("#log").inner_text()
            assert "Planner is drafting the contract" in mid_log
            assert "Planner reasoning (plan:contract," in mid_log or "Planner model call finished" in mid_log
            assert "Planner $0.00 /" not in mid_spend

            release_cases.set()
            page.wait_for_function(
                "() => document.body.innerText.includes('Action Card') || "
                "document.body.innerText.includes('READY_FOR_APPROVAL') || "
                "document.body.innerText.includes('Approve')",
                timeout=10000,
            )
            assert not page_errors, page_errors
            browser.close()
    finally:
        release_cases.set()
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()
