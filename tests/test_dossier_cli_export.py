"""Two-document trust wall, export modes, exit codes and the upstream bridge. No network."""

from __future__ import annotations

import shutil
import subprocess

import pytest
from fixtures import LEDGER_10_FILES, write_tree
from support import QUOTA_PYTHON, ScriptedTransport, body, quota_design
from test_polyfax_verify_core import PATCHES, brownfield_design

from polyfax_agent.cli import main
from polyfax_agent.contracts.cbir_bridge import CbirBridge
from polyfax_agent.docs_writer.audit import audit_run
from polyfax_agent.export import packager
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.schemas.exit_codes import translate_context_builder_exit
from polyfax_agent.storage.state_db import StateDB

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "git", "python3")),
                           reason="needs cargo, git and python3")


def cli(project, transport, *args) -> int:
    with pytest.raises(SystemExit) as found:
        main(["--project", str(project), *args], transport)
    return found.value.code


@pytest.fixture
def certified(tmp_path):
    design = tmp_path / "design.json"
    design.write_text(quota_design("python").model_dump_json())
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)})
    assert cli(tmp_path, transport, "run", "--design", str(design), "--budget", "1") == 0
    return next((tmp_path / ".polyfax" / "runs").iterdir())


@pytest.mark.parametrize("name", ["BUILD_DOSSIER.md", "run_manifest.json", "oracle_pack.json", "blueprint.json",
                                  "certificate.json", "audit_receipt.json", "workspace/py/units/check_quota.py"])
def test_one_changed_byte_in_a_sealed_file_is_exit_6(certified, tmp_path, name):
    path = certified / name
    data = bytearray(path.read_bytes())
    at = data.index(b"a")
    data[at] = ord("b")
    path.write_bytes(bytes(data))
    with pytest.raises(IntegrityError):
        audit_run(certified)
    assert cli(tmp_path, None, "audit", certified.name) == 6


def test_unsealed_documents_may_be_edited(certified, tmp_path):
    (certified / "ARCHITECTURE_SPEC.md").write_text("rewritten by hand\n")
    with (certified / "PROGRESS_LOG.md").open("a") as handle:
        handle.write("a note\n")
    assert cli(tmp_path, None, "audit", certified.name) == 0
    dossier = (certified / "BUILD_DOSSIER.md").read_text()
    assert "TIER_2_EMPIRICAL_HARDENED" in dossier and "Sandbox backend: `" in dossier


def test_archive_is_deterministic_and_patch_is_refused_for_greenfield(certified, tmp_path):
    first = packager.export_archive(certified, tmp_path / "a.zip")
    second = packager.export_archive(certified, tmp_path / "b.zip")
    assert first["digest_0x17"] == second["digest_0x17"]
    with pytest.raises(PreflightError):
        packager.export_patch(certified, tmp_path / "patch")
    assert cli(tmp_path, None, "export", certified.name, "--mode", "archive") == 5
    assert cli(tmp_path, None, "no-such-command") == 5
    assert cli(tmp_path, None, "audit", "run_missing") == 5


@needs
def test_brownfield_patch_applies_with_git_and_merges_back_atomically(tmp_path):
    repo = write_tree(tmp_path / "repo", LEDGER_10_FILES)
    design = tmp_path / "design.json"
    design.write_text(brownfield_design().model_dump_json())
    transport = ScriptedTransport(patch=dict(PATCHES))
    assert cli(tmp_path, transport, "run", "--design", str(design), "--repo", str(repo)) == 0
    run_dir = next((tmp_path / ".polyfax" / "runs").iterdir())
    report = packager.export_patch(run_dir, tmp_path / "out")
    assert report["git_apply_check"] and report["untouched_byte_identity"] == 1.0
    copy = tmp_path / "applied"
    shutil.copytree(repo, copy)
    subprocess.run(["git", "init", "-q"], cwd=copy, check=True)
    subprocess.run(["git", "apply", "--check", str(tmp_path / "out" / "changes.diff")], cwd=copy, check=True)

    drifted = tmp_path / "drifted"
    shutil.copytree(repo, drifted)
    (drifted / "src/quota.rs").write_text("// someone else edited this\n")
    with pytest.raises(PreflightError, match="drifted"):
        packager.merge_back(run_dir, drifted)
    changed = packager.merge_back(run_dir, repo)
    assert "src/quota.rs" in changed and "amount <= 100" in (repo / "src/quota.rs").read_text()
    assert not list(repo.glob(".polyfax-staging-*"))


def test_budget_exhaustion_checkpoints_and_resumes_with_a_higher_cap(tmp_path):
    design = tmp_path / "design.json"
    design.write_text(quota_design("python").model_dump_json())
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)})
    assert cli(tmp_path, transport, "run", "--design", str(design), "--budget", "0.041") == 3
    assert transport.seen == []
    run_id = next((tmp_path / ".polyfax" / "runs").iterdir()).name
    assert cli(tmp_path, transport, "resume", run_id) == 3
    assert cli(tmp_path, transport, "resume", run_id, "--budget", "1") == 0
    state = StateDB(tmp_path / ".polyfax" / "state.sqlite").load_checkpoint(run_id)
    assert state["budget_cap_usd"] == 1.0
    assert cli(tmp_path, None, "audit", run_id) == 0


@pytest.mark.parametrize(("tool", "code", "reason", "expected"), [
    ("builder", 0, "", 0), ("builder", 3, "oracle_incomplete", 6), ("builder", 3, "SandboxUnavailable", 7),
    ("builder", 4, "toolchain_failure", 7), ("builder", 2, "", 1), ("bundler", 3, "", 6), ("bundler", 2, "", 1),
])
def test_upstream_exit_translation(tool, code, reason, expected):
    assert int(translate_context_builder_exit(tool, code, reason)) == expected


@pytest.mark.skipif(not CbirBridge.available(), reason="context-builder and context-bundler are not installed")
def test_upstream_bridge_packs_and_bundles_a_repository(tmp_path):
    repo = write_tree(tmp_path / "repo", LEDGER_10_FILES)
    bridge = CbirBridge(Sandbox(tmp_path / "sandbox"))
    ir, base = bridge.baseline(repo)
    assert ir.stat().st_size > 0 and base.stat().st_size > 0
    assert bridge.bundle(repo, 2600)["modules"]
    written = {p.relative_to(repo).as_posix(): p.read_text() for p in repo.rglob("*") if p.is_file()}
    assert written == LEDGER_10_FILES, "the source repository is never written"
