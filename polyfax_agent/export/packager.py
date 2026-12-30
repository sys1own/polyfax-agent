"""Delivery of a certified run: clean-room archive, brownfield patch, or opt-in atomic merge-back."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from polyfax_agent.docs_writer.audit import BILLING_SLICE, audit_run
from polyfax_agent.docs_writer.dossier import CONTRACT_FILES, SUMMARY
from polyfax_agent.schemas.errors import PolyfaxError, PreflightError
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode
from polyfax_agent.storage.manifest import MANIFEST_NAME, verify_manifest
from polyfax_agent.storage.sealing import Tag, seal_file
from polyfax_agent.storage.toolpaths import search_path
from polyfax_agent.verify_core import leak_scanner

# The sealed files that Polyfax itself writes as JSON. Workspace and baseline files are source and scanned as text.
_JSON_DOCUMENTS = frozenset({MANIFEST_NAME, BILLING_SLICE, SUMMARY, *CONTRACT_FILES})


class NotCertified(PolyfaxError):
    exit_code = PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED


def _files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in sorted(root.rglob("*")) if p.is_file()}


def _digests(root: Path) -> dict[str, str]:
    return {name: seal_file(Tag.POLYFAX_RAW_FILE_BYTES, path) for name, path in _files(root).items()}


def _require_certified(run_dir: Path) -> None:
    summary = audit_run(run_dir)
    if summary["build_exit_code"] != 0:
        raise NotCertified(f"only a certified build can be exported; this run is {summary['verdict']}")


def _scan(texts: dict[str, str]) -> None:
    leak_scanner.require_clean(leak_scanner.scan_files(texts))


def _decode(text: str) -> object:
    return json.loads(text, object_pairs_hook=list)  # an object is its (key, value) pairs, repeated keys included


def _strings(node: object, open_jcs: bool) -> Iterator[str]:
    """Every key and string value of a decoded document. A `*_jcs` value is JSON text, so its own strings stand
    for it. Inside it, a key of that name is the user's data and is not opened again."""
    pending = [(node, False)]
    while pending:
        node, is_jcs = pending.pop()
        if isinstance(node, tuple):
            key, value = node
            pending += [(key, False), (value, open_jcs and key.endswith("_jcs"))]
        elif isinstance(node, list):
            pending += [(item, is_jcs) for item in node]
        elif isinstance(node, str):
            if is_jcs:
                try:
                    yield from _strings(_decode(node), open_jcs=False)
                    continue
                except (ValueError, RecursionError):
                    pass  # not JSON: scan it as it stands
            yield node


def _scan_document(name: str, text: str) -> list[leak_scanner.Finding]:
    """A UNC path is judged on the strings a JSON document holds, not on their escaped spelling: there the two
    escapes `\\n\\n` look like one, and a real path has too many backslashes to match. Every other pattern runs
    on both."""
    raw = leak_scanner.scan_text(text, name)
    try:
        strings = list(_strings(_decode(text), open_jcs=True))
    except (ValueError, RecursionError):
        return raw
    decoded = [replace(f, line=1) for value in strings for f in leak_scanner.scan_text(value, name)]
    return list(dict.fromkeys([f for f in raw if f.kind != "unc_path"] + decoded))


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    if not shutil.which("git", path=search_path()):
        raise PreflightError("git is required for patch export")
    env = {"PATH": search_path(), "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "polyfax", "GIT_AUTHOR_EMAIL": "polyfax@localhost",
           "GIT_COMMITTER_NAME": "polyfax", "GIT_COMMITTER_EMAIL": "polyfax@localhost"}
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd,
                          env=env, capture_output=True)


def export_archive(run_dir: Path, out: Path) -> dict[str, str]:
    """Deterministic zip of the manifest and everything it seals, so the unzipped folder passes `audit` on its
    own. Every file in it goes through the leak scan."""
    run_dir, out = Path(run_dir), Path(out)
    _require_certified(run_dir)
    entries = {name: run_dir / name for name in (MANIFEST_NAME, *verify_manifest(run_dir)["sealed_files"])}
    findings: list[leak_scanner.Finding] = []
    for name, path in sorted(entries.items()):
        text = path.read_bytes().decode("utf-8", "replace")
        findings += _scan_document(name, text) if name in _JSON_DOCUMENTS else leak_scanner.scan_text(text, name)
    leak_scanner.require_clean(findings)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, entries[name].read_bytes())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(buffer.getvalue())
    return {"archive": str(out), "digest_0x17": seal_file(Tag.POLYFAX_EXPORT_ARCHIVE, out)}


def unified_patch(run_dir: Path) -> bytes:
    """`git diff` between the sealed baseline and the verified tree."""
    run_dir = Path(run_dir)
    baseline, workspace = run_dir / "baseline", run_dir / "workspace"
    if not baseline.is_dir():
        raise PreflightError("patch export applies to brownfield runs only")
    with tempfile.TemporaryDirectory(prefix="polyfax_diff_") as temp:
        repo = Path(temp) / "repo"
        shutil.copytree(baseline, repo)
        for args in (["init", "-q"], ["add", "-A", "-f"], ["commit", "-qm", "base", "--allow-empty"]):
            if _git(args, repo).returncode:
                raise PreflightError(f"git {args[0]} failed")
        for name in set(_files(baseline)) - set(_files(workspace)):
            (repo / name).unlink()
        shutil.copytree(workspace, repo, dirs_exist_ok=True)
        _git(["add", "-A", "-f"], repo)
        done = _git(["diff", "--cached", "--binary", "--no-color", "--no-ext-diff"], repo)
        if done.returncode:
            raise PreflightError("git diff failed")
        return done.stdout


def _added_lines(patch: bytes) -> str:
    # Git ends a line with "\n" only; splitting on U+2028 or a form feed would hide the rest of a line from the scan.
    return "\n".join(line[1:] for line in patch.decode("utf-8", "replace").split("\n")
                     if line.startswith("+") and not line.startswith("+++"))


def export_patch(run_dir: Path, out_dir: Path) -> dict[str, object]:
    run_dir, out_dir = Path(run_dir), Path(out_dir)
    _require_certified(run_dir)
    patch = unified_patch(run_dir)
    _scan({"changes.diff": _added_lines(patch)})
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "changes.diff"
    target.write_bytes(patch)
    before, after = _digests(run_dir / "baseline"), _digests(run_dir / "workspace")
    with tempfile.TemporaryDirectory(prefix="polyfax_apply_") as temp:
        check = Path(temp) / "repo"
        shutil.copytree(run_dir / "baseline", check)
        _git(["init", "-q"], check)
        for flags in (["apply", "--check"], ["apply"]):
            done = _git([*flags, str(target.resolve())], check)
            if done.returncode:
                raise PreflightError(f"git {' '.join(flags)} rejected the patch: {done.stderr.decode()[:300]}")
        shutil.rmtree(check / ".git")
        if _digests(check) != after:
            raise PreflightError("applying the patch does not reproduce the verified tree")
    changed = sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))
    untouched = {n: d for n, d in before.items() if n not in changed}
    identity = sum(after.get(n) == d for n, d in untouched.items()) / len(untouched) if untouched else 1.0
    manifest = {"schema_version": "polyfax.patch_manifest.v1", "untouched_byte_identity": identity,
                "changed": {n: after.get(n) for n in changed}, "untouched": untouched,
                "patch_digest_0x17": seal_file(Tag.POLYFAX_EXPORT_ARCHIVE, target)}
    (out_dir / "changes.manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {"patch": str(target), "untouched_byte_identity": identity, "changed": changed,
            "git_apply_check": True}


def merge_back(run_dir: Path, target: Path) -> list[str]:
    """Stage every changed file, then swap them in. Refuses if the target drifted; rolls back on failure."""
    run_dir, target = Path(run_dir), Path(target).resolve()
    _require_certified(run_dir)
    baseline, workspace = run_dir / "baseline", run_dir / "workspace"
    if not target.is_dir() or not baseline.is_dir():
        raise PreflightError("merge-back needs a brownfield run and an existing target directory")
    before, after = _digests(baseline), _digests(workspace)
    changed = sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))
    # The patch was verified against the whole baseline, so a change to any file of it voids the merge.
    for name in sorted(set(before) | set(after)):
        current = target / name
        if name in changed and not current.resolve().is_relative_to(target):
            raise PreflightError(f"refusing to write outside the target: {name}")
        found = seal_file(Tag.POLYFAX_RAW_FILE_BYTES, current) if current.is_file() else None
        if found != before.get(name):
            raise PreflightError(f"target drifted since the build: {name}")
    _scan({n: (workspace / n).read_bytes().decode("utf-8", "replace") for n in changed if n in after})
    staging = Path(tempfile.mkdtemp(prefix=".polyfax-staging-", dir=target))
    done: list[str] = []
    try:
        for name in changed:
            for source, area in ((workspace / name, "new"), (target / name, "old")):
                if source.is_file():
                    copy = staging / area / name
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, copy)
                    if area == "new" and (target / name).is_file():
                        shutil.copymode(target / name, copy)  # a patched file keeps the mode the user gave it
        for name in changed:
            destination = target / name
            if name in after:
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging / "new" / name, destination)
            else:
                destination.unlink()
            done.append(name)
    except OSError:
        for name in done:
            if (staging / "old" / name).is_file():
                os.replace(staging / "old" / name, target / name)
            else:
                (target / name).unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return changed
