"""CLI inputs on a structured design, and what a repository patch refuses before any model is asked."""

from __future__ import annotations

import io
import json
import shutil
import stat
import zipfile

import pytest
from fixtures import LEDGER_10_FILES, write_tree
from support import QUOTA_PYTHON, ScriptedTransport, body, quota_design, run_build
from test_polyfax_verify_core import PATCHES, brownfield_design

from polyfax_agent import cli
from polyfax_agent.cli import main
from polyfax_agent.export import packager
from polyfax_agent.overlay.brownfield import BrownfieldHarness
from polyfax_agent.overlay.workspace import clone_tree
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.schemas.errors import PreflightError, SecurityError

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "git", "python3")),
                           reason="needs cargo, git and python3")
# Assembled so that this file itself holds nothing a secret scanner would report.
FAKE_KEY = "sk-" + "proj-1234567890abcdef1234567890abcdef"
ENV = f"DUMMY_KEY={FAKE_KEY}\n"
EXAMPLE = {"unit": "check_quota", "kind": "ok", "input": {"used": 4, "amount": 4, "limit": 10},
           "expect": {"ok": {"allowed": True, "remaining": 2}}}


def run_cli(project, transport, *args) -> int:
    with pytest.raises(SystemExit) as found:
        main(["--project", str(project), *args], transport)
    return found.value.code


def refused(tmp_path, capsys, *args) -> str:
    """Exit 5, no model call, and the message."""
    transport = ScriptedTransport()
    assert run_cli(tmp_path, transport, *args) == 5 and transport.seen == []
    return "".join(capsys.readouterr())


def brownfield(tmp_path, **extra):
    """The repository, its design with the Rust test moved out to a file, and the flag that gives it back."""
    repo = write_tree(tmp_path / "repo", {**LEDGER_10_FILES, **extra})
    design = brownfield_design()
    burst, headroom = design.test_files
    (tmp_path / "burst.rs").write_text(burst.content)
    path = tmp_path / "design.json"
    path.write_text(design.model_copy(update={"test_files": (headroom,)}).model_dump_json())
    return repo, path, f"tests/burst.rs={tmp_path / 'burst.rs'}"


@pytest.fixture
def imported(monkeypatch):
    """Every design the planner is handed."""
    seen, real = [], PlannerService.import_design

    def record(self, design, *args, **kwargs):
        seen.append(design)
        return real(self, design, *args, **kwargs)

    monkeypatch.setattr(PlannerService, "import_design", record)
    return seen


# ---- DBX-03: --acceptance-test and --examples with --design ----------------------------------------------


@needs
def test_run_with_a_design_merges_the_acceptance_test(tmp_path, imported):
    repo, design, flag = brownfield(tmp_path)
    code = run_cli(tmp_path, ScriptedTransport(patch=dict(PATCHES)), "run", "--design", str(design), "--repo",
                   str(repo), "--acceptance-test", flag, "--budget", "1")
    assert code == 0
    assert {t.path: t.authority for t in imported[0].test_files} == {
        "tests/test_headroom.py": "HUMAN_SUPPLIED", "tests/burst.rs": "HUMAN_SUPPLIED"}
    run_dir = next((tmp_path / ".polyfax" / "runs").iterdir())
    assert "refuses_bursts" in (run_dir / "workspace" / "tests" / "burst.rs").read_text()


def test_plan_and_run_merge_examples_into_the_cases(tmp_path, imported):
    design = tmp_path / "design.json"
    design.write_text(quota_design("python").model_dump_json())
    examples = tmp_path / "examples.json"
    examples.write_text(json.dumps([EXAMPLE]))
    assert run_cli(tmp_path, ScriptedTransport(), "plan", "--design", str(design), "--examples",
                   str(examples)) in (0, 4)
    transport = ScriptedTransport(compile={"check_quota": body(QUOTA_PYTHON)})
    assert run_cli(tmp_path, transport, "run", "--design", str(design), "--examples", str(examples),
                   "--budget", "1") == 0
    for found in imported:
        added = [c for c in found.cases if c.case_id == "check_quota-h1"]
        assert added and added[0].authority == "HUMAN_SUPPLIED"
        assert len(found.cases) == len(quota_design("python").cases) + 1
    assert len(imported) == 2


@pytest.mark.parametrize("destination", ["tests/test_headroom.py", "./tests//test_headroom.py"])
def test_a_second_test_at_the_same_path_is_refused(tmp_path, capsys, destination):
    repo, design, _ = brownfield(tmp_path)
    for command in ("plan", "run"):
        message = refused(tmp_path, capsys, command, "--design", str(design), "--repo", str(repo),
                          "--acceptance-test", f"{destination}={tmp_path / 'burst.rs'}")
        assert "already has a test file at tests/test_headroom.py" in message


@pytest.mark.parametrize("destination", ["../escape.rs", "tests/../../escape.rs", "/etc/escape.rs",
                                         ".git/hooks/pre-commit", "tests\\escape.rs"])
def test_a_destination_outside_the_repository_is_refused(tmp_path, capsys, destination):
    repo, design, _ = brownfield(tmp_path)
    message = refused(tmp_path, capsys, "run", "--design", str(design), "--repo", str(repo),
                      "--acceptance-test", f"{destination}={tmp_path / 'burst.rs'}")
    assert "inside the repository" in message


def test_a_duplicate_case_id_is_refused(tmp_path):
    design = quota_design("python")
    path = tmp_path / "examples.json"
    path.write_text(json.dumps([EXAMPLE]))
    once = cli._with_inputs(design, (), str(path))
    with pytest.raises(PreflightError, match="already has a case check_quota-h1"):
        cli._with_inputs(once, (), str(path))


def test_a_flag_the_build_would_ignore_is_refused(tmp_path, capsys):
    repo, design, flag = brownfield(tmp_path)
    examples = tmp_path / "examples.json"
    examples.write_text(json.dumps([EXAMPLE]))
    assert "new build" in refused(tmp_path, capsys, "run", "--design", str(design), "--repo", str(repo),
                                  "--examples", str(examples))
    fresh = tmp_path / "fresh.json"
    fresh.write_text(quota_design("python").model_dump_json())
    assert "repository patch" in refused(tmp_path, capsys, "plan", "--design", str(fresh), "--acceptance-test",
                                         flag)


def test_session_takes_neither_flag(tmp_path, capsys):
    examples = tmp_path / "examples.json"
    examples.write_text(json.dumps([EXAMPLE]))
    for command in ("plan", "run"):
        assert run_cli(tmp_path, ScriptedTransport(), command, "--session", "nope", "--examples",
                       str(examples)) == 5
        assert "not with --session" in "".join(capsys.readouterr())


# ---- DBX-04: local .env files stay behind; a committed secret still halts --------------------------------


def test_env_files_are_left_out_of_a_copy_and_templates_are_kept(tmp_path):
    names = [".env", ".env.local", ".env.production", "sub/.env", ".env.example", ".env.sample", ".env.template",
             "keep.txt"]
    clone_tree(write_tree(tmp_path / "from", {name: "x\n" for name in names}), tmp_path / "to")
    kept = sorted(p.relative_to(tmp_path / "to").as_posix() for p in (tmp_path / "to").rglob("*") if p.is_file())
    assert kept == [".env.example", ".env.sample", ".env.template", "keep.txt"]


@needs
def test_a_repository_with_local_env_files_certifies_without_them(tmp_path):
    local = {".env": ENV, ".env.local": ENV, ".env.example": "DUMMY_KEY=replace-me\n"}
    repo = write_tree(tmp_path / "repo", {**LEDGER_10_FILES, **local})
    design = tmp_path / "design.json"
    design.write_text(brownfield_design().model_dump_json())
    assert run_cli(tmp_path, ScriptedTransport(patch=dict(PATCHES)), "run", "--design", str(design), "--repo",
                   str(repo), "--budget", "1") == 0
    run_dir = next((tmp_path / ".polyfax" / "runs").iterdir())
    for tree in ("baseline", "workspace"):
        assert sorted(p.name for p in (run_dir / tree).glob(".env*")) == [".env.example"]
    packager.export_archive(run_dir, tmp_path / "run.zip")
    with zipfile.ZipFile(io.BytesIO((tmp_path / "run.zip").read_bytes())) as archive:
        assert not [n for n in archive.namelist() if n.rsplit("/", 1)[-1] in (".env", ".env.local")]
        assert all(FAKE_KEY.encode() not in archive.read(n) for n in archive.namelist())
    assert (repo / ".env").read_text() == ENV


@needs
def test_a_secret_committed_to_a_source_file_halts_before_any_repository_code_runs(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(BrownfieldHarness, "run_tests", lambda self, root, **kw: ran.append(root))
    source = LEDGER_10_FILES["src/lib.rs"] + f'\npub const KEY: &str = "{FAKE_KEY}";\n'
    repo = write_tree(tmp_path / "repo", {**LEDGER_10_FILES, "src/lib.rs": source})
    transport = ScriptedTransport(patch=dict(PATCHES))
    result = run_build(tmp_path, brownfield_design(), transport, repo=repo)
    assert int(result.exit_code) == 6 and "SECRET_LEAK" in result.message, result.message
    assert FAKE_KEY not in result.message
    assert ran == [] and transport.seen == []


# ---- DBX-05: a repository whose own tests fail is refused before any model call ---------------------------


@needs
def test_failing_baseline_tests_stop_the_run_before_any_spend(tmp_path):
    broken = {"tests/test_broken.py": "def test_broken():\n    assert 1 == 2\n"}
    repo = write_tree(tmp_path / "repo", {**LEDGER_10_FILES, **broken})
    transport = ScriptedTransport(patch=dict(PATCHES))
    result = run_build(tmp_path, brownfield_design(), transport, repo=repo)
    assert int(result.exit_code) == 5, result.message
    assert "BASELINE_TESTS_FAILING" in result.message and "test_broken" in result.message
    assert transport.seen == [] and result.spent_usd == 0 and result.calls == []


# ---- `bin/` is source unless something says it is build output ----------------------------------------------

BIN_SOURCES = {"Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
               "src/lib.rs": "pub fn one() -> u32 { 1 }\n",
               "src/bin/tool.rs": 'fn main() { println!("{}", demo::one()); }\n',
               "src/bin/multi/main.rs": "fn main() {}\n",
               "bin/setup.sh": "#!/bin/sh\necho hi\n",
               "bin/notes.txt": "MZ is how a Windows program starts.\n"}
BIN_OUTPUT = {"web/Web.csproj": "<Project />\n", "web/bin/Debug/Web.deps.json": "{}\n",
              "java/.classpath": "<classpath />\n", "java/bin/app.properties": "a=1\n",
              "bin/pfx_rust": "\x7fELF\x02\x01", "bin/tool.exe": "MZ\x90\x00\x03", "bin/libpfx.a": "!<arch>\n",
              "src/bin/.env": ENV, ".git/config": "[core]\n", "bin/.git/HEAD": "ref\n"}


def test_a_copy_keeps_source_bin_directories_and_leaves_build_output(tmp_path, monkeypatch):
    repo = write_tree(tmp_path / "repo", {**BIN_SOURCES, **BIN_OUTPUT})
    (repo / "bin" / "link").symlink_to("setup.sh")
    monkeypatch.setattr(BrownfieldHarness, "run_tests", lambda self, root: self.legacy)
    harness = BrownfieldHarness(repo, brownfield_design(), None, tmp_path / "work")
    harness.prepare()
    kept = sorted([*BIN_SOURCES, "web/Web.csproj", "java/.classpath"])
    baseline = harness.baseline_dir
    assert sorted(p.relative_to(baseline).as_posix() for p in baseline.rglob("*") if not p.is_dir()) == kept
    assert sorted(harness.baseline_digests) == kept
    assert all((harness.current / name).is_file() for name in BIN_SOURCES)


def test_a_secret_committed_under_src_bin_halts(tmp_path, monkeypatch):
    repo = write_tree(tmp_path / "repo", {**BIN_SOURCES, "src/bin/leak.rs": f'const API_KEY: &str = "{FAKE_KEY}";\n'})
    monkeypatch.setattr(BrownfieldHarness, "run_tests", lambda self, root, **kw: pytest.fail("ran the repository"))
    with pytest.raises(SecurityError, match="src/bin/leak.rs"):
        BrownfieldHarness(repo, brownfield_design(), None, tmp_path / "work").prepare()


@needs
def test_src_bin_reaches_the_legacy_suite_and_the_sealed_trees(tmp_path):
    extra = {"src/bin/tool.rs": "fn main() {}\n",
             "tests/tool.rs": "#[test]\nfn tool_runs() {\n    let tool = env!(\"CARGO_BIN_EXE_tool\");\n"
                              "    assert!(std::process::Command::new(tool).status().unwrap().success());\n}\n"}
    repo = write_tree(tmp_path / "repo", {**LEDGER_10_FILES, **extra})
    result = run_build(tmp_path, brownfield_design(), ScriptedTransport(patch=dict(PATCHES)), repo=repo)
    assert int(result.exit_code) == 0, result.message
    for tree in ("baseline", "workspace"):
        assert (tmp_path / "run_test" / tree / "src/bin/tool.rs").read_text() == extra["src/bin/tool.rs"]


# ---- a repository's executable files stay executable ------------------------------------------------------


@needs
def test_a_repository_script_stays_executable_through_the_run_and_the_merge(tmp_path):
    script = {"scripts/run": "#!/bin/sh\necho ran\n",
              "tests/test_script.py": "import subprocess\n\n\ndef test_script():\n"
                                      "    assert subprocess.check_output(['scripts/run']) == b'ran\\n'\n"}
    repo = write_tree(tmp_path / "repo", {**LEDGER_10_FILES, **script})
    (repo / "scripts/run").chmod(0o755)
    (repo / "app/report.py").chmod(0o555)  # patched by the run: executable, and read-only in the repository

    def mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    design = tmp_path / "design.json"
    design.write_text(brownfield_design().model_dump_json())
    assert run_cli(tmp_path, ScriptedTransport(patch=dict(PATCHES)), "run", "--design", str(design), "--repo",
                   str(repo), "--budget", "1") == 0
    run_dir = next((tmp_path / ".polyfax" / "runs").iterdir())
    for tree in ("baseline", "workspace"):
        assert mode(run_dir / tree / "scripts/run") & 0o111 == 0o111
        assert mode(run_dir / tree / "app/report.py") & 0o311 == 0o311, "executable, and the copy is writable"
    assert b"\nold mode " not in packager.unified_patch(run_dir), "the run changes no file's mode"

    (run_dir / "workspace" / "app/report.py").chmod(0o644)  # as a run sealed without the bit would hold it
    assert "app/report.py" in packager.merge_back(run_dir, repo)
    assert "def headroom" in (repo / "app/report.py").read_text()
    assert mode(repo / "app/report.py") == 0o555 and mode(repo / "scripts/run") == 0o755
