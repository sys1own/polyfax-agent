"""Layer 1 guarantees: scrubbed environment, allowlisted argv and honest fault classification."""

from __future__ import annotations

import sys

import pytest

from polyfax_agent.sandbox import runner
from polyfax_agent.schemas.errors import SecurityError


def test_secrets_never_reach_the_child_and_rustup_home_does(tmp_path, monkeypatch):
    (tmp_path / "rustup" / "toolchains").mkdir(parents=True)
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path / "rustup"))
    for name in ("DEEPSEEK_API_KEY", "GH_TOKEN", "CLIENT_SECRET", "SOME_API"):
        monkeypatch.setenv(name, "value-that-must-not-leak")
    env = runner.build_scrubbed_env(tmp_path / "home", {"PYTHONPATH": "x", "EXTRA_TOKEN": "value"})
    assert env["RUSTUP_HOME"] == str(tmp_path / "rustup") and env["HOME"] == str(tmp_path / "home")
    assert not any(runner.SECRET_NAME.search(k) for k in env) and "value-that-must-not-leak" not in env.values()
    box = runner.Sandbox(tmp_path / "box")
    done = box.run([sys.executable, "-c", "print(sorted(__import__('os').environ))"], tmp_path)
    assert done.ok and "DEEPSEEK_API_KEY" not in done.stdout and "GH_TOKEN" not in done.stdout


@pytest.mark.parametrize("argv", [["sh", "-c", "true"], ["cargo", "build;rm"], ["cargo", "$(id)"], []])
def test_only_allowlisted_argv_without_shell_syntax_runs(argv):
    with pytest.raises(SecurityError):
        runner.check_argv(argv)


def test_version_control_directories_are_stripped(tmp_path):
    (tmp_path / "a" / ".git").mkdir(parents=True)
    (tmp_path / "a" / "kept.txt").write_text("x")
    runner.strip_vcs(tmp_path)
    assert not (tmp_path / "a" / ".git").exists() and (tmp_path / "a" / "kept.txt").exists()


def test_rustup_shim_failure_is_the_environment_not_the_code():
    done = runner.SandboxResult(("cargo",), 1, "", "error: rustup could not choose a version of cargo to run")
    assert runner.classify_toolchain_fault(done) == "SANDBOX_INIT_FAIL"
