"""`polyfax.action_card.v1`: the only object a human approves before Plane 2 spends anything."""

from __future__ import annotations

from typing import Any, Literal

from polyfax_agent.schemas.blueprint import Extensible
from polyfax_agent.schemas.extension import ExtensionSummary

# "INTERACTIVE_FLASH_PLANNER" is the earlier name of "INTERACTIVE_PLANNER"; saved sessions still carry it.
EntryFlow = Literal["INTERACTIVE_PLANNER", "INTERACTIVE_FLASH_PLANNER", "DIRECT_TO_BUILDER", "ESCALATION_REVISION",
                    "ORACLE_ENRICHMENT"]
CardState = Literal[
    "DRAFTING", "NEEDS_CLARIFICATION", "READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL",
    "STALE_EDITED", "LOCKED_DISPATCHED", "INFEASIBLE", "REFUSED",
]


class ActionCard(Extensible):
    schema_version: Literal["polyfax.action_card.v1"] = "polyfax.action_card.v1"
    plan_session_id: str
    entry_flow: EntryFlow
    card_state: CardState
    blueprint_digest: str | None
    audit_receipt_digest: str | None
    assumptions_digest: str | None
    parent_blueprint_digest: str | None = None
    architecture_summary: dict[str, Any]
    oracle_preview: dict[str, Any]
    assumptions: tuple[dict[str, Any], ...]
    open_questions: tuple[str, ...]
    clarification_chips: tuple[str, ...]
    cost_projection: dict[str, Any]
    autospec_audit: dict[str, Any]
    checks: dict[str, Any] = {}  # flags the approver must resolve or accept, and notes
    extension: ExtensionSummary | None = None  # set when the card extends a certified build
