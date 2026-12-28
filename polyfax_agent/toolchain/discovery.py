"""Deterministic tool discovery, sealed as ToolchainInventory (tag 0x18)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from functools import cache
from pathlib import Path
from typing import Any

from polyfax_agent.sandbox.runner import detect_backend, detect_rustup_home
from polyfax_agent.schemas.errors import ToolchainFault
from polyfax_agent.storage.sealing import Tag, seal_jcs

VERSION_ARGS = {"go": ("version",)}
BINARIES = (
    "rustc", "cargo", "cargo-mutants", "cargo-kani", "verus", "python3", "node", "tsc", "vitest", "stryker",
    "clang++", "g++", "cmake", "ninja", "mull-runner", "go", "gremlins", "buf", "schemathesis", "bwrap",
    "runsc", "git",
)
PY_MODULES = ("pytest", "hypothesis", "mutmut", "z3", "mypy", "tree_sitter")
UPSTREAM_ENV = {
    "context-builder": "POLYFAX_CONTEXT_BUILDER_BIN",
    "context-bundler": "POLYFAX_CONTEXT_BUNDLER_BIN",
}
REQUIRED = {
    "rust": ("cargo", "rustc"), "python": ("python3",), "typescript": ("node",), "javascript": ("node",),
    "cpp20": ("g++",), "go": ("go",),
}


def upstream_binary(name: str) -> str | None:
    """context-builder / context-bundler: env override first, then PATH."""
    override = os.environ.get(UPSTREAM_ENV[name])
    if override:
        return override if Path(override).is_file() else None
    return shutil.which(name)


def _version(path: str, name: str) -> str:
    try:
        done = subprocess.run([path, *VERSION_ARGS.get(name, ("--version",))], capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unusable: {type(exc).__name__}"
    text = (done.stdout or done.stderr).strip().splitlines()
    return text[0][:120] if text else "unknown"


@cache
def _discover() -> dict[str, Any]:
    tools = {name: _version(path, name) for name in BINARIES if (path := shutil.which(name))}
    for name in UPSTREAM_ENV:
        path = upstream_binary(name)
        if path:
            tools[name] = _version(path, name)
    modules = [m for m in PY_MODULES if importlib.util.find_spec(m) is not None]
    backend, network = detect_backend()
    return {
        "schema_version": "polyfax.toolchain.v1",
        "tools": tools,
        "python_modules": modules,
        "sandbox_backend": backend,
        "network_isolation": network,
        "rustup_home_preserved": detect_rustup_home() is not None,
        "kani_available": "cargo-kani" in tools,
        "mutation_backend": "polyfax_ast_mutator",
    }


def inventory() -> dict[str, Any]:
    body = _discover()
    return {**body, "digest_0x18": seal_jcs(Tag.POLYFAX_TOOLCHAIN_FINGERPRINT, body)}


def require_languages(languages: tuple[str, ...]) -> None:
    """Cycle-0 preflight: every tool a target language needs must exist (exit 7 otherwise)."""
    for language in languages:
        for binary in REQUIRED[language]:
            if not shutil.which(binary):
                raise ToolchainFault(f"{language} requires {binary}", "MISSING_BINARY", (binary,))
