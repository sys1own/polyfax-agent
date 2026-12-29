"""`polyfax setup-tools`: find what a build host needs and install what can be installed without asking.

Idempotent: a tool that is already there is left alone. Nothing here raises for a missing tool or a failed
install; each ends up in the report with the command that would fix it.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from polyfax_agent.schemas.errors import PolyfaxError
from polyfax_agent.storage import sealing
from polyfax_agent.storage.toolpaths import install_env
from polyfax_agent.toolchain.discovery import UPSTREAM_ENV, find_binary, upstream_binary

CONTEXT_REPO = "https://github.com/sys1own/context-bundler"
CONTEXT_REV = "e9d49f0e7f315c25344b6f56d8b9f44454d70b2b"
REQUIRED_TOOLS = ("git", "python3", "cargo", "rustc", "polyfax-ir")
COMPANION_TOOLS = ("context-bundler", "context-builder")
OPTIONAL_TOOLS = ("g++", "node", "go")
APT_PACKAGES = {"git": "git", "g++": "g++", "node": "nodejs", "go": "golang-go"}
RUSTUP_COMMAND = "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y"
INSTALL_SECONDS = 30 * 60

Log = Callable[[str], None]


@dataclass
class Tool:
    name: str
    tier: str  # required, companion or optional
    state: str  # present, installed, built, missing, unusable or failed
    detail: str = ""  # where it is, or what to do about it

    @property
    def ready(self) -> bool:
        return self.state in ("present", "installed", "built")


def locate(name: str) -> str | None:
    if name == "polyfax-ir":
        return sealing.find_ir_binary()
    if name in UPSTREAM_ENV:
        return upstream_binary(name)
    if name == "python3":
        return find_binary(name) or sys.executable
    return find_binary(name)


def _run(argv: list[str], log: Log, timeout: float = INSTALL_SECONDS) -> bool:
    """One install step. Its output goes to stderr, so a long build is visibly doing something."""
    log("running: " + " ".join(argv))
    try:
        return subprocess.run(argv, env=install_env(), stdin=subprocess.DEVNULL, stdout=sys.stderr,
                              timeout=timeout).returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        log(f"{type(exc).__name__}: {exc}")
        return False


def _answers(path: str) -> bool:
    """A rustup proxy with no toolchain behind it is on disk and still cannot compile anything."""
    try:
        return subprocess.run([path, "--version"], env=install_env(), capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _inspect(name: str, tier: str) -> Tool:
    path = locate(name)
    if not path:
        return Tool(name, tier, "missing", _advice(name))
    if name in ("cargo", "rustc") and not _answers(path):
        return Tool(name, tier, "unusable", "run: rustup default stable")
    return Tool(name, tier, "present", path)


def _advice(name: str) -> str:
    if name in ("cargo", "rustc"):
        return f"install Rust: {RUSTUP_COMMAND}"
    if name == "polyfax-ir":
        return "run: polyfax setup-tools (or reinstall with pip install -e .)"
    if name in UPSTREAM_ENV:
        override = os.environ.get(UPSTREAM_ENV[name])
        if override:
            return f"{UPSTREAM_ENV[name]} names {override}, which is not a file"
        return "run: polyfax setup-tools (needs cargo)"
    if name in APT_PACKAGES:
        return system_command([APT_PACKAGES[name]])
    return f"install {name} with your package manager"


def system_command(packages: list[str]) -> str:
    if platform.system() == "Linux" and shutil.which("apt-get"):
        return f"sudo apt-get install -y {' '.join(packages)}"
    return f"install with your package manager: {' '.join(packages)}"


def _root_prefix() -> list[str] | None:
    """How to run apt-get without a password prompt, or None when that is not possible."""
    apt = shutil.which("apt-get")
    if not apt or not hasattr(os, "geteuid"):
        return None
    if os.geteuid() == 0:
        return ["env", "DEBIAN_FRONTEND=noninteractive", apt]
    sudo = shutil.which("sudo")
    if not sudo:
        return None
    try:
        allowed = subprocess.run([sudo, "-n", "true"], stdin=subprocess.DEVNULL, capture_output=True,
                                 timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [sudo, "-n", "env", "DEBIAN_FRONTEND=noninteractive", apt] if allowed else None


def _install_system(tools: dict[str, Tool], log: Log) -> list[str]:
    """apt-get the missing OS tools. Returns the commands a person has to run for what is still missing."""
    wanted = [name for name, tool in tools.items() if name in APT_PACKAGES and tool.state == "missing"]
    if not wanted:
        return []
    packages = [APT_PACKAGES[name] for name in wanted]
    apt = _root_prefix()
    if apt is None:
        return [system_command(packages)]
    install = [*apt, "install", "-y", "--no-install-recommends", *packages]
    if not _run(install, log):
        _run([*apt, "update"], log)  # a fresh container often has no package index yet
        if not _run(install, log):
            # One unavailable package must not hold back the others.
            for package in packages:
                _run([*apt, "install", "-y", "--no-install-recommends", package], log)
    for name in wanted:
        path = locate(name)
        if path:
            tools[name] = Tool(name, tools[name].tier, "installed", path)
    left = [APT_PACKAGES[name] for name in wanted if not tools[name].ready]
    return [system_command(left)] if left else []


def _build_engine(tools: dict[str, Tool], log: Log) -> None:
    if tools["polyfax-ir"].ready or not tools["cargo"].ready:
        return
    log("building polyfax-ir (cargo build --release)")
    try:
        built = sealing.build_ir_binary()
    except (PolyfaxError, OSError) as exc:
        tools["polyfax-ir"] = Tool("polyfax-ir", "required", "failed", str(exc)[-300:])
        return
    if built:
        tools["polyfax-ir"] = Tool("polyfax-ir", "required", "built", built)


def _install_companions(tools: dict[str, Tool], log: Log) -> None:
    wanted = [name for name in COMPANION_TOOLS
              if not tools[name].ready and not os.environ.get(UPSTREAM_ENV[name])]
    if not wanted or not (tools["cargo"].ready and tools["rustc"].ready):
        return
    argv = [locate("cargo"), "install", "--git", CONTEXT_REPO, "--rev", CONTEXT_REV, *wanted]
    ran = _run(argv, log)
    for name in wanted:
        path = locate(name)
        if path:
            tools[name] = Tool(name, "companion", "installed", path)
        else:
            why = "cargo install failed; see the output above" if not ran else \
                "installed, but not found: add cargo's bin directory to PATH"
            tools[name] = Tool(name, "companion", "failed", why)


def setup_tools(*, check_only: bool = False, system: bool = True, log: Log = lambda line: None) -> dict[str, Any]:
    """Inspect, and unless `check_only` install. `ready` is true when every required tool is."""
    tiers = [(REQUIRED_TOOLS, "required"), (COMPANION_TOOLS, "companion"), (OPTIONAL_TOOLS, "optional")]
    tools = {name: _inspect(name, tier) for names, tier in tiers for name in names}
    commands: list[str] = []
    if not check_only:
        if system:
            commands = _install_system(tools, log)
        _build_engine(tools, log)
        _install_companions(tools, log)
    else:
        missing = [APT_PACKAGES[n] for n, t in tools.items() if n in APT_PACKAGES and t.state == "missing"]
        commands = [system_command(missing)] if missing else []
    if any(tools[name].state == "missing" for name in ("cargo", "rustc")):
        commands.append(RUSTUP_COMMAND)
    return {"tools": [asdict(t) for t in tools.values()],
            "ready": all(t.ready for t in tools.values() if t.tier == "required"), "commands": commands}


def table(report: dict[str, Any]) -> str:
    rows = [("TOOL", "NEEDED", "STATE", "DETAIL")]
    rows += [(t["name"], "required" if t["tier"] == "required" else "optional", t["state"], t["detail"])
             for t in report["tools"]]
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    return "\n".join("  ".join([*(cell.ljust(width) for cell, width in zip(row, widths, strict=False)), row[3]])
                     for row in rows)
