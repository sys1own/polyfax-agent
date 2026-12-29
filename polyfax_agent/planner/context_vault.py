"""The Context Vault: compacted repository maps kept under <project>/planner_store/vault/.

Everything here is Plane 1. The builder never reads planner_store, so a vaulted map can inform the planner's
design and nothing else. A map is screened before it is written: the clone's temporary path is removed, and
anything shaped like a credential or a personal path is replaced by a marker.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from polyfax_agent.contracts.cbir_bridge import CbirBridge
from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.planner import github_source, workspace_context
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.errors import IntegrityError, PreflightError, ToolchainFault, VaultError
from polyfax_agent.storage.sealing import Tag, canonical_jcs, seal_bytes
from polyfax_agent.toolchain.discovery import upstream_binary
from polyfax_agent.verify_core import leak_scanner

MAX_ITEMS = 12
MAX_SPEC_BYTES = 1024 * 1024
CLONE_PREFIX = "polyfax_gh_"
_VAULT_ID = re.compile(r"v_[0-9a-f]{12}")
_CLONE_PATH = re.compile(rf"[^\s`'\"()\[\]]*{CLONE_PREFIX}[A-Za-z0-9_]+(?:/src/[A-Za-z0-9._-]+)?/?")
_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_TOKENS = re.compile(r"\((\d+) tokens / \d+ budget")
_SYMBOLS = re.compile(r"\*\*Symbols:\*\* (\d+)")
INSTALL_HINT = ("context-bundler is not installed. Run `polyfax setup-tools`, or `cargo install --git "
                "https://github.com/sys1own/context-bundler context-bundler`, or point "
                "POLYFAX_CONTEXT_BUNDLER_BIN at the binary.")


def require_bundler() -> None:
    if not upstream_binary("context-bundler"):
        raise VaultError(503, "CONTEXT_BUNDLER_NOT_FOUND", INSTALL_HINT)


def sanitize(text: str, roots: tuple[str, ...] = ()) -> tuple[str, int]:
    """Drop temporary paths and mask secret- or home-path-shaped strings. Returns (text, strings masked)."""
    for root in sorted(set(roots), key=len, reverse=True):
        text = text.replace(root.rstrip("/") + "/", "").replace(root, ".")
    text = _CLONE_PATH.sub("", text)
    text, masked = _KEY_BLOCK.subn("[redacted private_key_block]", text)
    for kind, pattern in (*leak_scanner.SECRET_PATTERNS, *leak_scanner.PATH_PATTERNS):
        text, count = re.subn(pattern, f"[redacted {kind}]", text)
        masked += count
    leak_scanner.require_clean(leak_scanner.scan_text(text, "vault spec"))
    return text, masked


_META_SEAL = "meta_blake3_digest"


def _meta_digest(meta: dict[str, Any]) -> str:
    body = {k: value for k, value in meta.items() if k != _META_SEAL}
    return seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, canonical_jcs(body).encode("utf-8"))


def _never_sealed(path: Path) -> bool:
    """A record from a version that did not seal records. It is refused like a tampered one, but not called one."""
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and _META_SEAL not in meta


class ContextVault:
    def __init__(self, project: Path):
        self.root = Path(project) / "planner_store" / "vault"

    # ---- reading ----------------------------------------------------------------------------------------

    def _dir(self, vault_id: str) -> Path:
        directory = self.root / vault_id if _VAULT_ID.fullmatch(vault_id or "") else None
        if directory is None or not (directory / "meta.json").is_file():
            raise VaultError(404, "VAULT_ITEM_NOT_FOUND", "that repository is not in the Context Vault")
        return directory

    def _meta(self, directory: Path) -> dict[str, Any]:
        """The stored record, only if it still carries its own seal."""
        try:
            meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
            intact = meta[_META_SEAL] == _meta_digest(meta) and meta["vault_id"] == directory.name
        except (OSError, ValueError, KeyError, TypeError):
            intact = False
        if not intact:
            raise IntegrityError(f"the vault record {directory.name} no longer matches its seal; "
                                 "remove it and bundle the repository again")
        return meta

    def items(self) -> list[dict[str, Any]]:
        """A record that fails its seal is listed only so it can be removed: none of it is passed on."""
        if not self.root.is_dir():
            return []
        found = []
        for path in self.root.glob("v_*/meta.json"):
            try:
                found.append(self._meta(path.parent))
            except IntegrityError:
                unsealed = _never_sealed(path)
                found.append({"vault_id": path.parent.name, "owner_repo": path.parent.name, "ref": None,
                              "tampered": not unsealed, "unsealed": unsealed, "active_in_planner": False,
                              "actual_bundled_tokens": 0, "created_at_utc": ""})
        return sorted(found, key=lambda m: (m["created_at_utc"], m["vault_id"]))

    def spec(self, vault_id: str) -> str:
        directory = self._dir(vault_id)
        meta = self._meta(directory)
        data = (directory / "spec.md").read_bytes()
        if seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, data) != meta["spec_blake3_digest"]:
            raise IntegrityError(f"the vaulted map of {meta['owner_repo']} no longer matches its digest")
        return data.decode("utf-8")

    def get(self, vault_id: str) -> dict[str, Any]:
        spec = self.spec(vault_id)
        return {**self._meta(self._dir(vault_id)), "spec": spec}

    def summary(self) -> dict[str, Any]:
        items = self.items()
        active = [m for m in items if m["active_in_planner"]]
        return {"items": items, "count": len(items), "active_count": len(active),
                "total_tokens": sum(m["actual_bundled_tokens"] for m in items),
                "active_tokens": sum(m["actual_bundled_tokens"] for m in active),
                "pool_tokens": workspace_context.VAULT_POOL_TOKENS}

    def references(self) -> tuple[str, dict[str, Any]]:
        """The active maps, fitted into the planner's reference pool, and what went in."""
        # Ordered by identity alone, so the same vault always yields the same bytes for the provider's cache.
        active = sorted((m for m in self.items() if m["active_in_planner"]), key=lambda m: m["vault_id"])
        maps = [(f"{m['owner_repo']} @ {m['commit_sha'][:12]}", self.spec(m["vault_id"])) for m in active]
        text = workspace_context.pack_references(maps)
        return text, {"vault_items_used": len(active), "vault_tokens_injected": estimate_tokens(text) if text else 0,
                      "vault_repos": [m["owner_repo"] for m in active]}

    # ---- writing ----------------------------------------------------------------------------------------

    def _write_meta(self, directory: Path, meta: dict[str, Any]) -> None:
        meta[_META_SEAL] = _meta_digest(meta)
        staged = directory / "meta.json.tmp"
        staged.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        staged.replace(directory / "meta.json")

    def set_active(self, vault_id: str, active: bool) -> dict[str, Any]:
        directory = self._dir(vault_id)
        meta = self._meta(directory)
        meta["active_in_planner"] = bool(active)
        self._write_meta(directory, meta)
        return meta

    def remove(self, vault_id: str) -> None:
        shutil.rmtree(self._dir(vault_id))

    def add_from_github(self, url: str, branch: str | None = None, preset: str = "auto") -> dict[str, Any]:
        """Validate, clone, measure, bundle and store. The clone is deleted whatever happens."""
        source = github_source.parse_github_url(url, branch)
        github_source.compute_scaled_bundle_budget(1, preset=preset)  # refuse a bad preset before any work
        require_bundler()
        same = [m["vault_id"] for m in self.items()
                if m["owner_repo"].lower() == source.owner_repo.lower() and m["ref"] == source.ref]
        if not same and len(self.items()) >= MAX_ITEMS:
            raise VaultError(409, "VAULT_FULL", f"the vault holds {MAX_ITEMS} repositories; remove one first")
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix=CLONE_PREFIX, ignore_cleanup_errors=True) as scratch:
            work = Path(scratch)
            repo, sha, branch_name = github_source.shallow_clone(source, work)
            clone_seconds = time.monotonic() - started
            shutil.rmtree(repo / ".git", ignore_errors=True)
            for config in repo.rglob(".context-bundler.toml"):
                config.unlink()  # a repository does not get to configure the tool that reads it
            measured = github_source.measure_repository(repo)
            bridge = CbirBridge(Sandbox(work / "sandbox"))
            try:
                topology = bridge.inspect(repo, work / "cache")
                budget = github_source.compute_scaled_bundle_budget(
                    measured["estimated_raw_tokens"], measured["source_file_count"], preset=preset)
                out = work / "spec.md"
                report = bridge.bundle_markdown(repo, budget.tokens, out, work / "cache")
            except (PreflightError, ToolchainFault) as exc:
                raise VaultError(422, "BUNDLE_FAILED",
                                 f"context-bundler could not map {source.owner_repo}") from exc
            if out.stat().st_size > MAX_SPEC_BYTES:
                raise VaultError(422, "BUNDLE_FAILED", "the compacted map is unexpectedly large")
            text, masked = sanitize(out.read_text(encoding="utf-8", errors="replace"),
                                    (str(repo), str(repo.resolve()), str(work), str(work.resolve())))
        reported = _TOKENS.search(report)
        actual = int(reported.group(1)) if reported else estimate_tokens(text)
        symbols = _SYMBOLS.search(text)
        data = text.encode("utf-8")
        meta = {
            "vault_id": "v_" + uuid.uuid4().hex[:12], "source_kind": "github_bundle", "repo_url": source.web_url,
            "owner_repo": source.owner_repo, "ref": source.ref, "branch": branch_name, "commit_sha": sha,
            "size_tier": budget.tier, "preset": preset, "source_file_count": measured["source_file_count"],
            "source_bytes": measured["source_bytes"], "module_count": int(topology.get("files_admitted", 0)),
            "unit_count": int(symbols.group(1)) if symbols else 0,
            "estimated_raw_tokens": measured["estimated_raw_tokens"], "scaled_budget_tokens": budget.tokens,
            "actual_bundled_tokens": actual,
            "compression_ratio": round(measured["estimated_raw_tokens"] / max(1, actual), 1),
            "redactions": masked, "spec_blake3_digest": seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, data),
            "clone_seconds": round(clone_seconds, 2), "wall_seconds": round(time.monotonic() - started, 2),
            "active_in_planner": True, "created_at_utc": datetime.now(UTC).isoformat(timespec="microseconds"),
        }
        self.root.mkdir(parents=True, exist_ok=True)
        staged = Path(tempfile.mkdtemp(prefix=".staged_", dir=self.root))
        (staged / "spec.md").write_bytes(data)
        self._write_meta(staged, meta)  # sealed under its vault id, which the directory takes next
        staged.replace(self.root / meta["vault_id"])
        for old in same:  # the same repository and branch again replaces its earlier map
            shutil.rmtree(self.root / old, ignore_errors=True)
        return meta
