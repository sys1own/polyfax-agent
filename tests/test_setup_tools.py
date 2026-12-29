"""Tools are found where installers put them, and `setup-tools` installs only what is missing.

Every program here is a stand-in script, and nothing is downloaded or installed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polyfax_agent import cli
from polyfax_agent.sandbox.runner import build_scrubbed_env
from polyfax_agent.service.studio import Studio
from polyfax_agent.storage import sealing, toolpaths
from polyfax_agent.toolchain import discovery, setup
from polyfax_agent.web.app import create_app

PINNED = ["install", "--git", "https://github.com/sys1own/context-bundler", "--rev",
          "e9d49f0e7f315c25344b6f56d8b9f44454d70b2b"]


def program(directory: Path, name: str, script: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{script or f'echo {name} 1.0.0'}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A machine with an empty PATH directory and an empty home: each test adds what it has.

    The sealing engine is the one thing carried over, by its explicit override: it may have been built into an
    external CARGO_TARGET_DIR, which this machine does not have."""
    engine = sealing.ir_binary()
    home, path = tmp_path / "home", tmp_path / "path"
    home.mkdir()
    path.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path))
    for name in ("CARGO_HOME", "CARGO_TARGET_DIR", *discovery.UPSTREAM_ENV.values()):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(sealing.IR_BIN_ENV, engine)
    monkeypatch.setattr(toolpaths, "GO_DIR", str(tmp_path / "no-go"))
    return home, path


def everything(path: Path, *leave_out: str) -> None:
    for name in ("git", "python3", "cargo", "rustc", "context-bundler", "context-builder", "g++", "node", "go"):
        if name not in leave_out:
            program(path, name)


def states(report: dict) -> dict[str, str]:
    return {tool["name"]: tool["state"] for tool in report["tools"]}


def test_context_tools_are_found_in_cargo_bin_without_it_on_path(host):
    home, _ = host
    for name in ("context-bundler", "context-builder"):
        program(home / ".cargo" / "bin", name, f"echo {name} 0.2.0")
    for name in ("context-bundler", "context-builder"):
        assert discovery.upstream_binary(name) == str(home / ".cargo" / "bin" / name)
        assert discovery.inventory()["tools"][name] == f"{name} 0.2.0"


def test_the_usual_directories_fill_gaps_and_never_shadow_path(host, monkeypatch, tmp_path):
    home, path = host
    program(home / ".local" / "bin", "node")
    program(home / ".cargo" / "bin", "cargo")
    program(tmp_path / "target" / "release", "polyfax-native")
    wanted = program(path, "cargo")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "target"))
    assert discovery.find_binary("cargo") == str(wanted)
    assert discovery.find_binary("node") == str(home / ".local" / "bin" / "node")
    assert discovery.find_binary("polyfax-native") == str(tmp_path / "target" / "release" / "polyfax-native")


def test_builds_see_the_directories_and_never_a_credential(host, monkeypatch, tmp_path):
    home, _ = host
    program(home / ".cargo" / "bin", "cargo")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-must-not-travel")
    monkeypatch.setenv("POLYFAX_WEB_TOKEN", "web-token")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    sandboxed, installing = build_scrubbed_env(tmp_path / "sandbox"), toolpaths.install_env()
    for env in (sandboxed, installing):
        assert str(home / ".cargo" / "bin") in env["PATH"].split(os.pathsep)
        assert "DEEPSEEK_API_KEY" not in env and "POLYFAX_WEB_TOKEN" not in env
    assert "HTTPS_PROXY" not in sandboxed and installing["HTTPS_PROXY"] == "http://proxy.invalid:3128"


def run_cli(argv: list[str], capsys) -> tuple[int, str]:
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    return stopped.value.code or 0, capsys.readouterr().out


def nothing_may_run(monkeypatch) -> None:
    def refuse(argv, *args, **kwargs):
        raise AssertionError(f"tried to run {argv}")

    monkeypatch.setattr(setup, "_run", refuse)


def test_check_only_reports_readiness_and_installs_nothing(host, monkeypatch, capsys):
    _, path = host
    everything(path, "context-builder", "go")
    nothing_may_run(monkeypatch)
    first = run_cli(["setup-tools", "--check-only"], capsys)
    assert first == run_cli(["setup-tools", "--check-only"], capsys), "asking twice gives the same answer"
    code, out = first
    assert code == 0 and "Every required tool is ready." in out
    rows = {line.split()[0]: line.split()[1:3] for line in out.splitlines() if line and not line.startswith(" ")}
    assert rows["cargo"] == ["required", "present"] and rows["polyfax-ir"] == ["required", "present"]
    assert rows["context-builder"] == ["optional", "missing"] and rows["go"] == ["optional", "missing"]
    assert "golang-go" in out


def test_a_missing_required_tool_exits_7_with_the_command_that_installs_it(host, monkeypatch, capsys):
    _, path = host
    everything(path, "cargo", "rustc")
    nothing_may_run(monkeypatch)
    code, out = run_cli(["setup-tools", "--check-only"], capsys)
    assert code == 7 and "Required tools are missing." in out
    assert f"to install what is still missing: {setup.RUSTUP_COMMAND}" in out


def test_a_rust_proxy_with_no_toolchain_is_not_reported_ready(host):
    _, path = host
    everything(path, "cargo", "context-builder")
    program(path, "cargo", "echo 'no default toolchain' >&2; exit 1")
    report = setup.setup_tools(check_only=False, system=False)
    assert states(report)["cargo"] == "unusable" and not report["ready"]
    assert states(report)["context-builder"] == "missing"  # nothing is built with a cargo that cannot run


def test_missing_context_tools_are_installed_from_the_pinned_revision_once(host, monkeypatch):
    home, path = host
    everything(path, "context-bundler", "context-builder")
    ran = []

    def install(argv, log, timeout=0):
        ran.append(argv)
        for name in argv[len(PINNED) + 1:]:
            program(home / ".cargo" / "bin", name)
        return True

    monkeypatch.setattr(setup, "_run", install)
    first = setup.setup_tools(system=False)
    assert [argv[1:] for argv in ran] == [[*PINNED, "context-bundler", "context-builder"]]
    assert states(first)["context-bundler"] == states(first)["context-builder"] == "installed"
    second = setup.setup_tools(system=False)
    assert len(ran) == 1 and states(second)["context-builder"] == "present" and second["ready"]


def test_a_failed_install_is_reported_and_leaves_the_host_ready(host, monkeypatch):
    _, path = host
    everything(path, "context-builder")
    monkeypatch.setattr(setup, "_run", lambda argv, log, timeout=0: False)
    report = setup.setup_tools(system=False)
    assert states(report)["context-builder"] == "failed" and report["ready"]


def test_system_packages_are_installed_only_without_a_password_and_only_when_allowed(host, monkeypatch):
    _, path = host
    everything(path, "g++", "go")
    ran = []

    def apt(argv, log, timeout=0):
        ran.append(argv)
        program(path, "g++")
        program(path, "go")
        return True

    monkeypatch.setattr(setup, "_run", apt)
    monkeypatch.setattr(setup, "system_command", lambda packages: "apt " + " ".join(packages))
    monkeypatch.setattr(setup, "_root_prefix", lambda: None)
    assert setup.setup_tools()["commands"] == ["apt g++ golang-go"] and not ran

    monkeypatch.setattr(setup, "_root_prefix", lambda: ["sudo", "-n", "apt-get"])
    assert setup.setup_tools(system=False)["commands"] == [] and not ran
    report = setup.setup_tools()
    assert ran == [["sudo", "-n", "apt-get", "install", "-y", "--no-install-recommends", "g++", "golang-go"]]
    assert states(report)["g++"] == states(report)["go"] == "installed" and report["commands"] == []


@pytest.mark.parametrize("flag", [True, False])
def test_serve_sets_tools_up_before_it_listens_only_when_asked(host, monkeypatch, tmp_path, capsys, flag):
    uvicorn = pytest.importorskip("uvicorn")
    _, path = host
    everything(path)
    order = []
    real = setup.setup_tools
    monkeypatch.setattr(setup, "setup_tools", lambda **kwargs: order.append("setup") or real(**kwargs))
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: order.append("listen"))
    nothing_may_run(monkeypatch)
    code, out = run_cli(["serve", "--projects-dir", str(tmp_path / "projects"),
                         *(["--auto-setup"] if flag else [])], capsys)
    assert code == 0 and order == (["setup", "listen"] if flag else ["listen"])
    assert ("Tools: all present" in out) is flag


def test_the_workspace_tells_optional_tools_from_required_ones(host, tmp_path):
    _, path = host
    everything(path, "context-builder", "rustc")
    studio = Studio(tmp_path / "projects")
    client = TestClient(create_app(studio, token=None), base_url="http://127.0.0.1:8000")
    notes = {note["name"]: note for note in client.get("/api/v1/capabilities").json()["toolchain_notes"]}
    assert notes["rust"]["required"] and "setup-tools" in notes["rust"]["message"]
    assert not notes["context-builder"]["required"]
    assert "optional - built-in fallback active" in notes["context-builder"]["message"]
    assert "context-bundler" not in notes

    program(path, "context-builder")  # installed while the server runs
    after = client.get("/api/v1/capabilities").json()
    assert after["ready"]["context_builder"] and "context-builder" in after["toolchain"]["tools"]
    studio.close()
