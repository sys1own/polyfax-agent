"""Regressions for the findings of the read-only live audit (PFX-01 to PFX-19)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from fixtures import LEDGER_10_FILES, write_tree
from support import QUOTA_PYTHON, QUOTA_RUST, ScriptedTransport, body, case, quota_design, run_build
from test_dossier_cli_export import cli
from test_planner_airgap import ESCALATE, REPORT, escalation_replies, planner_replies
from test_polyfax_verify_core import PATCHES, brownfield_design
from test_web_api_and_sse import (
    BASE,
    TOKEN,
    WebTransport,
    approval,
    build,
    draft,
    make,
    new_project,
    quota_transport,
)

from polyfax_agent.control import deepseek_provider
from polyfax_agent.control.deepseek_provider import DeepSeekTransport, Provider
from polyfax_agent.docs_writer.audit import audit_run
from polyfax_agent.export import packager
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import (
    CallCancelled,
    IntegrityError,
    PreflightError,
    ProviderError,
    SecurityError,
)
from polyfax_agent.storage.manifest import verify_manifest, write_manifest
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import frozen, leak_scanner, mutation_audit
from polyfax_agent.web.app import create_app

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "git", "python3")),
                           reason="needs cargo, git and python3")


# ---- PFX-01 and PFX-02: a tampered run is refused everywhere ------------------------------------------------

@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """One certified web build, copied afresh for every way of damaging it."""
    if not all(shutil.which(t) for t in ("cargo", "git", "python3")):
        pytest.skip("needs cargo, git and python3")
    root = tmp_path_factory.mktemp("built")
    studio, client = make(root, quota_transport())
    project = new_project(client)
    _, run_id = build(studio, client, project)
    studio.close()
    return root / "projects", project, run_id


def _copy(built, tmp_path):
    source, project, run_id = built
    shutil.copytree(source, tmp_path / "projects")
    home = tmp_path / "projects" / project / ".polyfax"
    return tmp_path / "projects" / project, home, home / "runs" / run_id, project, run_id


def _flip(path):
    data = bytearray(path.read_bytes())
    at = data.index(b"a")
    data[at] = ord("b")
    path.write_bytes(bytes(data))


def _sql(home, statement):
    with sqlite3.connect(home / "state.sqlite") as db:
        db.execute(statement)


DAMAGE = {
    "dossier": lambda home, run: _flip(run / "BUILD_DOSSIER.md"),
    "manifest": lambda home, run: _flip(run / "run_manifest.json"),
    "blueprint": lambda home, run: _flip(run / "blueprint.json"),
    "oracle_pack": lambda home, run: _flip(run / "oracle_pack.json"),
    "certificate": lambda home, run: _flip(run / "certificate.json"),
    "summary": lambda home, run: (run / "run_summary.json").write_text(
        json.dumps({"tcb_tier": "TIER_1_FORMAL_CHECKED", "verdict": "SPOOFED"})),
    "manifest_removed": lambda home, run: (run / "run_manifest.json").unlink(),
    "billing_row": lambda home, run: _sql(home, "UPDATE billing_hash_chain SET usd = usd + 0.0001 WHERE seq = 2"),
    "billing_truncated": lambda home, run: _sql(
        home, "DELETE FROM billing_hash_chain WHERE seq = (SELECT MAX(seq) FROM billing_hash_chain)"),
    "checkpoint": lambda home, run: _sql(
        home, "UPDATE run_checkpoints SET budget_cap_usd = 999.0, status = 'SPOOFED'"),
    "checkpoint_removed": lambda home, run: _sql(home, "DELETE FROM run_checkpoints"),
}


@pytest.mark.parametrize("name", list(DAMAGE))
def test_damage_is_exit_6_on_the_command_line_and_422_on_the_web(built, tmp_path, name):
    directory, home, run_dir, project, run_id = _copy(built, tmp_path)
    DAMAGE[name](home, run_dir)

    commands = [["audit", run_id], ["verify", run_id], ["diff", run_id],
                ["export", run_id, "--mode", "archive", "--out", str(tmp_path / "x.zip")], ["resume", run_id]]
    if name == "manifest_removed":
        # A directory without a manifest is no longer a sealed run, so each command refuses before auditing.
        commands = commands[:4]
    for command in commands:
        assert cli(directory, None, *command) == 6, command
    assert not (tmp_path / "x.zip").exists()

    studio, client = make(tmp_path, ScriptedTransport())
    runs = f"/api/v1/projects/{project}/runs/{run_id}"
    for path in ("audit", "diff", "files", "documents/dossier", "evidence", f"export/{run_id}_verified.zip"):
        assert client.get(f"{runs}/{path}").status_code == 422, path
    assert client.post(f"{runs}/verify").status_code == 422
    assert client.post(f"{runs}/export", json={"mode": "archive"}).status_code == 422
    assert client.post(f"{runs}/spec", json={}).status_code == 422
    resume = client.post("/api/v1/runs", json={"project_id": project, "resume_run_id": run_id,
                                               "budget_cap_usd": 1.0})
    assert resume.status_code == 422

    view = client.get(f"/api/v1/projects/{project}").json()
    assert view["project"]["tampered"] is True and view["project"]["group"] == "SECURITY HALT"
    run = view["run"]
    assert run["tampered"] and run["audit_ok"] is False and run["exit_code"] == 6 and not run["resumable"]
    assert run["verdict"] == "TAMPERED_SEAL_MISMATCH" and run["tcb_tier"] is None and run["certificates"] == []
    listed = client.get("/api/v1/projects").json()["projects"]
    assert [p["group"] for p in listed] == ["SECURITY HALT"]
    studio.close()


def test_an_untouched_build_is_intact_everywhere(built, tmp_path):
    directory, _, run_dir, project, run_id = _copy(built, tmp_path)
    assert cli(directory, None, "audit", run_id) == 0 and cli(directory, None, "verify", run_id) == 0
    studio, client = make(tmp_path, ScriptedTransport())
    view = client.get(f"/api/v1/projects/{project}").json()
    assert view["project"]["tampered"] is False and view["run"]["group"] == "CERTIFIED"
    assert view["run"]["tcb_tier"] and view["run"]["units"] and view["run"]["waves"]
    assert client.get(f"/api/v1/projects/{project}/runs/{run_id}/evidence").status_code == 200
    manifest = verify_manifest(run_dir)
    assert manifest["checkpoint_digest"] and "run_summary.json" in manifest["sealed_files"]
    studio.close()


def test_checkpoints_are_sealed_and_an_old_database_is_migrated(tmp_path):
    path = tmp_path / "state.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE run_checkpoints (run_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                   "blueprint_digest TEXT NOT NULL, completed_wave_ids TEXT NOT NULL, verified_uids TEXT NOT NULL, "
                   "wave_root_0x0e TEXT NOT NULL, budget_cap_usd REAL NOT NULL, payload TEXT NOT NULL)")
        db.execute("INSERT INTO run_checkpoints VALUES ('old','RUNNING','d','[]','[]','',1,'{}')")
    state = StateDB(path)
    with pytest.raises(IntegrityError, match="cannot be resumed"):
        state.load_checkpoint("old")
    assert state.load_checkpoint("old", legacy_ok=True)["checkpoint_digest"] is None
    state.save_checkpoint("new", status="RUNNING", blueprint_digest="d", completed_waves=[0], verified_uids=["u"],
                          wave_root="r", budget_cap_usd=1, payload={"mode": "GREENFIELD"})
    assert state.load_checkpoint("new")["budget_cap_usd"] == 1.0
    for column, value in (("status", "X"), ("completed_wave_ids", "[0,1]"), ("payload", "not json"),
                          ("budget_cap_usd", 2.0), ("wave_root_0x0e", "other")):
        with sqlite3.connect(path) as db:
            before = db.execute(f"SELECT {column} FROM run_checkpoints WHERE run_id='new'").fetchone()[0]
            db.execute(f"UPDATE run_checkpoints SET {column}=? WHERE run_id='new'", (value,))
        with pytest.raises(IntegrityError):
            state.load_checkpoint("new")
        with sqlite3.connect(path) as db:
            db.execute(f"UPDATE run_checkpoints SET {column}=? WHERE run_id='new'", (before,))
    assert state.load_checkpoint("new")


def _web_run(tmp_path, transport):
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    _, run_id = build(studio, client, project)
    base = f"/api/v1/projects/{project}"
    return studio, client, project, run_id, base, studio.store.project(project)


@needs
def test_a_paused_run_from_an_earlier_version_opens_but_does_not_resume(tmp_path):
    transport = WebTransport(planner=escalation_replies(), compile={"check_quota": body(QUOTA_RUST),
                                                                   "report": [ESCALATE, body(REPORT)]})
    studio, client, _, run_id, base, project = _web_run(tmp_path, transport)
    run_dir = project.run_dir(run_id)
    # What the previous version left behind: no checkpoint digest, in the row or in the manifest.
    with sqlite3.connect(project.state_db().path) as db:
        db.execute("UPDATE run_checkpoints SET checkpoint_digest=NULL")
    manifest = verify_manifest(run_dir)
    write_manifest(run_dir, run_id, manifest["verdict"], list(manifest["sealed_files"]),
                   {"exit_code": manifest["exit_code"], "dossier_digest_0x16": manifest["dossier_digest_0x16"]})
    view = client.get(base)
    assert view.status_code == 200, view.text
    run = view.json()["run"]
    assert run["group"] == "ESCALATION PAUSED" and run["tampered"] is False and run["resumable"] is False
    refused = client.post("/api/v1/runs", json={"project_id": base.rsplit("/", 1)[1], "resume_run_id": run_id,
                                                "budget_cap_usd": 0.5, "session_id": view.json()["project"]
                                                ["session_id"]})
    assert refused.status_code == 422 and "cannot be resumed" in refused.text
    studio.close()


@needs
def test_an_intact_run_from_another_core_is_refused_without_being_called_tampered(tmp_path, monkeypatch):
    studio, client, _, run_id, base, project = _web_run(tmp_path, quota_transport())
    monkeypatch.setattr(frozen, "verify_lock", lambda: "0" * 64)
    run = client.get(base).json()["run"]
    assert (run["verdict"], run["group"]) == ("FROZEN_CORE_DRIFT", "STALE CORE")
    assert run["stale_core"] and not run["tampered"] and run["exit_code"] == 6 and run["tcb_tier"] is None
    assert client.get(f"{base}/runs/{run_id}/audit").status_code == 422
    # A broken seal is still reported as tampering, not hidden behind the older core.
    with sqlite3.connect(project.state_db().path) as db:
        db.execute("UPDATE billing_hash_chain SET usd=usd+1 WHERE rowid=(SELECT MAX(rowid) FROM billing_hash_chain)")
    run = client.get(base).json()["run"]
    assert run["tampered"] and run["verdict"] == "TAMPERED_SEAL_MISMATCH"
    studio.close()


# ---- PFX-07: any drift of the baseline voids the merge ------------------------------------------------------

@needs
def test_a_change_to_an_untouched_file_refuses_the_whole_merge(tmp_path):
    repo = write_tree(tmp_path / "repo", LEDGER_10_FILES)
    design = tmp_path / "design.json"
    design.write_text(brownfield_design().model_dump_json())
    assert cli(tmp_path, ScriptedTransport(patch=dict(PATCHES)), "run", "--design", str(design), "--repo",
               str(repo)) == 0
    run_dir = next((tmp_path / ".polyfax" / "runs").iterdir())
    changed = set(packager.export_patch(run_dir, tmp_path / "out")["changed"])
    untouched = next(n for n in sorted(LEDGER_10_FILES) if n not in changed)
    (repo / untouched).write_text((repo / untouched).read_text() + " ")
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    with pytest.raises(PreflightError, match="drifted"):
        packager.merge_back(run_dir, repo)
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before

    # PFX-13 for a repository run: the archive carries its baseline and audits on its own.
    packager.export_archive(run_dir, tmp_path / "a.zip")
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        assert any(n.startswith("baseline/") for n in archive.namelist())
        archive.extractall(tmp_path / "unzipped")
    assert audit_run(tmp_path / "unzipped")["build_exit_code"] == 0


# ---- PFX-08: a foreign origin is refused whatever the method ------------------------------------------------

def test_foreign_origin_is_refused_on_reads(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    project = new_project(client)
    foreign = {"origin": "https://evil.example"}
    for path in ("/api/v1/capabilities", "/api/v1/projects", f"/api/v1/projects/{project}",
                 f"/api/v1/projects/{project}/events?follow=false"):
        response = client.get(path, headers=foreign)
        assert response.status_code == 403 and response.json()["error"]["code"] == "FOREIGN_ORIGIN", path
    for method in ("head", "options"):
        assert getattr(client, method)("/api/v1/capabilities", headers=foreign).status_code == 403
    assert client.get("/api/v1/capabilities", headers={"origin": "http://127.0.0.1:8000"}).status_code == 200


# ---- PFX-13: the archive is self-contained and scanned whole -------------------------------------------------

def test_an_unzipped_archive_passes_the_audit_and_every_member_is_scanned(tmp_path):
    design = tmp_path / "design.json"
    design.write_text(quota_design("python").model_dump_json())
    assert cli(tmp_path, ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)}), "run", "--design",
               str(design), "--budget", "1") == 0
    run_dir = next((tmp_path / ".polyfax" / "runs").iterdir())
    packager.export_archive(run_dir, tmp_path / "a.zip")
    target = tmp_path / "elsewhere"
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        names = set(archive.namelist())
        archive.extractall(target)
    assert {"run_manifest.json", "blueprint.json", "oracle_pack.json", "audit_receipt.json", "assumptions.json",
            "design.json", "certificate.json", "BUILD_DOSSIER.md"} <= names
    assert cli(tmp_path, None, "audit", str(target)) == 0
    # A copy of the CLI outside any project can audit it too.
    done = subprocess.run([sys.executable, "-m", "polyfax_agent.cli", "audit", str(target)], cwd=tmp_path,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr

    # A secret sealed into the dossier still stops the export.
    manifest = verify_manifest(run_dir)
    dossier = run_dir / "BUILD_DOSSIER.md"
    dossier.write_text(dossier.read_text() + "\ntoken sk-proj-abcdefghijklmnopqrstuvwxyz123456\n")
    from polyfax_agent.storage.sealing import Tag, seal_file
    extra = {k: v for k, v in manifest.items()
             if k not in ("schema_version", "run_id", "verdict", "sealed_files", "manifest_digest_0x15")}
    extra["dossier_digest_0x16"] = seal_file(Tag.POLYFAX_SEALED_BUILD_DOSSIER, dossier)
    write_manifest(run_dir, manifest["run_id"], manifest["verdict"], list(manifest["sealed_files"]), extra)
    assert audit_run(run_dir)
    with pytest.raises(SecurityError):
        packager.export_archive(run_dir, tmp_path / "b.zip")
    assert not (tmp_path / "b.zip").exists()


# ---- PFX-03: prefixed and unquoted secret assignments ------------------------------------------------------

LEAKS = ["DEEPSEEK_API_KEY=test", 'DEEPSEEK_API_KEY="supersecretvalue1234567890"', "POLYFAX_WEB_TOKEN=abc12345",
         "export POLYFAX_WEB_TOKEN=abc12345", "AWS_SECRET_ACCESS_KEY=foo", "DEEPSEEK_API=abc123",
         "DB_PASSWORD='p4ss'", 'client_secret = "abcdefgh12345678"', "  MY_AUTH_TOKEN=zzz9 # live",
         "SECRET_KEY=abc;", "x = 1\nDEEPSEEK_API_KEY=test\ny = 2"]
NOT_LEAKS = ["DEEPSEEK_API_KEY=", 'DEEPSEEK_API_KEY=""', "DEEPSEEK_API_KEY=''", "DEEPSEEK_API_KEY=<redacted>",
             "DEEPSEEK_API_KEY=${VAR}", 'DEEPSEEK_API_KEY="$VAR"', "API_KEY=$KEY", "API_KEY=your-key-here",
             "export DEEPSEEK_API_KEY=...", 'api_key = os.environ["DEEPSEEK_API_KEY"]', 'API_KEY=os.getenv("X")',
             "call(password=password)", "PASSWORD_MIN_LENGTH=8", 'api_key_env = "DEEPSEEK_API_KEY"',
             "secret: Option<String>,", "let password = input.password;", "ALLOW_SECRET=false"]


@pytest.mark.parametrize("text", LEAKS)
def test_secret_assignments_are_found(text):
    assert [f.violation for f in leak_scanner.scan_text(text)].count("SECRET_LEAK") >= 1
    with pytest.raises(SecurityError):
        leak_scanner.require_clean(leak_scanner.scan_text(text))


@pytest.mark.parametrize("text", NOT_LEAKS)
def test_placeholders_and_ordinary_code_are_not_secrets(text):
    assert leak_scanner.scan_text(text) == []


@pytest.mark.parametrize("content", ["DEEPSEEK_API_KEY=test\n", 'DEEPSEEK_API_KEY="supersecretvalue1234567890"\n'])
def test_uploading_an_env_assignment_is_422(tmp_path, content):
    _, client = make(tmp_path, ScriptedTransport())
    project = new_project(client)
    response = client.post(f"/api/v1/projects/{project}/uploads", files={"file": ("settings.md", content.encode())})
    assert response.status_code == 422 and "SECRET_LEAK" in response.json()["error"]["message"]


# ---- PFX-12: mutants of a string concatenation stay strings -------------------------------------------------

@pytest.mark.parametrize(("language", "code"), [
    ("python", 'return O(slug=input.prefix + "-" + input.title)'),
    ("javascript", 'return { slug: input.prefix + "-" + String(input.title) };'),
    ("typescript", 'return { slug: "a" + input.prefix + `b` };'),
    ("rust", 'Ok(O { slug: String::from("a") + &input.prefix })'),
    ("go", 'return O{Slug: input.Prefix + "-"}, nil'),
    ("cpp20", 'return O{std::string("a") + input.prefix};'),
])
def test_a_string_plus_is_never_mutated_to_minus(language, code):
    mutants = mutation_audit.generate_mutants(language, code)
    assert mutants and all(" - " not in m.body.replace('"-"', "") for m in mutants)
    assert any(") + (" in m.body for m in mutants)


def test_numeric_arithmetic_still_gets_the_sign_mutant():
    mutants = mutation_audit.generate_mutants("python", "return O(total=input.a + input.b)")
    assert [m.operator_class for m in mutants] == ["ARITHMETIC_SIGN"]


SLUG_CODE = """if input.title == "":
    raise PolyError("E_EMPTY")
return SOut(slug=input.prefix + "-" + input.title)"""


def slug_design(cases=None) -> BuildSpec:
    def one(number, kind, prefix, title, expect):
        return case("format_slug", number, kind, {"prefix": prefix, "title": title}, expect)

    return BuildSpec(
        title="slug", types={"SIn": {"prefix": "string", "title": "string"}, "SOut": {"slug": "string"}},
        units=(UnitDesign(name="format_slug", language="python", signature="format_slug(SIn) -> SOut ! E_EMPTY",
                          spec="slug is prefix, a hyphen, then title. An empty title is E_EMPTY.",
                          preconditions=(), postconditions=("len(output.slug) >= 1",)),),
        cases=cases or (one(1, "ok", "a", "b", {"ok": {"slug": "a-b"}}),
                        one(2, "ok", "post", "hello", {"ok": {"slug": "post-hello"}}),
                        one(3, "nok", "a", "", {"err": "E_EMPTY"}), one(4, "nok", "zz", "", {"err": "E_EMPTY"})))


@needs
def test_a_string_joining_unit_now_certifies_on_real_contract_kills(tmp_path):
    result = run_build(tmp_path, slug_design(), ScriptedTransport(compile={"format_slug": body(SLUG_CODE)}))
    assert result.exit_code == 0, result.message
    report = result.mutation["format_slug"]
    assert report["crash_only_kills"] == 0 and report["eff_ms"] >= 0.75 and report["contract_kills"] >= 3


# ---- PFX-04: bands in prose are not simultaneous constraints ------------------------------------------------

def _bound(name, op, rhs):
    return {"id": name, "lhs": [{"var": "celsius", "coeff": 1}], "op": op, "rhs": rhs, "source": "USER_EXPLICIT"}


BANDS = "classify celsius: freezing for <= 0, hot for > 25"
BAND_UNIT = {"name": "classify", "language": "python", "signature": "classify(TIn) -> TOut",
             "spec": "freezing for <= 0, hot for > 25, mild otherwise."}
BAND_CONTRACT = {"title": "bands", "types": {"TIn": {"celsius": "int"}, "TOut": {"band": "string"}},
                 "units": [BAND_UNIT], "constraints": [_bound("low", "<=", 0), _bound("high", ">", 25)]}


def _band_cases():
    rows = [("ok", 0, "freezing"), ("ok", 26, "hot"), ("ok", 10, "mild"), ("nok", -5, "freezing"),
            ("nok", 25, "mild")]
    return {"cases": [{"unit": "classify", "kind": kind, "input": {"celsius": value},
                       "expect": {"ok": {"band": band}}} for kind, value, band in rows]}


def _plan(tmp_path, verdict):
    db = StateDB(tmp_path / "state.sqlite")
    transport = ScriptedTransport(planner={"CONTRACT": BAND_CONTRACT, "VERIFY_CONTRADICTION": verdict,
                                           "CASES": _band_cases()})
    planner = PlannerService(tmp_path / ".polyfax", StateDB(tmp_path / "planner.sqlite"),
                             lambda s: Provider(BudgetGovernor(db, s, "planner", 0.5), transport))
    return planner, planner.draft(BANDS, "DIRECT_TO_BUILDER"), [mode for mode, _ in transport.seen]


def _piecewise(spec, ids=("low", "high")):
    return {"disjoint_clause_ids": list(ids), "units": [{"name": "classify", "spec": spec, "postconditions": [
        "implies(input.celsius <= 0, output.band == 'freezing')",
        "implies(input.celsius > 25, output.band == 'hot')"]}]}


def test_bands_misread_as_constraints_become_unit_behaviour(tmp_path):
    planner, card, modes = _plan(tmp_path, _piecewise("freezing for <= 0, hot for > 25, mild otherwise."))
    assert card.card_state == "AWAITING_ASSUMPTIONS_APPROVAL", card.autospec_audit["findings"]
    assert modes == ["CONTRACT", "VERIFY_CONTRADICTION", "CASES", "REVIEW"]
    assert planner.design(card.plan_session_id).constraints == ()


@pytest.mark.parametrize("verdict", [
    {"disjoint_clause_ids": [], "units": []},
    {"disjoint_clause_ids": ["low", "high"], "units": []},  # nothing takes the behaviour over
    {"disjoint_clause_ids": ["no_such_clause"], "units": [{"name": "classify", "spec": "x"}]},
    {"unexpected": True},
])
def test_a_confirmed_or_unclear_contradiction_stays_certified(tmp_path, verdict):
    _, card, modes = _plan(tmp_path, verdict)
    assert card.card_state == "INFEASIBLE" and card.autospec_audit["contradictions"]
    assert modes == ["CONTRACT", "VERIFY_CONTRADICTION"]


def test_a_rewrite_that_loses_a_bound_is_not_accepted(tmp_path):
    _, card, _ = _plan(tmp_path, {"disjoint_clause_ids": ["low", "high"], "units": [
        {"name": "classify", "spec": "freezing when cold.", "postconditions": []}]})
    assert card.card_state == "INFEASIBLE"


# ---- PFX-05: a certified state table replays ----------------------------------------------------------------

@needs
@pytest.mark.parametrize("order", [("state", "event"), ("event", "state")])
def test_a_certified_state_table_build_verifies(tmp_path, order):
    spec = {"transitions": [["idle", "go", "busy"], ["busy", "stop", "idle"]]}
    languages = [n for n, tool in (("python", "python3"), ("cpp20", "g++"), ("go", "go"), ("javascript", "node"))
                 if shutil.which(tool)]
    design = {"title": "machine", "types": {"Move": {name: "string" for name in order}, "State": {"state": "string"}},
              "units": [{"name": f"step_{n}", "language": n, "signature": f"step_{n}(Move) -> State ! E_MOVE",
                         "emitter_kind": "FSM_TRANSITION_TABLE", "emitter_spec_jcs": json.dumps(spec)}
                        for n in languages],
              "cases": [{"case_id": "c1", "unit": "step_python", "kind": "ok",
                         "input_jcs": '{"event":"go","state":"idle"}', "expect_jcs": '{"ok":{"state":"busy"}}'}]}
    path = tmp_path / "machine.json"
    path.write_text(json.dumps(design))
    assert cli(tmp_path, ScriptedTransport(), "run", "--design", str(path)) == 0
    run_id = next((tmp_path / ".polyfax" / "runs").iterdir()).name
    assert cli(tmp_path, ScriptedTransport(), "verify", run_id) == 0


# ---- PFX-06: a revision that fails the audit is retried, and stays answerable --------------------------------

def _escalated(tmp_path, revisions):
    replies = escalation_replies()
    good = replies["REVISE"]
    bad = {**good, "units": [{**good["units"][0], "postconditions": ["output.headroom < 0"]}]}
    replies["REVISE"] = [good if r == "good" else bad for r in revisions]
    transport = WebTransport(planner=replies, compile={"check_quota": body(QUOTA_RUST),
                                                       "report": [ESCALATE, body(REPORT)]})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card, run_id = build(studio, client, project)

    def answer(text):
        response = client.post(f"/api/v1/plan/{card['plan_session_id']}/escalation",
                               json={"project_id": project, "run_id": run_id, "answer": text})
        assert response.status_code == 200, response.text
        return response.json()["card"]

    return studio, transport, answer


@needs
def test_audit_findings_go_back_to_the_reviser(tmp_path):
    studio, transport, answer = _escalated(tmp_path, ["bad", "good"])
    assert answer("Use full when nothing remains.")["card_state"] == "READY_FOR_APPROVAL"
    revisions = [p["messages"][1]["content"] for p in transport.payloads
                 if p["messages"][1]["content"].startswith("MODE: REVISE")]
    assert len(revisions) == 2
    assert "## PROBLEMS TO FIX" not in revisions[0] and "VACUOUS_ORACLE" in revisions[1]
    studio.close()


@needs
def test_a_revision_that_keeps_failing_can_be_answered_again(tmp_path):
    studio, _, answer = _escalated(tmp_path, ["bad", "bad", "bad", "good"])
    assert answer("Use full.")["card_state"] == "NEEDS_CLARIFICATION"
    again = answer("Use the word full when allowed and nothing remains.")
    assert again["card_state"] == "READY_FOR_APPROVAL" and again["entry_flow"] == "ESCALATION_REVISION"
    studio.close()


@needs
def test_a_revision_replaces_a_case_the_decision_makes_wrong(tmp_path):
    replies = escalation_replies()
    # A case locked before the decision answers the undecided input the other way.
    stale = {"unit": "report", "kind": "ok", "input": {"used": 8, "amount": 2, "limit": 10},
             "expect": {"ok": {"text": "ok", "headroom": 0}}}
    replies["CASES"] = {"cases": replies["CASES"]["cases"] + [stale]}
    replies["REVISE"]["units"][0]["postconditions"] = [
        "implies(output.headroom == 0 and output.text != 'no', output.text == 'full')"]
    transport = WebTransport(planner=replies, compile={"check_quota": body(QUOTA_RUST),
                                                       "report": [ESCALATE, body(REPORT)]})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card, run_id = build(studio, client, project)
    revision = client.post(f"/api/v1/plan/{card['plan_session_id']}/escalation", json={
        "project_id": project, "run_id": run_id, "answer": "Use full when nothing remains."}).json()["card"]
    assert revision["card_state"] == "READY_FOR_APPROVAL", revision["autospec_audit"]["findings"]
    scenarios = [s for s in revision["oracle_preview"]["report"]["scenarios"] if '"used":8' in s["input"]
                 and '"amount":2' in s["input"]]
    assert [json.loads(s["expect"])["ok"]["text"] for s in scenarios] == ["full"]
    studio.close()


# ---- PFX-10 and PFX-11: input validation ----------------------------------------------------------------------

@pytest.mark.parametrize(("option", "content"), [
    ("--hidden-cases", '[{"unit": "x"}]'), ("--hidden-cases", '{"not": "a list"}'),
    ("--hidden-cases", '[{"unit": "x", "input": {}, "expect": {"maybe": 1}}]'),
    ("--hidden-cases", '[{"unit": 1, "input": {}, "expect": {"ok": {}}}]'), ("--examples", '{"not": "a list"}'),
])
def test_malformed_case_files_are_a_preflight_refusal(tmp_path, capsys, option, content):
    (tmp_path / "cases.json").write_text(content)
    (tmp_path / "design.json").write_text(quota_design("python").model_dump_json())
    target = ("build quota",) if option == "--examples" else ("--design", str(tmp_path / "design.json"))
    assert cli(tmp_path, ScriptedTransport(), "run", *target, option, str(tmp_path / "cases.json")) == 5
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("text", ["", "  \n ", "x" * 12_001, "nul\x00byte", "bell\x07"])
def test_unusable_requests_are_refused_before_any_model_call(tmp_path, text):
    transport = ScriptedTransport()
    planner = PlannerService(tmp_path, StateDB(tmp_path / "planner.sqlite"), None)
    with pytest.raises(PreflightError):
        planner.draft(text)
    _, client = make(tmp_path / "web", transport)
    project = new_project(client)
    response = client.post("/api/v1/plan/chat", json={"project_id": project, "message": text})
    assert response.status_code == 400 and transport.seen == []


def test_a_blank_project_name_gets_the_default(tmp_path):
    _, client = make(tmp_path, ScriptedTransport())
    made = client.post("/api/v1/projects", json={"name": "   "}).json()
    listed = client.get("/api/v1/projects").json()["projects"]
    assert made.get("name", listed[0]["name"]) == "Untitled project" and listed[0]["name"] == "Untitled project"


# ---- PFX-14: a resume never lowers the cap silently ------------------------------------------------------------

@needs
def test_cli_resume_with_a_lower_cap_is_refused(tmp_path, built):
    studio, _ = make(tmp_path / "server", WebTransport(
        planner=escalation_replies(), compile={"check_quota": body(QUOTA_RUST), "report": [ESCALATE]}))
    client = TestClient(create_app(studio, token=TOKEN), base_url=BASE, headers={"x-polyfax-token": TOKEN})
    project = new_project(client)
    _, run_id = build(studio, client, project)
    root = studio.store.path(project)
    assert cli(root, ScriptedTransport(), "resume", run_id, "--budget", "0.1", "--answer", "full") == 5


# ---- PFX-15: Stop interrupts the model call in flight ----------------------------------------------------------

class SlowTransport(WebTransport):
    """A compile reply that would take ten seconds."""

    def complete(self, payload):
        completion = super().complete(payload)
        if self.seen[-1][0] == "COMPILE":
            self.held.set()
            self.release.wait(10)
        return completion


@needs
def test_stop_abandons_the_call_and_leaves_no_hold(tmp_path):
    transport = SlowTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    card = draft(client, project)["card"]
    run_id = client.post("/api/v1/runs", json=approval(project, card)).json()["run_id"]
    assert transport.held.wait(60)
    time.sleep(0.2)
    began = time.monotonic()
    assert client.post(f"/api/v1/projects/{project}/runs/{run_id}/halt", json={"action": "stop"}).status_code == 200
    studio.runs.wait(run_id)
    assert time.monotonic() - began < 1.0
    view = client.get(f"/api/v1/projects/{project}/runs/{run_id}").json()
    assert view["verdict"] == "OPERATOR_STOPPED" and view["sealed"] and not view["tampered"]
    rows = StateDB(studio.store.path(project) / ".polyfax" / "state.sqlite").query(
        "SELECT hold_id, kind FROM billing_hash_chain WHERE plane='builder'")
    held = {r["hold_id"] for r in rows if r["kind"] == "HOLD"}
    assert held and held <= {r["hold_id"] for r in rows if r["kind"] != "HOLD"}
    transport.release.set()
    studio.close()


class _Stream(httpx.SyncByteStream):
    def __init__(self, chunks, delay):
        self.chunks, self.delay, self.closed = chunks, delay, threading.Event()

    def __iter__(self):
        for chunk in self.chunks:
            time.sleep(self.delay)
            yield chunk

    def close(self):
        self.closed.set()


def _deepseek(stream):
    transport = DeepSeekTransport("https://model.invalid", api_key="dummy")
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, stream=stream)

    transport._client = httpx.Client(base_url="https://model.invalid", transport=httpx.MockTransport(handle))
    return transport, seen


def _sse(*chunks):
    return [f"data: {json.dumps(c)}\n\n".encode() for c in chunks] + [b"data: [DONE]\n\n"]


def test_a_cancellable_call_is_streamed_and_assembled():
    chunks = _sse({"choices": [{"delta": {"content": '{"a"'}}]},
                  {"choices": [{"delta": {"content": ":1}"}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}})
    transport, seen = _deepseek(_Stream([b": keep-alive\n\n", *chunks], 0))
    done = transport.complete({"model": "m"}, threading.Event())
    assert (done.text, done.prompt_tokens, done.completion_tokens) == ('{"a":1}', 7, 3)
    assert seen[0]["stream"] is True and seen[0]["stream_options"] == {"include_usage": True}


def test_cancel_closes_the_stream_mid_generation():
    stream = _Stream(_sse(*[{"choices": [{"delta": {"content": "x"}}]}] * 200), 0.05)
    transport, _ = _deepseek(stream)
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    began = time.monotonic()
    with pytest.raises(CallCancelled):
        transport.complete({"model": "m"}, cancel)
    assert time.monotonic() - began < 1.0 and stream.closed.is_set()


# ---- PFX-16 to PFX-19: the web workspace --------------------------------------------------------------------

STATIC = Path(packager.__file__).resolve().parents[1] / "static"


def _js(name):
    return (STATIC / name).read_text(encoding="utf-8")


def test_an_unknown_project_is_a_404_and_reaches_no_model(tmp_path):
    transport = ScriptedTransport()
    _, client = make(tmp_path, transport)
    for wanted in ("nonexistent", "p_0000000000", "..%2F..", "%3Cscript%3E"):
        assert client.get(f"/api/v1/projects/{wanted}").status_code == 404, wanted
    assert transport.seen == []
    # Anything written as a project tag is looked up; it is never sent on as a planning request.
    assert r"/^@project:(\S+)(?:\s+([\s\S]*))?$/" in _js("app.js")  # text after the tag is still a lookup


def test_the_context_panel_is_persisted_and_labelled():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'aria-controls="context-body"' in html and 'id="context-body"' in html
    assert '"polyfax.contextOpen"' in _js("vault.js") and "aria-expanded" in _js("vault.js")


def test_verdict_cards_carry_no_brand_hairline():
    css = _js("styles.css")
    for kind, line in (("warn", "warn"), ("proof", "proof"), ("ok", "ok"), ("bad", "rose")):
        assert f".card.{kind}::before {{ background: var(--{line}-line); }}" in css
    assert ".card.warn, .card.proof, .card.ok, .card.bad { box-shadow: none; }" in css


def test_a_certified_contradiction_shows_clauses_and_planner_billing(tmp_path):
    bound = [{"id": "C1", "lhs": [{"var": "size", "coeff": 1}], "op": ">=", "rhs": 96, "source": "USER_EXPLICIT"},
             {"id": "C2", "lhs": [{"var": "size", "coeff": 1}], "op": "<=", "rhs": 64, "source": "USER_EXPLICIT"}]
    contract = {"title": "frame", "types": {}, "units": [], "constraints": bound}
    _, client = make(tmp_path, WebTransport(planner={"CONTRACT": contract}))
    project = new_project(client)
    view = draft(client, project, "size at least 96 and at most 64", "direct")
    runs = f"/api/v1/projects/{project}/runs/{view['run_id']}"
    assert [c["id"] for c in client.get(runs).json()["design"]["constraints"]] == ["C1", "C2"]
    evidence = client.get(f"{runs}/evidence").json()
    assert {row["role"] for row in evidence["ledger"]} == {"planner"}
    assert client.get(f"{runs}/audit").status_code == 200


# ---- a model call is bounded and retried -----------------------------------------------------------------------

def test_keep_alives_cannot_hold_a_call_open_past_its_deadline(monkeypatch):
    monkeypatch.setattr(deepseek_provider, "ATTEMPTS", 1)
    stream = _Stream([b": keep-alive\n\n"] * 200, 0.02)
    transport, _ = _deepseek(stream)
    transport.deadline = 0.3
    began = time.monotonic()
    with pytest.raises(ProviderError, match="no complete reply within 0 seconds"):
        transport.complete({"model": "m"})
    assert time.monotonic() - began < 2 and stream.closed.is_set()


def test_a_dropped_connection_is_retried_and_the_next_reply_used(monkeypatch):
    replies = [None, _sse({"choices": [{"delta": {"content": "{}"}, "finish_reason": "stop"}]},
                          {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})]

    def handle(request):
        reply = replies.pop(0)
        if reply is None:
            raise httpx.RemoteProtocolError("server disconnected")
        return httpx.Response(200, content=b"".join(reply))

    transport = DeepSeekTransport("https://model.invalid", api_key="dummy")
    transport._client = httpx.Client(base_url="https://model.invalid", transport=httpx.MockTransport(handle))
    assert transport.complete({"model": "m"}).text == "{}" and not replies
