"""The web face of the Context Vault: one bundling job per project, narrated on the project's event stream."""

from __future__ import annotations

import threading
from typing import Any

from polyfax_agent.planner import github_source
from polyfax_agent.planner.context_vault import require_bundler
from polyfax_agent.schemas.errors import IntegrityError, VaultError
from polyfax_agent.service.plan_service import PlanService
from polyfax_agent.service.project_service import ProjectStore
from polyfax_agent.service.sse_v2 import EventBroker

_CHANNEL = "context"


class VaultService:
    def __init__(self, store: ProjectStore, broker: EventBroker, plans: PlanService):
        self.store, self.broker, self.plans = store, broker, plans
        self._busy: set[str] = set()
        self._guard = threading.Lock()

    def _say(self, project_id: str, kind: str, text: str, **data: Any) -> None:
        self.broker.publish(project_id, _CHANNEL, kind, {"text": f"CONTEXT VAULT \u00b7 {text}", **data})

    def listing(self, project_id: str) -> dict[str, Any]:
        return self.plans.vault(project_id).summary()

    def bundle(self, repo_url: str, *, branch: str | None = None, preset: str = "auto",
               project_id: str | None = None, session_id: str | None = None) -> dict[str, Any]:
        # Everything that can be refused without touching the network is refused before a project is made.
        source = github_source.parse_github_url(repo_url, branch)
        github_source.compute_scaled_bundle_budget(1, preset=preset)
        require_bundler()
        if session_id:
            if not project_id:
                raise VaultError(400, "MALFORMED_REQUEST", "a plan session needs its project id")
            self.plans.check_session(project_id, session_id)
        project_id = project_id or self.store.create()["project_id"]
        vault = self.plans.vault(project_id)
        with self._guard:
            if project_id in self._busy:
                raise VaultError(409, "VAULT_BUSY", "another repository is still being bundled for this project")
            self._busy.add(project_id)
        try:
            self._say(project_id, "vault_bundling", f"Bundling {source.owner_repo}\u2026", repo=source.owner_repo)
            try:
                item = vault.add_from_github(repo_url, branch, preset)
            except (VaultError, IntegrityError) as exc:
                self._say(project_id, "vault_failed", f"Could not bundle {source.owner_repo}: {exc}"[:400])
                raise
            self._say(project_id, "vault_bundled", (
                f"Bundled {item['owner_repo']} ({item['size_tier'].replace('_', ' ')} tier, budget "
                f"{item['scaled_budget_tokens']:,} tok \u2192 {item['actual_bundled_tokens']:,} tok compacted)"),
                vault_id=item["vault_id"])
        finally:
            with self._guard:
                self._busy.discard(project_id)
        scaling = {key: item[key] for key in (
            "size_tier", "preset", "source_file_count", "source_bytes", "module_count", "unit_count",
            "estimated_raw_tokens", "scaled_budget_tokens", "actual_bundled_tokens", "compression_ratio")}
        return {"project_id": project_id, "item": item, "scaling": scaling, "vault": vault.summary()}

    def read(self, project_id: str, vault_id: str) -> dict[str, Any]:
        return self.plans.vault(project_id).get(vault_id)

    def set_active(self, project_id: str, vault_id: str, active: bool) -> dict[str, Any]:
        vault = self.plans.vault(project_id)
        item = vault.set_active(vault_id, active)
        self._say(project_id, "vault_toggled",
                  f"{item['owner_repo']} {'is in the planner' if active else 'is muted'}", vault_id=vault_id)
        return {"item": item, "vault": vault.summary()}

    def remove(self, project_id: str, vault_id: str) -> dict[str, Any]:
        vault = self.plans.vault(project_id)
        name = next((m["owner_repo"] for m in vault.items() if m["vault_id"] == vault_id), "")
        vault.remove(vault_id)
        self._say(project_id, "vault_removed", f"Removed {name}", vault_id=vault_id)
        return {"removed": vault_id, "vault": vault.summary()}
