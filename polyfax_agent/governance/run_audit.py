"""Zero-model re-verification of a sealed run directory. Any mismatch raises IntegrityError (exit 6)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.governance.budget import entry_digest, verify_chain
from polyfax_agent.overlay.workspace import unit_source
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.storage.manifest import verify_manifest
from polyfax_agent.storage.sealing import Tag, canonical_jcs_text, seal_bytes, seal_file
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import frozen

BILLING_SLICE = "billing_slice.json"


def _ledger_for(run_dir: Path, manifest: dict[str, Any]) -> Path | None:
    """The project ledger of a run that sits in `<project>/.polyfax/runs/`. An unzipped archive has none."""
    if run_dir.parent.name != "runs":
        return None
    home = run_dir.parents[1]
    if (home / "state.sqlite").is_file():
        return home / "state.sqlite"
    if home.name == ".polyfax" and manifest.get("checkpoint_digest"):
        raise IntegrityError("state.sqlite is missing from the project of this run")
    return None


def _check_ledger(run_dir: Path, manifest: dict[str, Any], state_db: Path | None) -> int:
    """The billing chain, the sealed slice of it, and the checkpoint the manifest names."""
    sealed_rows = []
    if BILLING_SLICE in manifest["sealed_files"]:
        sealed_rows = json.loads((run_dir / BILLING_SLICE).read_text(encoding="utf-8"))["entries"]
        for row in sealed_rows:
            if entry_digest(row) != row["entry_hash"]:
                raise IntegrityError(f"sealed billing entry {row['seq']} does not match its hash")
    if state_db is None:
        return 0
    db = StateDB(state_db)
    entries = verify_chain(db)
    stored = {r["seq"]: r["entry_hash"] for r in db.query("SELECT seq, entry_hash FROM billing_hash_chain")}
    for row in sealed_rows:
        if stored.get(row["seq"]) != row["entry_hash"]:
            raise IntegrityError(f"billing chain no longer holds sealed entry {row['seq']}")
    expected = manifest.get("checkpoint_digest")
    if expected:
        found = db.load_checkpoint(manifest["run_id"])
        if found is None or found["checkpoint_digest"] != expected:
            raise IntegrityError("run checkpoint does not match the one this run was sealed with")
    return entries


def _check_extension(run_dir: Path, blueprint: dict[str, Any], record: dict[str, Any]) -> None:
    """A certified extension says which source files it took from its parent. The blueprint and the certificate must
    tell the same lineage, and each file reused must still be the one the lineage names, byte for byte."""
    lineage = blueprint.get("extension")
    for certificate in record["certificates"] if record["certificate_tag"] == 0x0C else []:
        claimed = certificate.get("extension")
        if (claimed or {}).get("lineage") != lineage:
            raise IntegrityError("certificate and blueprint disagree about the build this one extends")
        if not claimed or not claimed["reused_units"]:
            continue
        design = BuildSpec.model_validate_json((run_dir / "design.json").read_text(encoding="utf-8"))
        ws = workspace_from_design(design)
        for reused in claimed["reused_units"]:
            name = reused["name"]
            path = run_dir / "workspace" / unit_source(ws, ws.units[name], None)[0] if name in ws.units else None
            if path is None or not path.is_file() \
                    or seal_file(Tag.POLYFAX_VERBATIM_OR_EMITTED_KERNEL, path) != reused["source_digest_0x03"] \
                    or lineage["pinned_unit_uids"].get(name) != reused["source_digest_0x03"]:
                raise IntegrityError(f"{name} is recorded as reused but its source is not the parent's")


def audit_run(run_dir: Path, state_db: Path | None = None) -> dict[str, Any]:
    run_dir = Path(run_dir).resolve()
    manifest = verify_manifest(run_dir)
    listed = manifest["sealed_files"]
    for required in ("BUILD_DOSSIER.md", "blueprint.json", "oracle_pack.json", "certificate.json",
                     "audit_receipt.json"):
        if required not in listed:
            raise IntegrityError(f"manifest does not seal {required}")
    if seal_file(Tag.POLYFAX_SEALED_BUILD_DOSSIER, run_dir / "BUILD_DOSSIER.md") \
            != manifest.get("dossier_digest_0x16"):
        raise IntegrityError("BUILD_DOSSIER.md does not match its 0x16 seal")

    def canonical(name: str) -> tuple[bytes, dict[str, Any]]:
        raw = (run_dir / name).read_bytes()
        text = raw.decode("utf-8")
        if canonical_jcs_text(text) != text:
            raise IntegrityError(f"{name} is not in canonical form")
        return raw, json.loads(text)

    blueprint_raw, blueprint = canonical("blueprint.json")
    oracle_raw, _ = canonical("oracle_pack.json")
    _, record = canonical("certificate.json")
    blueprint_digest = seal_bytes(Tag.POLYFAX_INIT_LOCK_BLUEPRINT, blueprint_raw)
    if seal_bytes(Tag.POLYFAX_LOCKED_ORACLE_PACK, oracle_raw) != blueprint["locked_oracle_blake3"]:
        raise IntegrityError("oracle pack does not match the blueprint lock")
    core = frozen.verify_lock()
    drifted = False
    for certificate in record["certificates"]:
        claimed = certificate.get("blueprint_digest_0x07")
        if claimed is not None and claimed != blueprint_digest:
            raise IntegrityError("certificate names a different blueprint")
        if record["certificate_tag"] == 0x0C:
            if certificate["oracle_digest_0x0b"] != blueprint["locked_oracle_blake3"]:
                raise IntegrityError("certificate names a different oracle pack")
            drifted = drifted or certificate["frozen_core_root_0x19"] != core
    if state_db is None:
        state_db = _ledger_for(run_dir, manifest)
    elif not Path(state_db).is_file():
        state_db = None
    entries = _check_ledger(run_dir, manifest, state_db)
    _check_extension(run_dir, blueprint, record)
    if drifted:
        raise IntegrityError("FROZEN_CORE_DRIFT: this build was certified by a different core")
    return {"run_id": manifest["run_id"], "verdict": manifest["verdict"], "build_exit_code": manifest["exit_code"],
            "sealed_files": len(listed), "billing_entries_verified": entries,
            "manifest_digest_0x15": manifest["manifest_digest_0x15"]}
