"""Domain tags and the binding to the single-authority Rust JCS/BLAKE3 engine.

Python never canonicalizes anything that is committed to: every seal goes through `polyfax-ir`.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import threading
from enum import IntEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from polyfax_agent.schemas.errors import IntegrityError, ToolchainFault
from polyfax_agent.storage.toolpaths import install_env, search_path


class Tag(IntEnum):
    POLYFAX_RAW_FILE_BYTES = 0x01
    POLYFAX_CODE_HIN_GRAPH = 0x02
    POLYFAX_VERBATIM_OR_EMITTED_KERNEL = 0x03
    POLYFAX_EVIDENCE_RECORD = 0x04
    POLYFAX_VERDICT_RECEIPT = 0x05
    POLYFAX_ASSUMPTION_LEDGER = 0x06
    POLYFAX_INIT_LOCK_BLUEPRINT = 0x07
    POLYFAX_SUBCOMPONENT_SPEC = 0x08
    POLYFAX_MODULE_MERKLE = 0x09
    POLYFAX_BOUNDARY_CONTRACT_LEDGER = 0x0A
    POLYFAX_LOCKED_ORACLE_PACK = 0x0B
    POLYFAX_BUILD_CERTIFICATE = 0x0C
    POLYFAX_DIAGNOSTIC_FINGERPRINT = 0x0D
    POLYFAX_WAVE_SNAPSHOT_ROOT = 0x0E
    POLYFAX_CBIR_INTERFACE_BRIDGE = 0x0F
    POLYFAX_SYSTEM_TOPOLOGY_IR = 0x10
    POLYFAX_BILLING_CHAIN_ENTRY = 0x11
    POLYFAX_MUTATION_AUDIT_RECEIPT = 0x12
    POLYFAX_DUAL_FALSIFIER_WITNESS = 0x13
    POLYFAX_AUTO_SPEC_AUDIT_RECEIPT = 0x14
    POLYFAX_RUN_MANIFEST = 0x15
    POLYFAX_SEALED_BUILD_DOSSIER = 0x16
    POLYFAX_EXPORT_ARCHIVE = 0x17
    POLYFAX_TOOLCHAIN_FINGERPRINT = 0x18
    POLYFAX_FROZEN_CORE_LOCK = 0x19
    POLYFAX_OVERLAY_DIFF_PATCH = 0x1A
    POLYFAX_ACTION_CARD = 0x1B
    POLYFAX_RUN_CHECKPOINT = 0x1C
    CERT_TOOLCHAIN_FAULT = 0x20
    CERT_LOCAL_IMPL_BUG = 0x21
    CERT_BOUNDARY_MISMATCH = 0x22
    CERT_SPEC_CONTRADICTION_MUS = 0x23
    CERT_ORACLE_INADEQUACY = 0x24
    CERT_SECURITY_OR_TAMPER = 0x25
    CERT_CANONICAL_MEP = 0x26
    CERT_ESCALATION_WITNESS = 0x27
    CONTROL_ARCH_SEARCH_STATE = 0x30
    CONTROL_DUHEM_QUINE_WITNESS = 0x31
    CONTROL_BLOCK_AB_PREFIX_LOCK = 0x32
    CONTROL_PROGRESS_RECEIPT = 0x33


IR_BIN_ENV = "POLYFAX_IR_BIN"
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _PACKAGE_ROOT.parent


def _source_target() -> Path:
    return _REPO_ROOT / (os.environ.get("CARGO_TARGET_DIR") or "target")


def _source_build() -> Path | None:
    """In a source checkout, (re)build the engine when it is missing or older than its sources."""
    crate = _REPO_ROOT / "crates" / "polyfax-ir"
    if not (crate / "Cargo.toml").is_file():
        return None
    target = _source_target()
    binary = target / "release" / "polyfax-ir"
    sources = [crate / "Cargo.toml", *(crate / "src").glob("*.rs")]
    if not binary.is_file() or binary.stat().st_mtime < max(p.stat().st_mtime for p in sources):
        cargo = shutil.which("cargo", path=search_path())
        if cargo is None:
            raise ToolchainFault("cargo is required to build polyfax-ir", argv=("cargo",))
        build = subprocess.run(
            [cargo, "build", "--release", "-p", "polyfax-ir", "--target-dir", str(target)],
            cwd=_REPO_ROOT, capture_output=True, text=True, env=install_env(),
        )
        if build.returncode != 0:
            raise ToolchainFault(f"building polyfax-ir failed: {build.stderr[-800:]}", "LINKER_SYSTEM_LIB")
        os.utime(binary)
    return binary


def find_ir_binary() -> str | None:
    """The engine `ir_binary` would start from, found without building anything."""
    override = os.environ.get(IR_BIN_ENV)
    if override:
        return override if Path(override).is_file() else None
    for path in (_PACKAGE_ROOT / "_bin" / "polyfax-ir", _source_target() / "release" / "polyfax-ir"):
        if path.is_file():
            return str(path)
    return shutil.which("polyfax-ir", path=search_path())


def build_ir_binary() -> str | None:
    """Build the engine from a source checkout. None when this installation carries no sources."""
    built = _source_build()
    return str(built) if built else None


def ir_binary() -> str:
    """Resolve the engine: env override, wheel-bundled binary, source build, then PATH."""
    override = os.environ.get(IR_BIN_ENV)
    if override:
        if not Path(override).is_file():
            raise ToolchainFault(f"{IR_BIN_ENV} does not name a file")
        return override
    bundled = _PACKAGE_ROOT / "_bin" / "polyfax-ir"
    if bundled.is_file():
        return str(bundled)
    built = _source_build()
    if built:
        return str(built)
    found = shutil.which("polyfax-ir", path=search_path())
    if found:
        return found
    raise ToolchainFault("polyfax-ir binary not found", argv=("polyfax-ir",))


class _Engine:
    def __init__(self) -> None:
        self._process: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def request(self, payload: dict[str, Any]) -> Any:
        line = json.dumps(payload, ensure_ascii=True)
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                self._process = subprocess.Popen(
                    [ir_binary()], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env={},
                )
            assert self._process.stdin and self._process.stdout
            self._process.stdin.write(line + "\n")
            self._process.stdin.flush()
            reply = self._process.stdout.readline()
        if not reply:
            raise ToolchainFault("polyfax-ir exited unexpectedly", "SANDBOX_INIT_FAIL")
        decoded = json.loads(reply)
        if "err" in decoded:
            raise IntegrityError(decoded["err"])
        return decoded["ok"]

    def close(self) -> None:
        if self._process and self._process.poll() is None:
            self._process.kill()
            self._process.wait()
        self._process = None


_engine = _Engine()
atexit.register(_engine.close)


def to_json_text(value: Any) -> str:
    """Admission text for the engine (not canonical). NaN and infinities are refused here already."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def canonical_jcs(value: Any) -> str:
    return _engine.request({"op": "canon", "json": to_json_text(value)})


def canonical_jcs_text(json_text: str) -> str:
    return _engine.request({"op": "canon", "json": json_text})


def seal_jcs(tag: int, value: Any) -> str:
    return _engine.request({"op": "seal", "tag": int(tag), "json": to_json_text(value)})


def seal_bytes(tag: int, data: bytes) -> str:
    return _engine.request({"op": "seal_hex", "tag": int(tag), "hex": data.hex()})


def seal_file(tag: int, path: Path | str) -> str:
    return _engine.request({"op": "seal_file", "tag": int(tag), "path": str(Path(path).resolve())})


def cbir_bridge(cbir_digest_hex: str) -> str:
    return _engine.request({"op": "bridge", "digest": cbir_digest_hex})


def serde_roundtrip(type_name: str, value: Any) -> str:
    return _engine.request({"op": "roundtrip", "type": type_name, "json": to_json_text(value)})


def engine_tags() -> list[tuple[int, str]]:
    return [(tag, name) for tag, name in _engine.request({"op": "tags"})]


def tagged(tag: int, digest: str) -> str:
    """Display form `b3:<tag>:<hex>` used on Action Cards."""
    return f"b3:{int(tag):02x}:{digest}"
