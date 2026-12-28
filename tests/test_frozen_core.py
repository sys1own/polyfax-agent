"""FROZEN_CORE.lock seals every module of the verification core and fails closed."""

import json
import shutil

import pytest

from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode
from polyfax_agent.verify_core import frozen


def test_committed_lock_matches_the_tree():
    root = frozen.verify_lock()
    assert len(root) == 64
    sealed = json.loads(frozen.LOCK_PATH.read_text(encoding="utf-8"))
    assert sorted(sealed["files"]) == sorted(
        f"verify_core/{p.name}" for p in frozen.CORE_DIR.glob("*.py"))


@pytest.fixture
def core_copy(tmp_path):
    core = tmp_path / "verify_core"
    shutil.copytree(frozen.CORE_DIR, core, ignore=shutil.ignore_patterns("__pycache__"))
    lock = tmp_path / "FROZEN_CORE.lock"
    shutil.copy(frozen.LOCK_PATH, lock)
    assert frozen.verify_lock(core, lock)
    return core, lock


@pytest.mark.parametrize("change", ["edit", "add", "remove", "missing_lock", "forged_root"])
def test_drift_fails_closed(core_copy, change):
    core, lock = core_copy
    if change == "edit":
        (core / "gates.py").write_bytes((core / "gates.py").read_bytes() + b"\n# x\n")
    elif change == "add":
        (core / "extra.py").write_text("x = 1\n")
    elif change == "remove":
        (core / "dq_router.py").unlink()
    elif change == "missing_lock":
        lock.unlink()
    else:
        sealed = json.loads(lock.read_text())
        sealed["root_blake3"] = "0" * 64
        lock.write_text(json.dumps(sealed))
    with pytest.raises(IntegrityError) as caught:
        frozen.verify_lock(core, lock)
    assert caught.value.exit_code == PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT
