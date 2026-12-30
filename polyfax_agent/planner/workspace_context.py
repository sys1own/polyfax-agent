"""Zero-model ingestion of user documents and repositories into the planner's quarantined store.

Originals are copied only under <project>/planner_store/, which Plane 2 never reads. Each input competes for
one token pool through a multiple-choice knapsack over its representations (full, outline, name only).
"""

from __future__ import annotations

import csv
import io
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polyfax_agent.contracts.cbir_bridge import CbirBridge
from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.overlay.workspace import is_env_file
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.errors import PreflightError, SecurityError
from polyfax_agent.storage.sealing import Tag, seal_bytes
from polyfax_agent.verify_core import leak_scanner

POOL_TOKENS = 6800
INPUT_CAP_TOKENS = 16000
# Vaulted repository maps are reference material with a pool of their own, on top of the input cap above.
VAULT_POOL_TOKENS = 24_000
# Read-only summaries of other workspace projects for Plane 1 planning (separate bounded pool, never enters Plane 2).
WORKSPACE_PROJECTS_POOL_TOKENS = 2000
PARENT_PROJECT_BUDGET_TOKENS = 1000
OTHER_PROJECTS_BUDGET_TOKENS = 1000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_REPO_FILES = 400
_SPEC_CAP, _CODE_CAP = 2400, 1400
_UNIT = 25  # knapsack weight granularity in tokens
_CODE = {".rs", ".py", ".ts", ".tsx", ".js", ".mjs", ".go", ".cpp", ".cc", ".hpp", ".h", ".c"}
_TEXT = {".md", ".txt", ".rst", ".toml", ".yaml", ".yml", ".sql", ".proto"} | _CODE
_SKIP_DIRS = {".git", "target", "node_modules", "__pycache__", "planner_store", ".polyfax", "build", "dist",
              ".venv", "venv"}
_SIGNATURE = re.compile(
    r"^\s*(pub(\([^)]*\))?\s+)?(async\s+)?(def |class |fn |struct |enum |trait |impl\b|func |type |interface |"
    r"export (default )?(async )?(function|class|interface|type|const)|function |template\b)")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


@dataclass(frozen=True)
class Artifact:
    name: str
    digest: str
    choices: tuple[tuple[str, str], ...]  # (representation, text), best first
    weight: float


def _clip(text: str, tokens: int) -> str:
    limit = int(tokens * 3.5)
    return text if len(text.encode()) <= limit else text.encode()[:limit - 16].decode("utf-8", "ignore") + "\n...[cut]"


def _screen(name: str, text: str) -> None:
    findings = [f for f in leak_scanner.scan_text(text, name) if f.violation == "SECRET_LEAK"]
    if findings:
        raise SecurityError(f"SECRET_LEAK: {name} contains what looks like a credential; remove it before planning")


def _read(path: Path) -> str:
    data = path.read_bytes()
    if len(data) > MAX_FILE_BYTES:
        raise PreflightError(f"INPUT_QUARANTINED: {path.name} is larger than 2 MB")
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader  # imported lazily: only PDF inputs need it

        try:
            return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages[:80])
        except Exception as exc:  # pypdf raises many types on malformed input
            raise PreflightError(f"INPUT_QUARANTINED: unreadable PDF {path.name}: {type(exc).__name__}") from exc
    if b"\x00" in data:
        raise PreflightError(f"INPUT_QUARANTINED: {path.name} is a binary file")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PreflightError(f"INPUT_QUARANTINED: {path.name} is not UTF-8") from exc


def outline(text: str, suffix: str) -> str:
    if suffix in _CODE:
        return "\n".join(line.rstrip() for line in text.splitlines() if _SIGNATURE.match(line))
    if suffix in (".md", ".rst", ".txt", ".pdf"):
        # Headings plus every line carrying a number: numeric requirements must survive verbatim.
        return "\n".join(line.rstrip() for line in text.splitlines() if line.startswith("#") or re.search(r"\d", line))
    return "\n".join(text.splitlines()[:40])


def _describe_json(name: str, text: str) -> str:
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise PreflightError(f"MALFORMED_SCHEMA: {name} is not valid JSON: {exc}") from exc
    if isinstance(value, dict) and ("openapi" in value or "swagger" in value):
        paths = value.get("paths")
        if not isinstance(paths, dict):
            raise PreflightError(f"MALFORMED_SCHEMA: {name} declares OpenAPI but has no paths object")
        operations = [f"{method.upper()} {path}" for path, item in sorted(paths.items()) if isinstance(item, dict)
                      for method in item if method in ("get", "put", "post", "delete", "patch")]
        schemas = value.get("components", {}).get("schemas", {})
        return "OpenAPI operations:\n" + "\n".join(operations) + "\nschemas:\n" + json.dumps(
            schemas, separators=(",", ":"))
    if isinstance(value, dict) and ("$schema" in value or "properties" in value):
        if not isinstance(value.get("properties", {}), dict):
            raise PreflightError(f"MALFORMED_SCHEMA: {name} has non-object properties")
    return json.dumps(value, separators=(",", ":"))


def _describe_csv(text: str) -> str:
    rows = list(csv.reader(io.StringIO(text)))
    head = "\n".join(",".join(r) for r in rows[:6])
    return f"CSV with {max(len(rows) - 1, 0)} data rows. Header and first rows:\n{head}"


def artifact(name: str, text: str, suffix: str, weight: float = 1.0) -> Artifact:
    _screen(name, text)
    if suffix == ".json":
        full = _describe_json(name, text)
    elif suffix == ".csv":
        full = _describe_csv(text)
    else:
        full = text
    cap = _CODE_CAP if suffix in _CODE else _SPEC_CAP
    choices = [("full", full)] if estimate_tokens(full) <= cap else []
    short = outline(full, suffix)
    if short and short != full:
        choices.append(("outline", _clip(short, cap)))
    if not choices:
        choices.append(("outline", _clip(full, cap)))
    choices.append(("name", ""))
    return Artifact(name, seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, text.encode()), tuple(choices), weight)


def ingest(project: Path, paths: list[Path]) -> list[Artifact]:
    """Copy each user file into planner_store/ and summarise it. Fails closed on secrets and bad schemas."""
    store = Path(project) / "planner_store"
    found: list[Artifact] = []
    for path in paths:
        path = Path(path)
        suffix = path.suffix.lower()
        if not path.is_file():
            raise PreflightError(f"no such input file: {path}")
        if suffix not in _TEXT | {".pdf", ".json", ".csv"}:
            raise PreflightError(f"INPUT_QUARANTINED: unsupported input type {suffix or path.name}")
        item = artifact(path.name, _read(path), suffix, 2.0)
        store.mkdir(parents=True, exist_ok=True)
        (store / f"{item.digest[:16]}{suffix}").write_bytes(path.read_bytes())
        found.append(item)
    return found


def repository_files(repo: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(Path(repo).rglob("*")):
        relative = path.relative_to(repo)
        if not path.is_file() or path.is_symlink() or any(part in _SKIP_DIRS for part in relative.parts) \
                or is_env_file(path.name):
            continue
        if path.suffix.lower() not in _TEXT | {".json"} or path.stat().st_size > MAX_FILE_BYTES:
            continue
        data = path.read_bytes()
        if b"\x00" not in data:
            files[relative.as_posix()] = data.decode("utf-8", "replace")
    if len(files) > MAX_REPO_FILES:
        raise PreflightError(f"repository has {len(files)} source files; the limit is {MAX_REPO_FILES}")
    return files


def impact_slice(repo: Path, request: str) -> tuple[list[Artifact], dict[str, Any]]:
    """Four steps: topology, seed files, dirty cone, weighted candidates for the knapsack."""
    repo = Path(repo)
    files = repository_files(repo)
    for name, text in files.items():
        _screen(name, text)
    topology = "\n".join(files)
    backend = "file-list"
    if CbirBridge.available():
        with tempfile.TemporaryDirectory(prefix="polyfax_plan_") as scratch:
            graph = CbirBridge(Sandbox(Path(scratch))).bundle(repo, 2600)
        modules = graph.get("modules", [])
        topology = "\n".join(str(m.get("structural_summary", "")).strip() for m in modules)
        backend = "context-bundler"
    words = {w.lower() for w in _WORD.findall(request)}
    symbols = {name: {m.lower() for line in text.splitlines() if _SIGNATURE.match(line)
                      for m in _WORD.findall(line)} - {"pub", "def", "class", "struct", "enum", "impl", "func",
                                                       "function", "export", "async", "self", "type", "const"}
               for name, text in files.items()}
    seeds = {name for name in files
             if (symbols[name] & words) or ({w.lower() for w in _WORD.findall(name)} & words)}
    cone = set(seeds)
    for name, text in files.items():
        used = {w.lower() for w in _WORD.findall(text)}
        if any(symbols[seed] & used for seed in seeds) or any(Path(name).stem.lower() in
                                                             files[seed].lower() for seed in seeds):
            cone.add(name)
    weights = {name: 6.0 if name in seeds else 3.0 if name in cone else 0.5 for name in files}
    found = [artifact(name, text, Path(name).suffix.lower(), weights[name]) for name, text in files.items()]
    found.append(Artifact("code-graph", "", (("full", _clip(topology, 2600)), ("name", "")), 4.0))
    return found, {"backend": backend, "seeds": sorted(seeds), "dirty_cone": sorted(cone), "files": len(files)}


def pack(artifacts: list[Artifact], budget: int = POOL_TOKENS) -> tuple[str, dict[str, str]]:
    """Multiple-choice knapsack: at most one representation per artifact, maximising weighted detail."""
    value_of = {"full": 10.0, "outline": 4.0, "name": 0.5}
    size = budget // _UNIT
    best = [0.0] * (size + 1)
    picks: list[list[int]] = []
    for item in artifacts:
        options = [((estimate_tokens(f"### {item.name} ({kind})\n{text}\n") + _UNIT - 1) // _UNIT,
                    value_of[kind] * item.weight) for kind, text in item.choices]
        updated, chosen = list(best), [-1] * (size + 1)
        for room in range(size + 1):
            for index, (cost, value) in enumerate(options):
                if cost <= room and best[room - cost] + value > updated[room]:
                    updated[room], chosen[room] = best[room - cost] + value, index
        best = updated
        picks.append(chosen)
    room, selected = size, {}
    for item, chosen in reversed(list(zip(artifacts, picks, strict=True))):
        index = chosen[room]
        if index < 0:
            continue
        kind, text = item.choices[index]
        selected[item.name] = kind
        room -= (estimate_tokens(f"### {item.name} ({kind})\n{text}\n") + _UNIT - 1) // _UNIT
    text = "".join(f"### {item.name} ({selected[item.name]})\n{dict(item.choices)[selected[item.name]]}\n"
                   for item in artifacts if item.name in selected)
    return text, selected


def pack_references(maps: list[tuple[str, str]], budget: int = VAULT_POOL_TOKENS) -> str:
    """Share one token pool between repository maps.

    Short maps are kept whole and leave their spare room to the longer ones; a longer map is cut at a line
    boundary from the end, where the bundler puts its least important modules. Deterministic for a given input.
    """
    if not maps:
        return ""
    headers = [f"### repository map: {name}\n" for name, _ in maps]
    remaining, share = budget - sum(estimate_tokens(h) + 2 for h in headers), {}
    by_size = sorted(range(len(maps)), key=lambda i: (estimate_tokens(maps[i][1]), maps[i][0]))
    for position, index in enumerate(by_size):
        share[index] = min(estimate_tokens(maps[index][1]), remaining // (len(maps) - position))
        remaining -= share[index]
    blocks = []
    for index, (_, text) in enumerate(maps):
        if estimate_tokens(text) > share[index]:
            kept, size = [], 0
            for line in text.splitlines(keepends=True):
                size += len(line.encode())
                if size > int(share[index] * 3.5) - 80:
                    break
                kept.append(line)
            text = "".join(kept) + "[map cut here to fit the planner's reference pool]\n"
        blocks.append(headers[index] + text.strip())
    return "\n\n".join(blocks)


def _has_secret(name: str, text: str) -> bool:
    return any(f.violation == "SECRET_LEAK" for f in leak_scanner.scan_text(text, name))


def _format_parent_project(item: dict[str, Any], budget: int) -> str:
    verdict = item.get("verdict") or item.get("group") or "DRAFT"
    tier = f" ({item['tcb_tier']})" if item.get("tcb_tier") else ""
    langs = ", ".join(item.get("languages") or []) or "none"
    lines = [
        "### Parent Project (Follow-Up Reference)",
        (f"Project: {item.get('name', 'Untitled')} ({item.get('project_id', '')}) "
         f"| Status: {verdict}{tier} | Languages: {langs}"),
    ]
    if item.get("summary"):
        lines.append(f"Summary: {item['summary']}")
    if item.get("message"):
        lines.append(f"Finding: {item['message']}")
    types = item.get("types") or {}
    if isinstance(types, dict) and types:
        compact_types = json.dumps(types, ensure_ascii=False, separators=(",", ":"))
        if len(compact_types) <= 900:
            lines.append(f"Types: {compact_types}")
    units = item.get("units") or []
    if units:
        lines.append("Units:")
        for u in units[:12]:
            emitter = f" [{u['emitter_kind']}]" if u.get("emitter_kind") else ""
            sig = u.get("signature") or u.get("name", "")
            spec = f" — {u['spec']}" if u.get("spec") else ""
            lines.append(f"- {u.get('name', '')} ({u.get('language', '')}{emitter}): {sig}{spec}")
    block = _clip("\n".join(lines), budget)
    if _has_secret(f"workspace_project:{item.get('project_id', '')}", block):
        return ""
    return block


def pack_workspace_projects(parent_summary: dict[str, Any] | None, other_summaries: list[dict[str, Any]], *,
                            total_budget: int = WORKSPACE_PROJECTS_POOL_TOKENS,
                            parent_budget: int = PARENT_PROJECT_BUDGET_TOKENS,
                            index_budget: int = OTHER_PROJECTS_BUDGET_TOKENS) -> str:
    """Pack read-only summaries of workspace projects into a hard-bounded Plane 1 token budget.

    Never leaks secrets (secret-bearing entries are omitted). Parent project gets priority when present."""
    blocks: list[str] = []
    used = 0
    if parent_summary:
        parent_block = _format_parent_project(parent_summary, min(parent_budget, total_budget))
        if parent_block:
            blocks.append(parent_block)
            used += estimate_tokens(parent_block)
    remaining = min(index_budget, max(0, total_budget - used))
    if other_summaries and remaining >= 30:
        header = "### Other Workspace Projects"
        header_tokens = estimate_tokens(header) + 2
        index_lines: list[str] = []
        index_used = header_tokens
        for item in other_summaries:
            verdict = item.get("verdict") or item.get("group") or "DRAFT"
            tier = f"/{item['tcb_tier']}" if item.get("tcb_tier") else ""
            langs = ",".join(item.get("languages") or []) or "-"
            unit_names = ",".join(u["name"] for u in (item.get("units") or [])[:8] if u.get("name")) or "-"
            title = item.get("name", "Untitled")[:60]
            pid = item.get("project_id", "")
            line = f"- {title} ({pid}) | {verdict}{tier} | langs:{langs} | units:{unit_names}"
            if _has_secret(f"workspace_project:{item.get('project_id', '')}", line):
                continue
            cost = estimate_tokens(line) + 1
            if index_used + cost > remaining:
                break
            index_lines.append(line)
            index_used += cost
        if index_lines:
            blocks.append(header + "\n" + "\n".join(index_lines))
    return "\n\n".join(blocks)
