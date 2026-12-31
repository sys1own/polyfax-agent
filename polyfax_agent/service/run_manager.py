"""Background builder runs: strict admission, immediate telemetry, cooperative pause and stop, resume."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from typing import Any

from polyfax_agent.control import credentials, resume_guard, service
from polyfax_agent.control.deepseek_provider import Transport
from polyfax_agent.governance.budget import Pricing
from polyfax_agent.service import builds
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.service.plan_service import PlanService
from polyfax_agent.service.project_service import ProjectStore
from polyfax_agent.service.sse_v2 import EventBroker

_NAMES = {"SEED_SKELETON": "Seed skeleton", "KAHN_WAVE_SYNTH": "Kahn-wave synthesis",
          "LOCAL_REPAIR": "Local repair", "PRIMAL_ARCH_PIVOT": "Architecture pivot",
          "DUAL_AUDIT_AND_INFEASIBILITY": "Dual audit", "TERMINATE": "Terminate"}
INITIATION = "INIT_LOCK 0x07 verified - starting Cycle 0 unified skeleton and preflight..."
# A build that says nothing for this long reports what it is still doing, so silence is never mistaken for death.
HEARTBEAT_SECONDS = 12.0
log = logging.getLogger(__name__)


def describe(event: dict[str, Any]) -> str:
    kind = event["type"]
    if kind == "mode":
        detail = ""
        if event.get("unit"):
            detail = f" on {event['unit']}"
        elif event.get("wave") is not None:
            detail = f" wave {event['wave']}: {', '.join(event.get('units', []))}"
        return f"Mode: {_NAMES.get(event['mode'], event['mode'])}{detail}"
    if kind == "stage":
        return event["text"]
    if kind == "gate":
        return "Five-stage specification audit " + ("passed" if event["passed"] else "reported findings")
    if kind == "plan":
        emitted = sum(u["lane"] != "LLM_BLU_NARROW" for u in event["units"].values())
        return (f"Kahn plan: {len(event['waves'])} wave(s), {len(event['units'])} unit(s), "
                f"{emitted} from deterministic emitters")
    if kind == "unit":
        return f"Compiling {event['unit']} (wave {event['wave']}, attempt {event['attempt']})"
    if kind == "gates":
        if event.get("ok"):
            return f"Wave {event['wave']}: all overlay gates passed"
        return f"Wave {event['wave']}: gate failed - {event.get('detail', '')[:1000]}"
    if kind == "wave_commit":
        return f"Wave {event['wave']} committed: {', '.join(event['units'])} (root {event['wave_root'][:12]})"
    if kind == "wave_recheck":
        return (f"Wave {event['wave']}: verifying the bodies already built for {', '.join(event['units'])} "
                "against the current locked cases, with no model call")
    if kind == "lineage":
        return (f"Extension v{event['revision']} of {event['parent']}: {len(event['pinned'])} certified unit(s) "
                f"pinned, {len(event['rebuilt'])} to build")
    if kind == "wave_pinned":
        return (f"Wave {event['wave']}: verifying the certified bodies of {', '.join(event['units'])} from "
                f"{event['parent']}, with no model call")
    if kind == "dual_carried":
        return (f"Dual critic on {event['unit']}: the finding of {event['reused_from']} still applies "
                "(same code, same locked cases, same callees)")
    if kind == "wave_restored":
        return f"Wave {event['wave']} restored from the checkpoint at no cost: {', '.join(event['units'])}"
    if kind == "progress":
        return f"Progress {event['progress']:.4f} (change {event['delta']:+.4f}) after {event['cause']}"
    if kind == "rung0_block":
        return f"Rung-0 rejected a repeated body for {event['unit']} without running it"
    if kind == "dual":
        return (f"Dual critic on {event['unit']}: {event['proposed']} inputs proposed, "
                f"{event['confirmed']} counterexample(s) confirmed by the host")
    if kind == "dual_skipped":
        return f"Dual critic skipped for {event['unit']}: {event['reason']}"
    if kind == "repair_attempt":
        outcome = "verified" if event.get("ok") else f"{event.get('category', 'failed')} [{event.get('stage', '')}]"
        detail = f" - {event['detail'][:700]}" if not event.get("ok") and event.get("detail") else ""
        return f"Repair {event['unit']} attempt {event['attempt']} ({event.get('role', '')}): {outcome}{detail}"
    if kind == "retry":
        return f"{event['label']}: {event['reason']}"
    if kind == "escalation_refused":
        return f"Builder did not accept a claimed contradiction in {event['unit']}: {event['reason']}"
    if kind == "escalation" and event.get("witness_kind") == "CONTRACT_CONFLICT":
        return (f"Builder stopped: locked requirements of {event['unit']} contradict each other: "
                f"{event['ambiguous'][:700]}")
    if kind == "escalation":
        return f"Builder stopped on an undecided behaviour in {event['unit']}: {event['ambiguous'][:220]}"
    if kind == "baseline":
        return f"Brownfield baseline sealed; {event['legacy_tests']} legacy test(s) must keep passing"
    if kind == "terminate":
        return f"Builder finished: {event['verdict']} (exit {event['exit_code']}); sealing the dossier"
    return kind


class _Active:
    def __init__(self, project_id: str, run_id: str, cap: float, spent: float):
        self.project_id, self.run_id, self.cap = project_id, run_id, cap
        self.halt: str | None = None
        self.cancel = threading.Event()  # set by Stop only; Pause lets the call in flight finish
        self.thread: threading.Thread | None = None
        self.telemetry = {"spent_usd": spent, "budget_cap_usd": cap, "prompt_tokens": 0, "cached_tokens": 0,
                          "calls": 0}
        self.waves: list[list[str]] = []
        # Set, under `lock`, just before the terminal event: from then on the run counts as inactive.
        self.finished = threading.Event()
        self.lock = threading.Lock()
        self.started_at = time.time()
        self.last_at, self.last_text = time.monotonic(), INITIATION


class RunManager:
    def __init__(self, store: ProjectStore, broker: EventBroker, plans: PlanService, *,
                 pricing: Pricing | None = None, transport: Transport | None = None, max_run_usd: float = 2.0,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS):
        self.heartbeat_seconds = heartbeat_seconds
        self.store, self.broker, self.plans = store, broker, plans
        self.pricing, self.transport, self.max_run_usd = pricing, transport, max_run_usd
        self._active: dict[str, _Active] = {}
        self._admission = threading.Lock()

    def _running(self, run_id: str) -> _Active | None:
        active = self._active.get(run_id)
        return active if active and not active.finished.is_set() else None

    def is_active(self, run_id: str) -> bool:
        return self._running(run_id) is not None

    def active_started_at(self, run_id: str) -> float | None:
        active = self._running(run_id)
        return active.started_at if active else None

    def active_run(self, project_id: str) -> str | None:
        return next((a.run_id for a in list(self._active.values())
                     if a.project_id == project_id and not a.finished.is_set()), None)

    def _budget(self, value: Any) -> float:
        try:
            budget = float(value)
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "budget_cap_usd must be a number") from exc
        if not 0 < budget <= self.max_run_usd:
            raise ServiceError(400, f"budget_cap_usd must be above 0 and at most {self.max_run_usd:g}")
        return budget

    def launch(self, project_id: str, *, session_id: str | None, blueprint_digest: str | None,
               assumptions_digest: str | None, approved_assumption_ids: list[str], budget_cap_usd: Any,
               resume_run_id: str | None = None, accepted_flag_ids: list[str] | None = None) -> dict[str, Any]:
        """Admit exactly one approved card. 400 missing digest, 409 stale or unapproved, 422 infeasible."""
        with self._admission:
            if self.active_run(project_id):
                raise ServiceError(409, "a build is already running in this project")
            budget = self._budget(budget_cap_usd)
            project = self.store.project(project_id)
            planner = self.plans.planner(project_id)
            spent = 0.0
            if resume_run_id:
                run_id, approval, session_id, repo, hidden, budget = self._resume(
                    project_id, resume_run_id, blueprint_digest, assumptions_digest, approved_assumption_ids, budget,
                    accepted_flag_ids or [])
                spent = self.store.spent(project_id, run_id)
                text = (f"Resuming {run_id}: verified waves are restored from the checkpoint and not bought "
                        f"again; cap {budget:g} USD")
            else:
                if not session_id:
                    raise ServiceError(400, "session_id is required")
                self.plans.check_session(project_id, session_id)
                approval = planner.approve(session_id, blueprint_digest, assumptions_digest,
                                           approved_assumption_ids, budget, accepted_flag_ids or [])
                payload = project.planner_db().load_session(session_id)[1]
                run_id, repo, hidden = service.new_run_id(), payload.get("repo"), []
                text = INITIATION
            project.run_dir(run_id).mkdir(parents=True, exist_ok=True)
            self.store.add_run(project_id, run_id)
            self.store.update(project_id, budget_cap_usd=budget)
            active = _Active(project_id, run_id, budget, spent)
            self._active[run_id] = active
            self.broker.publish(project_id, run_id, "run_initiated", {
                "text": text, "telemetry": dict(active.telemetry), "resumed": bool(resume_run_id),
                "blueprint_digest": approval.locked.blueprint_digest})
            active.thread = threading.Thread(
                target=self._work, args=(active, approval, session_id, repo, hidden),
                name=f"polyfax-{run_id}", daemon=True)
            active.thread.start()
            threading.Thread(target=self._beat, args=(active,), name=f"polyfax-beat-{run_id}", daemon=True).start()
        return {"run_id": run_id, "budget_cap_usd": budget}

    def _resume(self, project_id: str, run_id: str, blueprint: str | None, assumptions: str | None,
                ids: list[str], budget: float, accepted: list[str]) -> tuple:
        project = self.store.project(project_id)
        run_dir = self.store.run_dir(project_id, run_id)
        self.store.require_intact(project_id, run_id)
        if not (run_dir / "run.json").is_file():
            raise ServiceError(409, "that run stopped before it recorded anything to resume")
        record = service.read_json(run_dir / "run.json")
        state = service.checkpoint(project, run_id)
        certificate = service.read_json(run_dir / "certificate.json") \
            if (run_dir / "certificate.json").is_file() else None
        if certificate and certificate["exit_code"] in (0, 2, 6):
            raise ServiceError(409, f"that run is final: {certificate['verdict']}")
        if certificate and certificate["verdict"] == "OPERATOR_STOPPED":
            raise ServiceError(409, "that run was stopped; approve a new card to build again")
        persisted = state["budget_cap_usd"]
        if budget < persisted - 1e-9:
            raise ServiceError(400, f"budget_cap_usd {budget:g} is below the persisted cap {persisted:g}; "
                                    "a resume can keep or raise the cap, never lower it")
        cap = budget
        if cap > self.max_run_usd:
            raise ServiceError(400, f"the persisted cap exceeds the server limit of {self.max_run_usd:g}")
        planner = self.plans.planner(project_id)
        session = record["session_id"]
        # An escalation is answered by approving its revision card. An enrichment card replaces the locked pack,
        # so it too is built against only once approved; without one, a plain retry uses the pack already locked.
        enrichment = planner.pending_enrichment(session, run_id)
        approvable = enrichment in ("READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL", "STALE_EDITED")
        # A run that ended on weak checks is refused, before any spend, unless it brings an approval of others.
        refusal = resume_guard.resume_refusal(run_dir, certificate)
        if refusal and not (enrichment and (blueprint or assumptions)):
            raise ServiceError(409, refusal)
        rewritten = planner.recontracted(session, run_id)  # read before the approval dispatches the card
        if (certificate and certificate["certificate_tag"] == 0x27) or approvable \
                or (enrichment and (blueprint or assumptions)):
            approval = planner.approve(session, blueprint, assumptions, ids, cap, accepted)
        else:
            approval = builds.resume_approval(project, planner, run_id, cap)
        refusal = resume_guard.resume_refusal(run_dir, certificate,
                                              approval.locked.oracle_pack.model_dump(mode="json"))
        if refusal and not rewritten:
            raise ServiceError(409, refusal)
        return run_id, approval, session, record["repo"], record["hidden_cases"], cap

    # ---- the worker -------------------------------------------------------------------------------------

    def _publish(self, active: _Active, kind: str, data: dict[str, Any]) -> None:
        if kind != "heartbeat":
            active.last_at, active.last_text = time.monotonic(), data.get("text", kind)
        self.broker.publish(active.project_id, active.run_id, kind, {**data, "telemetry": dict(active.telemetry)})

    def _beat(self, active: _Active) -> None:
        while not active.finished.wait(self.heartbeat_seconds / 4):
            quiet = time.monotonic() - active.last_at
            if quiet < self.heartbeat_seconds:
                continue
            with active.lock:  # never after the terminal event
                if active.finished.is_set():
                    return
                try:
                    self._publish(active, "heartbeat", {
                        "text": f"Still working, {quiet:.0f}s since: {active.last_text[:200]}"})
                except Exception:
                    log.exception("run %s: could not publish a heartbeat", active.run_id)
            active.finished.wait(self.heartbeat_seconds * 3 / 4)

    def _on_event(self, active: _Active, event: dict[str, Any]) -> None:
        if event["type"] == "plan":
            active.waves = event["waves"]
        data = {k: v for k, v in event.items() if k != "type"}
        self._publish(active, event["type"], {**data, "text": describe(event)})

    def _on_model(self, active: _Active, phase: str, record: dict[str, Any]) -> None:
        if phase not in ("start", "done"):
            return
        role = record["role"].replace("_", " ")
        if phase == "start":
            text = f"{record['model']} call started ({role}, {record.get('label', '')})"
        else:
            totals = active.telemetry
            totals["spent_usd"] = round(totals["spent_usd"] + record["usd"], 8)
            totals["prompt_tokens"] += record["prompt_tokens"]
            totals["cached_tokens"] += record["cached_tokens"]
            totals["calls"] += 1
            text = (f"{record['model']} call finished ({role}): {record['prompt_tokens']} prompt, "
                    f"{record['cached_tokens']} cached, {record['completion_tokens']} out, "
                    f"{record['usd']:.6f} USD")
        self._publish(active, "model_call", {"phase": phase, "text": text, **record})

    def _work(self, active: _Active, approval, session_id: str, repo: str | None, hidden: list) -> None:
        """Whatever happens, the run ends with a terminal event, and a failure is logged and persisted."""
        ending = ("run_failed", {"text": "The build stopped without a result"})
        try:
            result = builds.run_approved(
                self.store.project(active.project_id), approval, run_id=active.run_id, session_id=session_id,
                repo=repo, hidden=hidden, budget=active.cap, pricing=self.pricing,
                transport=self.transport or self.plans.model_transport(),
                on_event=lambda e: self._on_event(active, e),
                observer=lambda p, r: self._on_model(active, p, r), halt_requested=lambda: active.halt,
                cancel_event=active.cancel)
            ending = ("run_finished", {
                "text": f"Sealed BUILD_DOSSIER.md (0x16): {result.verdict} (exit {int(result.exit_code)})",
                "exit_code": int(result.exit_code), "verdict": result.verdict})
        except BaseException as exc:  # a thread that dies quietly leaves the page waiting for ever
            keys = (self.plans.keys.session, credentials.process_key()[0])
            log.error("run %s stopped on an unexpected error:\n%s", active.run_id,
                      credentials.redact(traceback.format_exc(), *keys))
            error = credentials.redact(f"{type(exc).__name__}: {exc}", *keys)[:800]
            ending = ("run_failed", {"text": f"The build stopped: {error}", "error": error})
            try:
                builds.record_failure(self.store.project(active.project_id), approval, active.run_id, active.cap,
                                      error)
            except Exception:
                log.exception("run %s: could not persist the failure", active.run_id)
        finally:
            with active.lock:
                active.finished.set()
                try:
                    self._publish(active, *ending)
                except Exception:
                    log.exception("run %s: could not publish its end", active.run_id)
                finally:
                    with self._admission:  # a resume of this run may already have taken the slot
                        if self._active.get(active.run_id) is active:
                            del self._active[active.run_id]

    def halt(self, project_id: str, run_id: str, how: str) -> dict[str, Any]:
        """Ask a running build to pause or stop. A run that is no longer running answers with where it ended."""
        if how not in ("pause", "stop"):
            raise ServiceError(400, "action must be pause or stop")
        active = self._running(run_id)
        if active is None or active.project_id != project_id:
            return self._ended(project_id, run_id, how)
        active.halt = how
        if how == "stop":
            active.cancel.set()
        boundary = "cancelling the model call in flight" if how == "stop" else "halting at the next unit boundary"
        self._publish(active, "halt_requested", {"text": f"{how.title()} requested; {boundary}", "action": how})
        return {"run_id": run_id, "requested": how}

    def stop_run(self, run_id: str) -> dict[str, Any]:
        return self.halt(self.store.project_of(run_id), run_id, "stop")

    def pause_run(self, run_id: str) -> dict[str, Any]:
        return self.halt(self.store.project_of(run_id), run_id, "pause")

    def _ended(self, project_id: str, run_id: str, how: str) -> dict[str, Any]:
        """What disk says about a run with no worker. 404 only when the project has no such run."""
        view = self.store.run_view(project_id, run_id)
        verdict = view["verdict"] if view["exit_code"] is not None else "INTERRUPTED"
        status = None if view["tampered"] else self.store.checkpoint_status(project_id, run_id)
        return {"run_id": run_id, "requested": how, "already_inactive": True, "verdict": verdict,
                "status": status if status and status != "RUNNING" else verdict, "error": view["message"]}

    def wait(self, run_id: str, timeout: float = 120.0) -> None:
        active = self._active.get(run_id)
        if active and active.thread:
            active.thread.join(timeout)
