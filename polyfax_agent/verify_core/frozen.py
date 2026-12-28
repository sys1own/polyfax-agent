"""Byte lock over this package (tag 0x19). `python -m polyfax_agent.verify_core.frozen --write` reseals."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.storage.sealing import Tag, seal_file, seal_jcs

CORE_DIR = Path(__file__).resolve().parent
LOCK_PATH = CORE_DIR.parent / "FROZEN_CORE.lock"


def compute_lock(core_dir: Path = CORE_DIR) -> dict:
    files = {f"verify_core/{p.relative_to(core_dir).as_posix()}": seal_file(Tag.POLYFAX_RAW_FILE_BYTES, p)
             for p in sorted(core_dir.rglob("*.py"))}
    return {"schema_version": "polyfax.frozen_core.v1", "files": files,
            "root_blake3": seal_jcs(Tag.POLYFAX_FROZEN_CORE_LOCK, files)}


def verify_lock(core_dir: Path = CORE_DIR, lock_path: Path = LOCK_PATH) -> str:
    """Return the root hash, or raise. A missing or unreadable lock is a failure."""
    try:
        sealed = json.loads(lock_path.read_text(encoding="utf-8"))
        files, root = sealed["files"], sealed["root_blake3"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise IntegrityError(f"FROZEN_CORE_DRIFT: cannot read {lock_path.name}: {exc}") from exc
    current = compute_lock(core_dir)
    if current["files"] != files or current["root_blake3"] != root:
        changed = sorted(set(files.items()) ^ set(current["files"].items()))
        raise IntegrityError(f"FROZEN_CORE_DRIFT: {sorted({name for name, _ in changed}) or 'root mismatch'}")
    return root


if __name__ == "__main__":
    if "--write" in sys.argv:
        LOCK_PATH.write_text(json.dumps(compute_lock(), indent=2) + "\n", encoding="utf-8")
    print(verify_lock())
