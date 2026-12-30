"""Copy-on-write overlay trees, unified builds and black-box case execution."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polyfax_agent.emitters import ffi, logic, rust_lang
from polyfax_agent.emitters.model import Unit, Workspace
from polyfax_agent.emitters.router import BACKENDS, render_unit, uses_ffi, workspace_files
from polyfax_agent.sandbox.runner import SENTINEL_EXIT, Sandbox, SandboxResult, classify_toolchain_fault
from polyfax_agent.schemas.errors import ToolchainFault
from polyfax_agent.storage.sealing import Tag, seal_file, seal_jcs
from polyfax_agent.verify_core import leak_scanner

_FICLONE = 0x40049409
SKIP_DIRS = frozenset({".git", "target", "__pycache__", ".pytest_cache", "node_modules"})
# `bin/` is as often source (Rust's `src/bin/`, a project's scripts) as build output, so its name alone decides nothing.
# Beside one of these (.NET, Visual C++, Eclipse) it is output as a whole.
_BIN_OUTPUT_MARKERS = (".csproj", ".fsproj", ".vbproj", ".vcxproj", ".classpath")
# Anywhere else only its compiled files are: ELF, Mach-O, Java class, static archive and WebAssembly (PE is below).
_COMPILED_MAGIC = (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                   b"\xca\xfe\xba\xbe", b"!<arch>\n", b"\x00asm")
# The `.env.*` names that by convention hold placeholders, not values. They are copied, and scanned like any file.
ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})


def is_env_file(name: str) -> bool:
    """A local environment file (`.env`, `.env.local`, ...), which is where a developer's credentials live."""
    return name == ".env" or (name.startswith(".env.") and name not in ENV_TEMPLATES)


def clone_file(source: str, destination: str) -> None:
    """Reflink where the filesystem allows it, else copy. Always yields a fresh mtime. Of the source's mode only
    the executable bits come across, so that a repository's scripts still run and a read-only file can be patched."""
    with open(source, "rb") as src, open(destination, "wb") as dst:
        try:
            fcntl.ioctl(dst.fileno(), _FICLONE, src.fileno())
        except OSError:
            shutil.copyfileobj(src, dst)
        executable = os.fstat(src.fileno()).st_mode & 0o111
        if executable:
            os.fchmod(dst.fileno(), os.fstat(dst.fileno()).st_mode | executable)


def _is_compiled(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with open(path, "rb") as handle:
        start = handle.read(64)
    # Two letters are too little to know a Windows program by; its header also holds zero bytes.
    return start.startswith(_COMPILED_MAGIC) or (start.startswith(b"MZ") and b"\0" in start)


def walk_tree(root: Path) -> Iterator[tuple[Path, list[str]]]:
    """Each directory of a tree with its files, in order, without version control data, caches or build output."""
    for current, dirs, files in os.walk(root):
        directory = Path(current)
        output = any(name.endswith(_BIN_OUTPUT_MARKERS) for name in files)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (output and d == "bin"))
        if "bin" in directory.relative_to(root).parts:
            files = [name for name in files if not _is_compiled(directory / name)]
        yield directory, sorted(files)


def clone_tree(source: Path, destination: Path) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    for directory, files in walk_tree(source):
        relative = directory.relative_to(source)
        (destination / relative).mkdir(exist_ok=True)
        for name in files:
            path = directory / name
            # An environment file holds credentials, so it is never copied into a run directory.
            if not is_env_file(name) and not path.is_symlink():
                clone_file(str(path), str(destination / relative / name))


def tree_files(root: Path) -> list[Path]:
    return [directory / name for directory, files in walk_tree(root) for name in files]


def scan_workspace(root: Path) -> list[leak_scanner.Finding]:
    """The leak scan over every regular file of a tree, chosen by the same rule that copies and seals it."""
    return leak_scanner.scan_files({p.relative_to(root).as_posix(): p.read_bytes().decode("utf-8", "replace")
                                    for p in tree_files(root) if p.is_file() and not p.is_symlink()})


def tree_digests(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): seal_file(Tag.POLYFAX_RAW_FILE_BYTES, p) for p in tree_files(root)}


def tree_root(root: Path) -> str:
    """Wave snapshot Merkle root (tag 0x0E)."""
    return seal_jcs(Tag.POLYFAX_WAVE_SNAPSHOT_ROOT, tree_digests(root))


def write_text(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@dataclass(frozen=True)
class UnitCode:
    body: str
    imports: tuple[str, ...] = ()


def unit_source(ws: Workspace, unit: Unit, code: UnitCode | None) -> tuple[str, str]:
    if unit.lane == "DETERMINISTIC_EMITTER":
        return render_unit(ws, unit, logic.emit_body(ws, unit))
    return render_unit(ws, unit, code.body if code else None, code.imports if code else ())


def materialize(ws: Workspace, root: Path, code: dict[str, UnitCode]) -> None:
    """Write the whole unified workspace. Units without code are trap sentinels."""
    for relative, content in workspace_files(ws).items():
        write_text(root, relative, content)
    for name, unit in ws.units.items():
        relative, content = unit_source(ws, unit, code.get(name))
        write_text(root, relative, content)


@dataclass(frozen=True)
class BuildResult:
    ok: bool
    language: str = ""
    log: str = ""


_DIAGNOSTIC = re.compile(r"^(?:error(?:\[E\d+\])?:|.*?(?:: error\b|error TS\d+)|Traceback |SyntaxError:)", re.M)


def diagnostic_span(output: str, limit: int) -> str:
    """The part of a build log a repair needs: from the first error, with the notes that follow it (where a
    value was first assigned, what was expected), not whatever happens to be at the end."""
    found = _DIAGNOSTIC.search(output)
    return output[found.start():][:limit] if found else output[-limit:]


def wire_reply(line: bytes) -> tuple[int, dict] | None:
    """One NDJSON reply as (id, reply), or None for a line that is not one. Text that is not valid Unicode is a
    schema violation: a lenient decoder would turn a body's broken bytes into a different, plausible answer."""
    bad = ""
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        text, bad = line.decode("utf-8", "replace"), "the reply is not valid UTF-8"
    try:
        reply = json.loads(text)
        number = int(reply.pop("id"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if not bad:
        try:
            json.dumps(reply, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            bad = "the reply holds a lone surrogate, which is not valid Unicode"
    return number, {"schema_violation": bad} if bad else reply


class Runner:
    """Builds and runs a workspace inside the sandbox with a shared incremental cargo target."""

    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox
        self.cargo_target = sandbox.scratch / "cargo-target"

    def _env(self) -> dict[str, str]:
        return {"CARGO_TARGET_DIR": str(self.cargo_target)}

    def launch(self, argv: list[str], root: Path, *, stdin: str | None = None,
             timeout: float | None = None) -> SandboxResult:
        return self.sandbox.run(argv, root, stdin=stdin, env=self._env(), timeout=timeout,
                                writable=(self.cargo_target,) if self.cargo_target.exists() else ())

    def build(self, ws: Workspace, root: Path, languages: tuple[str, ...] | None = None) -> BuildResult:
        (root / "bin").mkdir(exist_ok=True)
        self.cargo_target.mkdir(exist_ok=True)
        ordered = sorted(languages or ws.languages, key=lambda name: name != "rust")
        for language in ordered:
            if language == "rust":
                (root / "bin" / "pfx_rust").unlink(missing_ok=True)
                for source in (root / "rust").rglob("*.rs"):
                    os.utime(source)
            commands = BACKENDS[language].build_commands(ws)
            if language == "rust" and uses_ffi(ws):
                commands = [*commands, ffi.build_command()]
            for argv in commands:
                result = self.launch(argv, root, timeout=300)
                if not result.ok:
                    fault = classify_toolchain_fault(result)
                    if fault:
                        raise ToolchainFault(f"{language} build environment fault: {result.stderr[-500:]}",
                                             fault, tuple(argv))
                    return BuildResult(False, language, diagnostic_span(result.stdout + result.stderr, 4000))
            if language == "rust":
                built, installed = rust_lang.artifact(str(self.cargo_target))
                shutil.copy(built, root / installed)
        return BuildResult(True)

    def run_cases(self, ws: Workspace, root: Path, cases: list[dict[str, Any]],
                  timeout: float = 30.0, *, retry: bool = True) -> list[dict[str, Any]]:
        """One reply per case, in order. A dead or hung process yields `crash`, `sentinel` or `timeout`.
        A case that got no reply in its batch is run again alone, unless `retry` is off: then it stays a `crash`."""
        replies: list[dict[str, Any] | None] = [None] * len(cases)
        for language in ws.languages:
            indices = [i for i, c in enumerate(cases) if ws.units[c["unit"]].language == language]
            if not indices:
                continue
            batch = self._batch(language, root, [(i, cases[i]) for i in indices], timeout)
            for i in indices:
                replies[i] = batch.get(i) or (self._batch(language, root, [(i, cases[i])], timeout).get(
                    i, {"crash": "no reply"}) if retry else {"crash": "no reply"})
        return [r if r is not None else {"crash": "no backend"} for r in replies]

    def _batch(self, language: str, root: Path, items: list[tuple[int, dict]], timeout: float) -> dict[int, dict]:
        stdin = "".join(json.dumps({"id": i, "unit": c["unit"], "input": c["input"]}) + "\n" for i, c in items)
        result = self.launch(BACKENDS[language].run_argv(), root, stdin=stdin, timeout=timeout)
        replies: dict[int, dict] = {}
        for line in result.raw_stdout.split(b"\n"):  # NDJSON: a JSON string may hold U+2028 or U+0085 raw
            parsed = wire_reply(line)
            if parsed:
                replies[parsed[0]] = parsed[1]
        if len(items) == 1 and items[0][0] not in replies:
            if result.returncode == SENTINEL_EXIT:
                replies[items[0][0]] = {"sentinel": True}
            elif result.timed_out:
                replies[items[0][0]] = {"timeout": True}
            else:
                replies[items[0][0]] = {"crash": (result.stderr or "process died")[-400:]}
        return replies
