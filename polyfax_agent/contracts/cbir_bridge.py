"""Subprocess seam to `context-bundler` / `context-builder`, plus deterministic SMT lowering.

Binaries are found through POLYFAX_CONTEXT_BUNDLER_BIN / POLYFAX_CONTEXT_BUILDER_BIN, PATH or the usual install
directories. They are optional: a caller that needs them gets a toolchain fault (exit 7) when they are absent.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from polyfax_agent.sandbox.runner import Sandbox, SandboxResult
from polyfax_agent.schemas.errors import PreflightError, ToolchainFault
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode, translate_context_builder_exit
from polyfax_agent.toolchain.discovery import upstream_binary

_SYMBOL = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_OPS = {"<=": "<=", "<": "<", ">=": ">=", ">": ">", "==": "=", "=": "=", "!=": "distinct"}


def _number(value: Any, real: bool) -> str:
    fraction = Fraction(str(value))
    text = str(abs(fraction.numerator)) if fraction.denominator == 1 else \
        f"(/ {abs(fraction.numerator)} {fraction.denominator})"
    if real and fraction.denominator == 1:
        text += ".0"
    return f"(- {text})" if fraction < 0 else text


def lower_linear_constraints_to_smt2(constraints: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, str]]]:
    """Closed-world JSON linear constraints to (declarations, [{id, smt2}]).

    Each constraint is {"id", "lhs": [{"var", "coeff"}], "op", "rhs"}. No model ever writes SMT-LIB text.
    """
    real = False
    for constraint in constraints:
        values = [constraint.get("rhs")] + [t.get("coeff", 1) for t in constraint.get("lhs", [])]
        try:
            real = real or any(Fraction(str(v)).denominator != 1 for v in values)
        except (ValueError, ZeroDivisionError) as exc:
            raise PreflightError(f"non-numeric constraint value in {constraint.get('id')!r}") from exc
    variables: set[str] = set()
    clauses: list[dict[str, str]] = []
    seen: set[str] = set()
    for constraint in constraints:
        clause_id, op, terms = constraint.get("id"), constraint.get("op"), constraint.get("lhs")
        if not isinstance(clause_id, str) or not clause_id or clause_id in seen or op not in _OPS or not terms:
            raise PreflightError(f"malformed linear constraint: {clause_id!r}")
        seen.add(clause_id)
        parts = []
        for term in terms:
            name = term.get("var")
            if not isinstance(name, str) or not _SYMBOL.match(name):
                raise PreflightError(f"bad constraint variable: {name!r}")
            variables.add(name)
            coefficient = Fraction(str(term.get("coeff", 1)))
            parts.append(name if coefficient == 1 else f"(* {_number(term['coeff'], real)} {name})")
        left = parts[0] if len(parts) == 1 else f"(+ {' '.join(parts)})"
        clauses.append({"id": clause_id,
                        "smt2": f"({_OPS[op]} {left} {_number(constraint.get('rhs'), real)})"})
    sort = "Real" if real else "Int"
    return [f"(declare-const {v} {sort})" for v in sorted(variables)], clauses


@dataclass(frozen=True)
class UpstreamResult:
    exit_code: PolyfaxExitCode
    result: SandboxResult

    @property
    def ok(self) -> bool:
        return self.result.ok


class CbirBridge:
    """Zero-LLM upstream operations (`--dev --no-llm`, scaffold, apply, diff)."""

    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox

    @staticmethod
    def available() -> bool:
        return bool(upstream_binary("context-bundler") and upstream_binary("context-builder"))

    def _run(self, tool: str, args: list[str], cwd: Path, timeout: float = 600.0) -> UpstreamResult:
        binary = upstream_binary(f"context-{tool}")
        if not binary:
            raise ToolchainFault(f"context-{tool} not found", "MISSING_BINARY", (f"context-{tool}", *args))
        result = self.sandbox.run([binary, *args], cwd, timeout=timeout)
        reason = result.stderr if result.returncode else ""
        lowered = reason.lower()
        if "sandbox" in lowered and "unavailable" in lowered:
            reason = "SandboxUnavailable"
        elif "toolchain_failure" in lowered:
            reason = "toolchain_failure"
        elif "oracle_incomplete" in lowered:
            reason = "oracle_incomplete"
        return UpstreamResult(translate_context_builder_exit(tool, result.returncode, reason), result)

    def pack_ir(self, repo: Path, out: Path, base: Path) -> UpstreamResult:
        return self._run("bundler", ["pack-ir", str(repo), "--dev", "--no-llm", "--with-base", str(base),
                                     "--out", str(out)], repo)

    def bundle(self, repo: Path, budget: int) -> dict[str, Any]:
        done = self._run("bundler", ["bundle", str(repo), "--format", "json", "--budget", str(budget),
                                     "--stdout"], repo)
        if not done.ok:
            raise PreflightError(f"context-bundler bundle failed: {done.result.stderr[-400:]}")
        return json.loads(done.result.stdout)

    def inspect(self, repo: Path, cache: Path) -> dict[str, Any]:
        """Topology counts for a repository; an empty dict when the bundler cannot report them."""
        done = self._run("bundler", ["inspect", str(repo), "--json", "--cache-dir", str(cache)], repo, 120.0)
        try:
            return json.loads(done.result.stdout) if done.ok else {}
        except json.JSONDecodeError:
            return {}

    def bundle_markdown(self, repo: Path, budget: int, out: Path, cache: Path) -> str:
        """Write the deterministic context map to `out`. Returns the bundler's one-line report."""
        done = self._run("bundler", ["bundle", str(repo), "--no-llm", "--budget", str(budget), "--format", "md",
                                     "--out", str(out), "--cache-dir", str(cache), "--no-incremental"], repo, 120.0)
        if not done.ok or not out.is_file():
            raise PreflightError(f"context-bundler bundle failed: {done.result.stderr[-400:]}")
        return done.result.stderr

    def heal(self, ir: Path) -> UpstreamResult:
        return self._run("builder", ["heal", "--json", str(ir)], ir.parent)

    def fmt(self, ir: Path) -> UpstreamResult:
        return self._run("builder", ["fmt", str(ir)], ir.parent)

    def seal(self, ir: Path, out: Path, base: Path | None = None) -> UpstreamResult:
        args = ["seal", "--out", str(out)] + (["--base", str(base)] if base else []) + [str(ir)]
        return self._run("builder", args, ir.parent)

    def scaffold(self, ir: Path, out: Path) -> UpstreamResult:
        return self._run("builder", ["compile", "--scaffold-only", "--out", str(out), "--force", str(ir)], ir.parent)

    def apply(self, ir: Path, base: Path, out: Path) -> UpstreamResult:
        return self._run("builder", ["apply", str(ir), "--base", str(base), "--out", str(out)], ir.parent)

    def diff(self, old: Path, new: Path) -> UpstreamResult:
        return self._run("builder", ["diff", "--json", str(old), str(new)], old.parent)

    def baseline(self, repo: Path, work: Path | None = None) -> tuple[Path, Path]:
        """pack-ir a brownfield repository into (ir, base) under a private directory."""
        work = work or Path(tempfile.mkdtemp(prefix="polyfax_cbir_", dir=self.sandbox.scratch))
        ir, base = work / "ir.cbir.md", work / "base.cbir-base"
        done = self.pack_ir(repo, ir, base)
        if not done.ok:
            raise PreflightError(f"pack-ir failed ({done.result.returncode}): {done.result.stderr[-400:]}")
        return ir, base
