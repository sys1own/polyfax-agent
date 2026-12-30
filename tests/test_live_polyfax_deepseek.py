"""Bounded live verification matrix L0-L5 against DeepSeek. No replies are mocked.

Run with `pytest tests/test_live_polyfax_deepseek.py -m live`. Set POLYFAX_LIVE_DIR to keep the project,
ledger and metrics. All spend across every attempt in that directory stays under CEILING_USD.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import live_tasks as tasks
import pytest
from fixtures import write_tree

from polyfax_agent import cli as cli_module
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.control import service
from polyfax_agent.control.deepseek_provider import DeepSeekTransport
from polyfax_agent.governance.budget import PLANNER_DAILY_USD, Pricing, verify_chain
from polyfax_agent.overlay.wave_harness import case_passes
from polyfax_agent.overlay.workspace import Runner, clone_tree
from polyfax_agent.planner.action_card_service import assumption_ids
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import CardError

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API")),
                                 reason="set DEEPSEEK_API_KEY or DEEPSEEK_API")]

CEILING_USD = 2.00
BUILD_CAPS = {"L0": 0.30, "L1": 0.40, "L2": 0.35, "L3": 0.40}


class Recorder:
    """Passes every request to the real API and keeps what was sent and billed."""

    def __init__(self):
        self.real = DeepSeekTransport(Pricing.load().base_url)
        self.log: list[dict] = []

    def complete(self, payload):
        done = self.real.complete(payload)
        system, user = payload["messages"][0]["content"], "".join(m["content"] for m in payload["messages"][1:])
        mode = re.search(r"^MODE: (\w+)", user, re.M) or re.match(r"(\w+)", user)  # ANALYSE has no MODE line
        name = re.search(r"^TARGET .*?(?:name|file)=([\w./-]+)", user, re.M)
        self.log.append({"system": system, "user": user, "reply": done.text, "model": payload["model"],
                         "mode": mode.group(1) if mode else "", "name": name.group(1) if name else "",
                         "prompt": done.prompt_tokens, "cached": done.cached_tokens,
                         "completion": done.completion_tokens,
                         "builder": system.startswith("POLYFAX COMPILER")})
        return done


class Live:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.project = service.Project(root / "project")
        self.project.root.mkdir(parents=True, exist_ok=True)
        self.recorder = Recorder()
        self.results: dict[str, object] = {}
        self.metrics_path = root / "metrics.json"
        self.metrics = json.loads(self.metrics_path.read_text()) if self.metrics_path.is_file() else {}

    def ledger(self, where: str = "1=1", *params) -> list[dict]:
        return self.project.state_db().query(
            f"SELECT * FROM billing_hash_chain WHERE kind='SETTLE' AND {where}", params)

    def spent(self) -> float:
        return sum(r["usd"] for r in self.ledger())

    def cap(self, scenario: str) -> str:
        left = CEILING_USD - self.spent() - PLANNER_DAILY_USD
        value = min(BUILD_CAPS[scenario], left)
        assert value > 0.06, f"live ceiling nearly reached: {self.spent():.4f} USD spent"
        return f"{value:.4f}"

    def cli(self, capsys, *args) -> tuple[int, str]:
        capsys.readouterr()
        with pytest.raises(SystemExit) as found:
            cli_module.main(["--project", str(self.project.root), *map(str, args)], self.recorder)
        captured = capsys.readouterr()
        print(captured.out[-3000:], captured.err[-1500:], sep="\n")
        return found.value.code or 0, captured.out

    def runs(self) -> set[str]:
        folder = self.project.home / "runs"
        return {p.name for p in folder.iterdir()} if folder.is_dir() else set()

    def certificate(self, run_id: str) -> dict:
        return json.loads((self.project.run_dir(run_id) / "certificate.json").read_text())

    def card(self, session_id: str):
        return cli_module.Context(str(self.project.root), None).planner().card(session_id)

    def record(self, scenario: str, **values) -> None:
        self.metrics[scenario] = values
        self.metrics["total_settled_usd"] = round(self.spent(), 6)
        self.metrics_path.write_text(json.dumps(self.metrics, indent=2))

    def usage(self, rows: list[dict]) -> dict:
        prompt = sum(r["prompt_tokens"] for r in rows)
        cached = sum(r["cached_tokens"] for r in rows)
        return {"calls": len(rows), "prompt_tokens": prompt, "cached_tokens": cached,
                "uncached_tokens": prompt - cached, "completion_tokens": sum(r["completion_tokens"] for r in rows),
                "cache_hit_rate": round(cached / prompt, 4) if prompt else 0.0,
                "usd": round(sum(r["usd"] for r in rows), 6)}


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    return Live(Path(os.environ.get("POLYFAX_LIVE_DIR") or tmp_path_factory.mktemp("live")))


@pytest.fixture
def results(monkeypatch):
    """Keep the RunResult of each build the CLI performs."""
    kept = []
    real = service.execute

    def spy(*args, **kwargs):
        outcome = real(*args, **kwargs)
        kept.append(outcome)
        return outcome

    monkeypatch.setattr(cli_module.service, "execute", spy)
    return kept


def independent_checks(run_dir: Path, checks: list[dict], workdir: Path) -> int:
    """Rebuild the sealed workspace and run host-only checks outside the builder."""
    design = BuildSpec.model_validate_json((run_dir / "design.json").read_text())
    workspace = workspace_from_design(design)
    runner = Runner(Sandbox(workdir / "sandbox"))
    clone_tree(run_dir / "workspace", workdir / "tree")
    built = runner.build(workspace, workdir / "tree")
    assert built.ok, built
    replies = runner.run_cases(workspace, workdir / "tree",
                               [{"unit": c["unit"], "input": c["input"]} for c in checks])
    failed = [(c, r) for c, r in zip(checks, replies, strict=True) if not case_passes(r, c["expect"])]
    assert not failed, failed[:3]
    return len(checks)


def invariant_prefixes(result) -> None:
    assert result.prefix_digests
    assert all(len(set(digests)) == 1 for digests in result.prefix_digests.values()), result.prefix_digests


def build_summary(live: Live, result) -> dict:
    certificate = result.certificates[0]
    return {"exit": int(result.exit_code), "verdict": result.verdict, "tcb_tier": result.tcb_tier,
            "waves": f"{result.waves_committed}/{result.waves_total}",
            "eff_ms": certificate.get("eff_mutation_score"), "spr": certificate.get("spr"),
            "run_id": result.run_id, "dual_witnesses": len(result.witnesses),
            "epochs": len(result.prefix_digests), "sandbox": certificate.get("sandbox_backend"),
            **live.usage(live.ledger("run_id=? AND plane='builder'", result.run_id))}


def test_l0_action_cards_and_escalation_checkpoint_resume(live, capsys, results):
    # Flow A: plan, then an edit voids the digests until a re-audit, and only the fresh digest approves.
    code, out = live.cli(capsys, "plan", tasks.FLOW_A_REQUEST, "--json")
    assert code == 0
    card = json.loads(out)
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]
    planner = cli_module.Context(str(live.project.root), None, live.recorder).planner()
    session = card["plan_session_id"]
    design = planner.design(session)
    unit = design.units[0]
    planner.edit(session, design.model_copy(update={
        "units": (unit.model_copy(update={"spec": unit.spec + " The limits are inclusive."}), *design.units[1:])}))
    with pytest.raises(CardError) as stale:
        planner.approve(session, card["blueprint_digest"], card["assumptions_digest"],
                        assumption_ids(design), 0.1)
    fresh = planner.reaudit(session)
    with pytest.raises(CardError) as old:
        planner.approve(session, card["blueprint_digest"], fresh.assumptions_digest, assumption_ids(design), 0.1)
    approval = planner.approve(session, fresh.blueprint_digest, fresh.assumptions_digest,
                               assumption_ids(planner.design(session)), 0.1)
    assert stale.value.http_status == 409 and old.value.http_status == 409 and approval.approval_digest

    # Flow B: a prose run pauses with no builder spend.
    builder_rows = len(live.ledger("plane='builder'"))
    code, out = live.cli(capsys, "run", tasks.ESCALATION_REQUEST, "--json", "--budget", live.cap("L0"))
    assert code == 4
    card = json.loads(out)
    assert card["card_state"] == "AWAITING_ASSUMPTIONS_APPROVAL", card["autospec_audit"]
    assert len(live.ledger("plane='builder'")) == builder_rows

    before = live.runs()
    start = len(live.recorder.log)
    code, out = live.cli(capsys, "run", "--session", card["plan_session_id"], "--approve-blueprint",
                         card["blueprint_digest"], "--approve-assumptions", card["assumptions_digest"],
                         "--approve-all", "--budget", live.cap("L0"))
    (run_id,) = live.runs() - before
    paused = live.certificate(run_id)
    assert (code, paused["certificate_tag"]) == (4, 0x27), out
    first = results[-1]
    assert first.waves_committed >= 1
    wave0 = [c["name"] for c in live.recorder.log[start:] if c["mode"] == "COMPILE" and c["name"] == "check_quota"]
    assert len(wave0) >= 1

    code, out = live.cli(capsys, "resume", run_id, "--answer", tasks.ESCALATION_ANSWER, "--json")
    assert code == 4
    revision = json.loads(out.split("\n  revises blueprint")[0])
    assert revision["entry_flow"] == "ESCALATION_REVISION"
    assert revision["parent_blueprint_digest"] == paused["certificates"][0]["blueprint_digest_0x07"]
    mark = len(live.recorder.log)
    code, out = live.cli(capsys, "resume", run_id, "--approve-blueprint", revision["blueprint_digest"],
                         "--approve-assumptions", revision["assumptions_digest"], "--approve-all")
    assert code == 0, out
    resumed = results[-1]
    duplicated = [c for c in live.recorder.log[mark:] if c["mode"] == "COMPILE" and c["name"] == "check_quota"]
    assert duplicated == [], "wave 0 was paid for twice"

    builder = [c for c in live.recorder.log if c["builder"]]
    leaked = sum(c["system"].count(tasks.CANARY) + c["user"].count(tasks.CANARY) for c in builder)
    assert builder and leaked == 0
    assert live.cli(capsys, "audit", run_id)[0] == 0
    invariant_prefixes(resumed)
    live.record("L0", flow_a="approved after 409", flow_b="paused with no builder spend", paused_exit=4,
                resume_exit=code, wave0_calls_before_pause=len(wave0), wave0_calls_after_resume=0,
                airgap_leaked_bytes=leaked, planner_usd=round(sum(r["usd"] for r in live.ledger(
                    "plane='planner'")), 6), build=build_summary(live, resumed))


def test_l1_greenfield_event_ledger(live, tmp_path, capsys, results):
    (tmp_path / "design.json").write_text(tasks.p1_design().model_dump_json())
    (tmp_path / "hidden.json").write_text(json.dumps(tasks.P1_HIDDEN))
    code, out = live.cli(capsys, "run", "--design", tmp_path / "design.json", "--hidden-cases",
                         tmp_path / "hidden.json", "--budget", live.cap("L1"))
    result = results[-1]
    assert code == 0, out
    assert (result.waves_committed, result.waves_total, len(result.units)) == (3, 3, 6)
    assert result.committed_wave_integration_errors == 0
    assert result.hidden_passed == result.hidden_total == len(tasks.P1_HIDDEN)
    run_dir = live.project.run_dir(result.run_id)
    passed = independent_checks(run_dir, tasks.P1_HIDDEN, tmp_path / "check")
    assert (run_dir / "BUILD_DOSSIER.md").is_file() and result.certificate_tag == 0x0C
    assert live.cli(capsys, "audit", result.run_id)[0] == 0
    invariant_prefixes(result)
    live.results["L1"] = result
    live.record("L1", hidden=f"{passed}/{len(tasks.P1_HIDDEN)}", integration_errors=0, **build_summary(live, result))


def test_l2_brownfield_patch(live, tmp_path, capsys, results):
    repo = write_tree(tmp_path / "repo", tasks.P2_REPO)
    (tmp_path / "design.json").write_text(tasks.p2_design().model_dump_json())
    code, out = live.cli(capsys, "run", "--design", tmp_path / "design.json", "--repo", repo, "--budget",
                         live.cap("L2"))
    result = results[-1]
    assert code == 0, out
    assert result.untouched_byte_identity == 1.0
    untouched = sorted(set(tasks.P2_REPO) - set(tasks.P2_TOUCHED))
    assert len(tasks.P2_REPO) == 8 and len(untouched) == 5
    run_dir = live.project.run_dir(result.run_id)
    tree = tmp_path / "patched"
    clone_tree(run_dir / "workspace", tree)
    for name in untouched:
        patched, original = (tree / name).read_bytes(), (repo / name).read_bytes()
        assert hashlib.sha256(patched).digest() == hashlib.sha256(original).digest(), name
    write_tree(tree, tasks.P2_HIDDEN)
    sandbox = Sandbox(tmp_path / "sandbox")
    cargo = sandbox.run(["cargo", "test", "--offline", "--quiet"], tree, timeout=600)
    assert cargo.ok, cargo.stdout[-2000:] + cargo.stderr[-2000:]
    python = sandbox.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], tree,
                         env={"PYTHONPATH": str(tree)}, timeout=600)
    assert python.ok, python.stdout[-3000:]
    code, out = live.cli(capsys, "export", result.run_id, "--mode", "patch", "--out", tmp_path / "patch")
    assert code == 0, out
    copy = tmp_path / "apply"
    shutil.copytree(repo, copy)
    subprocess.run(["git", "init", "-q"], cwd=copy, check=True)
    subprocess.run(["git", "apply", "--check", str(tmp_path / "patch" / "changes.diff")], cwd=copy, check=True)
    assert live.cli(capsys, "audit", result.run_id)[0] == 0
    invariant_prefixes(result)
    live.results["L2"] = result
    live.record("L2", untouched_byte_identity=1.0, untouched_files=5, legacy_regressions=0,
                hidden="cargo and pytest pass", git_apply_check=True, **build_summary(live, result))


def test_l3_adversarial_lease_lock(live, tmp_path, capsys, results):
    (tmp_path / "design.json").write_text(tasks.p3_design().model_dump_json())
    (tmp_path / "hidden.json").write_text(json.dumps(tasks.P3_HIDDEN))
    start = len(live.recorder.log)
    code, out = live.cli(capsys, "run", "--design", tmp_path / "design.json", "--hidden-cases",
                         tmp_path / "hidden.json", "--budget", live.cap("L3"))
    result = results[-1]
    assert code == 0, out
    certificate = result.certificates[0]
    assert certificate["eff_mutation_score"] >= 0.85 and certificate["spr"] == 1.0
    assert result.hidden_passed == result.hidden_total == 16
    run_dir = live.project.run_dir(result.run_id)
    passed = independent_checks(run_dir, tasks.P3_HIDDEN, tmp_path / "check")
    calls = live.recorder.log[start:]
    critics = [c for c in calls if c["mode"] == "FALSIFY"]
    bodies = []
    for call in calls:
        if call["mode"] == "COMPILE":
            body = json.loads(call["reply"]).get("body_code", "")
            bodies += [line.strip() for line in body.splitlines() if len(line.strip()) > 24]
    assert critics and bodies
    assert not any(line in c["system"] + c["user"] for c in critics for line in bodies)
    assert live.cli(capsys, "audit", result.run_id)[0] == 0
    invariant_prefixes(result)
    live.results["L3"] = result
    live.record("L3", edges=f"{passed}/16", blind_critic_calls=len(critics), **build_summary(live, result))


def test_l4_contradictory_specification(live, capsys, results):
    before, planner_rows = live.runs(), len(live.ledger("plane='planner'"))
    builder_rows = len(live.ledger("plane='builder'"))
    code, out = live.cli(capsys, "run", tasks.INFEASIBLE_REQUEST)
    assert code == 2, out
    (run_id,) = live.runs() - before
    certificate = live.certificate(run_id)
    design = BuildSpec.model_validate_json((live.project.run_dir(run_id) / "design.json").read_text())
    variables = {c.id: tuple(t.var for t in c.lhs) for c in design.constraints}
    cores = [c["mus_clause_ids"] for c in certificate["certificates"] if c["prover_backend"] == "Z3_MARCO_MUS"]
    conflicting = {var for core in cores for clause in core for var in variables.get(clause, ())}
    assert len(cores) >= 2, certificate["certificates"]
    assert any("proto" in v.lower() for v in conflicting), conflicting
    assert any(w in v.lower() for v in conflicting for w in ("frame", "byte", "size", "len")), conflicting
    spend = sum(r["usd"] for r in live.ledger("plane='planner'")[planner_rows:])
    assert len(live.ledger("plane='builder'")) == builder_rows and 0 < spend <= 0.02
    assert live.cli(capsys, "audit", run_id)[0] == 0
    live.record("L4", exit=code, multi_mus=cores, builder_usd=0.0, planner_usd=round(spend, 6), run_id=run_id)


def flip(path: Path) -> None:
    """Change one byte, keeping the file the same length."""
    data = bytearray(path.read_bytes())
    at = next(i for i in range(len(data) // 2, len(data)) if chr(data[i]).isalpha())
    data[at] = ord("q") if data[at] != ord("q") else ord("z")
    path.write_bytes(bytes(data))


def test_l5_cache_ratio_spend_and_tamper_matrix(live, tmp_path, capsys):
    missing = {"L1", "L2", "L3"} - set(live.results)
    assert not missing, f"needs the earlier scenarios in the same session: {sorted(missing)}"
    rows = [r for name in ("L1", "L2", "L3") for r in live.ledger(
        "run_id=? AND plane='builder'", live.results[name].run_id)]
    usage = live.usage(rows)
    for name in ("L1", "L2", "L3"):
        invariant_prefixes(live.results[name])
    assert usage["cache_hit_rate"] >= 0.80, usage
    entries = verify_chain(live.project.state_db())
    assert live.spent() <= CEILING_USD

    source = live.project.run_dir(live.results["L1"].run_id)
    codes = {}
    for name in ("BUILD_DOSSIER.md", "run_manifest.json", "oracle_pack.json"):
        copy = tmp_path / name.split(".")[0] / uuid.uuid4().hex[:6]
        shutil.copytree(source, copy, symlinks=True)
        flip(copy / name)
        codes[name] = live.cli(capsys, "audit", copy)[0]
    edited = tmp_path / "edited"
    shutil.copytree(source, edited, symlinks=True)
    (edited / "ARCHITECTURE_SPEC.md").write_text("rewritten by hand\n")
    codes["ARCHITECTURE_SPEC.md"] = live.cli(capsys, "audit", edited)[0]
    assert codes == {"BUILD_DOSSIER.md": 6, "run_manifest.json": 6, "oracle_pack.json": 6,
                     "ARCHITECTURE_SPEC.md": 0}
    live.record("L5", main_stage=usage, tamper_exit_codes=codes, billing_entries_verified=entries,
                total_settled_usd=round(live.spent(), 6))
