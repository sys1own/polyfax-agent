"""Deterministic tool discovery, sealed as ToolchainInventory (tag 0x18)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

from polyfax_agent.sandbox.runner import build_scrubbed_env, detect_backend, detect_rustup_home
from polyfax_agent.schemas.errors import ToolchainFault
from polyfax_agent.storage.sealing import Tag, seal_jcs
from polyfax_agent.storage.toolpaths import search_path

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
# Minimum versions that a binary on PATH does not prove by itself.
REQUIREMENT_NOTES = {"typescript": "Node >= 22.6 (--experimental-strip-types)"}
TYPE_STRIPPING_PROBE = ("--experimental-strip-types", "-e", "const x: number = 1;")
TYPE_STRIPPING_HINT = "Node >= 22.6 required for --experimental-strip-types"
PROBE_TIMEOUT_SECONDS = 5


def find_binary(name: str) -> str | None:
    """A program on PATH or in one of the usual install directories."""
    return shutil.which(name, path=search_path())


def upstream_binary(name: str) -> str | None:
    """context-builder / context-bundler: env override first, then `find_binary`."""
    override = os.environ.get(UPSTREAM_ENV[name])
    if override:
        return override if Path(override).is_file() else None
    return find_binary(name)


def _version(path: str, name: str) -> str:
    try:
        done = subprocess.run([path, *VERSION_ARGS.get(name, ("--version",))], capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unusable: {type(exc).__name__}"
    text = (done.stdout or done.stderr).strip().splitlines()
    return text[0][:120] if text else "unknown"


def _strips_types(node: str) -> bool:
    """Run one typed statement the way generated TypeScript is run: type stripping, scrubbed environment."""
    with tempfile.TemporaryDirectory(prefix="polyfax_probe_") as home:
        try:
            done = subprocess.run([node, *TYPE_STRIPPING_PROBE], cwd=home, env=build_scrubbed_env(Path(home)),
                                  capture_output=True, timeout=PROBE_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            return False
    return done.returncode == 0


def language_blocker(language: str) -> tuple[str, str] | None:
    """(binary, reason) when this host cannot build and run a language, else None."""
    for binary in REQUIRED[language]:
        if not find_binary(binary):
            return binary, f"{language} requires {binary}"
    if language == "typescript":
        node = find_binary("node")
        if not _strips_types(node):
            return "node", f"typescript is unavailable: {TYPE_STRIPPING_HINT} (found {_version(node, 'node')})"
    return None


def _located() -> tuple[tuple[str, str], ...]:
    found = [(name, find_binary(name)) for name in BINARIES]
    found += [(name, upstream_binary(name)) for name in UPSTREAM_ENV]
    return tuple((name, path) for name, path in found if path)


@cache
def _discover(located: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    """Probed once per set of binaries, so a tool installed while the server runs is picked up."""
    tools = {name: _version(path, name) for name, path in located}
    modules = [m for m in PY_MODULES if importlib.util.find_spec(m) is not None]
    backend, network = detect_backend()
    blocked = {language: found[1] for language in sorted(REQUIRED) if (found := language_blocker(language))}
    return {
        "schema_version": "polyfax.toolchain.v1",
        "tools": tools,
        "unavailable_languages": blocked,
        "python_modules": modules,
        "sandbox_backend": backend,
        "network_isolation": network,
        "rustup_home_preserved": detect_rustup_home() is not None,
        "kani_available": "cargo-kani" in tools,
        "mutation_backend": "polyfax_ast_mutator",
    }


def inventory() -> dict[str, Any]:
    body = _discover(_located())
    return {**body, "digest_0x18": seal_jcs(Tag.POLYFAX_TOOLCHAIN_FINGERPRINT, body)}


def require_languages(languages: tuple[str, ...]) -> None:
    """Cycle-0 preflight: every tool a target language needs must exist and work (exit 7 otherwise)."""
    for language in languages:
        found = language_blocker(language)
        if found:
            raise ToolchainFault(found[1], "MISSING_BINARY", (found[0],))
