"""The closed contracts of an extension build (mirrored by crates/polyfax-ir/src/extension.rs): what the planner may
ask to change in a certified design, and what the approver is shown of it."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from polyfax_agent.schemas.blueprint import Frozen, SynthesisLane, TargetLang, UnitChange
from polyfax_agent.schemas.design import AssumptionDesign, LinearConstraint, UnitDesign, WireContract


class ExtensionDelta(Frozen):
    """Only what changes. A unit or type it does not name stays exactly as the parent certified it."""

    schema_version: Literal["polyfax.extension_delta.v1"] = "polyfax.extension_delta.v1"
    title: str = ""
    summary: str = ""
    add_types: dict[str, dict[str, str]] = Field(default_factory=dict)
    modify_types: dict[str, dict[str, str]] = Field(default_factory=dict)
    add_units: tuple[UnitDesign, ...] = ()
    modify_units: tuple[UnitDesign, ...] = ()  # the whole unit as it is to be
    remove_units: tuple[str, ...] = ()
    add_wire_contracts: tuple[WireContract, ...] = ()
    add_constraints: tuple[LinearConstraint, ...] = ()
    assumptions: tuple[AssumptionDesign, ...] = ()
    open_questions: tuple[str, ...] = ()


class AddedUnit(Frozen):
    name: str
    language: TargetLang
    lane: SynthesisLane
    callees: tuple[str, ...] = ()


class ExtensionSummary(Frozen):
    """The Extension Contract on the Action Card."""

    schema_version: Literal["polyfax.extension_summary.v1"] = "polyfax.extension_summary.v1"
    parent_run_id: str
    parent_certificate_digest_0x0c: str
    revision_number: int
    pinned: tuple[str, ...] = ()  # source and evidence reused, no model call
    rechecked: tuple[str, ...] = ()  # source reused, verified again
    modified: tuple[UnitChange, ...] = ()
    added: tuple[AddedUnit, ...] = ()
    removed: tuple[str, ...] = ()
    new_types: tuple[str, ...] = ()
    changed_types: tuple[str, ...] = ()
    new_contracts: tuple[str, ...] = ()
