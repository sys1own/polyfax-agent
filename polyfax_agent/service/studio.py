"""The one object the web layer talks to. It composes the services and overlays live run state."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from polyfax_agent.control import credentials, service
from polyfax_agent.control.deepseek_provider import ROLE_MODEL, Transport
from polyfax_agent.governance.budget import Pricing
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.service.plan_jobs import PlanJobs
from polyfax_agent.service.plan_service import PlanService
from polyfax_agent.service.project_service import GATES, ProjectStore
from polyfax_agent.service.run_manager import RunManager
from polyfax_agent.service.sse_v2 import EventBroker
from polyfax_agent.service.terminal_service import TerminalManager
from polyfax_agent.service.vault_service import VaultService

# What a missing entry of `ready` means. Only the context tools have a built-in fallback.
OPTIONAL_TOOLS = {
    "context_bundler": "context-bundler: optional - built-in repository scan active; run polyfax setup-tools to "
                       "enable the code graph and the GitHub Context Vault",
    "context_builder": "context-builder: optional - built-in fallback active; run polyfax setup-tools to enable the "
                       "code graph",
}
REQUIRED_TOOLS = {
    "rust": "rust: required for Rust builds - run polyfax setup-tools for the install command",
    "python": "python: required - install python3",
    "z3": "z3: required - reinstall with pip install -e .",
    "git": "git: required for the GitHub Context Vault and patch export - run polyfax setup-tools",
}
DEFAULT_RUN_USD = 0.50
MAX_RUN_USD = 2.00


class Studio:
    def __init__(self, projects_dir: Path | str, *, provider: str = "deepseek", pricing: str | Path | None = None,
                 transport: Transport | None = None, planner_model: str | None = None,
                 cases_model: str | None = None, planner_daily_cap_usd: float | None = None):
        if provider != "deepseek":
            raise ValueError("the only provider is deepseek")
        self.provider_name = provider
        self.pricing = Pricing.load(pricing)
        self.transport = transport
        self.max_run_usd = float(os.environ.get("POLYFAX_WEB_MAX_RUN_USD") or MAX_RUN_USD)
        self.store = ProjectStore(projects_dir)
        self.broker = EventBroker(self.store.root / ".events.sqlite")
        self.keys = credentials.KeyRing()
        self.plans = PlanService(self.store, self.broker, pricing=self.pricing, transport=transport, keys=self.keys,
                                 model=planner_model, cases_model=cases_model, daily_cap_usd=planner_daily_cap_usd)
        self.jobs = PlanJobs()
        self.runs = RunManager(self.store, self.broker, self.plans, pricing=self.pricing, transport=transport,
                               max_run_usd=self.max_run_usd)
        self.store.is_active = self.runs.is_active
        self.vault = VaultService(self.store, self.broker, self.plans)
        self.terminals = TerminalManager(self.store.root)

    def capabilities(self) -> dict[str, Any]:
        found = service.capabilities()
        toolchain = found["toolchain"]
        ready = {
            "rust": found["languages"]["rust"]["available"],
            "python": found["languages"]["python"]["available"],
            "z3": "z3" in toolchain["python_modules"],
            "git": "git" in toolchain["tools"],
            "context_bundler": "context-bundler" in toolchain["tools"],
            "context_builder": "context-builder" in toolchain["tools"],
        }
        notes = [{"name": name.replace("_", "-"), "required": name in REQUIRED_TOOLS,
                  "message": REQUIRED_TOOLS.get(name) or OPTIONAL_TOOLS[name]}
                 for name, ok in ready.items() if not ok]
        key = self.keys.status()
        return {**found, "ready": ready, "toolchain_notes": notes, "provider": {
            "name": self.provider_name, "ready": key["configured"] or self.transport is not None},
            "deepseek_configured": key["configured"], "api_key_configured": key["configured"],
            "key_source": key["source"],
            "max_run_usd": self.max_run_usd, "default_run_usd": min(DEFAULT_RUN_USD, self.max_run_usd),
            "planner_daily_usd": self.plans.daily_cap_usd, "planner_model": self.plans.model,
            "cases_model": self.plans.cases_model,
            "builder_model": ROLE_MODEL["role3_compiler"], "gates": list(GATES), "projects_dir": str(self.store.root)}

    def set_api_key(self, api_key: str) -> dict[str, Any]:
        """Keep a key in this process's memory for as long as the server runs. It is never stored or returned."""
        key = credentials.usable(api_key)
        if not key:
            raise ServiceError(400, "that is not an API key: it needs printable characters, no spaces, and at most "
                                    f"{credentials.MAX_KEY_CHARS} of them")
        self.keys.session = key
        return self.keys.status()

    def clear_api_key(self) -> dict[str, Any]:
        """Forget the session key. A key from the shell or a .env file applies again."""
        self.keys.session = ""
        return self.keys.status()

    def _overlay(self, card: dict[str, Any]) -> dict[str, Any]:
        active = self.runs.active_run(card["project_id"])
        if active:
            return {**card, "group": "RUNNING", "active_run": active}
        return {**card, "active_run": None}

    def projects(self) -> list[dict[str, Any]]:
        return [self._overlay(card) for card in self.store.listing()]

    def enrich_oracles(self, project_id: str, run_id: str | None = None) -> dict[str, Any]:
        summary = self.store.card(project_id)
        if self.runs.active_run(project_id):
            raise ServiceError(409, "a build is running in this project")
        run_id = run_id or summary.get("latest_run")
        if not run_id:
            raise ServiceError(409, "this project has no run whose locked cases could be enriched")
        return self.plans.enrich_oracles(project_id, run_id)

    def run(self, project_id: str, run_id: str) -> dict[str, Any]:
        view = self.store.run_view(project_id, run_id)
        active = self.runs.active_run(project_id) == run_id
        if active:
            view.update(group="RUNNING", verdict="RUNNING", exit_code=None, resumable=False, resume_blocked=None,
                        sealed=False)
        elif view["exit_code"] is None:
            view.update(group="INTERRUPTED", verdict="INTERRUPTED", resumable=True)
        view["active"] = active
        if active:
            view["started_at"] = self.runs.active_started_at(run_id)
        view["last_event_id"] = self.broker.latest(project_id)
        return view

    def create_project(self, name: str = "", parent_id: str | None = None, *,
                       provisional_name: bool | None = None) -> dict[str, Any]:
        meta = self.store.create(name, parent_id, provisional_name=provisional_name)
        if parent_id:
            self.vault.try_attach_parent(meta["project_id"], parent_id)
        return meta

    def context_view(self, project_id: str) -> dict[str, Any]:
        context = self.plans.context_view(project_id)
        context["vault"] = self.vault.listing(project_id)
        return context

    def project(self, project_id: str) -> dict[str, Any]:
        """Everything a reload needs: the card list entry, chat, current card, latest run and spend."""
        summary = self._overlay(self.store.card(project_id))
        session = summary.get("session_id")
        card = self.plans.card(project_id, session) if session else None
        run_id = summary.get("latest_run")
        budget = self.plans.planner_budget_snapshot(project_id)
        return {"project": summary, "workspace_dir": str(self.store.path(project_id)),
                "chat": self.plans.transcript(project_id), "card": card,
                "run": self.run(project_id, run_id) if run_id else None,
                "runs": self.store.revisions(project_id),
                "context": self.context_view(project_id),
                # Read last: a page that has shown fewer rows than this has missed some.
                "last_event_id": self.broker.latest(project_id),
                "planner_spent_today": budget["planner_spent_usd"],
                **budget}

    def trash(self, project_id: str) -> None:
        if self.runs.active_run(project_id):
            raise ServiceError(409, "stop the running build before moving the project to the trash")
        self.store.trash(project_id)

    def close(self) -> None:
        self.plans.closing.set()
        self.jobs.join(5.0)
        for card in self.store.listing():
            active = self.runs.active_run(card["project_id"])
            if active:
                self.runs.halt(card["project_id"], active, "pause")
        self.terminals.close_all()
