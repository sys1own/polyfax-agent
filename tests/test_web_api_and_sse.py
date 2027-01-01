"""The web server end to end with a scripted model: security headers, admission, events, seals and the shell."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from support import (
    QUOTA_RUST,
    TAKE_BOUNDARY_CASES,
    TAKE_RUST,
    TAKE_TYPES,
    TAKE_UNIT,
    TAKE_WEAK_CASES,
    ScriptedTransport,
    body,
    take_replies,
    user_text,
)
from test_extension_builds import NOTE_PYTHON, add_note_replies
from test_planner_airgap import CANARY, ESCALATE, REPORT, TYPES, escalation_replies, planner_replies

from polyfax_agent import cli
from polyfax_agent.control import credentials, deepseek_provider
from polyfax_agent.control.deepseek_provider import Completion, DeepSeekTransport
from polyfax_agent.overlay.workspace import clone_tree
from polyfax_agent.schemas.errors import ProviderError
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
        user = user_text(payload)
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
    assert {mode for mode, _ in transport.seen} == {"CONTRACT", "CASES", "REVIEW"}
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
    for option in ("--projects-dir", "--provider", "--pricing", "--host", "--port", "--open",
                   "--allow-cloud-preview", "--allow-origin"):
        assert option in shown


def test_the_vault_routes_are_not_taken_for_a_plan_session(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    project = new_project(client)
    listed = client.get("/api/v1/plan/vault", params={"project_id": project})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["items"] == [] and body["count"] == 0 and body["active_count"] == 0
    assert body["total_tokens"] == 0 and body["active_tokens"] == 0 and body["pool_tokens"] == 24_000
    assert body["attached_projects"] == [] and body["attachable_projects"] == []
    assert body["total_active_tokens"] == 0 and body["vault_token_budget"] == 24_000
    scoped = client.get(f"/api/v1/projects/{project}/vault")
    assert scoped.status_code == 200 and scoped.json()["project_id"] == project
    assert scoped.json()["files"] == [] and scoped.json()["attached_projects"] == []
    assert client.get(f"/api/v1/projects/{project}").json()["context"]["vault"] == body
    assert client.get("/static/vault.js").status_code == 200
    extra = client.post("/api/v1/plan/vault/bundle-github", json={"repo_url": "x", "shell": "sh"})
    assert extra.status_code == 400 and extra.json()["error"]["code"] == "MALFORMED_REQUEST"


# ---- the DeepSeek key -------------------------------------------------------------------------------------

SESSION_KEY = "sk-session-0123456789abcdefWXYZ"
KEY_URL = "/api/v1/session/api-key"


@pytest.fixture
def no_key(monkeypatch):
    """No key in the shell and none remembered from a .env; both are restored afterwards."""
    for name in credentials.KEY_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(credentials, "_dotenv_key", "")


def key_state(client) -> tuple:
    caps = client.get("/api/v1/capabilities").json()
    assert caps["deepseek_configured"] == caps["api_key_configured"]
    return caps["api_key_configured"], caps["key_source"]


def files_holding(root, secret: str) -> list:
    return [p for p in root.rglob("*") if p.is_file() and secret.encode() in p.read_bytes()]


@pytest.mark.parametrize("text, key", [
    ("DEEPSEEK_API_KEY=sk-plain", "sk-plain"),
    ('# note\nOTHER=1\nexport DEEPSEEK_API_KEY="sk-quoted"  # mine\n', "sk-quoted"),
    ("DEEPSEEK_API = 'sk-short-name' \r\n", "sk-short-name"),
    ("DEEPSEEK_API=sk-second\nDEEPSEEK_API_KEY=sk-first # comment", "sk-first"),
    ("DEEPSEEK_API_KEY=\nDEEPSEEK_API_KEY=two words\nPOLYFAX_WEB_TOKEN=x", ""),
])
def test_dotenv_parsing(text, key):
    assert credentials.parse_dotenv(text) == key


def test_dotenv_is_a_fallback_that_never_overrides_the_shell(tmp_path, monkeypatch, no_key):
    credentials.load_dotenv([tmp_path / "absent", tmp_path])
    assert credentials.process_key() == ("", "none")
    (tmp_path / "parent").mkdir()
    (tmp_path / "parent" / ".env").write_text("DEEPSEEK_API_KEY=sk-from-file\n", encoding="utf-8")
    (tmp_path / "binary").mkdir()
    (tmp_path / "binary" / ".env").write_bytes(b"\xff\xfe\x00")
    credentials.load_dotenv([tmp_path / "binary", tmp_path, tmp_path / "parent"])
    assert credentials.process_key() == ("sk-from-file", "dotenv")
    assert not set(credentials.KEY_NAMES) & set(os.environ), "a .env key is not exported to child processes"
    _, client = make(tmp_path, ScriptedTransport())
    assert key_state(client) == (True, "dotenv")
    monkeypatch.setenv("DEEPSEEK_API", "sk-from-shell")
    assert credentials.process_key() == ("sk-from-shell", "env") and key_state(client) == (True, "env")


@pytest.mark.parametrize("where", ["working directory", "projects parent", "shell", "nowhere"])
def test_serve_reports_the_key_at_startup_without_printing_it(tmp_path, monkeypatch, capsys, no_key, where):
    started = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.update(kwargs))
    monkeypatch.delenv("WEB_HOST", raising=False)
    cwd = tmp_path / "cwd"
    (tmp_path / "data").mkdir()
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    secret = "sk-startup-0123456789abcdef"
    if where == "shell":
        monkeypatch.setenv("DEEPSEEK_API_KEY", secret)
    elif where != "nowhere":
        target = cwd if where == "working directory" else tmp_path / "data"
        (target / ".env").write_text(f"DEEPSEEK_API_KEY='{secret}'\n", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        cli.main(["serve", "--projects-dir", str(tmp_path / "data" / "projects")])
    out = capsys.readouterr().out
    assert stopped.value.code == 0 and started["host"] == "127.0.0.1"
    expected = {"working directory": "configured (source: .env)", "projects parent": "configured (source: .env)",
                "shell": "configured (source: env)", "nowhere": "NOT SET (deterministic --design runs work"}[where]
    assert f"DeepSeek API key: {expected}" in out
    assert secret not in out and secret[-6:] not in out and "Cloud preview" not in out


def test_serve_announces_cloud_preview_and_refuses_a_bad_origin(tmp_path, monkeypatch, capsys, no_key):
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: None)
    monkeypatch.setenv("WEB_HOST", "cs-1-default.cs-us-east1.cloudshell.dev")
    monkeypatch.setenv("POLYFAX_WEB_TOKEN", TOKEN)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["serve", "--port", "8000", "--allow-cloud-preview", "--allow-origin", "https://dev.example.com"])
    out = capsys.readouterr().out
    assert "Cloud preview mode:" in out and "access token is still required" in out
    assert f"https://8000-cs-1-default.cs-us-east1.cloudshell.dev/?token={TOKEN}" in out
    assert "Also answering to: https://dev.example.com" in out
    with pytest.raises(SystemExit) as refused:
        cli.main(["serve", "--allow-origin", "dev.example.com/path"])
    assert refused.value.code == 5


def test_session_key_is_token_gated_held_in_memory_and_never_echoed(tmp_path, no_key):
    studio, client = make(tmp_path, ScriptedTransport())
    body_ = {"provider": "deepseek", "api_key": SESSION_KEY}
    bare = TestClient(client.app, base_url=BASE)
    for headers in ({}, {"x-polyfax-token": "wrong"}):
        assert bare.post(KEY_URL, json=body_, headers=headers).status_code == 401
        assert bare.delete(KEY_URL, headers=headers).status_code == 401
    assert client.post(KEY_URL, json=body_, headers={"origin": "http://evil.example"}).status_code == 403
    assert key_state(client) == (False, "none")

    saved = client.post(KEY_URL, json={**body_, "api_key": f"  {SESSION_KEY}\n"})
    assert saved.status_code == 200 and saved.json() == {"configured": True, "source": "session"}
    assert key_state(client) == (True, "session") and studio.keys.resolve() == (SESSION_KEY, "session")
    assert SESSION_KEY not in client.get("/api/v1/capabilities").text
    assert SESSION_KEY not in os.environ.values() and not files_holding(tmp_path, SESSION_KEY)

    for wrong in ({"provider": "other", "api_key": SESSION_KEY}, {"api_key": SESSION_KEY},
                  {"provider": "deepseek", "api_key": [SESSION_KEY]}, {"provider": "deepseek", SESSION_KEY: "x"},
                  {"provider": "deepseek", "api_key": "two words " + SESSION_KEY},
                  {"provider": "deepseek", "api_key": SESSION_KEY + "\u00e9"},
                  {"provider": "deepseek", "api_key": SESSION_KEY * 40}):
        refused = client.post(KEY_URL, json=wrong)
        assert refused.status_code == 400 and SESSION_KEY not in refused.text, wrong
    assert studio.keys.session == SESSION_KEY, "a refused key leaves the working one"

    cleared = client.delete(KEY_URL)
    assert cleared.json() == {"configured": False, "source": "none"} and key_state(client) == (False, "none")


def test_the_session_key_reaches_the_model_and_a_refusal_keeps_it_out_of_the_records(tmp_path, monkeypatch, no_key):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-shell-000000")
    sent = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["authorization"])
        return httpx.Response(int(status), json={"error": {"message": f"api key: ****{SESSION_KEY[-4:]} or "
                                                                      f"{SESSION_KEY} is invalid"}})

    opened = DeepSeekTransport.__init__

    def offline(self, *args, **kwargs):
        opened(self, *args, **kwargs)
        self._client = httpx.Client(base_url="https://model.invalid", headers=self._client.headers,
                                    transport=httpx.MockTransport(refuse))

    monkeypatch.setattr(DeepSeekTransport, "__init__", offline)
    studio, client = make(tmp_path, None)
    project = new_project(client)
    assert client.post(KEY_URL, json={"provider": "deepseek", "api_key": SESSION_KEY}).status_code == 200
    for status in ("401", "400"):
        refused = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."})
        assert refused.status_code == 502 and f"DeepSeek HTTP {status}" in refused.text
        seen = refused.text + client.get(f"/api/v1/projects/{project}").text + json.dumps(events(client, project))
        assert SESSION_KEY not in seen and SESSION_KEY[-4:] not in seen
    assert sent == [f"Bearer {SESSION_KEY}"] * 2, "a session key takes the place of the shell's"
    assert not files_holding(tmp_path, SESSION_KEY) and not files_holding(tmp_path, SESSION_KEY[-4:])
    client.delete(KEY_URL)
    client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Check a quota."})
    assert sent[-1] == "Bearer sk-from-shell-000000"
    studio.close()


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX shell")
def test_terminal_never_sees_a_session_or_dotenv_key(tmp_path, monkeypatch, no_key):
    (tmp_path / ".env").write_text("DEEPSEEK_API_KEY=sk-dotenv-must-not-appear\n", encoding="utf-8")
    credentials.load_dotenv([tmp_path])
    studio, client = make(tmp_path, ScriptedTransport())
    client.post(KEY_URL, json={"provider": "deepseek", "api_key": SESSION_KEY})
    with client.websocket_connect(f"{WS}?cols=200&rows=50") as socket:
        socket.send_json({"type": "input", "data": 'env; echo "KEY=[$DEEPSEEK_API_KEY$DEEPSEEK_API]"; '
                                                   "echo done-$((1+1))\r"})
        seen = read_until(socket, "done-2\r\n")
    assert "KEY=[]" in seen and SESSION_KEY not in seen and "sk-dotenv" not in seen
    studio.close()


def test_a_dotenv_file_is_not_copied_into_a_run(tmp_path):
    (tmp_path / "repo" / "sub").mkdir(parents=True)
    for name in (".env", "sub/.env", "sub/kept.py"):
        (tmp_path / "repo" / name).write_text("x", encoding="utf-8")
    clone_tree(tmp_path / "repo", tmp_path / "copy")
    assert [p.name for p in (tmp_path / "copy").rglob("*") if p.is_file()] == ["kept.py"]


# ---- preview and proxy addresses ----------------------------------------------------------------------------

PREVIEW = "8000-cs-123-default.cs-us-east1.cloudshell.dev"
UNTRUSTED = ("https://evil.example", "https://cloudshell.dev.evil.example", "https://evilcloudshell.dev", "null")


def test_default_server_refuses_preview_and_foreign_addresses(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    for host in (PREVIEW, "x.colab.dev", "evil.example"):
        assert client.get("/api/v1/capabilities", headers={"host": host}).status_code == 403
        assert client.get("/api/v1/capabilities", headers={"origin": f"https://{host}"}).status_code == 403
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(WS, headers={"origin": f"https://{host}"}):
            pass
    page = client.get("/api/v1/capabilities")
    assert "wss:" not in page.headers["content-security-policy"] and "socket_ticket" not in page.json()


def test_cloud_preview_is_opt_in_and_still_needs_the_token(tmp_path):
    studio = Studio(tmp_path / "projects", transport=ScriptedTransport())
    with pytest.raises(ValueError):
        create_app(studio, cloud_preview=True)
    app = create_app(studio, token=TOKEN, cloud_preview=True)
    token = {"x-polyfax-token": TOKEN}
    for host in (PREVIEW, "8000-abc-colab.googleusercontent.com", "8000-x.colab.googleusercontent.com",
                 "8000-m.prod.colab.dev", "127.0.0.1:8000", "localhost:8000"):
        hosted = TestClient(app, base_url=f"https://{host}")
        expected = 403 if host == "8000-abc-colab.googleusercontent.com" else 200
        assert hosted.get("/api/v1/capabilities", headers=token).status_code == expected, host
    hosted = TestClient(app, base_url=f"https://{PREVIEW}")
    assert hosted.get("/api/v1/capabilities").status_code == 401
    assert hosted.get("/api/v1/capabilities", headers={"x-polyfax-token": "wrong"}).status_code == 401
    assert hosted.post(KEY_URL, json={"provider": "deepseek", "api_key": SESSION_KEY}).status_code == 401

    same = {**token, "origin": f"https://{PREVIEW}", "sec-fetch-site": "same-origin"}
    assert hosted.post("/api/v1/projects", json={}, headers=same).status_code == 200
    for origin in (*UNTRUSTED, "https://other-cs-9.cloudshell.dev"):
        assert hosted.post("/api/v1/projects", json={}, headers={**token, "origin": origin}).status_code == 403, origin
    for host in ("evil.example", "cloudshell.dev.evil.example", "evilcloudshell.dev"):
        assert hosted.get("/api/v1/capabilities", headers={**token, "host": host}).status_code == 403, host

    # A proxy that rewrites Host to localhost leaves the preview address in Origin.
    local = TestClient(app, base_url=BASE, headers=token)
    assert local.post("/api/v1/projects", json={}, headers={"origin": f"https://{PREVIEW}"}).status_code == 200
    for origin in (*UNTRUSTED, f"http://{PREVIEW}"):
        assert local.post("/api/v1/projects", json={}, headers={"origin": origin}).status_code == 403, origin
    for site in ("same-site", "cross-site"):
        refused = local.get("/api/v1/capabilities", headers={"sec-fetch-site": site})
        assert refused.status_code == 403, site
    assert hosted.get("/", headers={"sec-fetch-site": "cross-site"}).status_code == 200  # a followed link

    policy = hosted.get("/").headers["content-security-policy"]
    assert "wss://*.cloudshell.dev" in policy and "unsafe" not in policy and " wss: " not in policy
    studio.close()


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX shell")
def test_preview_terminal_needs_the_token_and_the_page_ticket(tmp_path):
    studio = Studio(tmp_path / "projects", transport=ScriptedTransport())
    app = create_app(studio, token=TOKEN, cloud_preview=True)
    origin = {"origin": f"https://{PREVIEW}"}
    preview_ws = f"wss://{PREVIEW}/api/v1/terminal/ws"

    def refused(client, url, headers):
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(url, headers=headers) as socket:
            socket.receive_text()
        assert closed.value.code == 4403, (url, headers)

    browser = TestClient(app, base_url=f"https://{PREVIEW}")
    refused(browser, preview_ws, origin)
    assert browser.get(f"/?token={TOKEN}", follow_redirects=False).status_code == 303
    ticket = browser.get("/api/v1/capabilities").json()["socket_ticket"]
    assert ticket and ticket != TOKEN
    refused(browser, preview_ws, origin)  # the cookie alone, as another preview page would have it
    refused(browser, f"{preview_ws}?ticket=wrong", origin)
    refused(browser, f"{preview_ws}?ticket={ticket}", {"origin": "https://evil.example"})
    refused(browser, f"{preview_ws}?ticket={ticket}", {**origin, "sec-fetch-site": "same-site"})
    refused(TestClient(app, base_url=f"https://{PREVIEW}"), f"{preview_ws}?ticket={ticket}", origin)  # no token
    with browser.websocket_connect(f"{preview_ws}?ticket={ticket}", headers=origin) as socket:
        socket.send_json({"type": "input", "data": "echo up-$((2+3))\r"})
        assert "up-5" in read_until(socket, "up-5\r\n")
    studio.close()


def test_a_named_proxy_origin_is_allowed_exactly(tmp_path):
    studio = Studio(tmp_path / "projects", transport=ScriptedTransport())
    for bad in ("dev.example.com", "ftp://dev.example.com", "https://*.example.com", "https://a.example.com/x",
                "https://u@dev.example.com", "https://dev.example.com:port"):
        with pytest.raises(ValueError):
            create_app(studio, token=TOKEN, allow_origins=(bad,))
    app = create_app(studio, token=TOKEN, allow_origins=("https://dev.example.com:8443/",))
    token = {"x-polyfax-token": TOKEN}
    proxied = TestClient(app, base_url="https://dev.example.com:8443", headers=token)
    assert proxied.get("/api/v1/capabilities").status_code == 200
    assert TestClient(app, base_url=f"https://{PREVIEW}", headers=token).get("/").status_code == 403
    local = TestClient(app, base_url=BASE, headers=token)
    for origin, expected in (("https://dev.example.com:8443", 200), ("https://dev.example.com", 403),
                             ("http://dev.example.com:8443", 403), (f"https://{PREVIEW}", 403)):
        assert local.get("/api/v1/capabilities", headers={"origin": origin}).status_code == expected, origin
    assert "wss://dev.example.com:8443" in proxied.get("/").headers["content-security-policy"]
    studio.close()


# ---- a run always ends visibly ---------------------------------------------------------------------------------

class _Crashing(WebTransport):
    """Fails a compile with something the orchestrator does not handle, so it reaches the worker thread."""

    failure: type[BaseException] | None = RuntimeError

    def complete(self, payload):
        if self.failure and "MODE: COMPILE" in user_text(payload):
            raise self.failure(f"boom near {SESSION_KEY}")
        return super().complete(payload)


@needs
@pytest.mark.parametrize("failure", [RuntimeError, SystemExit])
def test_a_crashed_worker_is_logged_persisted_and_announced(tmp_path, caplog, no_key, failure):
    transport = _Crashing(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
    transport.failure = failure
    studio, client = make(tmp_path, transport)
    client.post(KEY_URL, json={"provider": "deepseek", "api_key": SESSION_KEY})
    project = new_project(client)

    at_the_end = []
    publish = studio.broker.publish

    def record(channel, run_id, kind, data=None):
        if kind == "run_failed":
            at_the_end.append((run_id in studio.runs._active, studio.runs.is_active(run_id)))
        return publish(channel, run_id, kind, data)

    studio.broker.publish = record
    _, run_id = build(studio, client, project)

    assert at_the_end == [(True, False)], "the terminal event goes out before the run leaves the table"
    assert not studio.runs._active and studio.runs.active_run(project) is None
    assert "Traceback (most recent call last)" in caplog.text and f"{failure.__name__}: boom" in caplog.text
    last = events(client, project)[-1]
    assert last["type"] == "run_failed" and failure.__name__ in last["data"]["text"]

    checkpoint = studio.store.project(project).state_db().load_checkpoint(run_id)
    assert checkpoint["status"] == "RUN_FAILED" and failure.__name__ in checkpoint["payload"]["error"]
    view = client.get(f"/api/v1/projects/{project}/runs/{run_id}").json()
    assert (view["verdict"], view["group"], view["exit_code"]) == ("RUN_FAILED", "FAILED", 5)
    assert view["resumable"] and not view["active"] and failure.__name__ in view["message"]
    assert client.get("/api/v1/projects").json()["projects"][0]["group"] == "FAILED"

    for url, sent in ((f"/api/v1/runs/{run_id}/stop", None), (f"/api/v1/runs/{run_id}/pause", None),
                      (f"/api/v1/projects/{project}/runs/{run_id}/halt", {"action": "stop"})):
        halted = client.post(url, json=sent)
        assert halted.status_code == 200, halted.text
        found = halted.json()
        assert found["already_inactive"] is True and found["status"] == found["verdict"] == "RUN_FAILED"
        assert failure.__name__ in found["error"]
    seen = caplog.text + json.dumps(events(client, project)) + json.dumps(view)
    assert SESSION_KEY not in seen and not files_holding(tmp_path, SESSION_KEY)

    transport.failure = None
    resumed = client.post("/api/v1/runs", json={"project_id": project, "resume_run_id": run_id,
                                                "budget_cap_usd": 0.75})
    assert resumed.status_code == 200, resumed.text
    studio.runs.wait(run_id)
    assert client.get(f"/api/v1/projects/{project}/runs/{run_id}").json()["verdict"] == "BUILD_CERTIFIED"
    studio.close()


@needs
def test_stop_on_a_finished_run_answers_with_where_it_ended(tmp_path):
    studio, client = make(tmp_path, quota_transport())
    project = new_project(client)
    _, run_id = build(studio, client, project)
    before = len(events(client, project))

    found = client.post(f"/api/v1/runs/{run_id}/stop")
    assert found.status_code == 200
    assert found.json() == {"run_id": run_id, "requested": "stop", "already_inactive": True,
                            "verdict": "BUILD_CERTIFIED", "status": "CERTIFIED", "error": ""}
    assert client.post(f"/api/v1/projects/{project}/runs/{run_id}/halt",
                       json={"action": "pause"}).json()["already_inactive"] is True
    assert len(events(client, project)) == before, "asking about a finished run writes nothing"

    for url in ("/api/v1/runs/run_000000000000/stop", "/api/v1/runs/nonsense/pause"):
        assert client.post(url).status_code == 404, url
    elsewhere = new_project(client)
    assert client.post(f"/api/v1/projects/{elsewhere}/runs/{run_id}/halt",
                       json={"action": "stop"}).status_code == 404
    assert TestClient(client.app, base_url=BASE).post(f"/api/v1/runs/{run_id}/stop").status_code == 401
    studio.close()


class _SilentModel:
    """A local server that accepts a request, sends the stream headers and one keep-alive, then says nothing."""

    def __init__(self):
        self.requests = 0
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(8)
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        self.held: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                peer, _ = self.socket.accept()
            except OSError:
                return
            self.requests += 1
            self.held.append(peer)
            peer.recv(65536)
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                         b"e\r\n: keep-alive\n\n\r\n")

    def close(self):
        for peer in [self.socket, *self.held]:
            peer.close()


@pytest.fixture
def silent_model(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = _SilentModel()
    yield server
    server.close()


@needs
def test_stop_aborts_a_call_that_has_gone_silent(tmp_path, silent_model):
    scripted = quota_transport()
    real = DeepSeekTransport(silent_model.url, api_key="dummy")

    class Silent:
        supports_cancel = True

        def complete(self, payload, cancel_event=None):
            if "MODE: COMPILE" in user_text(payload):
                return real.complete(payload, cancel_event)
            return scripted.complete(payload)

    studio, client = make(tmp_path, Silent())
    studio.runs.heartbeat_seconds = 0.2
    project = new_project(client)
    card = draft(client, project)["card"]
    run_id = client.post("/api/v1/runs", json=approval(project, card)).json()["run_id"]
    deadline = time.monotonic() + 30

    def waiting_on_the_model():
        return [e for e in events(client, project)
                if e["type"] == "heartbeat" and "call started" in e["data"]["text"]]

    while not waiting_on_the_model():
        assert time.monotonic() < deadline, "a silent call reports that it is still being waited for"
        time.sleep(0.05)
    assert waiting_on_the_model()[0]["data"]["text"].startswith("Still working")

    began = time.monotonic()
    assert client.post(f"/api/v1/runs/{run_id}/stop").json() == {"run_id": run_id, "requested": "stop"}
    studio.runs.wait(run_id, 20)
    assert time.monotonic() - began < 10 and not studio.runs.is_active(run_id)
    assert client.get(f"/api/v1/projects/{project}/runs/{run_id}").json()["verdict"] == "OPERATOR_STOPPED"
    assert events(client, project)[-1]["type"] == "run_finished", "nothing follows the terminal event"
    studio.close()


def test_a_silent_model_times_out_and_is_retried_a_bounded_number_of_times(silent_model, monkeypatch):
    monkeypatch.setattr(deepseek_provider, "ATTEMPTS", 2)
    transport = DeepSeekTransport(silent_model.url, api_key="dummy", idle_timeout=0.3)
    began = time.monotonic()
    with pytest.raises(ProviderError, match="unreachable after retries: ReadTimeout"):
        transport.complete({"model": "m"})
    assert silent_model.requests == 2 and time.monotonic() - began < 8
    limits = DeepSeekTransport("https://model.invalid", api_key="dummy")._client.timeout
    assert (limits.connect, limits.read) == (15.0, 120.0)


@needs
def test_a_follow_up_in_the_same_project_extends_the_certified_build(tmp_path):
    first, grown = planner_replies(), add_note_replies()
    transport = WebTransport(
        planner={"CONTRACT": first["CONTRACT"], "CASES": [first["CASES"], grown["CASES"]],
                 "EXTEND_CONTRACT": grown["EXTEND_CONTRACT"]},
        compile={"check_quota": body(QUOTA_RUST), "format_note": body(NOTE_PYTHON)})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    _, v1 = build(studio, client, project)
    [listed] = client.get(f"/api/v1/projects/{project}").json()["runs"]
    assert (listed["revision"], listed["certified"], listed["extendable"]) == (1, True, True)

    asked = {"project_id": project, "message": "Add a Python note formatter.", "extend_run_id": v1}
    response = client.post("/api/v1/plan/chat", json=asked)
    assert response.status_code == 200, response.text
    card = response.json()["card"]
    assert card["extension"]["parent_run_id"] == v1 and card["extension"]["pinned"] == ["check_quota"]
    assert [u["name"] for u in card["extension"]["added"]] == ["format_note"]
    v2 = client.post("/api/v1/runs", json=approval(project, card)).json()["run_id"]
    studio.runs.wait(v2)

    view = client.get(f"/api/v1/projects/{project}").json()
    assert [(r["run_id"], r["revision"], r["parent_run_id"]) for r in view["runs"]] == [(v1, 1, None), (v2, 2, v1)]
    assert view["run"]["run_id"] == v2 and view["run"]["exit_code"] == 0, view["run"]["message"]
    assert view["run"]["extension"]["lineage"]["parent_run_id"] == v1
    assert client.get(f"/api/v1/projects/{project}/runs/{v1}").json()["extension"] is None
    base = f"/api/v1/projects/{project}/runs/{v2}"
    listing = client.get(f"{base}/files").json()
    statuses = {f["path"]: f["status"] for f in listing["files"]}
    assert listing["extension"] and statuses["rust/src/units/check_quota.rs"] == "unchanged"
    assert statuses["py/units/format_note.py"] == "new"
    diff = client.get(f"{base}/diff").json()
    assert diff["extension"] and "+++ b/py/units/format_note.py" in diff["diff"]
    for run in (v1, v2):
        assert client.get(f"/api/v1/projects/{project}/runs/{run}/audit").status_code == 200

    # a parent with one altered byte is refused before anything is said or spent
    sealed = studio.store.run_dir(project, v1) / "BUILD_DOSSIER.md"
    sealed.write_bytes(sealed.read_bytes() + b" ")
    calls, said = len(transport.seen), len(view["chat"])
    refused = client.post("/api/v1/plan/chat", json={**asked, "message": "Add another."})
    assert refused.status_code == 422, refused.text
    assert len(transport.seen) == calls and len(client.get(f"/api/v1/projects/{project}").json()["chat"]) == said
    studio.close()


@needs
def test_only_a_certified_run_can_be_extended_over_the_api(tmp_path):
    wrong = body('Err("E_AMOUNT")')
    transport = WebTransport(planner=planner_replies(), compile={"check_quota": wrong}, patch={"check_quota": wrong})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    _, run_id = build(studio, client, project)
    calls = len(transport.seen)
    asked = {"project_id": project, "message": "Add a formatter.", "extend_run_id": run_id}
    for flow in ("chat", "direct"):
        response = client.post(f"/api/v1/plan/{flow}", json=asked)
        assert response.status_code == 400 and "certified" in response.json()["error"]["message"], response.text
    assert len(transport.seen) == calls
    [listed] = client.get(f"/api/v1/projects/{project}").json()["runs"]
    assert not listed["extendable"] and not listed["certified"]
    studio.close()


@needs
def test_an_escalation_inside_an_extension_is_answered_and_resumed(tmp_path):
    first, asked = planner_replies(), escalation_replies()
    report = asked["CONTRACT"]["units"][1]
    delta = {"title": "quota report", "summary": "Adds a report.", "add_types": {"Note": TYPES["Note"]},
             "add_units": [report], "modify_units": [], "remove_units": [], "assumptions": []}
    cases = [c for c in asked["CASES"]["cases"] if c["unit"] == "report"]
    transport = WebTransport(
        planner={"CONTRACT": first["CONTRACT"], "CASES": [first["CASES"], {"cases": cases}],
                 "EXTEND_CONTRACT": delta, "REVISE": asked["REVISE"]},
        compile={"check_quota": body(QUOTA_RUST), "report": [ESCALATE, body(REPORT)]})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    _, v1 = build(studio, client, project)
    card = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Add a report of the decision.",
                                                  "extend_run_id": v1}).json()["card"]
    v2 = client.post("/api/v1/runs", json=approval(project, card)).json()["run_id"]
    studio.runs.wait(v2)
    runs = f"/api/v1/projects/{project}/runs/{v2}"
    assert client.get(runs).json()["certificate_tag"] == 0x27

    revision = client.post(f"/api/v1/plan/{card['plan_session_id']}/escalation", json={
        "project_id": project, "run_id": v2, "answer": "Use full when nothing remains."}).json()["card"]
    assert revision["entry_flow"] == "ESCALATION_REVISION"
    assert revision["extension"]["parent_run_id"] == v1 and revision["extension"]["pinned"] == ["check_quota"]
    resumed = client.post("/api/v1/runs", json=approval(project, revision, resume_run_id=v2))
    assert resumed.status_code == 200, resumed.text
    studio.runs.wait(v2)
    done = client.get(runs).json()
    assert done["exit_code"] == 0, done["message"]
    assert done["extension"]["lineage"]["parent_run_id"] == v1
    assert [key for mode, key in transport.seen if mode == "COMPILE"] == ["check_quota", "report", "report"]
    assert client.get(f"{runs}/audit").status_code == 200
    studio.close()


@needs
def test_a_weak_new_unit_in_an_extension_is_enriched_without_touching_the_certified_core(tmp_path):
    first, taken = planner_replies(), take_replies(TAKE_BOUNDARY_CASES)
    delta = {"title": "quota and take", "summary": "Adds take.", "add_types": TAKE_TYPES, "add_units": [TAKE_UNIT],
             "modify_units": [], "remove_units": [], "assumptions": []}
    transport = WebTransport(
        planner={"CONTRACT": first["CONTRACT"], "CASES": [first["CASES"], {"cases": TAKE_WEAK_CASES}],
                 "EXTEND_CONTRACT": delta, "ENRICH": taken["ENRICH"]},
        compile={"check_quota": body(QUOTA_RUST), "take": body(TAKE_RUST)})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    _, v1 = build(studio, client, project)
    card = client.post("/api/v1/plan/chat", json={"project_id": project, "message": "Add take from a count.",
                                                  "extend_run_id": v1}).json()["card"]
    v2 = client.post("/api/v1/runs", json=approval(project, card)).json()["run_id"]
    studio.runs.wait(v2)
    weak = client.get(f"/api/v1/projects/{project}/runs/{v2}").json()
    assert weak["certificate_tag"] == 0x24, weak["message"]

    answer = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={})
    assert answer.status_code == 200, answer.text
    enriched = answer.json()["card"]
    assert enriched["card_state"] == "READY_FOR_APPROVAL", enriched["autospec_audit"]["findings"]
    assert enriched["extension"]["parent_run_id"] == v1 and enriched["extension"]["pinned"] == ["check_quota"]
    resumed = client.post("/api/v1/runs", json=approval(project, enriched, resume_run_id=v2))
    assert resumed.status_code == 200, resumed.text
    studio.runs.wait(v2)
    done = client.get(f"/api/v1/projects/{project}/runs/{v2}").json()
    assert done["verdict"] == "BUILD_CERTIFIED", done["message"]
    assert [r["name"] for r in done["extension"]["reused_units"]] == ["check_quota"]
    assert [key for mode, key in transport.seen if mode == "COMPILE"] == ["check_quota", "take"]
    assert client.get(f"/api/v1/projects/{project}/runs/{v2}/audit").status_code == 200
    studio.close()
