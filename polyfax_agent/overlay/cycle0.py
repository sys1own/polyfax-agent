"""Cycle-0: toolchain preflight, wave order and the trap-sentinel skeleton build (Mode 3)."""

from __future__ import annotations

from pathlib import Path

from polyfax_agent.emitters.model import Workspace
from polyfax_agent.overlay.workspace import Runner, materialize
from polyfax_agent.schemas.errors import PreflightError, ToolchainFault
from polyfax_agent.toolchain.discovery import require_languages


def kahn_waves(ws: Workspace) -> list[list[str]]:
    """Bottom-up layers: every unit's callees live in an earlier wave."""
    pending = {name: set(unit.callees) for name, unit in ws.units.items()}
    waves: list[list[str]] = []
    done: set[str] = set()
    while pending:
        ready = sorted(name for name, deps in pending.items() if deps <= done)
        if not ready:
            raise PreflightError(f"CYCLIC_DEPENDENCY_SCC: {sorted(pending)}")
        waves.append(ready)
        done.update(ready)
        for name in ready:
            del pending[name]
    return waves


def build_skeleton(ws: Workspace, runner: Runner, root: Path) -> None:
    """Every unit body is a sentinel trap. A skeleton that does not build means the interfaces are wrong."""
    require_languages(ws.languages)
    materialize(ws, root, {})
    built = runner.build(ws, root)
    if not built.ok:
        raise ToolchainFault(f"Cycle-0 {built.language} skeleton does not build:\n{built.log[-1500:]}",
                             "SANDBOX_INIT_FAIL", (built.language,))
