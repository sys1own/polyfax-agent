"""Zero-model re-verification of a sealed run directory. Any mismatch raises IntegrityError (exit 6)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from polyfax_agent.governance.budget import verify_chain
from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.storage.manifest import verify_manifest
from polyfax_agent.storage.sealing import Tag, canonical_jcs_text, seal_bytes, seal_file
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import frozen


def audit_run(run_dir: Path, state_db: Path | None = None) -> dict[str, Any]:
    run_dir = Path(run_dir)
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
    for certificate in record["certificates"]:
        claimed = certificate.get("blueprint_digest_0x07")
        if claimed is not None and claimed != blueprint_digest:
            raise IntegrityError("certificate names a different blueprint")
        if record["certificate_tag"] == 0x0C:
            if certificate["oracle_digest_0x0b"] != blueprint["locked_oracle_blake3"]:
                raise IntegrityError("certificate names a different oracle pack")
            if certificate["frozen_core_root_0x19"] != core:
                raise IntegrityError("FROZEN_CORE_DRIFT: this build was certified by a different core")
    entries = verify_chain(StateDB(state_db)) if state_db and Path(state_db).is_file() else 0
    return {"run_id": manifest["run_id"], "verdict": manifest["verdict"], "build_exit_code": manifest["exit_code"],
            "sealed_files": len(listed), "billing_entries_verified": entries,
            "manifest_digest_0x15": manifest["manifest_digest_0x15"]}
