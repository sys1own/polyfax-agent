"""The web server end to end with a scripted model: security headers, admission, events, seals and the shell."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from support import QUOTA_RUST, ScriptedTransport, body
from test_planner_airgap import CANARY, ESCALATE, REPORT, escalation_replies, planner_replies

from polyfax_agent.control.deepseek_provider import Completion
from polyfax_agent.service.studio import Studio
from polyfax_agent.web.app import create_app

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo and python3")
TOKEN = "test-token"
# The unrevised report contract: nothing yet says what happens when nothing remains.
PLAIN_REPORT = """r = check_quota(input)
return Note(text="ok" if r.allowed else "no", headroom=r.remaining)"""
BASE = "http://127.0.0.1:8000"
WS = "ws://127.0.0.1:8000/api/v1/terminal/ws"


class WebTransport(ScriptedTransport):
    """Adds the architecture-note call, and an optional gate that holds one compile reply back."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hold: str | None = None
        self.held = threading.Event()
        self.release = threading.Event()

    def complete(self, payload):
        user = payload["messages"][1]["content"]
        if user.startswith("DESIGN"):
            return Completion(json.dumps({"markdown": "# Note\n\nOne unit."}), 100, 0, 10)
        completion = super().complete(payload)
        if self.hold and self.seen[-1] == ("COMPILE", self.hold):
            self.held.set()
            assert self.release.wait(30)
        return completion


def make(tmp_path, transport, token=TOKEN):
    studio = Studio(tmp_path / "projects", transport=transport)
    client = TestClient(create_app(studio, token=token), base_url=BASE, headers={"x-polyfax-token": TOKEN})
    return studio, client


def quota_transport():
    return WebTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})


def new_project(client) -> str:
    return client.post("/api/v1/projects", json={}).json()["project_id"]


def draft(client, project, message="Check a quota.", flow="chat"):
    response = client.post(f"/api/v1/plan/{flow}", json={"project_id": project, "message": message})
    assert response.status_code == 200, response.text
    return response.json()


def approval(project, card, **override):
    return {"project_id": project, "session_id": card["plan_session_id"],
            "blueprint_digest": card["blueprint_digest"], "assumptions_digest": card["assumptions_digest"],
            "approved_assumption_ids": [a["id"] for a in card["assumptions"]], "budget_cap_usd": 0.75, **override}


def events(client, project, after=0, **headers) -> list[dict]:
    response = client.get(f"/api/v1/projects/{project}/events", params={"after": after, "follow": False},
                          headers=headers)
    assert response.status_code == 200
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-cache, no-transform"
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def build(studio, client, project):
    card = draft(client, project)["card"]
    launched = client.post("/api/v1/runs", json=approval(project, card))
    assert launched.status_code == 200, launched.text
    run_id = launched.json()["run_id"]
    studio.runs.wait(run_id)
    return card, run_id


def test_headers_token_and_origin_are_enforced(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    page = client.get("/")
    policy = page.headers["content-security-policy"]
    assert page.status_code == 200 and "script-src 'self'" in policy and "style-src 'self'" in policy
    assert "unsafe" not in policy and "connect-src 'self' ws://127.0.0.1:* ws://localhost:*" in policy
    assert page.headers["x-frame-options"] == "DENY"
    for asset in ("/favicon.ico", "/static/favicon.svg", "/static/favicon-32x32.png", "/static/polyfax-emblem.svg",
                  "/static/app.js", "/static/styles.css"):
        assert client.get(asset).status_code == 200, asset

    bare = TestClient(client.app, base_url=BASE)
    assert bare.get("/api/v1/capabilities").status_code == 401
    assert bare.get("/api/v1/capabilities", headers={"x-polyfax-token": "wrong"}).status_code == 401
    assert bare.get("/?token=wrong").status_code == 401
    opened = bare.get(f"/?token={TOKEN}", follow_redirects=False)
    cookie = opened.headers["set-cookie"].lower()
    assert opened.status_code == 303 and "httponly" in cookie and "samesite=strict" in cookie
    assert bare.get("/api/v1/capabilities").status_code == 200

    assert client.get("/api/v1/capabilities", headers={"host": "evil.example"}).status_code == 403
    foreign = client.post("/api/v1/projects", json={}, headers={"origin": "http://evil.example"})
    assert foreign.status_code == 403
    assert client.get("/api/v1/projects/p_0000000000").status_code == 404
    assert client.get("/api/v1/projects/../secrets").status_code == 404
    assert client.post("/api/v1/plan/chat", json={"nonsense": 1}).status_code == 400
    caps = client.get("/api/v1/capabilities").json()
    assert caps["frozen_core_root_0x19"] and caps["max_run_usd"] > 0 and len(caps["gates"]) == 5


@needs
def test_planning_never_builds_and_admission_fails_closed(tmp_path):
    transport = quota_transport()
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card = draft(client, project)["card"]
    assert card["card_state"] == "READY_FOR_APPROVAL"
    direct = draft(client, new_project(client), flow="direct")["card"]
    assert direct["card_state"] == "AWAITING_ASSUMPTIONS_APPROVAL"
    assert {mode for mode, _ in transport.seen} == {"CONTRACT", "CASES"}
    assert not (tmp_path / "projects" / project / ".polyfax" / "runs").exists()

    def refused(status, **override):
        response = client.post("/api/v1/runs", json=approval(project, card, **override))
        assert response.status_code == status, response.text

    refused(400, blueprint_digest=None)
    refused(400, budget_cap_usd=None)
    refused(400, budget_cap_usd=10_000)
    refused(409, blueprint_digest="f" * 64)
    refused(409, approved_assumption_ids=[])

    session = card["plan_session_id"]
    edited = client.patch(f"/api/v1/plan/{session}/card", json={
        "project_id": project,
        "assumptions": [{"id": card["assumptions"][0]["id"], "statement": "Amount is validated before the limit."}]})
    stale = edited.json()["card"]
    assert stale["card_state"] == "STALE_EDITED" and stale["blueprint_digest"] is None
    refused(409)
    fresh = client.post(f"/api/v1/plan/{session}/reaudit", json={"project_id": project}).json()["card"]
    assert fresh["assumptions_digest"] != card["assumptions_digest"]
    refused(409)
    assert not (tmp_path / "projects" / project / ".polyfax" / "runs").exists()
    studio.close()


def test_infeasible_specification_is_certified_without_building(tmp_path):
    bound = [{"id": "low", "lhs": [{"var": "size", "coeff": 1}], "op": ">=", "rhs": 96, "source": "USER_EXPLICIT"},
             {"id": "high", "lhs": [{"var": "size", "coeff": 1}], "op": "<=", "rhs": 64, "source": "USER_EXPLICIT"}]
    transport = WebTransport(planner={"CONTRACT": {"title": "frame", "types": {}, "units": [], "constraints": bound}})
    _, client = make(tmp_path, transport)
    project = new_project(client)
    view = draft(client, project, "size at least 96 and at most 64", "direct")
    assert view["card"]["card_state"] == "INFEASIBLE"
    refused = client.post("/api/v1/runs", json=approval(project, view["card"], blueprint_digest="a" * 64,
                                                        assumptions_digest="b" * 64))
    assert refused.status_code == 422
    run = client.get(f"/api/v1/projects/{project}/runs/{view['run_id']}").json()
    assert run["exit_code"] == 2 and run["group"] == "INFEASIBLE PROOF" and run["spent_usd"] == 0
    assert run["certificates"][0]["mus_clause_ids"] and run["sealed"]
    assert client.get(f"/api/v1/projects/{project}/runs/{view['run_id']}/audit").status_code == 200
    assert [mode for mode, _ in transport.seen] == ["CONTRACT", "VERIFY_CONTRADICTION"]


@needs
def test_build_streams_replays_seals_and_refuses_tampering(tmp_path):
    transport = quota_transport()
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    client.post(f"/api/v1/projects/{project}/uploads", files={"file": ("limits.md", b"# Limits\nUse whole units.\n")})
    _, run_id = build(studio, client, project)
    runs = f"/api/v1/projects/{project}/runs/{run_id}"
    view = client.get(runs).json()
    assert view["exit_code"] == 0 and view["group"] == "CERTIFIED" and view["tcb_tier"] and view["sealed"]
    assert view["budget_cap_usd"] == 0.75 and view["certificate_digest_0x0c"]
    reloaded = client.get(f"/api/v1/projects/{project}").json()
    assert reloaded["run"]["budget_cap_usd"] == 0.75 and reloaded["project"]["budget_cap_usd"] == 0.75

    seen = events(client, project)
    kinds = [e["type"] for e in seen]
    mine = [e for e in seen if e["run_id"] == run_id]
    assert mine[0]["type"] == "run_initiated" and mine[0]["data"]["text"].startswith("INIT_LOCK 0x07 verified")
    assert mine[-1]["type"] == "run_finished" and "gates" in kinds and "wave_commit" in kinds
    assert len({(e["run_id"], e["event_id"]) for e in seen}) == len(seen)
    middle = seen[len(seen) // 2]["event_id"]
    rest = events(client, project, **{"last-event-id": str(middle)})
    assert [e["event_id"] for e in rest] == [e["event_id"] for e in seen if e["event_id"] > middle]

    audit = client.get(f"{runs}/audit").json()
    assert audit["ok"] if "ok" in audit else audit["manifest_digest_0x15"]
    files = client.get(f"{runs}/files").json()["files"]
    rust = next(f["path"] for f in files if f["path"].endswith(".rs"))
    assert "used" in client.get(f"{runs}/file", params={"path": rust}).json()["text"]
    assert client.get(f"{runs}/file", params={"path": "../run.json"}).status_code == 404
    assert "+++ b/" in client.get(f"{runs}/diff").json()["diff"]
    assert client.get(f"{runs}/documents/dossier").json()["sealed"] is True
    assert client.get(f"{runs}/documents/spec").json()["sealed"] is False
    evidence = client.get(f"{runs}/evidence").json()
    assert evidence["chain_verified"] and evidence["ledger"] and evidence["oracle_pack"]
    note = client.post(f"{runs}/spec", json={}).json()
    assert note["text"].startswith("> Unsealed")
    exported = client.post(f"{runs}/export", json={"mode": "archive"}).json()
    assert client.get(f"{runs}/export/{exported['download']}").content[:2] == b"PK"

    # The builder's model calls never saw the chat or the upload.
    builder = [p for p in transport.payloads if p["messages"][0]["content"].startswith("POLYFAX COMPILER")]
    assert builder and all("Use whole units" not in json.dumps(p) for p in builder)

    dossier = tmp_path / "projects" / project / ".polyfax" / "runs" / run_id / "BUILD_DOSSIER.md"
    original = dossier.read_bytes()
    dossier.write_bytes(original[:-2] + b"X" + original[-1:])
    for path in ("audit", "diff", "files", "documents/dossier", f"export/{exported['download']}"):
        response = client.get(f"{runs}/{path}")
        assert response.status_code == 422, path
    assert client.post(f"{runs}/export", json={"mode": "archive"}).status_code == 422
    assert client.post(f"{runs}/verify").status_code == 422
    dossier.write_bytes(original)
    assert client.get(f"{runs}/audit").status_code == 200
    studio.close()


@needs
def test_air_gap_pause_and_resume_buy_nothing_twice(tmp_path):
    replies = escalation_replies()
    transport = WebTransport(planner=replies,
                             compile={"check_quota": body(QUOTA_RUST), "report": body(PLAIN_REPORT)})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card = draft(client, project, f"Check a quota and report it. {CANARY} is only chat.")["card"]
    if card["card_state"] == "NEEDS_CLARIFICATION":
        card = client.post("/api/v1/plan/chat", json={"project_id": project, "session_id": card["plan_session_id"],
                                                      "message": "Use no."}).json()["card"]
    transport.hold = "check_quota"
    run_id = client.post("/api/v1/runs", json=approval(project, card)).json()["run_id"]
    assert transport.held.wait(30)
    # The launch is visible before the first model reply has come back.
    assert events(client, project)[-1]["type"] in ("model_call", "unit", "mode")
    assert any(e["type"] == "run_initiated" for e in events(client, project))
    assert client.post("/api/v1/runs", json=approval(project, card)).status_code == 409
    assert client.delete(f"/api/v1/projects/{project}").status_code == 409
    runs = f"/api/v1/projects/{project}/runs/{run_id}"
    assert client.post(f"{runs}/halt", json={"action": "pause"}).status_code == 200
    transport.release.set()
    studio.runs.wait(run_id)
    paused = client.get(runs).json()
    assert paused["verdict"] == "OPERATOR_PAUSED" and paused["group"] == "CHECKPOINTED" and paused["resumable"]

    transport.hold = None
    lowered = client.post("/api/v1/runs", json={"project_id": project, "resume_run_id": run_id,
                                                "budget_cap_usd": 0.10})
    assert lowered.status_code == 400 and "never lower" in lowered.json()["error"]["message"]
    resumed = client.post("/api/v1/runs", json={"project_id": project, "resume_run_id": run_id,
                                                "budget_cap_usd": 0.75})
    assert resumed.status_code == 200 and resumed.json()["budget_cap_usd"] == 0.75
    studio.runs.wait(run_id)
    assert client.get(runs).json()["exit_code"] == 0
    assert [key for mode, key in transport.seen if mode == "COMPILE"] == ["check_quota", "report"]
    builder = [p for p in transport.payloads if p["messages"][0]["content"].startswith("POLYFAX COMPILER")]
    assert builder and all(CANARY not in json.dumps(p) for p in builder)
    studio.close()


@needs
def test_escalation_is_answered_with_a_revision_card(tmp_path):
    transport = WebTransport(planner=escalation_replies(),
                             compile={"check_quota": body(QUOTA_RUST), "report": [ESCALATE, body(REPORT)]})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card, run_id = build(studio, client, project)
    runs = f"/api/v1/projects/{project}/runs/{run_id}"
    paused = client.get(runs).json()
    assert paused["group"] == "ESCALATION PAUSED" and paused["certificate_tag"] == 0x27
    revision = client.post(f"/api/v1/plan/{card['plan_session_id']}/escalation", json={
        "project_id": project, "run_id": run_id, "answer": "Use full when nothing remains."}).json()["card"]
    assert revision["entry_flow"] == "ESCALATION_REVISION"
    resumed = client.post("/api/v1/runs", json=approval(project, revision, resume_run_id=run_id))
    assert resumed.status_code == 200, resumed.text
    studio.runs.wait(run_id)
    assert client.get(runs).json()["exit_code"] == 0
    assert [key for mode, key in transport.seen if mode == "COMPILE"] == ["check_quota", "report", "report"]
    studio.close()


def test_trash_restore_and_uploads(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    project = new_project(client)
    assert client.delete(f"/api/v1/projects/{project}").status_code == 200
    assert client.get("/api/v1/projects").json()["projects"] == []
    assert client.post(f"/api/v1/projects/{project}/restore").status_code == 200
    assert client.get("/api/v1/projects").json()["projects"][0]["project_id"] == project

    uploads = f"/api/v1/projects/{project}/uploads"
    leak = b'KEY = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"\n'
    assert client.post(uploads, files={"file": ("leak.py", leak)}).status_code == 422
    assert client.post(uploads, files={"file": ("big.md", b"a" * (2 * 1024 * 1024 + 1))}).status_code == 400
    kept = client.post(uploads, files={"file": ("../../notes.md", b"# Notes\n")}).json()
    assert [f["name"] for f in kept["files"]] == ["notes.md"] and kept["tokens_used"] > 0
    assert client.delete(f"{uploads}/notes.md").json()["files"] == []


def read_until(socket, marker: str, seconds: float = 20.0) -> str:
    seen, end = "", time.time() + seconds
    while marker not in seen and time.time() < end:
        seen += socket.receive_text()
    return seen


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX shell")
def test_terminal_runs_commands_with_credentials_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-must-not-appear")
    monkeypatch.setenv("SOME_SERVICE_TOKEN", "also-hidden")
    studio, client = make(tmp_path, ScriptedTransport())
    project = new_project(client)
    with client.websocket_connect(f"{WS}?project_id={project}&cols=120&rows=20") as socket:
        socket.send_json({"type": "input", "data": 'echo "KEY=[$DEEPSEEK_API_KEY$SOME_SERVICE_TOKEN]"; pwd\r'})
        seen = read_until(socket, f"projects/{project}\r\n")
        assert "KEY=[]" in seen and f"projects/{project}" in seen
        assert "sk-must-not-appear" not in seen and "also-hidden" not in seen
        socket.send_json({"type": "resize", "cols": 90, "rows": 30})
        socket.send_json({"type": "input", "data": "stty size; echo done-$((1+1))\r"})
        assert "30 90" in read_until(socket, "done-2")
    bare = TestClient(client.app, base_url=BASE)
    with pytest.raises(WebSocketDisconnect) as closed, bare.websocket_connect(WS) as socket:
        socket.receive_text()
    assert closed.value.code == 4403
    studio.close()


def test_serve_command_is_wired():
    shown = subprocess.run([sys.executable, "-m", "polyfax_agent.cli", "serve", "--help"],
                           capture_output=True, text=True, check=True).stdout
    for option in ("--projects-dir", "--provider", "--pricing", "--host", "--port", "--open"):
        assert option in shown


def test_the_vault_routes_are_not_taken_for_a_plan_session(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    project = new_project(client)
    listed = client.get("/api/v1/plan/vault", params={"project_id": project})
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"items": [], "count": 0, "active_count": 0, "total_tokens": 0, "active_tokens": 0,
                             "pool_tokens": 24_000}
    assert client.get(f"/api/v1/projects/{project}").json()["context"]["vault"] == listed.json()
    assert client.get("/static/vault.js").status_code == 200
    extra = client.post("/api/v1/plan/vault/bundle-github", json={"repo_url": "x", "shell": "sh"})
    assert extra.status_code == 400 and extra.json()["error"]["code"] == "MALFORMED_REQUEST"
