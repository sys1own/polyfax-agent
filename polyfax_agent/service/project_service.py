"""Projects on disk, and read-only views over their sealed runs and SQLite state.

Each project is a directory under --projects-dir with its own .polyfax/ state, the same layout the command line
uses, so `polyfax --project <dir> audit <run_id>` works on anything the web workspace built.
"""

from __future__ import annotations

import difflib
import json
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from polyfax_agent.control import resume_guard, service
from polyfax_agent.docs_writer.audit import audit_run
from polyfax_agent.docs_writer.dossier import CHANGES
from polyfax_agent.export import packager
from polyfax_agent.governance.budget import ledger_rows, verify_chain
from polyfax_agent.schemas.errors import IntegrityError, PolyfaxError, VaultError
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.storage.manifest import verify_manifest
from polyfax_agent.storage.sealing import Tag, seal_jcs
from polyfax_agent.storage.state_db import RUN_FAILED

_PROJECT_ID = re.compile(r"^p_[0-9a-f]{10}$")
_RUN_ID = re.compile(r"^run_[0-9a-f]{12}$")
_MAX_VIEW_BYTES = 400_000
FINAL_EXITS = (0, 2, 6)
DOCUMENTS = {"dossier": "BUILD_DOSSIER.md", "spec": "ARCHITECTURE_SPEC.md", "progress": "PROGRESS_LOG.md"}

# Gate pips shown to a person, each mapped to the wave harness stage that has to pass for it to light.
GATES = (
    {"id": "G1", "label": "Interface, emitter hash and purity", "stage": 1},
    {"id": "G2", "label": "Call-edge boundaries", "stage": 2},
    {"id": "G3", "label": "Unified native build", "stage": 3},
    {"id": "G4", "label": "Locked cases, mutation and integration", "stage": 5},
    {"id": "G5", "label": "Outbound secret and path scan", "stage": 6},
)


def verdict_group(exit_code: int | None, verdict: str, certificate_tag: int = 0) -> str:
    if verdict == RUN_FAILED:
        return "FAILED"
    if exit_code is None:
        return "DRAFT"
    if exit_code == 0:
        return "CERTIFIED"
    if exit_code == 2:
        return "INFEASIBLE PROOF"
    if certificate_tag == 0x27:
        return "ESCALATION PAUSED"
    if exit_code == 3 or verdict == "OPERATOR_PAUSED":
        return "CHECKPOINTED"
    if verdict == "OPERATOR_STOPPED":
        return "STOPPED"
    if exit_code == 6:
        return "SECURITY HALT"
    if exit_code == 7:
        return "TOOLCHAIN FAULT"
    if exit_code == 4:
        return "STALLED"
    return "UNVERIFIED"


def _stale_core(problem: str) -> bool:
    """`audit_run` raises this only after every seal of the run has verified."""
    return problem.startswith("FROZEN_CORE_DRIFT")


def _tampered_view(run_id: str, problem: str) -> dict[str, Any]:
    """A run that cannot be verified: none of its stored figures, verdicts or design are passed on. An intact run
    certified by another verifier core is told apart from a tampered one, and trusted no more than it."""
    stale = _stale_core(problem)
    return {
        "run_id": run_id, "tampered": not stale, "stale_core": stale, "audit_ok": False, "exit_code": 6,
        "verdict": "FROZEN_CORE_DRIFT" if stale else "TAMPERED_SEAL_MISMATCH",
        "sealed": True, "group": "STALE CORE" if stale else "SECURITY HALT", "certificate_tag": 0, "certificates": [],
        "certificate_digest_0x0c": None, "calls": [], "tcb_tier": None, "extension": None, "gate_results": {},
        "budget_cap_usd": None,
        "completed_waves": [], "wave_root_0x0e": "", "blueprint_digest_0x07": "", "committed_units": 0,
        "resumable": False, "resume_blocked": None,
        "design": dict.fromkeys(("title", "mode", "summary", "units", "assumptions", "constraints")),
        "units": [], "waves": [], "mutation": {}, "message": problem[:600], "spent_usd": 0.0,
    }


def _diffed(path: Path) -> dict[str, str]:
    """{file name: "new" or "modified"} for every file a sealed changes.diff says this revision touched."""
    found: dict[str, str] = {}
    name = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("diff --git a/"):
            name = line.split(" b/", 1)[1]
            found[name] = "modified"
        elif name and line == "--- /dev/null":
            found[name] = "new"
    return found


class ProjectStore:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.trash_root = self.root / ".trash"
        self._lock = threading.RLock()
        # Set by the run manager: a run being built is unsealed by design.
        self.is_active: Callable[[str], bool] = lambda run_id: False

    # ---- metadata --------------------------------------------------------------------------------------

    def _dir(self, project_id: str, base: Path | None = None) -> Path:
        if not _PROJECT_ID.match(project_id or ""):
            raise ServiceError(404, "unknown project")
        return (base or self.root) / project_id

    def path(self, project_id: str) -> Path:
        directory = self._dir(project_id)
        if not (directory / "project.json").is_file():
            raise ServiceError(404, "unknown project")
        return directory

    def project(self, project_id: str) -> service.Project:
        return service.Project(self.path(project_id))

    def meta(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            return json.loads((self.path(project_id) / "project.json").read_text(encoding="utf-8"))

    def _write(self, directory: Path, meta: dict[str, Any]) -> None:
        staged = directory / "project.json.tmp"
        staged.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        staged.replace(directory / "project.json")

    def update(self, project_id: str, **changes: Any) -> dict[str, Any]:
        with self._lock:
            meta = {**self.meta(project_id), **changes, "updated": time.time()}
            self._write(self.path(project_id), meta)
            return meta

    def create(self, name: str = "", parent_id: str | None = None, *,
               provisional_name: bool | None = None) -> dict[str, Any]:
        if parent_id:
            self.path(parent_id)
        project_id = "p_" + uuid.uuid4().hex[:10]
        directory = self.root / project_id
        directory.mkdir()
        clean_name = (name or "").strip()[:120]
        is_provisional = (not clean_name) if provisional_name is None else bool(provisional_name)
        meta = {"project_id": project_id, "name": clean_name or "Untitled project",
                "provisional_name": is_provisional,
                "created": time.time(), "updated": time.time(), "parent_id": parent_id, "repo": None,
                "budget_cap_usd": None, "session_id": None, "runs": []}
        self._write(directory, meta)
        return meta

    def add_run(self, project_id: str, run_id: str) -> None:
        with self._lock:
            runs = [r for r in self.meta(project_id)["runs"] if r != run_id] + [run_id]
            self.update(project_id, runs=runs)

    def _parent_name(self, parent_id: str | None) -> str | None:
        if not parent_id:
            return None
        try:
            return str(self.meta(parent_id).get("name") or "") or None
        except (ServiceError, OSError, ValueError):
            return None

    def listing(self) -> list[dict[str, Any]]:
        found = []
        for directory in self.root.iterdir():
            if directory.is_dir() and _PROJECT_ID.match(directory.name) and (directory / "project.json").is_file():
                found.append(self.card(directory.name))
        return sorted(found, key=lambda item: item["updated"], reverse=True)

    def card(self, project_id: str) -> dict[str, Any]:
        meta = self.meta(project_id)
        parent_name = self._parent_name(meta.get("parent_id"))
        run_id = meta["runs"][-1] if meta["runs"] else None
        problem = self.seal_problem(project_id, run_id) if run_id else None
        if problem:
            stale = _stale_core(problem)
            return {**meta, "parent_name": parent_name, "latest_run": run_id,
                    "group": "STALE CORE" if stale else "SECURITY HALT",
                    "tampered": not stale, "audit_ok": False}
        record = self._certificate(project_id, run_id) if run_id else None
        group = verdict_group(record["exit_code"], record["verdict"], record["certificate_tag"]) if record \
            else "DRAFT"
        status = self.checkpoint_status(project_id, run_id) if run_id else None
        if status == RUN_FAILED and not (record and record["exit_code"] in FINAL_EXITS):
            group = "FAILED"
        elif record is None and status == "RUNNING":  # overlaid with RUNNING while a worker still has it
            group = "INTERRUPTED"
        elif record is None and meta.get("session_id"):
            stored = self.project(project_id).planner_db().load_session(meta["session_id"])
            state = stored[0] if stored else ""
            group = {"REFUSED": "REFUSED", "NEEDS_CLARIFICATION": "AWAITING ANSWER"}.get(
                state, "AWAITING APPROVAL" if state else "DRAFT")
        weak = resume_guard.resume_refusal(self.project(project_id).run_dir(run_id), record) if record else None
        return {**meta, "parent_name": parent_name, "latest_run": run_id, "group": group, "tampered": False,
                **({"resumable": False} if weak else {})}

    def _latest_certified_run(self, project_id: str) -> str | None:
        meta = self.meta(project_id)
        for run_id in reversed(meta.get("runs") or []):
            if self.is_active(run_id) or self.seal_problem(project_id, run_id):
                continue
            run_dir = self.project(project_id).run_dir(run_id)
            record = self._certificate(project_id, run_id)
            if (run_dir / "run_manifest.json").is_file() and record \
                    and record.get("exit_code") == 0 and record.get("certificate_tag") == 0x0C \
                    and record.get("certificates"):
                return run_id
        return None

    def certified_project_snapshot(self, project_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Fail-closed contract snapshot of one certified, intact project run for explicit attachment.

        Reads only project.json, design.json, and certificate.json (never chat transcripts or planner_store).
        Raises 404 if missing/trashed, 422 (IntegrityError) if tampered/stale-core, and 400 if not certified.
        """
        meta = self.meta(project_id)
        runs = list(meta.get("runs") or [])
        target_run = run_id or (runs[-1] if runs else None)
        if not target_run:
            raise VaultError(
                400,
                "PROJECT_NOT_CERTIFIED",
                f"project {project_id} has no certified build; complete a verified build before attaching it",
            )
        run_dir = self.run_dir(project_id, target_run)
        if self.is_active(target_run):
            raise VaultError(
                400,
                "PROJECT_NOT_CERTIFIED",
                f"project {project_id} run {target_run} is still running; wait for a certified build before attaching",
            )
        if (run_dir / "run_manifest.json").is_file():
            audit_run(run_dir)
        else:
            self.require_intact(project_id, target_run)
            raise VaultError(
                400,
                "PROJECT_NOT_CERTIFIED",
                f"project {project_id} run {target_run} is not sealed/certified; only verified builds can be attached",
            )
        record = self._certificate(project_id, target_run)
        if not (record and record.get("exit_code") == 0 and record.get("certificate_tag") == 0x0C
                and record.get("certificates")):
            verdict = str((record or {}).get("verdict") or "UNVERIFIED")
            raise VaultError(
                400,
                "PROJECT_NOT_CERTIFIED",
                f"project {project_id} run {target_run} is {verdict}, not BUILD_CERTIFIED; "
                "only verified builds can be attached",
            )
        build = record["certificates"][0]
        design = service.read_json(run_dir / "design.json") if (run_dir / "design.json").is_file() else {}
        raw_units = design.get("units") if isinstance(design.get("units"), list) else []
        languages = sorted({str(u.get("language", "")).strip() for u in raw_units
                            if isinstance(u, dict) and u.get("language")})
        cert_digest = seal_jcs(Tag.POLYFAX_BUILD_CERTIFICATE, build)
        return {
            "project_id": project_id,
            "name": str(meta.get("name") or design.get("title") or "Untitled project"),
            "run_id": target_run,
            "verdict": str(record.get("verdict") or "BUILD_CERTIFIED"),
            "tcb_tier": build.get("tcb_tier"),
            "languages": languages,
            "unit_count": sum(1 for u in raw_units if isinstance(u, dict) and u.get("name")),
            "certificate_digest_0x0c": cert_digest,
            "design": design,
        }

    def verify_attached_source(self, source_project_id: str, source_run_id: str,
                               expected_cert_digest: str = "") -> tuple[bool, str | None]:
        """Re-verify an attached project's source run on disk; fails closed on trash, tamper, or stale core."""
        try:
            self.path(source_project_id)
        except ServiceError:
            return False, "source_trashed"
        try:
            run_dir = self.run_dir(source_project_id, source_run_id)
        except ServiceError:
            return False, "source_run_missing"
        if not (run_dir / "run_manifest.json").is_file():
            return False, "source_unsealed"
        try:
            audit_run(run_dir)
        except IntegrityError as exc:
            return False, "source_stale_core" if _stale_core(str(exc)) else "source_tampered"
        except (PolyfaxError, OSError, ValueError):
            return False, "source_tampered"
        record = self._certificate(source_project_id, source_run_id)
        if not (record and record.get("exit_code") == 0 and record.get("certificate_tag") == 0x0C
                and record.get("certificates")):
            return False, "source_not_certified"
        if expected_cert_digest:
            actual_digest = seal_jcs(Tag.POLYFAX_BUILD_CERTIFICATE, record["certificates"][0])
            if actual_digest != expected_cert_digest:
                return False, "source_digest_mismatch"
        return True, None

    def attachable_projects(self, exclude_project_id: str,
                            attached_ids: set[str] | None = None) -> list[dict[str, Any]]:
        """Lightweight picker metadata for other verified, non-trashed, non-tampered projects in --projects-dir."""
        already = attached_ids or set()
        found: list[dict[str, Any]] = []
        for entry in self.listing():
            pid = entry["project_id"]
            if pid == exclude_project_id:
                continue
            if entry.get("tampered") or entry.get("group") in ("SECURITY HALT", "STALE CORE"):
                continue
            run_id = self._latest_certified_run(pid)
            if not run_id:
                continue
            try:
                snap = self.certified_project_snapshot(pid, run_id)
            except (PolyfaxError, OSError, ValueError):
                continue
            found.append({
                "project_id": pid,
                "name": snap["name"],
                "latest_run": snap["run_id"],
                "verdict": snap["verdict"],
                "tcb_tier": snap["tcb_tier"],
                "languages": snap["languages"],
                "unit_count": snap["unit_count"],
                "already_attached": pid in already,
            })
        return found

    def trash(self, project_id: str) -> None:
        with self._lock:
            source = self.path(project_id)
            self.trash_root.mkdir(exist_ok=True)
            source.rename(self.trash_root / project_id)

    def restore(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            source = self._dir(project_id, self.trash_root)
            if not source.is_dir():
                raise ServiceError(404, "nothing to restore")
            source.rename(self.root / project_id)
            return self.card(project_id)

    # ---- runs ------------------------------------------------------------------------------------------

    def run_dir(self, project_id: str, run_id: str) -> Path:
        if not _RUN_ID.match(run_id or ""):
            raise ServiceError(404, "unknown run")
        directory = self.project(project_id).run_dir(run_id)
        if not directory.is_dir():
            raise ServiceError(404, "unknown run")
        return directory

    def _certificate(self, project_id: str, run_id: str) -> dict[str, Any] | None:
        path = self.project(project_id).run_dir(run_id) / "certificate.json"
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) and "exit_code" in value else None
        except (ValueError, UnicodeDecodeError):
            return {"exit_code": 6, "verdict": "UNREADABLE_CERTIFICATE", "certificate_tag": 0, "certificates": []}

    def seal_problem(self, project_id: str, run_id: str) -> str | None:
        """Why the stored results of a run must not be believed, or None."""
        project = self.project(project_id)
        run_dir = project.run_dir(run_id)
        if self.is_active(run_id):
            return None
        try:
            if (run_dir / "run_manifest.json").is_file():
                audit_run(run_dir)
                return None
            project.state_db().load_checkpoint(run_id, legacy_ok=True)
        except (PolyfaxError, OSError, ValueError, KeyError, TypeError) as exc:
            return str(exc) or type(exc).__name__
        record = self._certificate(project_id, run_id)
        if record and record.get("exit_code") in FINAL_EXITS:
            return "the run claims a final verdict but carries no seal"
        return None

    def revisions(self, project_id: str) -> list[dict[str, Any]]:
        """Every run of a project in build order with its place in the line of extensions. Nothing of a run whose
        seals do not verify is passed on."""
        found = []
        for run_id in self.meta(project_id)["runs"]:
            if self.is_active(run_id) or self.seal_problem(project_id, run_id):
                found.append({"run_id": run_id, "revision": None, "parent_run_id": None, "certified": False,
                              "verdict": None, "tcb_tier": None, "extendable": False,
                              "active": self.is_active(run_id)})
                continue
            run_dir = self.project(project_id).run_dir(run_id)
            record = self._certificate(project_id, run_id)
            sealed = (run_dir / "run_manifest.json").is_file()
            extension, greenfield = None, False
            try:
                extension = service.read_json(run_dir / "blueprint.json").get("extension")
                greenfield = service.read_json(run_dir / "design.json").get("mode") == "GREENFIELD"
            except (PolyfaxError, OSError, ValueError, AttributeError):
                pass
            certified = bool(sealed and record and record["exit_code"] == 0 and record["certificate_tag"] == 0x0C)
            build = record["certificates"][0] if certified else {}
            found.append({
                "run_id": run_id, "revision": extension["revision_number"] if extension else 1,
                "parent_run_id": extension["parent_run_id"] if extension else None, "certified": certified,
                "verdict": record["verdict"] if record else None, "tcb_tier": build.get("tcb_tier"),
                "extendable": certified and greenfield, "active": False})
        return found

    def checkpoint_status(self, project_id: str, run_id: str) -> str | None:
        found = self.project(project_id).state_db().load_checkpoint(run_id, legacy_ok=True)
        return found["status"] if found else None

    def project_of(self, run_id: str) -> str:
        """The project that holds a run, for the routes that name only the run."""
        if _RUN_ID.match(run_id or ""):
            for directory in self.root.iterdir():
                if _PROJECT_ID.match(directory.name) and (directory / "project.json").is_file() \
                        and run_id in self.meta(directory.name)["runs"]:
                    return directory.name
        raise ServiceError(404, "unknown run")

    def require_intact(self, project_id: str, run_id: str) -> None:
        problem = self.seal_problem(project_id, run_id)
        if problem:
            raise IntegrityError(problem)

    def audit(self, project_id: str, run_id: str) -> dict[str, Any]:
        """Re-check every seal. Tampering raises IntegrityError, which the web layer answers with 422."""
        run_dir = self.run_dir(project_id, run_id)
        if not (run_dir / "run_manifest.json").is_file():
            self.require_intact(project_id, run_id)
            raise ServiceError(409, "this run has not been sealed yet")
        return audit_run(run_dir)

    def verify(self, project_id: str, run_id: str) -> dict[str, Any]:
        """Audit, then rebuild the sealed code and run its locked checks again. No model is used."""
        summary = self.audit(project_id, run_id)
        return {"audit": summary, "replay": service.replay(self.run_dir(project_id, run_id))}

    def run_view(self, project_id: str, run_id: str) -> dict[str, Any]:
        """Everything the telemetry deck and inspector need, rebuilt from disk so a reload loses nothing."""
        project = self.project(project_id)
        run_dir = self.run_dir(project_id, run_id)
        problem = self.seal_problem(project_id, run_id)
        if problem:
            return _tampered_view(run_id, problem)
        record = self._certificate(project_id, run_id)
        state = project.state_db()
        checkpoint = state.load_checkpoint(run_id, legacy_ok=True) or {}
        design = service.read_json(run_dir / "design.json") if (run_dir / "design.json").is_file() else {}
        sealed = (run_dir / "run_manifest.json").is_file()
        # Of a sealed run, only files its manifest lists are shown.
        listed = verify_manifest(run_dir)["sealed_files"] if sealed else {"run_summary.json": ""}
        summary = service.read_json(run_dir / "run_summary.json") \
            if "run_summary.json" in listed and (run_dir / "run_summary.json").is_file() else {}
        certificates = (record or {}).get("certificates", [])
        tag = (record or {}).get("certificate_tag", 0)
        build = certificates[0] if tag == 0x0C and certificates else {}
        rows = state.query("SELECT wave_id, uid FROM wave_states WHERE run_id=? ORDER BY wave_id", (run_id,))
        exit_code = record["exit_code"] if record else None
        verdict = record["verdict"] if record else "RUNNING"
        message = summary.get("message", "")
        failed = checkpoint.get("status") == RUN_FAILED and not sealed and exit_code not in FINAL_EXITS
        if failed:
            exit_code, verdict = int(PolyfaxExitCode.PREFLIGHT_OR_INTERNAL_ERROR), RUN_FAILED
            message = checkpoint["payload"].get("error", "")
        refusal = resume_guard.resume_refusal(run_dir, record)
        return {
            "run_id": run_id, "tampered": False, "exit_code": exit_code, "verdict": verdict, "sealed": sealed,
            "group": verdict_group(exit_code, verdict, tag) if record or failed else "RUNNING",
            "certificate_tag": tag, "certificates": certificates,
            "certificate_digest_0x0c": seal_jcs(Tag.POLYFAX_BUILD_CERTIFICATE, build) if build else None,
            "calls": summary.get("calls", []),
            "tcb_tier": build.get("tcb_tier"), "extension": build.get("extension"),
            "gate_results": json.loads(build["gate_results_jcs"]) if build.get("gate_results_jcs") else {},
            "budget_cap_usd": checkpoint.get("budget_cap_usd"),
            "completed_waves": checkpoint.get("completed_wave_ids", []),
            "wave_root_0x0e": checkpoint.get("wave_root_0x0e", ""),
            "blueprint_digest_0x07": checkpoint.get("blueprint_digest", ""),
            "committed_units": len(rows),
            # A failed build can be resumed once the builder got far enough to store its design.
            "resumable": bool(record or (failed and design)) and exit_code not in FINAL_EXITS
            and verdict != "OPERATOR_STOPPED" and checkpoint.get("checkpoint_digest", "") is not None
            and not refusal,
            "resume_blocked": refusal,
            "design": {key: design.get(key)
                       for key in ("title", "mode", "summary", "units", "assumptions", "constraints")},
            "units": summary.get("units", []), "waves": summary.get("waves", []),
            "mutation": summary.get("mutation", {}), "message": message,
            "progress": max((p.get("progress", 0) for p in summary.get("progress", [])), default=None),
            "p_impossible": summary.get("p_impossible"),
            "spent_usd": self.spent(project_id, run_id),
        }

    def spent(self, project_id: str, run_id: str) -> float:
        rows = ledger_rows(self.project(project_id).state_db(), run_id)
        return round(sum(r["usd"] for r in rows), 8)

    def files(self, project_id: str, run_id: str) -> dict[str, Any]:
        """Only files the manifest seals are listed, so what is shown is what was verified."""
        self.audit(project_id, run_id)
        run_dir = self.run_dir(project_id, run_id)
        sealed = verify_manifest(run_dir)["sealed_files"]
        names = sorted(n.removeprefix("workspace/") for n in sealed if n.startswith("workspace/"))
        base = {n.removeprefix("baseline/"): d for n, d in sealed.items() if n.startswith("baseline/")}
        changed_since = _diffed(run_dir / CHANGES) if CHANGES in sealed else None  # an extension, by its sealed diff
        files = []
        for name in names:
            digest = sealed["workspace/" + name]
            if changed_since is not None:
                status = changed_since.get(name, "unchanged")
            else:
                status = "new" if not base or name not in base else (
                    "unchanged" if base[name] == digest else "modified")
            files.append({"path": name, "size": (run_dir / "workspace" / name).stat().st_size, "status": status})
        identity = None
        if base:
            changed = {f["path"] for f in files if f["status"] != "unchanged"} | (set(base) - set(names))
            untouched = [n for n in base if n not in changed]
            identity = sum(sealed.get("workspace/" + n) == base[n] for n in untouched) / len(untouched) \
                if untouched else 1.0
        return {"files": files, "brownfield": bool(base), "untouched_byte_identity": identity,
                "extension": changed_since is not None}

    def read_file(self, project_id: str, run_id: str, path: str) -> dict[str, Any]:
        self.audit(project_id, run_id)
        run_dir = self.run_dir(project_id, run_id)
        if "workspace/" + path not in verify_manifest(run_dir)["sealed_files"]:
            raise ServiceError(404, "no such file in the verified workspace")
        target = (run_dir / "workspace" / path).resolve()
        if not target.is_relative_to((run_dir / "workspace").resolve()):
            raise ServiceError(404, "no such file in the verified workspace")
        data = target.read_bytes()
        binary = b"\x00" in data[:4096]
        return {"path": path, "binary": binary, "truncated": len(data) > _MAX_VIEW_BYTES,
                "text": "" if binary else data[:_MAX_VIEW_BYTES].decode("utf-8", "replace")}

    def diff(self, project_id: str, run_id: str) -> dict[str, Any]:
        listing = self.files(project_id, run_id)
        run_dir = self.run_dir(project_id, run_id)
        if listing["extension"]:
            text = (run_dir / CHANGES).read_text(encoding="utf-8", errors="replace")
        elif listing["brownfield"]:
            text = packager.unified_patch(run_dir).decode("utf-8", "replace")
        else:
            chunks = []
            for entry in listing["files"]:
                content = (run_dir / "workspace" / entry["path"]).read_bytes()
                if b"\x00" in content[:4096]:
                    continue
                lines = content.decode("utf-8", "replace").splitlines(keepends=True)
                chunks.extend(difflib.unified_diff([], lines, "/dev/null", "b/" + entry["path"]))
                if chunks and not chunks[-1].endswith("\n"):
                    chunks[-1] += "\n"
            text = "".join(chunks)
        return {"diff": text[:_MAX_VIEW_BYTES], "truncated": len(text) > _MAX_VIEW_BYTES,
                "brownfield": listing["brownfield"], "untouched_byte_identity": listing["untouched_byte_identity"],
                "extension": listing["extension"]}

    def document(self, project_id: str, run_id: str, kind: str) -> dict[str, Any]:
        if kind not in DOCUMENTS:
            raise ServiceError(404, "unknown document")
        run_dir = self.run_dir(project_id, run_id)
        sealed = kind == "dossier"
        audit = self.audit(project_id, run_id) if sealed else None
        path = run_dir / DOCUMENTS[kind]
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        return {"kind": kind, "name": DOCUMENTS[kind], "sealed": sealed, "text": text[:_MAX_VIEW_BYTES],
                "manifest_digest_0x15": audit["manifest_digest_0x15"] if audit else None}

    def evidence(self, project_id: str, run_id: str) -> dict[str, Any]:
        """Locked oracles, counterexamples, exclusions, niches and the billing chain."""
        project = self.project(project_id)
        run_dir = self.run_dir(project_id, run_id)
        self.require_intact(project_id, run_id)
        state = project.state_db()
        verify_chain(state)
        pack = service.read_json(run_dir / "oracle_pack.json") if (run_dir / "oracle_pack.json").is_file() else {}
        record = service.read_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
        ledger = ledger_rows(state, run_id)
        if record.get("session_id"):
            ledger += ledger_rows(state, record["session_id"])
        witnesses = [json.loads(r["payload"]) for r in
                     state.query("SELECT payload FROM dual_witness_pool WHERE run_id=?", (run_id,))]
        return {
            "oracle_pack": pack, "witnesses": witnesses,
            "refutations": state.query("SELECT mep_id, uid, ast_hash, directive, structural_wall FROM "
                                       "refutation_ledger WHERE run_id=?", (run_id,)),
            "niches": state.query("SELECT cell, node_id, objectives FROM mome_cvt_cells WHERE run_id=?",
                                  (run_id,)),
            "ledger": sorted(ledger, key=lambda r: r["seq"]), "chain_verified": True,
        }

    # ---- delivery --------------------------------------------------------------------------------------

    def export(self, project_id: str, run_id: str, mode: str) -> dict[str, Any]:
        self.audit(project_id, run_id)
        run_dir = self.run_dir(project_id, run_id)
        out = self.path(project_id) / "exports" / run_id
        try:
            if mode == "archive":
                result = packager.export_archive(run_dir, out / f"{run_id}_verified.zip")
                return {"mode": mode, "download": f"{run_id}_verified.zip", "digest_0x17": result["digest_0x17"]}
            if mode == "patch":
                result = packager.export_patch(run_dir, out)
                return {"mode": mode, "download": "changes.diff", "changed": result["changed"],
                        "untouched_byte_identity": result["untouched_byte_identity"], "git_apply_check": True}
            if mode == "staged_merge":
                record = service.read_json(run_dir / "run.json")
                if not record.get("repo"):
                    raise ServiceError(409, "staged merge-back needs a run built against an attached repository")
                return {"mode": mode, "target": record["repo"],
                        "merged": packager.merge_back(run_dir, Path(record["repo"]))}
        except packager.NotCertified as exc:
            raise ServiceError(409, str(exc)) from exc
        raise ServiceError(400, "mode must be archive, patch or staged_merge")

    def export_path(self, project_id: str, run_id: str, name: str) -> Path:
        self.audit(project_id, run_id)
        if name not in (f"{run_id}_verified.zip", "changes.diff"):
            raise ServiceError(404, "no such export")
        path = self.path(project_id) / "exports" / run_id / name
        if not path.is_file():
            raise ServiceError(404, "export it first")
        return path

    def purge_trash(self) -> None:
        shutil.rmtree(self.trash_root, ignore_errors=True)


EXIT_NAMES = {int(code): code.name for code in PolyfaxExitCode}
