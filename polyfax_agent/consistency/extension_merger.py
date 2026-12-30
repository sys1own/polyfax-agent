"""The deterministic half of an extension build: apply a delta to a certified design and work out, from the two designs
alone, what has to be written again, what only has to be verified again, and what is reused as it stands.

No model is involved and nothing is read from disk: whoever holds the parent run audits it and hands it in as a
`ParentBuild`. Because the classification compares two designs, a later edit of the card (an answer, a corrected case,
an escalation) is classified the same way the first delta was.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.emitters.model import drop_nulls, parse_signature, violations
from polyfax_agent.schemas.blueprint import ExtensionLineage, UnitChange
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.schemas.extension import AddedUnit, ExtensionDelta, ExtensionSummary
from polyfax_agent.schemas.repeats import RepeatError, expand_text
from polyfax_agent.verify_core import predicates

# A change to one of these is a change a caller can see, so its callers are written again.
_INTERFACE_CHANGES = frozenset({"SIGNATURE_CHANGED", "TYPE_CHANGED", "NEW_ERROR_CODE"})


class ExtensionRefused(PreflightError):
    """The delta cannot be applied to the certified design. Refused at stage 1, before anything is spent."""


@dataclass(frozen=True)
class ParentBuild:
    """What an audited, certified run hands to the build that extends it."""

    run_id: str
    design: BuildSpec
    certificate_digest: str
    wave_root: str
    manifest_digest: str
    revision: int
    source_digests: Mapping[str, str]  # unit name -> digest (0x03) of its certified source file


@dataclass(frozen=True)
class Cone:
    """Every unit of the new design, in design order, sorted by what has to happen to it."""

    added: tuple[str, ...]
    removed: tuple[str, ...]
    modified: Mapping[str, tuple[str, ...]]  # name -> reasons, AFFECTED_DOWNSTREAM included
    recheck: tuple[str, ...]  # source kept, but something under it or a locked case of it changed
    untouched: tuple[str, ...]

    @property
    def dirty(self) -> frozenset[str]:
        """The units that are written again."""
        return frozenset((*self.added, *self.modified))

    @property
    def pinned(self) -> tuple[str, ...]:
        """The units whose certified source is used as it stands."""
        return (*self.untouched, *self.recheck)


@dataclass(frozen=True)
class MergedExtension:
    design: BuildSpec
    cone: Cone
    lineage: ExtensionLineage
    retired_cases: tuple[str, ...]  # parent cases of changed units that the new contract no longer admits


def _refuse(code: str, message: str) -> None:
    raise ExtensionRefused(f"{code}: {message}")


def merge_design(parent: BuildSpec, delta: ExtensionDelta) -> BuildSpec:
    """The unified design: the parent's, with exactly the delta applied. A unit the delta does not name is the same
    object as in the parent, with its locked cases."""
    if parent.mode != "GREENFIELD":
        _refuse("EXTENSION_UNSUPPORTED", "only a build made from scratch can be extended, not a repository patch")
    old = {u.name: u for u in parent.units}
    added = {u.name: u for u in delta.add_units}
    changed = {u.name: u for u in delta.modify_units}
    removed = set(delta.remove_units)
    if len(added) != len(delta.add_units) or len(changed) != len(delta.modify_units):
        _refuse("DUPLICATE_UNIT", "the delta names one unit twice")
    for name in sorted(set(added) & set(old)):
        _refuse("DUPLICATE_UNIT", f"add_units names {name}, which already exists: change it with modify_units")
    for name in sorted((set(changed) | removed) - set(old)):
        _refuse("DANGLING_SYMBOL_REF", f"{name} is not a unit of the certified design")
    for name in sorted(removed & set(changed)):
        _refuse("DUPLICATE_UNIT", f"{name} is both modified and removed")
    for name, fields in sorted(delta.add_types.items()):
        if name in parent.types and parent.types[name] != fields:
            _refuse("DUPLICATE_UNIT", f"add_types redeclares {name}: change it with modify_types")
    for name in sorted(set(delta.modify_types) - set(parent.types)):
        _refuse("DANGLING_SYMBOL_REF", f"modify_types names {name}, which is not a type of the certified design")
    units = [changed.get(u.name, u) for u in parent.units if u.name not in removed] + list(delta.add_units)
    for unit in units:
        for callee in unit.callees:
            if callee in removed:
                _refuse("DANGLING_SYMBOL_REF", f"{unit.name} still calls {callee}, which the delta removes")
    if not units:
        _refuse("DANGLING_SYMBOL_REF", "the delta removes every unit")

    def merged(before: tuple[Any, ...], more: tuple[Any, ...], key) -> tuple[Any, ...]:
        replaced = {key(item): item for item in more}
        kept = [replaced.pop(key(item), item) for item in before]
        return (*kept, *replaced.values())

    return BuildSpec(
        title=parent.title, mode=parent.mode, summary=delta.summary or parent.summary,
        types={**parent.types, **delta.modify_types, **delta.add_types},
        units=tuple(units),
        cases=tuple(c for c in parent.cases if c.unit not in removed),
        test_files=parent.test_files,
        wire_contracts=merged(parent.wire_contracts, delta.add_wire_contracts, lambda w: w.contract_id),
        constraints=merged(parent.constraints, delta.add_constraints, lambda c: c.id),
        dependencies=parent.dependencies,
        assumptions=merged(parent.assumptions, delta.assumptions, lambda a: (a.category, a.statement)),
        open_questions=delta.open_questions)


def type_closure(types: Mapping[str, Mapping[str, str]], roots: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """Every type the roots reach through their fields, by name."""
    found: dict[str, dict[str, str]] = {}
    pending = [name for name in roots if name in types]
    while pending:
        name = pending.pop()
        if name in found:
            continue
        found[name] = dict(types[name])
        for kind in types[name].values():
            if not kind.startswith("enum:"):  # an enum's values are not type names
                pending += [word for word in re.findall(r"[A-Za-z_]\w*", kind) if word in types]
    return found


def _interface(design: BuildSpec, unit: UnitDesign) -> tuple[str, str, str, frozenset[str], dict]:
    _, given, returned, errors = parse_signature(unit.signature)
    return unit.language, given, returned, frozenset(errors), type_closure(design.types, (given, returned))


def _reasons(parent: BuildSpec, target: BuildSpec, before: UnitDesign, after: UnitDesign) -> tuple[str, ...]:
    language, given, returned, errors, types = _interface(parent, before)
    new_language, new_given, new_returned, new_errors, new_types = _interface(target, after)
    reasons = []
    if (language, given, returned) != (new_language, new_given, new_returned) or errors - new_errors:
        reasons.append("SIGNATURE_CHANGED")
    if new_errors - errors:
        reasons.append("NEW_ERROR_CODE")
    if set(after.callees) - set(before.callees):
        reasons.append("CALLEE_ADDED")
    if types != new_types:
        reasons.append("TYPE_CHANGED")
    # Whatever else differs in the unit's own contract.
    same = {"signature": before.signature, "language": before.language, "callees": before.callees}
    if before != after.model_copy(update=same) or set(before.callees) - set(after.callees):
        reasons.append("SPEC_REFINED")
    return tuple(reasons)


def _case_set(design: BuildSpec, name: str) -> set[tuple[str, str, str, str]]:
    return {(c.case_id, c.kind, c.input_jcs, c.expect_jcs) for c in design.cases if c.unit == name}


def classify(parent: BuildSpec, target: BuildSpec) -> Cone:
    """The dirty cone of the change from `parent` to `target`."""
    old = {u.name: u for u in parent.units}
    new = {u.name: u for u in target.units}
    added = tuple(n for n in new if n not in old)
    modified = {n: r for n in new if n in old and (r := _reasons(parent, target, old[n], new[n]))}
    visible = {n for n, reasons in modified.items() if set(reasons) & _INTERFACE_CHANGES}
    for name, unit in new.items():
        if name in old and name not in modified and set(unit.callees) & visible:
            modified[name] = ("AFFECTED_DOWNSTREAM",)
    modified = {n: modified[n] for n in new if n in modified}
    reached = {*added, *modified}
    recheck: set[str] = set()
    grew = True
    while grew:  # a caller of a caller of a changed unit behaves differently too
        grew = False
        for name, unit in new.items():
            if name not in reached and set(unit.callees) & reached:
                reached.add(name)
                recheck.add(name)
                grew = True
    recheck |= {n for n in new if n in old and n not in modified and _case_set(parent, n) != _case_set(target, n)}
    return Cone(added, tuple(n for n in old if n not in new), modified,
                tuple(n for n in new if n in recheck),
                tuple(n for n in new if n in old and n not in modified and n not in recheck))


def contract_changed(cone: Cone) -> frozenset[str]:
    """Units whose own contract is new or different: theirs are the cases to write and to read a second time. A unit
    that is only downstream of a change keeps its contract and its cases."""
    return frozenset((*cone.added, *(n for n, r in cone.modified.items() if r != ("AFFECTED_DOWNSTREAM",))))


def settled_units(parent: BuildSpec, design: BuildSpec, cone: Cone) -> frozenset[str]:
    """Units whose contract and locked cases are the certified ones: the coverage rubric already passed them."""
    changed = contract_changed(cone)
    old = {u.name for u in parent.units}
    return frozenset(u.name for u in design.units
                     if u.name in old and u.name not in changed
                     and _case_set(parent, u.name) == _case_set(design, u.name))


def _admits(workspace, unit: UnitDesign, case: OracleCase) -> bool:
    """Whether a case written for the old contract is still well formed under the new one."""
    built = workspace.units[unit.name]
    try:
        given, expect = expand_text(case.input_jcs), expand_text(case.expect_jcs)
    except (RepeatError, ValueError):
        return False
    if violations(given, workspace.schema(built.in_type)):
        return False
    if set(expect) == {"err"}:
        return expect["err"] in built.errors
    if set(expect) != {"ok"}:
        return False
    answer = expect["ok"]
    if violations(drop_nulls(answer), workspace.schema(built.out_type)):
        return False
    try:
        return all(predicates.evaluate(text, given, answer) for text in unit.postconditions)
    except (PreflightError, KeyError, TypeError, ValueError):
        return False


def retire_stale_cases(design: BuildSpec, changed: frozenset[str]) -> tuple[BuildSpec, tuple[str, ...]]:
    """`design` without the cases of the `changed` units that their new contract cannot take. A design that does not
    assemble is returned as it is, for the audit to report."""
    try:
        workspace = workspace_from_design(design)
    except (PreflightError, ValueError, KeyError, TypeError):
        return design, ()
    units = {u.name: u for u in design.units}
    gone = {c.case_id for c in design.cases
            if c.unit in changed and c.unit in units and not _admits(workspace, units[c.unit], c)}
    if not gone:
        return design, ()
    return (design.model_copy(update={"cases": tuple(c for c in design.cases if c.case_id not in gone)}),
            tuple(sorted(gone)))


def lineage_for(parent: ParentBuild, design: BuildSpec, cone: Cone | None = None) -> ExtensionLineage:
    cone = cone or classify(parent.design, design)
    missing = [n for n in cone.pinned if n not in parent.source_digests]
    if missing:
        _refuse("PARENT_SOURCE_MISSING", f"the parent run holds no certified source for {', '.join(missing)}")
    return ExtensionLineage(
        parent_run_id=parent.run_id, parent_certificate_digest_0x0c=parent.certificate_digest,
        parent_wave_root_0x0e=parent.wave_root, parent_manifest_digest_0x15=parent.manifest_digest,
        revision_number=parent.revision + 1,
        pinned_unit_uids={n: parent.source_digests[n] for n in sorted(cone.pinned)},
        modified_units=tuple(UnitChange(name=n, change_reasons=r) for n, r in cone.modified.items()),
        added_units=cone.added, removed_units=cone.removed, recheck_units=cone.recheck)


def apply_extension_delta(parent: ParentBuild, delta: ExtensionDelta) -> MergedExtension:
    design = merge_design(parent.design, delta)
    changed = frozenset(classify(parent.design, design).modified)
    design, retired = retire_stale_cases(design, changed)
    cone = classify(parent.design, design)
    return MergedExtension(design, cone, lineage_for(parent, design, cone), retired)


def summarize(parent: BuildSpec, design: BuildSpec, lineage: ExtensionLineage) -> ExtensionSummary:
    """The Extension Contract as the approver reads it."""
    lanes = {}
    try:
        lanes = {name: unit.lane for name, unit in workspace_from_design(design).units.items()}
    except (PreflightError, ValueError, KeyError, TypeError):
        pass
    units = {u.name: u for u in design.units}
    edges = {(u.name, c) for u in parent.units for c in u.callees}
    visible = {m.name for m in lineage.modified_units if set(m.change_reasons) & _INTERFACE_CHANGES}
    contracts = [f"{u.name} calls {c}" for u in design.units for c in u.callees
                 if (u.name, c) not in edges or c in visible]
    old_wires = {w.contract_id: w for w in parent.wire_contracts}
    contracts += [w.contract_id for w in design.wire_contracts if old_wires.get(w.contract_id) != w]
    return ExtensionSummary(
        parent_run_id=lineage.parent_run_id,
        parent_certificate_digest_0x0c=lineage.parent_certificate_digest_0x0c,
        revision_number=lineage.revision_number,
        pinned=tuple(sorted(set(lineage.pinned_unit_uids) - set(lineage.recheck_units))),
        rechecked=lineage.recheck_units, modified=lineage.modified_units,
        added=tuple(AddedUnit(name=n, language=units[n].language, lane=lanes.get(n, "LLM_BLU_NARROW"),
                              callees=units[n].callees) for n in lineage.added_units),
        removed=lineage.removed_units,
        new_types=tuple(sorted(set(design.types) - set(parent.types))),
        changed_types=tuple(sorted(n for n in set(design.types) & set(parent.types)
                                   if design.types[n] != parent.types[n])),
        new_contracts=tuple(contracts))
