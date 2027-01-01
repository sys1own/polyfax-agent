"""The web face of the per-project Context Vault: GitHub repo maps and attached projects, narrated on SSE."""

from __future__ import annotations

import threading
from typing import Any

from polyfax_agent.planner import github_source, workspace_context
from polyfax_agent.planner.context_vault import require_bundler
from polyfax_agent.schemas.errors import IntegrityError, PolyfaxError, VaultError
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

    def _annotated_attached(self, project_id: str) -> list[dict[str, Any]]:
        vault = self.plans.vault(project_id)
        entries: list[dict[str, Any]] = []
        for item in vault.attached_projects():
            if item.get("tampered") or item.get("unsealed"):
                entries.append({
                    **item,
                    "source_unavailable": True,
                    "source_tampered": bool(item.get("tampered")),
                    "source_status_reason": "vault_entry_tampered" if item.get("tampered") else "vault_entry_unsealed",
                    "effective_active": False,
                })
                continue
            ok, reason = self.store.verify_attached_source(
                item["source_project_id"],
                item["source_run_id"],
                item.get("source_certificate_digest_0x0c", ""),
            )
            tampered = reason in ("source_tampered", "source_stale_core", "source_digest_mismatch")
            entries.append({
                **item,
                "source_unavailable": not ok,
                "source_tampered": tampered,
                "source_status_reason": reason,
                "effective_active": bool(item.get("active_in_planner")) and ok,
            })
        return entries

    def listing(self, project_id: str) -> dict[str, Any]:
        base = self.plans.vault(project_id).summary()
        attached = self._annotated_attached(project_id)
        attached_ids = {item["source_project_id"] for item in attached}
        active_attached = [item for item in attached if item.get("effective_active")]
        attached_tokens = sum(int(item.get("token_estimate", 0)) for item in attached if not item.get("tampered"))
        attached_active_tokens = sum(int(item.get("token_estimate", 0)) for item in active_attached)
        repo_active_tokens = int(base.get("active_tokens", 0))
        return {
            **base,
            "project_id": project_id,
            "repos": base["items"],
            "attached_projects": attached,
            "attachable_projects": self.store.attachable_projects(project_id, attached_ids=attached_ids),
            "attached_count": len(attached),
            "attached_active_count": len(active_attached),
            "attached_tokens": attached_tokens,
            "attached_active_tokens": attached_active_tokens,
            "repo_active_tokens": repo_active_tokens,
            "total_active_tokens": repo_active_tokens + attached_active_tokens,
            "vault_token_budget": workspace_context.VAULT_POOL_TOKENS,
        }

    def project_vault(self, project_id: str) -> dict[str, Any]:
        """Full per-project Context Vault view: repos, files, local repo, attached projects, and attachable picker."""
        ctx = self.plans.context_view(project_id)
        vault_summary = self.listing(project_id)
        return {
            **vault_summary,
            "files": ctx["files"],
            "files_tokens_used": ctx["tokens_used"],
            "files_token_budget": ctx["token_budget"],
            "local_repo": {"path": ctx["repo"], "report": ctx["repo_report"]},
        }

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
        return {"project_id": project_id, "item": item, "scaling": scaling, "vault": self.listing(project_id)}

    def read(self, project_id: str, vault_id: str) -> dict[str, Any]:
        return self.plans.vault(project_id).get(vault_id)

    def set_active(self, project_id: str, vault_id: str, active: bool) -> dict[str, Any]:
        vault = self.plans.vault(project_id)
        item = vault.set_active(vault_id, active)
        self._say(project_id, "vault_toggled",
                  f"{item['owner_repo']} {'is in the planner' if active else 'is muted'}", vault_id=vault_id)
        return {"item": item, "vault": self.listing(project_id)}

    def remove(self, project_id: str, vault_id: str) -> dict[str, Any]:
        vault = self.plans.vault(project_id)
        name = next((m["owner_repo"] for m in vault.items() if m["vault_id"] == vault_id), "")
        vault.remove(vault_id)
        self._say(project_id, "vault_removed", f"Removed {name}", vault_id=vault_id)
        return {"removed": vault_id, "vault": self.listing(project_id)}

    # ---- attached projects ------------------------------------------------------------------------------

    def attach_project(self, project_id: str, source_project_id: str, *,
                       run_id: str | None = None) -> dict[str, Any]:
        self.store.path(project_id)
        if project_id == source_project_id:
            raise VaultError(400, "SELF_ATTACH_REFUSED", "cannot attach a project to itself")
        snap = self.store.certified_project_snapshot(source_project_id, run_id)
        summary_text = workspace_context.format_attached_project_summary(
            project_id=snap["project_id"],
            name=snap["name"],
            run_id=snap["run_id"],
            verdict=snap["verdict"],
            tcb_tier=snap["tcb_tier"],
            design=snap["design"],
        )
        item = self.plans.vault(project_id).attach_project_summary(
            source_project_id=snap["project_id"],
            source_name=snap["name"],
            source_run_id=snap["run_id"],
            source_verdict=snap["verdict"],
            source_tcb_tier=snap["tcb_tier"],
            source_languages=snap["languages"],
            source_unit_count=snap["unit_count"],
            source_certificate_digest_0x0c=snap["certificate_digest_0x0c"],
            summary_text=summary_text,
        )
        self._say(
            project_id,
            "vault_project_attached",
            f"Attached project {item['source_name']} ({item['source_project_id']}, {item['token_estimate']} tok)",
            source_project_id=source_project_id,
        )
        return {"project_id": project_id, "item": item, "vault": self.listing(project_id)}

    def toggle_attached_project(self, project_id: str, source_project_id: str, active: bool) -> dict[str, Any]:
        self.store.path(project_id)
        item = self.plans.vault(project_id).set_attached_project_active(source_project_id, active)
        self._say(
            project_id,
            "vault_toggled",
            f"Project {item['source_name']} {'is in the planner' if active else 'is muted'}",
            source_project_id=source_project_id,
        )
        return {"item": item, "vault": self.listing(project_id)}

    def preview_attached_project(self, project_id: str, source_project_id: str) -> dict[str, Any]:
        self.store.path(project_id)
        full = self.plans.vault(project_id).get_attached_project(source_project_id)
        ok, reason = self.store.verify_attached_source(
            full["source_project_id"],
            full["source_run_id"],
            full.get("source_certificate_digest_0x0c", ""),
        )
        return {
            **full,
            "source_unavailable": not ok,
            "source_tampered": reason in ("source_tampered", "source_stale_core", "source_digest_mismatch"),
            "source_status_reason": reason,
        }

    def detach_project(self, project_id: str, source_project_id: str) -> dict[str, Any]:
        self.store.path(project_id)
        vault = self.plans.vault(project_id)
        name = next(
            (m.get("source_name") or source_project_id for m in vault.attached_projects()
             if m["source_project_id"] == source_project_id),
            source_project_id,
        )
        vault.detach_project(source_project_id)
        self._say(project_id, "vault_removed", f"Detached project {name}", source_project_id=source_project_id)
        return {"removed": source_project_id, "vault": self.listing(project_id)}

    def try_attach_parent(self, project_id: str, parent_id: str | None) -> dict[str, Any] | None:
        """When Iterate creates a child project from a certified parent, attach the parent explicitly to its vault."""
        if not parent_id or parent_id == project_id:
            return None
        try:
            return self.attach_project(project_id, parent_id)
        except (PolyfaxError, OSError, ValueError):
            return None
