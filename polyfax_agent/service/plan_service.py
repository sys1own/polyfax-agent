"""Plane 1 for the web workspace: uploads, repository scans, chat turns and Action Cards.

Nothing here builds anything. Chat text and uploads live under the project's planner store and planner database,
which the builder never reads; only the structured design on an approved card crosses the air gap.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from polyfax_agent.contracts.cbir_bridge import CbirBridge
from polyfax_agent.control import service
from polyfax_agent.control.credentials import KeyRing
from polyfax_agent.control.deepseek_provider import (
    DeepSeekTransport,
    Provider,
    Transport,
    call_tag,
    estimate_tokens,
    planner_model,
    pulse_text,
)
from polyfax_agent.control.deepseek_provider import (
    cases_model as resolve_cases_model,
)
from polyfax_agent.governance.budget import BudgetGovernor, Pricing, planner_daily_cap
from polyfax_agent.governance.lineage import require_certified
from polyfax_agent.planner import workspace_context
from polyfax_agent.planner.action_card_service import (
    PlannerService,
    _validate_directive,
    assumption_ids,
    card_blueprint_digest,
)
from polyfax_agent.planner.context_vault import ContextVault
from polyfax_agent.schemas.action_card import ActionCard
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.service import builds
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.service.project_service import ProjectStore
from polyfax_agent.service.sse_v2 import EventBroker

_SESSION_ID = re.compile(r"^plan_[0-9a-f]{12}$")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_CHAT_SCHEMA = ("CREATE TABLE IF NOT EXISTS chat (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, role TEXT, "
                "session_id TEXT, payload TEXT)")
MAX_UPLOAD_BYTES = workspace_context.MAX_FILE_BYTES
_UNIT_FIELDS = ("spec", "signature", "language", "preconditions", "postconditions", "invariants")

SPEC_PROTOCOL = """You write the exploratory architecture note for a build that already exists. It is read by a
person and is not a certificate. Reply with exactly one JSON object: {"markdown": "<the note>"}. Describe the
units, how they call each other, data shapes, error behaviour and sensible next steps. Do not claim anything was
proved or verified. Use plain Markdown without emoji."""


class PlanService:
    def __init__(self, store: ProjectStore, broker: EventBroker, *, pricing: Pricing | None = None,
                 transport: Transport | None = None, keys: KeyRing | None = None, model: str | None = None,
                 cases_model: str | None = None, daily_cap_usd: float | None = None):
        self.store, self.broker, self.pricing, self.transport = store, broker, pricing, transport
        self.model = planner_model(model)
        self.cases_model = resolve_cases_model(cases_model)
        self.daily_cap_usd = planner_daily_cap(daily_cap_usd)
        loaded_pricing = pricing or Pricing.load()
        loaded_pricing.cost(self.model, 0, 0, 0)  # an unpriced model is refused before any work
        loaded_pricing.cost(self.cases_model, 0, 0, 0)
        self.closing = threading.Event()  # set when the server stops: running planner calls are abandoned
        self.keys = keys or KeyRing()
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock(self, project_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(project_id, threading.Lock())

    # ---- plumbing ---------------------------------------------------------------------------------------

    def model_transport(self) -> Transport | None:
        """The injected transport, else one bound to the session key. None leaves the shell or .env key in charge."""
        if self.transport is not None or not self.keys.session:
            return self.transport
        return DeepSeekTransport((self.pricing or Pricing.load()).base_url, api_key=self.keys.session)

    def _publish_budget(self, project_id: str, session_id: str) -> None:
        snap = self.planner_budget_snapshot(project_id)
        text = (f"Planner spend: ${snap['planner_spent_usd']:.4f}"
                + (f" (+${snap['planner_reserved_usd']:.4f} held)" if snap["planner_reserved_usd"] > 0 else "")
                + f" / ${snap['planner_daily_cap_usd']:.2f}")
        self.broker.publish(project_id, session_id, "planner_budget_update", {"text": text, **snap})

    def provider(self, project_id: str, session_id: str) -> Provider:
        project = self.store.project(project_id)
        governor = BudgetGovernor(project.state_db(), session_id, "planner", self.daily_cap_usd, self.pricing)
        provider = Provider(governor, self.model_transport(), planner=self.model, cases=self.cases_model)
        provider.cancel_event = self.closing

        def observe(phase: str, record: dict[str, Any]) -> None:
            if phase in ("reserve", "release"):
                self._publish_budget(project_id, session_id)
                return
            if phase == "heartbeat":
                text = pulse_text(
                    record.get("label", ""), record.get("stage", "reasoning"), float(record.get("seconds", 0.0)),
                    reasoning_tokens=int(record.get("reasoning_tokens", 0)),
                    output_tokens=int(record.get("output_tokens", 0)), about=record.get("about", ""),
                )
                self.broker.publish(project_id, session_id, "heartbeat", {"text": text, **record})
                return
            tag = call_tag(record.get("label", ""), record.get("about", ""))
            text = f"Planner model call started ({tag}, {record.get('model', '')})" \
                if phase == "start" else (
                    f"Planner model call finished ({tag}): {record['prompt_tokens']} prompt, {record['cached_tokens']} "
                    f"cached, {record['completion_tokens']} completion tokens "
                    f"({record['reasoning_tokens']} reasoning), {record['usd']:.6f} USD")
            if record.get("diagnostic") == "DEGENERATE_LOOP":
                text += (f". DEGENERATE_LOOP: stopped early, {record['detail'].partition('; ended')[0]}. A stopped "
                         "stream reports no usage, so the prompt count is an estimate, all of it charged as uncached")
            elif record.get("diagnostic"):
                text += f". {record['diagnostic']}: cut off at the {record['max_tokens']} token output ceiling"
            self.broker.publish(project_id, session_id, "planner_call", {"text": text, "phase": phase, **record})
            if phase == "done":
                self._publish_budget(project_id, session_id)

        provider.observer = observe
        return provider

    def planner(self, project_id: str) -> PlannerService:
        project = self.store.project(project_id)

        def revising(session_id: str, text: str) -> None:
            self.broker.publish(project_id, session_id, "planner_call", {"text": text, "phase": "audit"})

        return PlannerService(project.home, project.planner_db(),
                              lambda session_id: self.provider(project_id, session_id), self.pricing,
                              model=self.model, cases_model=self.cases_model, daily_cap_usd=self.daily_cap_usd,
                              notify=revising)

    def planner_budget_snapshot(self, project_id: str) -> dict[str, Any]:
        governor = BudgetGovernor(self.store.project(project_id).state_db(), "web", "planner", self.daily_cap_usd,
                                  self.pricing)
        settled, reserved = governor.summary()
        return {
            "planner_spent_usd": settled,
            "planner_reserved_usd": reserved,
            "planner_daily_cap_usd": self.daily_cap_usd,
        }

    def planner_spent_today(self, project_id: str) -> float:
        return self.planner_budget_snapshot(project_id)["planner_spent_usd"]

    def _say(self, project_id: str, role: str, session_id: str, payload: dict[str, Any]) -> None:
        db = self.store.project(project_id).planner_db()
        db.execute(_CHAT_SCHEMA)
        db.execute("INSERT INTO chat (ts, role, session_id, payload) VALUES (?,?,?,?)",
                   (time.time(), role, session_id, json.dumps(payload)))

    def transcript(self, project_id: str) -> list[dict[str, Any]]:
        db = self.store.project(project_id).planner_db()
        db.execute(_CHAT_SCHEMA)
        return [{"seq": r["seq"], "ts": r["ts"], "role": r["role"], "session_id": r["session_id"],
                 **json.loads(r["payload"])} for r in db.query("SELECT * FROM chat ORDER BY seq")]

    def check_session(self, project_id: str, session_id: str) -> None:
        if not _SESSION_ID.match(session_id or "") or \
                self.store.project(project_id).planner_db().load_session(session_id) is None:
            raise ServiceError(404, "unknown plan session")

    # ---- workspace context ------------------------------------------------------------------------------

    def vault(self, project_id: str) -> ContextVault:
        return ContextVault(self.store.project(project_id).home)

    def _upload_dir(self, project_id: str) -> Path:
        return self.store.project(project_id).home / "planner_store" / "uploads"

    def upload(self, project_id: str, name: str, data: bytes) -> dict[str, Any]:
        """Screen one file and keep it only if it passes. A secret or a malformed schema refuses it."""
        safe = _SAFE_NAME.sub("_", Path(name or "").name).strip("._")[:80]
        if not safe:
            raise ServiceError(400, "the upload needs a file name")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ServiceError(400, "uploads are limited to 2 MB each")
        project = self.store.project(project_id)
        with tempfile.TemporaryDirectory(prefix="polyfax_upload_") as scratch:
            staged = Path(scratch) / safe
            staged.write_bytes(data)
            item = workspace_context.ingest(project.home, [staged])[0]
            if CbirBridge.available():
                from_bundle = Path(scratch) / "bundle"
                from_bundle.mkdir()
                shutil.copy2(staged, from_bundle / safe)
                workspace_context.impact_slice(from_bundle, safe)
            directory = self._upload_dir(project_id)
            directory.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(staged, directory / safe)
        self.broker.publish(project_id, "context", "upload", {"text": f"Added {safe} to the planner workspace",
                                                              "name": safe, "digest": item.digest})
        return self.context_view(project_id)

    def remove_upload(self, project_id: str, name: str) -> dict[str, Any]:
        for path in self._uploads(project_id):
            if path.name == name:
                path.unlink()
        return self.context_view(project_id)

    def _uploads(self, project_id: str) -> list[Path]:
        directory = self._upload_dir(project_id)
        return sorted(p for p in directory.glob("*") if p.is_file()) if directory.is_dir() else []

    def context_view(self, project_id: str) -> dict[str, Any]:
        paths = self._uploads(project_id)
        items, used = [], 0
        if paths:
            with tempfile.TemporaryDirectory(prefix="polyfax_context_") as scratch:
                artifacts = workspace_context.ingest(Path(scratch), paths)
            text, selected = workspace_context.pack(artifacts)
            used = estimate_tokens(text)
            items = [{"name": p.name, "size": p.stat().st_size, "representation": selected.get(p.name, "omitted")}
                     for p in paths]
        meta = self.store.meta(project_id)
        return {"files": items, "tokens_used": used, "token_budget": workspace_context.POOL_TOKENS,
                "repo": meta.get("repo"), "repo_report": meta.get("repo_report"),
                "vault": self.vault(project_id).summary()}

    def attach_repo(self, project_id: str, path: str) -> dict[str, Any]:
        """Scan a local repository for a brownfield patch: topology and the cone a request would touch."""
        if not path:
            self.store.update(project_id, repo=None, repo_report=None)
            return self.context_view(project_id)
        repo = Path(path).expanduser()
        if not repo.is_dir():
            raise ServiceError(400, "that path is not a directory")
        repo = repo.resolve()
        if repo == self.store.root or self.store.root.is_relative_to(repo):
            raise ServiceError(400, "choose a repository outside the projects directory")
        asked = [m["text"] for m in self.transcript(project_id) if m["role"] == "user"]
        _, report = workspace_context.impact_slice(repo, asked[-1] if asked else "")
        files = workspace_context.repository_files(repo)
        signatures = sum(bool(workspace_context._SIGNATURE.match(line))
                         for text in files.values() for line in text.splitlines())
        summary = {"backend": report["backend"], "modules": report["files"], "units": signatures,
                   "seeds": report["seeds"][:40], "dirty_cone": report["dirty_cone"][:40],
                   "dirty_cone_size": len(report["dirty_cone"])}
        self.store.update(project_id, repo=str(repo), repo_report=summary)
        self.broker.publish(project_id, "context", "repo", {
            "text": f"Scanned {summary['modules']} modules with {summary['backend']}", **summary})
        return self.context_view(project_id)

    # ---- chat and cards ---------------------------------------------------------------------------------

    def view(self, project_id: str, card: ActionCard) -> dict[str, Any]:
        design = self.planner(project_id).design(card.plan_session_id)
        units = design.units
        by_name = {u.name: u for u in units}
        waves: list[list[str]] = []
        placed: set[str] = set()
        while len(placed) < len(units):
            wave = [u.name for u in units if u.name not in placed
                    and all(c in placed or c not in by_name for c in u.callees)]
            wave = wave or [u.name for u in units if u.name not in placed]
            waves.append(wave)
            placed.update(wave)
        return {"card": card.model_dump(mode="json"), "design": design.model_dump(mode="json"),
                "planner_context": self.planner(project_id).reference_report(card.plan_session_id),
                "shape": {"mode": design.mode, "languages": sorted({u.language for u in units}), "waves": waves,
                          "emitted": [u.name for u in units if u.emitter_kind],
                          "model_compiled": [u.name for u in units if not u.emitter_kind]}}

    @staticmethod
    def _reply(view: dict[str, Any]) -> str:
        card = view["card"]
        summary = card["architecture_summary"]
        state = card["card_state"]
        head = summary["summary"] or summary["title"]
        if state == "INFEASIBLE":
            return "These requirements contradict each other. The solver's proof is below; nothing was built."
        if state == "REFUSED":
            return "The design still fails its audit after several rounds, so this card cannot be approved."
        flags = card.get("checks", {}).get("flags", [])
        if state == "NEEDS_CLARIFICATION":
            return PlanService._why_not_yet(head, card)
        if flags:
            return (f"{head}\n\nThe design passed its audit, but {len(flags)} check(s) on the card need your decision "
                    "before it can be approved. Nothing is built until then.")
        if state == "AWAITING_ASSUMPTIONS_APPROVAL":
            return f"{head}\n\nReview the assumptions I inferred. Nothing is built until you approve them."
        return f"{head}\n\nThe design passed its audit. Check the card, then approve it to start the builder."

    @staticmethod
    def _why_not_yet(head: str, card: dict[str, Any]) -> str:
        """What a card that cannot be approved yet asks of the person, in words: the audit's own findings stay on the
        card."""
        checks, findings = card.get("checks", {}), card["autospec_audit"].get("findings", [])
        if card["open_questions"] and not findings:
            return f"{head}\n\nI need one thing before I can draft this. {' '.join(card['open_questions'][:3])}"
        blocking = " ".join(f["message"] for f in checks.get("flags", []) if f["blocking"])
        parts = []
        for gap in checks.get("constants", []):
            parts.append(f"{gap['unit']} seems to give only {gap['field']} = {gap['value']}. Confirm that with the "
                         "button on the card, or tell me when it should give another value.")
        if checks.get("replace") and not checks.get("constants_only"):
            parts.append(f"{', '.join(checks['replace']['units'])} needs more locked cases: the button on the card "
                         "drafts them.")
        if not parts:
            parts.append(blocking or "The draft did not pass its own checks, which are listed on the card. Tell me "
                         "what to change, or ask me to try again, and I will redraft it.")
        return f"{head}\n\nThe draft is on the card but cannot be approved yet. {' '.join(parts)}"

    @staticmethod
    def _announce(card: Any, lead: str = "Action card") -> dict[str, Any]:
        """The log line for a card, which calls it ready only when nothing is left to decide."""
        waiting = len(card.checks.get("flags", []))
        state = card.card_state
        if waiting and card.autospec_audit.get("passed") and state not in ("INFEASIBLE", "REFUSED"):
            text = f"{lead} ready for review: NEEDS_DECISIONS ({waiting} check(s) to decide)"
        else:
            text = f"{lead} ready: {state}"
        return {"text": text, "state": state, "decisions": waiting}

    def turn(self, project_id: str, message: str, *, session_id: str | None = None,
             direct: bool = False, extend_run_id: str | None = None) -> dict[str, Any]:
        """One chat turn. It drafts or refines a card and never starts a build. With `extend_run_id` the card grows
        that certified run of the project instead of starting a new system."""
        message = _validate_directive(message or "")
        if session_id:
            self.check_session(project_id, session_id)
        parent_dir = None
        if extend_run_id:  # audited before anything is said or spent: tamper is 422, not certified is 400
            parent_dir = self.store.run_dir(project_id, extend_run_id)
            require_certified(parent_dir)
        lock = self._lock(project_id)
        if not lock.acquire(blocking=False):
            raise ServiceError(409, "the planner is still working on the previous message")
        try:
            meta = self.store.meta(project_id)
            planner = self.planner(project_id)
            refine = False
            if session_id:
                previous = planner.card(session_id)
                refine = previous.card_state not in ("LOCKED_DISPATCHED", "INFEASIBLE") \
                    and (previous.entry_flow == "DIRECT_TO_BUILDER") == direct \
                    and (not extend_run_id or (previous.extension is not None
                                               and previous.extension.parent_run_id == extend_run_id))
            vault = self.vault(project_id)
            attached_projects, attached_report = vault.attached_references(
                verify_source=lambda m: self.store.verify_attached_source(
                    m["source_project_id"],
                    m["source_run_id"],
                    m.get("source_certificate_digest_0x0c", ""),
                ),
            )
            attached_tokens = attached_report["attached_project_tokens_injected"]
            repo_budget = max(0, workspace_context.VAULT_POOL_TOKENS - attached_tokens)
            reference, used = vault.references(budget=repo_budget)
            used = {**used, **attached_report}
            self._say(project_id, "user", session_id or "", {
                "text": message, "files": [p.name for p in self._uploads(project_id)], "repo": meta.get("repo"),
                "vault": used["vault_repos"], "attached_projects": attached_report["attached_project_ids"],
                "direct": direct, "extend_run_id": extend_run_id})
            self.broker.publish(project_id, session_id or "plan", "plan_initiated", {
                "text": "Planner is drafting the contract. Nothing is being built."})
            self._publish_budget(project_id, session_id or "plan")
            if not service.toolchain_known():
                self.broker.publish(project_id, session_id or "plan", "planner_call", {
                    "text": "Checking which languages this host can build (first request only).", "phase": "audit"})
            try:
                if refine:
                    card = planner.clarify(session_id, message, reference=reference, reference_report=used,
                                           workspace_projects=attached_projects)
                elif parent_dir is not None:
                    card = planner.draft_extension(
                        parent_dir, message, "DIRECT_TO_BUILDER" if direct else "INTERACTIVE_PLANNER",
                        files=self._uploads(project_id), reference=reference, reference_report=used,
                        workspace_projects=attached_projects)
                else:
                    repo = meta.get("repo")
                    card = planner.draft(
                        message, "DIRECT_TO_BUILDER" if direct else "INTERACTIVE_PLANNER",
                        files=self._uploads(project_id), repo=Path(repo) if repo else None,
                        reference=reference, reference_report=used,
                        workspace_projects=attached_projects)
            except Exception as exc:
                self._publish_budget(project_id, session_id or "plan")
                self.broker.publish(project_id, session_id or "plan", "plan_failed",
                                    {"text": f"Planning stopped: {exc}"[:600]})
                self._say(project_id, "error", session_id or "", {"text": str(exc)[:900]})
                raise
            view = self.view(project_id, card)
            self.store.update(project_id, session_id=card.plan_session_id)
            if meta["name"] == "Untitled project" or meta.get("provisional_name"):
                upgraded = (card.architecture_summary.get("title") or "").strip()[:120] or message[:60]
                self.store.update(project_id, name=upgraded, provisional_name=False)
            self._say(project_id, "planner", card.plan_session_id, {
                "text": self._reply(view), "chips": list(card.clarification_chips)[:3]
                if card.card_state == "NEEDS_CLARIFICATION" else []})
            self._publish_budget(project_id, card.plan_session_id)
            self.broker.publish(project_id, card.plan_session_id, "card_ready", self._announce(card))
            if card.card_state == "INFEASIBLE":
                view["run_id"] = self.certify(project_id, card.plan_session_id)
            return view
        finally:
            lock.release()

    def certify(self, project_id: str, session_id: str) -> str:
        """Seal an infeasible specification as its own zero-build run."""
        project = self.store.project(project_id)
        design = self.planner(project_id).design(session_id)
        payload = project.planner_db().load_session(session_id)[1]
        result = builds.certify_infeasible(project, design, payload["request"], session_id, self.pricing)
        self.store.add_run(project_id, result.run_id)
        clauses = [f"{c['prover_backend']}: {', '.join(c['mus_clause_ids'])}" for c in result.certificates
                   if "mus_clause_ids" in c]
        self.broker.publish(project_id, result.run_id, "terminate", {
            "text": "SPEC_INFEASIBILITY_CERTIFIED (exit 2) at 0.00 USD builder spend. " + "; ".join(clauses),
            "exit_code": int(result.exit_code), "verdict": result.verdict})
        return result.run_id

    def card(self, project_id: str, session_id: str) -> dict[str, Any]:
        self.check_session(project_id, session_id)
        return self.view(project_id, self.planner(project_id).card(session_id))

    def import_design(self, project_id: str, design: dict[str, Any], request: str = "",
                      direct: bool = False) -> dict[str, Any]:
        """A structured design supplied by the user: audited, no model involved."""
        card = self.planner(project_id).import_design(
            self._validate(design), request, "DIRECT_TO_BUILDER" if direct else "INTERACTIVE_PLANNER")
        view = self.view(project_id, card)
        self.store.update(project_id, session_id=card.plan_session_id)
        self._say(project_id, "user", "", {"text": request or "Imported a structured design.", "files": [],
                                           "repo": None, "direct": direct})
        self._say(project_id, "planner", card.plan_session_id, {"text": self._reply(view), "chips": []})
        if card.card_state == "INFEASIBLE":
            view["run_id"] = self.certify(project_id, card.plan_session_id)
        return view

    @staticmethod
    def _validate(design: dict[str, Any]) -> BuildSpec:
        try:
            return service.admit_design(BuildSpec.model_validate(design))
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise ServiceError(400, f"not a polyfax.design.v1 document: {where}: {first['msg']}") from exc

    def patch(self, project_id: str, session_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """Manual edits. They void both digests until the card is audited again."""
        self.check_session(project_id, session_id)
        planner = self.planner(project_id)
        design = planner.design(session_id)
        data = design.model_dump(mode="json")
        ids = assumption_ids(design)
        edits = {str(e.get("id")): e for e in changes.get("assumptions") or [] if isinstance(e, dict)}
        unknown = set(edits) - set(ids)
        if unknown:
            raise ServiceError(409, "that assumption is no longer on the card")
        kept = []
        for identifier, assumption in zip(ids, data["assumptions"], strict=True):
            edit = edits.get(identifier)
            if edit and edit.get("remove"):
                continue
            if edit:
                for key in ("statement", "value_jcs"):
                    if key in edit:
                        assumption[key] = str(edit[key])
                assumption["provenance"] = "USER_EXPLICIT"
            kept.append(assumption)
        data["assumptions"] = kept
        by_name = {u["name"]: u for u in data["units"]}
        for edit in changes.get("units") or []:
            unit = by_name.get(str(edit.get("name")))
            if unit is None:
                raise ServiceError(400, "that unit is not on the card")
            unit.update({k: edit[k] for k in _UNIT_FIELDS if k in edit})
        for key in ("mode", "title", "summary"):
            if key in changes:
                data[key] = changes[key]
        design = self._validate(data)
        card = planner.edit(session_id, design)
        self.broker.publish(project_id, session_id, "card_stale", {
            "text": "Card edited by hand; both digests are void until it is audited again."})
        return self.view(project_id, card)

    def reaudit(self, project_id: str, session_id: str) -> dict[str, Any]:
        self.check_session(project_id, session_id)
        planner = self.planner(project_id)
        if planner.card(session_id).card_state == "LOCKED_DISPATCHED":
            raise ServiceError(409, "this card was already dispatched")
        card = planner.reaudit(session_id)
        self.broker.publish(project_id, session_id, "card_ready", {
            "text": f"Five-stage audit re-run: {card.card_state}", "state": card.card_state})
        view = self.view(project_id, card)
        if card.card_state == "INFEASIBLE":
            view["run_id"] = self.certify(project_id, session_id)
        return view

    def correct_case(self, project_id: str, session_id: str, case_id: str, *, expect: dict[str, Any] | None = None,
                     kind: str | None = None, drop: bool = False, replace_if_needed: bool = False) -> dict[str, Any]:
        """The approver's answer for one locked case. The card is audited again and gets new digests."""
        self.check_session(project_id, session_id)
        done = f"Case {case_id} {'removed' if drop else 'corrected'} by hand. Action card"

        def work() -> Any:
            return self.planner(project_id).correct_case(session_id, case_id, expect=expect, kind=kind, drop=drop,
                                                         replace_if_needed=replace_if_needed)

        calls = (drop and replace_if_needed) or (not drop and self.planner(project_id).rereads(session_id, case_id))
        card = self._edit_card(project_id, session_id, work, calls_model=calls)
        self.broker.publish(project_id, session_id, "card_ready", self._announce(card, done))
        return self.view(project_id, card)

    def confirm_constant(self, project_id: str, session_id: str, unit: str, field: str, value: str) -> dict[str, Any]:
        """The approver states that an output has only one value. Audited again, and read a second time."""
        self.check_session(project_id, session_id)
        card = self._edit_card(project_id, session_id,
                               lambda: self.planner(project_id).confirm_constant(session_id, unit, field, value),
                               calls_model=True)
        self.broker.publish(project_id, session_id, "card_ready", self._announce(card))
        return self.view(project_id, card)

    def replace_cases(self, project_id: str, session_id: str) -> dict[str, Any]:
        """Draft the cases a card is short of. One planner call for those units, then a blind reading of the new."""
        self.check_session(project_id, session_id)
        card = self._edit_card(project_id, session_id,
                               lambda: self.planner(project_id).replace_cases(session_id), calls_model=True)
        self.broker.publish(project_id, session_id, "card_ready", self._announce(card))
        return self.view(project_id, card)

    def _edit_card(self, project_id: str, session_id: str, work: Callable[[], Any], *, calls_model: bool) -> Any:
        """A card edit that may call the planner holds the project's planner lock and reports its spend."""
        if not calls_model:
            return work()
        lock = self._lock(project_id)
        if not lock.acquire(blocking=False):
            raise ServiceError(409, "the planner is still working on the previous message")
        try:
            return work()
        finally:
            self._publish_budget(project_id, session_id)
            lock.release()

    def escalation(self, project_id: str, session_id: str, run_id: str, answer: str) -> dict[str, Any]:
        """A revision card answering a builder that stopped on an undecided behaviour."""
        self.check_session(project_id, session_id)
        if not (answer or "").strip():
            raise ServiceError(400, "a decision is required")
        run_dir = self.store.run_dir(project_id, run_id)
        self.store.require_intact(project_id, run_id)
        record = service.read_json(run_dir / "certificate.json")
        if record["certificate_tag"] != 0x27:
            raise ServiceError(409, "that run is not waiting on a decision")
        self.broker.publish(project_id, session_id, "plan_initiated", {
            "text": "Planner is writing a revision card from your decision."})
        card = self.planner(project_id).revise(session_id, record["certificates"][0], answer)
        self._say(project_id, "user", session_id, {"text": answer, "files": [], "repo": None, "direct": False})
        view = self.view(project_id, card)
        self._say(project_id, "planner", session_id, {"text": self._reply(view), "chips": []})
        return view

    def enrich_oracles(self, project_id: str, run_id: str) -> dict[str, Any]:
        """A card with further locked cases, for a run whose mutation gate found the locked pack too weak.

        It reads the run's sealed certificate and hands the planner the names of the weak units and the kinds of
        change that survived. Nothing is built: the card has to be approved like any other."""
        lock = self._lock(project_id)
        if not lock.acquire(blocking=False):
            raise ServiceError(409, "the planner is still working on the previous message")
        try:
            run_dir = self.store.run_dir(project_id, run_id)
            self.store.require_intact(project_id, run_id)
            view = self.store.run_view(project_id, run_id)
            certificate = (view["certificates"] or [{}])[0]
            if view["certificate_tag"] != 0x24 or certificate.get("reason") != "LOW_EFF_MUTATION_SCORE":
                raise ServiceError(409, "that run did not end because its locked cases were too weak")
            survivors = {name: tuple(report["survivors"]) for name, report in view["mutation"].items()
                         if report.get("eff_ms") is not None and report["eff_ms"] < report["required"]}
            session = service.read_json(run_dir / "run.json")["session_id"]
            self.check_session(project_id, session)
            planner = self.planner(project_id)
            # Inputs the run's host refuted: the builder guarded against them, and no locked case may say what for.
            refuted = [json.loads(row["payload"]) for row in self.store.project(project_id).state_db().query(
                "SELECT payload FROM dual_witness_pool WHERE run_id=? ORDER BY digest", (run_id,))]
            built = BuildSpec.model_validate(service.read_json(run_dir / "design.json"))
            if card_blueprint_digest(built) != card_blueprint_digest(planner.dispatched_design(session)):
                raise ServiceError(409, "a later card has replaced the one this run was built from")
            self.broker.publish(project_id, session, "plan_initiated", {
                "text": f"Planner is adding locked cases for {', '.join(sorted(survivors))}. "
                        "Nothing is being built."})
            try:
                separating = {name: view["mutation"][name].get("separating_inputs", []) for name in survivors}
                card = planner.enrich(session, run_id, view["blueprint_digest_0x07"], survivors, refuted=refuted,
                                      separating=separating)
            except Exception as exc:
                self.broker.publish(project_id, session, "plan_failed", {"text": f"Enrichment stopped: {exc}"[:600]})
                self._say(project_id, "error", session, {"text": str(exc)[:900]})
                raise
            added = sum(preview.get("added", 0) for preview in card.oracle_preview.values())
            result = self.view(project_id, card)
            if card.card_state == "READY_FOR_APPROVAL":
                before = {u.name: u for u in built.units}
                changed = [u.name for u in planner.design(session).units if u != before[u.name]]
                contract = (f"I also changed the contract of {', '.join(changed)}, to settle an input the run refuted. "
                            "Read that change and the new cases, then approve to verify against them.") if changed \
                    else "The contract is unchanged. Check the new cases, then approve to verify against them."
                reply = f"I added {added} locked case(s) and the pack passed the audit again. {contract}"
            else:
                findings = "; ".join(card.autospec_audit.get("findings", [])[:4])
                reply = f"The enriched pack did not pass the audit, so it cannot be approved. {findings}"[:900]
            self._say(project_id, "planner", session, {"text": reply, "chips": []})
            self.broker.publish(project_id, session, "card_ready", {
                "text": f"Oracle enrichment card: {card.card_state}, {added} case(s) added", "state": card.card_state})
            return result
        finally:
            lock.release()

    # ---- exploratory architecture note ------------------------------------------------------------------

    def refresh_spec(self, project_id: str, run_id: str) -> dict[str, Any]:
        """Rewrite the unsealed ARCHITECTURE_SPEC.md with one metered call on the fast model."""
        run_dir = self.store.run_dir(project_id, run_id)
        self.store.require_intact(project_id, run_id)
        design = service.read_json(run_dir / "design.json")
        record = service.read_json(run_dir / "run.json")
        workspace = run_dir / "workspace"
        code = "".join(f"\n## {p.relative_to(workspace).as_posix()}\n{p.read_text(errors='replace')[:2500]}\n"
                       for p in sorted(workspace.rglob("*")) if p.is_file()) if workspace.is_dir() else ""
        user = (f"DESIGN\n{json.dumps({k: design[k] for k in ('title', 'summary', 'units', 'types')})[:9000]}\n"
                f"CODE\n{code[:12000]}")
        provider = self.provider(project_id, record["session_id"])
        reply = provider.call_json("planner_note", SPEC_PROTOCOL, user, label="plan:spec")
        if not reply or not str(reply.get("markdown", "")).strip():
            raise PreflightError("the model returned no note; the file was left unchanged")
        banner = "> Unsealed and exploratory. Written by a model after the build; it certifies nothing.\n\n"
        (run_dir / "ARCHITECTURE_SPEC.md").write_text(banner + str(reply["markdown"]).strip() + "\n",
                                                      encoding="utf-8")
        return self.store.document(project_id, run_id, "spec")
