"""Sealed run manifest (tag 0x15): the list of sealed artifacts and their exact-byte digests."""

from __future__ import annotations

import json
from pathlib import Path

from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.storage.sealing import Tag, seal_file, seal_jcs

MANIFEST_NAME = "run_manifest.json"


def write_manifest(run_dir: Path, run_id: str, verdict: str, sealed: list[str],
                   extra: dict | None = None) -> str:
    body = {
        **(extra or {}),
        "schema_version": "polyfax.run_manifest.v1",
        "run_id": run_id,
        "verdict": verdict,
        "sealed_files": {name: seal_file(Tag.POLYFAX_RAW_FILE_BYTES, run_dir / name) for name in sorted(sealed)},
    }
    digest = seal_jcs(Tag.POLYFAX_RUN_MANIFEST, body)
    (run_dir / MANIFEST_NAME).write_text(json.dumps({**body, "manifest_digest_0x15": digest}, indent=2) + "\n")
    return digest


def verify_manifest(run_dir: Path) -> dict:
    """Re-verify the manifest seal and every listed file. Any mismatch raises IntegrityError."""
    path = run_dir / MANIFEST_NAME
    if not path.is_file():
        raise IntegrityError(f"missing {MANIFEST_NAME}")
    raw = path.read_bytes()
    try:
        document = json.loads(raw.decode("utf-8"))
        claimed = document.pop("manifest_digest_0x15")
        listed = dict(document["sealed_files"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise IntegrityError(f"{MANIFEST_NAME} is unreadable: {exc}") from exc
    if seal_jcs(Tag.POLYFAX_RUN_MANIFEST, document) != claimed:
        raise IntegrityError(f"{MANIFEST_NAME} seal mismatch")
    if raw != (json.dumps({**document, "manifest_digest_0x15": claimed}, indent=2) + "\n").encode():
        raise IntegrityError(f"{MANIFEST_NAME} bytes differ from the sealed serialization")
    for name, expected in listed.items():
        target = run_dir / name
        if ".." in Path(name).parts or not target.is_file():
            raise IntegrityError(f"sealed artifact missing: {name}")
        if seal_file(Tag.POLYFAX_RAW_FILE_BYTES, target) != expected:
            raise IntegrityError(f"sealed artifact tampered: {name}")
    return {**document, "manifest_digest_0x15": claimed}
