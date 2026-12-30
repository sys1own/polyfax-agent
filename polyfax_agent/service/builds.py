"""Dispatch an approved card and seal the outcome. The command line and the web server both come through here."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.blueprint_builder import lock_design
from polyfax_agent.control import service
from polyfax_agent.control.deepseek_provider import Transport
from polyfax_agent.control.run_model import EventHook, RunConfig, RunResult
from polyfax_agent.docs_writer.dossier import finalize
from polyfax_agent.governance.budget import Pricing
from polyfax_agent.planner.action_card_service import Approval, PlannerService, card_blueprint_digest
from polyfax_agent.schemas.blueprint import ExtensionLineage
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.storage.state_db import RUN_FAILED


def run_approved(project: service.Project, approval: Approval, *, run_id: str, session_id: str,
                 repo: str | None, hidden: list[dict[str, Any]], budget: float, pricing: Pricing | None = None,
                 transport: Transport | None = None, on_event: EventHook | None = None,
                 observer: Callable[[str, dict[str, Any]], None] | None = None,
                 halt_requested: Callable[[], str | None] | None = None,
                 cancel_event: threading.Event | None = None) -> RunResult:
    run_dir = project.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    resolutions = list(approval.approved_resolutions)
    (run_dir / "run.json").write_text(json.dumps({
        "run_id": run_id, "session_id": session_id, "repo": repo, "approval_digest": approval.approval_digest,
        "hidden_cases": hidden, "approved_resolutions": resolutions}), encoding="utf-8")
    locked = approval.locked
    if hidden:
        locked = lock_design(approval.design, approval.approval_digest, hidden_suite=hidden,
                             extension=locked.blueprint.extension)
    result = service.execute(project, approval.design, locked, run_id=run_id, budget_usd=budget, pricing=pricing,
                             transport=transport, repo=Path(repo) if repo else None, request=approval.request,
                             config=RunConfig(hidden_cases=tuple(hidden)), on_event=on_event, observer=observer,
                             halt_requested=halt_requested, cancel_event=cancel_event,
                             approved_resolutions=approval.approved_resolutions)
    finalize(run_dir, result, project.state_db(), session_id)
    return result


def record_failure(project: service.Project, approval: Approval, run_id: str, cap: float, error: str) -> None:
    """Persist that a build died outside the orchestrator's own verdicts. A sealed run keeps the verdict it has."""
    if (project.run_dir(run_id) / "run_manifest.json").is_file():
        return
    state = project.state_db()
    found = state.load_checkpoint(run_id) or {}  # a tampered row raises here and is left as evidence
    state.save_checkpoint(
        run_id, status=RUN_FAILED, blueprint_digest=found.get("blueprint_digest", approval.locked.blueprint_digest),
        completed_waves=found.get("completed_wave_ids", []), verified_uids=found.get("verified_uids", []),
        wave_root=found.get("wave_root_0x0e", ""), budget_cap_usd=found.get("budget_cap_usd", cap),
        payload={**found.get("payload", {}), "error": error})


def certify_infeasible(project: service.Project, design: BuildSpec, request: str, session_id: str,
                       pricing: Pricing | None = None, on_event: EventHook | None = None) -> RunResult:
    """A contradiction is a result in its own right: seal it as a zero-build run."""
    try:
        locked = lock_design(design, "0" * 64)
    except (PreflightError, ValueError, KeyError, TypeError):
        design = design.model_copy(update={"types": {}, "units": (), "cases": (), "test_files": ()})
        locked = lock_design(design, "0" * 64)
    result = service.execute(project, design, locked, run_id=service.new_run_id(), budget_usd=0.0,
                             pricing=pricing, request=request, model=False, on_event=on_event)
    # The session is what the evidence view follows to the planner's billing entries for this proof.
    (project.run_dir(result.run_id) / "run.json").write_text(json.dumps({
        "run_id": result.run_id, "session_id": session_id, "repo": None, "hidden_cases": []}), encoding="utf-8")
    finalize(project.run_dir(result.run_id), result, project.state_db(), session_id)
    return result


def resume_approval(project: service.Project, planner: PlannerService, run_id: str, cap: float) -> Approval:
    """Rebuild the approval of a checkpointed run from its stored, digest-checked inputs."""
    run_dir = project.run_dir(run_id)
    record = service.read_json(run_dir / "run.json")
    state = service.checkpoint(project, run_id)
    session = record["session_id"]
    design = BuildSpec.model_validate(service.read_json(run_dir / "design.json"))
    payload = project.planner_db().load_session(session)[1]
    extension = service.read_json(run_dir / "blueprint.json").get("extension")
    locked = lock_design(design, record["approval_digest"], hidden_suite=record["hidden_cases"],
                         extension=ExtensionLineage.model_validate(extension) if extension else None)
    if locked.blueprint_digest != state["blueprint_digest"]:
        raise IntegrityError("the stored design or hidden suite no longer matches the locked blueprint")
    if card_blueprint_digest(design) != card_blueprint_digest(planner.dispatched_design(session)):
        raise IntegrityError("the run design differs from the approved card")
    resolutions = tuple(record.get("approved_resolutions") or ())
    return Approval(design, locked, cap, payload["request"], None, record["approval_digest"], resolutions)
