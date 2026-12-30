"""The door a certified run goes through before anything is built on it. It is audited again, every time, and what is
taken from it is checked against its own sealed files.

The planner comes here to draft an extension and the builder comes here again before it splices a byte of the parent
into a new tree. Nothing from the planner's conversation passes through."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.blueprint_builder import unit_uid, workspace_from_design
from polyfax_agent.consistency.extension_merger import ParentBuild
from polyfax_agent.governance.run_audit import audit_run
from polyfax_agent.overlay.workspace import UnitCode, unit_source
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.storage.manifest import MANIFEST_NAME, verify_manifest
from polyfax_agent.storage.sealing import Tag, seal_file, seal_jcs
from polyfax_agent.storage.state_db import StateDB

UNIT_BODIES = "unit_bodies.json"  # sealed with a certified run: the body and imports of every unit, as verified
BODIES_SCHEMA = "polyfax.unit_bodies.v1"


@dataclass(frozen=True)
class ParentRun:
    build: ParentBuild
    run_dir: Path
    certificate: dict[str, Any]  # the sealed BuildCertificate
    suites: dict[str, str]  # unit name -> digest of its locked cases
    units: dict[str, dict[str, Any]]  # unit name -> the evidence the parent sealed for it

    def evidence_origin(self, name: str) -> str:
        """The run in which the evidence the parent holds for this unit was actually produced."""
        for reused in (self.certificate.get("extension") or {}).get("reused_units", ()):
            if reused["name"] == name:
                return reused["evidence_run_id"]
        return self.build.run_id


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def require_certified(run_dir: Path) -> dict[str, Any]:
    """The sealed certificate record of a run that may be extended. Altered files raise IntegrityError; a run that
    did not certify, or never finished, raises PreflightError."""
    run_dir = Path(run_dir)
    record_path = run_dir / "certificate.json"
    if not run_dir.is_dir():
        raise PreflightError(f"no run {run_dir.name!r} in this project")
    if not (run_dir / MANIFEST_NAME).is_file():
        try:
            finished_well = _read(record_path)["exit_code"] == 0
        except (OSError, ValueError, KeyError, TypeError):
            finished_well = False
        if finished_well:
            raise IntegrityError(f"{run_dir.name}: a certified run has lost its {MANIFEST_NAME}")
        raise PreflightError(f"{run_dir.name} has no sealed result, so nothing can be built on it")
    audit_run(run_dir)
    record = _read(record_path)
    if record["exit_code"] != 0 or record["certificate_tag"] != 0x0C:
        raise PreflightError(f"only a certified build can be extended; {run_dir.name} ended {record['verdict']}")
    return record


def load_parent(run_dir: Path) -> ParentRun:
    run_dir = Path(run_dir).resolve()
    record = require_certified(run_dir)
    certificate = record["certificates"][0]
    manifest = verify_manifest(run_dir)
    for required in ("design.json", "oracle_pack.json", "run_summary.json"):
        if required not in manifest["sealed_files"]:
            raise IntegrityError(f"{run_dir.name}: manifest does not seal {required}")
    design = BuildSpec.model_validate(_read(run_dir / "design.json"))
    if design.mode != "GREENFIELD":
        raise PreflightError("only a build made from scratch can be extended, not a repository patch")
    ws = workspace_from_design(design)
    digests = {}
    for name, unit in ws.units.items():
        relative = "workspace/" + unit_source(ws, unit, None)[0]
        if relative not in manifest["sealed_files"]:
            raise IntegrityError(f"{run_dir.name}: the certified source of {name} is not sealed")
        digests[name] = seal_file(Tag.POLYFAX_VERBATIM_OR_EMITTED_KERNEL, run_dir / relative)
    lineage = _read(run_dir / "blueprint.json").get("extension")
    build = ParentBuild(
        run_id=manifest["run_id"], design=design,
        certificate_digest=seal_jcs(Tag.POLYFAX_BUILD_CERTIFICATE, certificate),
        wave_root=certificate["final_wave_root_0x0e"], manifest_digest=manifest["manifest_digest_0x15"],
        revision=lineage["revision_number"] if lineage else 1, source_digests=digests)
    return ParentRun(build, run_dir, certificate, dict(_read(run_dir / "oracle_pack.json")["unit_suite_blake3s"]),
                     {u["name"]: u for u in _read(run_dir / "run_summary.json").get("units", [])})


def _recorded_bodies(parent: ParentRun) -> dict[str, UnitCode]:
    """Bodies as the parent sealed them. A run sealed before it did so still has them in its project's ledger."""
    if UNIT_BODIES in verify_manifest(parent.run_dir)["sealed_files"]:
        found = _read(parent.run_dir / UNIT_BODIES)["units"]
        return {name: UnitCode(entry["body"], tuple(entry["imports"])) for name, entry in found.items()}
    ledger = parent.run_dir.parents[1] / "state.sqlite"
    if not ledger.is_file():
        return {}
    rows = {r["uid"]: r for r in StateDB(ledger).query(
        "SELECT * FROM wave_states WHERE run_id=?", (parent.build.run_id,))}
    bodies = {}
    for unit in parent.build.design.units:
        row = rows.get(unit_uid(unit.name, unit.language, unit.signature))
        if row and row["spec_digest"] == seal_jcs(Tag.POLYFAX_SUBCOMPONENT_SPEC, unit.model_dump(mode="json")):
            bodies[unit.name] = UnitCode(row["body"], tuple(json.loads(row["imports"])))
    return bodies


def pinned_bodies(parent: ParentRun, design: BuildSpec, pinned: dict[str, str]) -> dict[str, UnitCode]:
    """The verified body of every unit `design` keeps from the parent. Each is rendered into its file again and must
    reproduce the certified source named in `pinned` (unit name -> 0x03 digest); anything else is refused."""
    ws = workspace_from_design(design)
    recorded = _recorded_bodies(parent)
    bodies: dict[str, UnitCode] = {}
    for name, digest in sorted(pinned.items()):
        if name not in ws.units or parent.build.source_digests.get(name) != digest:
            raise IntegrityError(f"the lineage names a source for {name} that the parent did not certify")
        unit = ws.units[name]
        code = recorded.get(name)
        if unit.lane != "DETERMINISTIC_EMITTER" and code is None:
            raise IntegrityError(f"the parent holds no verified body for {name}")
        relative, content = unit_source(ws, unit, code)
        if content.encode("utf-8") != (parent.run_dir / "workspace" / relative).read_bytes():
            raise IntegrityError(f"{name}: the recorded body does not reproduce the certified source")
        if code is not None:
            bodies[name] = code
    return bodies
