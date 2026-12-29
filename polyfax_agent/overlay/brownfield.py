"""Mode 2: differential patching of an existing Rust and/or Python repository.

A unit names one symbol in one file. The model returns replacement items; the harness splices exactly those
items, so every other byte of the repository is preserved by construction and re-checked by digest. Locked
acceptance tests and the legacy suite run with the native runners.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path

from polyfax_agent.overlay.workspace import SKIP_DIRS, Runner, clone_tree, tree_digests, write_text
from polyfax_agent.sandbox.runner import classify_toolchain_fault
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import PreflightError, ToolchainFault
from polyfax_agent.storage.sealing import Tag, seal_bytes
from polyfax_agent.verify_core import ast_guard, leak_scanner, mutation_audit

SUPPORTED = ("rust", "python")


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    body_start: int
    body_end: int
    header: str


def _children(node, language):
    for child in node.named_children:
        if language == "python" and child.type == "decorated_definition":
            yield child, child.child_by_field_name("definition")
        else:
            yield child, child


def find_symbol(language: str, source: str, symbol: str) -> Span | None:
    """Locate `name` or `Type::name` / `Class.name` (top level, or one impl/class level down)."""
    data = source.encode()
    root = ast_guard.parser(language).parse(data).root_node
    owner, _, name = symbol.replace("::", ".").rpartition(".")

    def text(node) -> str:
        return data[node.start_byte:node.end_byte].decode()

    def span(outer, node) -> Span:
        body = node.child_by_field_name("body")
        header = data[node.start_byte:body.start_byte if body else node.end_byte].decode()
        return Span(outer.start_byte, outer.end_byte, body.start_byte if body else node.end_byte,
                    body.end_byte if body else node.end_byte, header)

    def search(node, wanted_owner: str):
        for outer, item in _children(node, language):
            if item is None:
                continue
            if item.type in ("impl_item", "class_definition"):
                label = item.child_by_field_name("type") or item.child_by_field_name("name")
                if wanted_owner and label is not None and text(label).split("<")[0] == wanted_owner:
                    found = search(item.child_by_field_name("body"), "")
                    if found:
                        return found
                    continue
                if wanted_owner or item.type == "impl_item":
                    continue
            identifier = item.child_by_field_name("name")
            if not wanted_owner and identifier is not None and text(identifier) == name:
                return span(outer, item)
        return None

    return search(root, owner)


def _normalize(header: str) -> str:
    collapsed = re.sub(r"\s+", " ", header).strip().rstrip(":{").strip()
    return re.sub(r"\s*([(),:<>\[\]&=-])\s*", r"\1", collapsed).replace(",)", ")")


def splice(language: str, source: str, symbol: str, code: str) -> str:
    """Replace the symbol with `code`, or append it (inside its impl/class when qualified)."""
    data = source.encode()
    found = find_symbol(language, source, symbol)
    code = code.strip("\n")
    owner = symbol.replace("::", ".").rpartition(".")[0]
    if found:
        line_start = data.rfind(b"\n", 0, found.start) + 1
        indent = data[line_start:found.start].decode()
        indent = indent if not indent.strip() else ""
        body = _reindent(code, indent)
        return (data[:line_start] + body.encode() + data[found.end:]).decode()
    if owner:
        container = find_symbol(language, source, owner) if language == "python" else _impl_span(source, owner)
        if container is None:
            raise PreflightError(f"DANGLING_SYMBOL_REF: no {owner} to add {symbol} to")
        if language == "python":
            return (data[:container.end] + ("\n\n" + _reindent(code, "    ")).encode()
                    + data[container.end:]).decode()
        close = data.rfind(b"}", 0, container.end)
        return (data[:close] + ("\n" + _reindent(code, "    ") + "\n").encode() + data[close:]).decode()
    separator = "\n\n\n" if language == "python" else "\n\n"
    return (source.rstrip("\n") + separator + code + "\n") if source.strip() else code + "\n"


def _impl_span(source: str, owner: str) -> Span | None:
    data = source.encode()
    root = ast_guard.parser("rust").parse(data).root_node
    for node in root.named_children:
        label = node.child_by_field_name("type") if node.type == "impl_item" else None
        if label is not None and data[label.start_byte:label.end_byte].decode().split("<")[0] == owner \
                and node.child_by_field_name("trait") is None:
            return Span(node.start_byte, node.end_byte, node.start_byte, node.end_byte, "")
    return None


def _reindent(code: str, indent: str) -> str:
    lines = code.expandtabs(4).split("\n")
    common = min((len(line) - len(line.lstrip()) for line in lines if line.strip()), default=0)
    return "\n".join(indent + line[common:] if line.strip() else "" for line in lines)


def signature_matches(language: str, code: str, symbol: str, approved: str) -> bool:
    name = symbol.replace("::", ".").rpartition(".")[2]
    found = find_symbol(language, _reindent(code, ""), name)
    if found is None:
        return False
    header = found.header
    if language == "rust":
        header = re.sub(r"^(?:\s*(?://[^\n]*|#\[[^\]]*\])\n)*", "", header)
    return _normalize(header) == _normalize(approved)


@dataclass(frozen=True)
class TestOutcome:
    ok: bool
    passed: frozenset[str]
    failed: frozenset[str]
    log: str
    build_failed: bool = False


class BrownfieldHarness:
    def __init__(self, repo: Path, design: BuildSpec, runner: Runner, workdir: Path, *, max_mutants: int = 12):
        for unit in design.units:
            if unit.language not in SUPPORTED:
                raise PreflightError(f"UNSUPPORTED_LANGUAGE_EMITTER: brownfield patching supports "
                                     f"{'/'.join(SUPPORTED)}, not {unit.language}")
        self.repo, self.design, self.runner = Path(repo), design, runner
        self.baseline_dir = workdir / "baseline"
        self.current = workdir / "current"
        self.mutants = workdir / "mutants"
        self.max_mutants = max_mutants
        self.languages = tuple(sorted({u.language for u in design.units}))
        self.baseline_digests: dict[str, str] = {}
        self.legacy = TestOutcome(True, frozenset(), frozenset(), "")

    def target_files(self) -> set[str]:
        return {u.path for u in self.design.units} | {t.path for t in self.design.test_files}

    def units_by_path(self) -> dict[str, list[UnitDesign]]:
        grouped: dict[str, list[UnitDesign]] = {}
        for unit in self.design.units:
            grouped.setdefault(unit.path, []).append(unit)
        return grouped

    def run_tests(self, root: Path) -> TestOutcome:
        passed: set[str] = set()
        failed: set[str] = set()
        logs, ok, build_failed = [], True, False
        if (root / "Cargo.toml").is_file():
            for source in root.rglob("*.rs"):
                os.utime(source)
            self.runner.cargo_target.mkdir(exist_ok=True)
            done = self.runner.launch(["cargo", "test", "--offline", "--no-fail-fast", "--quiet", "--",
                                     "--format=pretty"], root, timeout=600)
            self._check_toolchain(done)
            for name, verdict in re.findall(r"^test (\S+) \.\.\. (ok|FAILED)$", done.stdout, re.M):
                (passed if verdict == "ok" else failed).add(f"cargo::{name}")
            ok &= done.ok
            build_failed |= not done.ok and "test result:" not in done.stdout
            logs.append((done.stderr + done.stdout)[-2500:])
        if any(root.rglob("test_*.py")) or any(root.rglob("*_test.py")):
            report = root / ".pfx_report.xml"
            done = self.runner.sandbox.run(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report.name}"],
                root, env={"PYTHONPATH": str(root)}, timeout=600)
            self._check_toolchain(done)
            if "No module named pytest" in done.stderr:
                raise ToolchainFault("pytest is not installed", "MISSING_BINARY", (sys.executable, "-m", "pytest"))
            if report.is_file():
                for case in ElementTree.parse(report).getroot().iter("testcase"):
                    name = f"pytest::{case.get('classname')}::{case.get('name')}"
                    bad = any(child.tag in ("failure", "error") for child in case)
                    (failed if bad else passed).add(name)
                report.unlink()
            ok &= done.returncode in (0, 5)
            build_failed |= done.returncode == 2  # collection or import error
            logs.append(done.stdout[-2500:])
        return TestOutcome(ok, frozenset(passed), frozenset(failed), "\n".join(logs), build_failed)

    def _check_toolchain(self, result) -> None:
        fault = classify_toolchain_fault(result)
        if fault:
            raise ToolchainFault(result.stderr[-500:], fault, result.argv)

    def prepare(self) -> None:
        """Copy the repository, screen the copy for secrets, then run the legacy suite before anything changes.

        The order matters. The copy leaves `.env` files behind, so a developer's local credentials are no finding;
        a secret committed to the repository is one, and it halts before any of the repository's code runs."""
        clone_tree(self.repo, self.baseline_dir)
        leak_scanner.require_clean([f for f in leak_scanner.scan_tree(self.baseline_dir, frozenset(SKIP_DIRS))
                                    if f.violation == "SECRET_LEAK"])
        self.baseline_digests = tree_digests(self.baseline_dir)
        clone_tree(self.baseline_dir, self.current)
        self.legacy = self.run_tests(self.current)
        shutil.rmtree(self.current)
        clone_tree(self.baseline_dir, self.current)
        for test in self.design.test_files:
            write_text(self.current, test.path, test.content)

    def acceptance_is_vacuous(self) -> bool:
        """True when the locked acceptance tests already pass before any change was made."""
        probe = self.mutants.with_name("vacuity")
        clone_tree(self.baseline_dir, probe)
        for test in self.design.test_files:
            write_text(probe, test.path, test.content)
        outcome = self.run_tests(probe)
        shutil.rmtree(probe, ignore_errors=True)
        return outcome.ok

    def apply(self, root: Path, items: dict[str, str], imports: dict[str, tuple[str, ...]]) -> list[str]:
        """items: unit name -> replacement code. Returns problems (signature drift, purity)."""
        problems: list[str] = []
        for path, units in self.units_by_path().items():
            target = root / path
            source = target.read_text(encoding="utf-8") if target.is_file() else ""
            language = units[0].language
            added = [i for i in imports.get(path, ()) if i.strip() and i.strip() not in source]
            for unit in units:
                code = items.get(unit.name, "")
                if not code.strip():
                    problems.append(f"{unit.name}: no code was produced")
                    continue
                if not signature_matches(language, code, unit.name, unit.signature):
                    problems.append(f"{unit.name}: signature must be exactly `{unit.signature}`")
                    continue
                span = find_symbol(language, _reindent(code, ""), unit.name.replace("::", ".").rpartition(".")[2])
                body = _reindent(code, "").encode()[span.body_start:span.body_end].decode()
                if language == "rust":
                    body = body.strip()[1:-1]
                for finding in ast_guard.purity_violations(language, _reindent(body, ""), (),
                                                           ("os", "pathlib")):
                    if "does not parse" not in finding:
                        problems.append(f"{unit.name}: {finding}")
                source = splice(language, source, unit.name, code)
            if added:
                source = self._add_imports(language, source, added)
            write_text(root, path, source)
        return problems

    @staticmethod
    def _add_imports(language: str, source: str, imports: list[str]) -> str:
        lines = source.split("\n")
        prefix = ("use ",) if language == "rust" else ("import ", "from ")
        positions = [i for i, line in enumerate(lines) if line.startswith(prefix)]
        at = positions[-1] + 1 if positions else 0
        return "\n".join(lines[:at] + imports + lines[at:])

    def untouched_identity(self, root: Path | None = None) -> float:
        """Share of files outside the change set whose bytes are unchanged."""
        now = tree_digests(root or self.current)
        outside = [p for p in self.baseline_digests if p not in self.target_files()]
        if not outside:
            return 1.0
        return sum(now.get(p) == self.baseline_digests[p] for p in outside) / len(outside)

    def changed_digests(self) -> dict[str, str]:
        return {p: seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, (self.current / p).read_bytes())
                for p in sorted(self.target_files()) if (self.current / p).is_file()}

    def mutation(self, unit: UnitDesign) -> mutation_audit.MutationReport:
        """Advisory: mutate the patched symbol's body and report which mutants the locked tests notice.

        Without typed inputs there is no way to filter equivalent mutants, so this score is reported and does
        not gate. Brownfield non-vacuity is instead that the acceptance tests fail on the unpatched baseline.
        """
        if not self.run_tests(self.current).ok:
            raise PreflightError("mutation audit needs a candidate that passes its tests")
        source = (self.current / unit.path).read_text(encoding="utf-8")
        span = find_symbol(unit.language, source, unit.name)
        data = source.encode()
        body = data[span.body_start:span.body_end].decode()
        indent = ""
        if unit.language == "python":
            line_start = data.rfind(b"\n", 0, span.body_start) + 1
            indent = " " * (span.body_start - line_start)
            body = _reindent(indent + body, "")
        else:
            body = body[1:-1]
        policy = mutation_audit.MutationAdequacyPolicy(max_mutants_per_unit=self.max_mutants)

        def evaluate(mutants):
            clone_tree(self.current, self.mutants)
            results = []
            for mutant in mutants:
                if unit.language == "python":
                    patched = _reindent(mutant.body, indent).lstrip(" ")
                else:
                    patched = "{" + mutant.body + "}"
                (self.mutants / unit.path).write_bytes(
                    data[:span.body_start] + patched.encode() + data[span.body_end:])
                outcome = self.run_tests(self.mutants)
                results.append("unviable" if outcome.build_failed else
                               "contract_kill" if not outcome.ok else "survived")
            return results

        return mutation_audit.audit(unit.language, body, (), 1.0, evaluate, policy,
                                    security_boundary=unit.security_boundary)
