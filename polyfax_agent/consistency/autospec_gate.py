"""The deterministic five-stage Auto-Specification Audit Gate (tag 0x14). Zero model calls.

It reads only the structured design, never free prose. The one use of the request text is numeric fidelity
and the check that a certified contradiction rests on constants the user actually wrote.
"""

from __future__ import annotations

import ast
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from polyfax_agent.consistency.blueprint_builder import oracle_cases, unit_uid, workspace_from_design
from polyfax_agent.consistency.boundaries import coverage_needs
from polyfax_agent.consistency.predicate_types import judge
from polyfax_agent.consistency.predicate_types import problems as predicate_problems
from polyfax_agent.consistency.satisfiability import wire_overflow_witnesses
from polyfax_agent.contracts.cbir_bridge import lower_linear_constraints_to_smt2
from polyfax_agent.emitters import logic
from polyfax_agent.emitters.model import (
    MAX_SAFE,
    NAME_RE,
    RESERVED,
    TYPE_RE,
    WIRE_INT_MAX,
    WIRE_INT_MIN,
    Unit,
    Workspace,
    drop_nulls,
    parse_signature,
    parse_type,
    violations,
)
from polyfax_agent.sandbox import z3_worker
from polyfax_agent.schemas.control_contracts import AutoSpecAuditReceipt
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.schemas.repeats import RepeatError, expand_text
from polyfax_agent.storage.sealing import Tag, canonical_jcs, seal_jcs
from polyfax_agent.verify_core import formal, predicates, schema_prover

BLUS_PER_MODULE = 3
COVERAGE_GAP = "BOUNDARY_GAP"
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.]*\d)(?![A-Za-z_])")
_OVERFLOW_CODE = re.compile(r"(OVERFLOW|UNDERFLOW|RANGE|BOUNDS?|LIMIT|TOO_LARGE|SAFE_INT|INT_MAX|OUT_OF_RANGE)")
_OVERFLOW_SPEC = re.compile(
    r"(?i)\b(overflow|underflow|out[- ]of[- ]range|wire[- ]range|safe[- ]int|9007199254740991|2\^53|"
    r"exceeds?\s+(?:the\s+)?(?:wire|safe|max|integer|range|limit|bound))")


# A request that says its units build on one another. Kahn waves come only from "callees" edges.
_STAGED = re.compile(r"(?i)\beach\s+stage\s+depends\s+on\b|\bmulti[- ]?wave\b|\b(?:two|three|four|five|[2-9])[- ]wave\b"
                     r"|\bdependency[- ]chain\b")
_WAVES_NAMED = re.compile(r"(?i)\b(two|three|four|five|[2-9])[- ]wave\b")
_COUNTS = {"two": 2, "three": 3, "four": 4, "five": 5}
# How a spec says one unit calls another, and what may stand between the verb and the name.
_CALLING = (r"(?i:call(?:s|ing)?(?:\s+to)?|invok(?:e|es|ing)|run(?:s|ning)?|appl(?:y|ies|ying)|delegat(?:e|es|ing)\s+to"
            r"|pass(?:es|ing)?\s+(?:it|them|the\s+\w+)\s+to)")
_NOT_NEGATED = r"(?<![Nn]ot )(?<![Nn]ever )(?<!n't )"
_ARTICLES = r"(?:(?i:the|unit|function|stage|upstream|previous)\s+){0,3}"


@dataclass(frozen=True)
class Finding:
    stage: int
    code: str
    message: str
    details: dict[str, Any] | None = field(default=None, compare=False)  # what a coverage gap needs to be closed


@dataclass(frozen=True)
class Contradiction:
    backend: str
    clause_ids: tuple[str, ...]
    derivation_jcs: str


@dataclass
class AuditOutcome:
    findings: list[Finding] = field(default_factory=list)
    contradictions: list[Contradiction] = field(default_factory=list)
    receipt: AutoSpecAuditReceipt | None = None

    @property
    def infeasible(self) -> bool:
        return bool(self.contradictions)

    @property
    def passed(self) -> bool:
        return not self.findings and not self.contradictions

    def fail(self, stage: int, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.findings.append(Finding(stage, code, message, details))


def request_numbers(text: str) -> set[str]:
    """Explicit quantities in the user's words (two or more digits, or decimals)."""
    return {n for n in _NUMBER.findall(text) if len(n) >= 2}


def numbers_in(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", text.replace("_", " ")))


def find_cycle(edges: dict[str, tuple[str, ...]]) -> list[str]:
    """Tarjan: the first strongly connected component with a cycle, or []."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    cyclic: list[str] = []

    def visit(node: str) -> None:
        index[node] = low[node] = len(index)
        stack.append(node)
        for child in edges.get(node, ()):
            if child not in index:
                visit(child)
                low[node] = min(low[node], low[child])
            elif child in stack:
                low[node] = min(low[node], index[child])
        if low[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                component.append(member)
                if member == node:
                    break
            if (len(component) > 1 or node in edges.get(node, ())) and not cyclic:
                cyclic.extend(sorted(component))

    for name in sorted(edges):
        if name not in index:
            visit(name)
    return cyclic


def states_call(spec: str, callee: str) -> bool:
    """Whether a unit's spec says it calls `callee`: `name(`, or a calling verb and then the name."""
    name = re.escape(callee)
    return bool(re.search(
        rf"(?<![\w.]){name}\(|{_NOT_NEGATED}\b{_CALLING}\s+{_ARTICLES}[`'\"]?{name}\b"
        rf"|\b{name}[`'\"]?\s+(?:is\s+)?(?i:called|invoked)\b", spec))


def uncalled(design: BuildSpec) -> list[tuple[str, str]]:
    """The "callees" entries the unit's spec never calls. An emitter's calls are generated, so they are all real."""
    return [(u.name, callee) for u in design.units if not u.emitter_kind
            for callee in u.callees if not states_call(u.spec, callee)]


def wave_count(design: BuildSpec, *, called_only: bool = False) -> int:
    """How many Kahn waves the "callees" edges make: 1 when no unit calls another, 0 with no units or a cycle.
    `called_only` counts only the entries a spec calls."""
    unmade = set(uncalled(design)) if called_only else set()
    edges = {u.name: [c for c in u.callees if (u.name, c) not in unmade] for u in design.units}
    if find_cycle(edges):
        return 0
    depth: dict[str, int] = {}

    def of(name: str) -> int:
        if name not in depth:
            depth[name] = 1 + max((of(callee) for callee in edges[name] if callee in edges), default=0)
        return depth[name]

    return max(map(of, edges), default=0)


def asks_for_stages(request: str) -> bool:
    """Whether the request says its units build on one another."""
    return bool(_STAGED.search(request))


def _staged(design: BuildSpec, request: str) -> bool:
    return design.mode == "GREENFIELD" and len(design.units) >= 2 and asks_for_stages(request)


def _listed(edges: list[tuple[str, str]]) -> str:
    return ", ".join(f"{unit} -> {callee}" for unit, callee in edges[:8])


def _named_waves(request: str) -> int:
    """How many waves the request names ("five-wave"), or 2 where it only asks for dependent stages."""
    return max((_COUNTS.get(n.lower()) or int(n) for n in _WAVES_NAMED.findall(request)), default=2)


def topology_mismatch(design: BuildSpec, request: str) -> str:
    """What to send back when the request asks for dependent stages and a "callees" entry is never called, or the
    calls make one wave or fewer waves than the request names; else ""."""
    if not _staged(design, request):
        return ""
    if unmade := uncalled(design):
        return ("TOPOLOGY_MISMATCH: The request asks for dependent stages, but these \"callees\" entries name a unit "
                f"the spec never calls: {_listed(unmade)}. A stage that depends on another calls it: write "
                "\"call <name>\" in its spec, give it an input it can build that call from, and declare every error "
                "the call can return. Remove an entry the unit has no use for.")
    waves, named = wave_count(design), _named_waves(request)
    if not 0 < waves < named:
        return ""
    if waves > 1:
        return (f"TOPOLOGY_MISMATCH: The request names a {named}-wave DAG, but these callees make {waves}. A stage "
                "that depends on the previous one calls it itself: chain the stages, each saying \"call <name>\" of "
                "the one before it and declaring every error that call can return, rather than having one unit call "
                "them all.")
    return ("TOPOLOGY_MISMATCH: The request asks for dependent stages / a multi-wave DAG, but all units have empty "
            "callees (Kahn waves = 1). Wire callees edges between dependent stages so Kahn scheduling forms the "
            "requested waves: each stage calls the one before it, says \"call <name>\" in its spec, and declares "
            "every error that call can return.")


def topology_note(design: BuildSpec, request: str) -> str:
    """What the approver is told when stages are only listed, not called, or make fewer waves than asked for."""
    if not _staged(design, request):
        return ""
    waves = wave_count(design, called_only=True)
    named = _named_waves(request)
    asked = f"The request asks for dependent stages{f' in {named} waves' if named > 2 else ''}"
    if unmade := uncalled(design):
        return (f"{asked}, but these \"callees\" entries are never called in the spec, so they only order the build: "
                f"{_listed(unmade)}. Counting only the calls the specs state, Kahn waves = {waves}. Check before "
                "approving.")
    if not 0 < waves < named:
        return ""
    return f"{asked}, but this design has Kahn waves = {waves}. Check each unit's callees before approving."


def _contradictions(design: BuildSpec, request: str, outcome: AuditOutcome) -> None:
    stated = numbers_in(request)

    def certify(backend: str, ids: tuple[str, ...], sources: list[str], derivation: Any) -> None:
        if all(s == "USER_EXPLICIT" for s in sources):
            outcome.contradictions.append(Contradiction(backend, ids, canonical_jcs(derivation)))
        else:
            outcome.fail(3, "IMPOSSIBLE_NUMERIC_BOUNDS",
                         f"contradiction involving inferred clauses {list(ids)}; drop or correct them")

    if design.constraints:
        by_id = {c.id: c for c in design.constraints}
        try:
            declarations, clauses = lower_linear_constraints_to_smt2(
                [c.model_dump(mode="json") for c in design.constraints])
        except PreflightError as exc:
            outcome.fail(3, "MALFORMED_CONSTRAINT", f"{exc}; a variable is a plain snake_case quantity name")
            return
        solved = z3_worker.solve(
            {"op": "muses", "declarations": "".join(declarations), "clauses": clauses, "limit": 8}, 60)
        if solved.get("status") not in ("sat", "unsat", "ok"):
            outcome.fail(3, "SOLVER_TIMEOUT", f"solver status {solved.get('status')}")
        for mus in solved.get("muses", []):
            members = [by_id[i] for i in mus]
            constants = {str(abs(Fraction(v))) for c in members for v in [c.rhs, *[t.coeff for t in c.lhs]]
                         if abs(Fraction(v)) > 1}
            invented = sorted(constants - stated)
            if invented:
                outcome.fail(3, "USER_NUMBER_MUTATED",
                             f"constraints {mus} use numbers the request never states: {invented}")
                continue
            certify("Z3_MARCO_MUS", tuple(sorted(mus)), [c.source for c in members],
                    {"clauses": [c for c in clauses if c["id"] in mus], "declarations": declarations,
                     "statements": [by_id[i].statement for i in sorted(mus)]})
    for contract in design.wire_contracts:
        producer, consumer = json.loads(contract.producer_schema_jcs), json.loads(contract.consumer_schema_jcs)
        try:
            compatible, _ = schema_prover.inhabit([producer, consumer])
            if not compatible:
                certify("JSON_SCHEMA_REFUTATIONAL_NORM", (contract.contract_id,), [contract.source],
                        {"contract": contract.contract_id, "producer": producer, "consumer": consumer,
                         "result": "no instance satisfies both schemas"})
                continue
            escapes, witness = schema_prover.inclusion_counterexample(producer, consumer)
            if escapes:
                outcome.fail(2, "POLYGLOT_TYPE_MISMATCH",
                             f"{contract.contract_id}: producer may send {canonical_jcs(witness)[:200]} "
                             "which the consumer rejects")
        except PreflightError as exc:
            outcome.fail(2, "AMBIGUOUS_WIRE_ENCODING", f"{contract.contract_id}: {exc}")
    if design.dependencies:
        sources = {d.clause_id: d.source for d in design.dependencies}
        try:
            for conflict in schema_prover.version_conflicts(
                    [(d.clause_id, d.ecosystem, d.package, d.constraint) for d in design.dependencies]):
                ids = tuple(conflict["clause_ids"])
                certify("SEMVER_INTERVAL_SOLVER", ids, [sources[i] for i in ids], conflict)
        except PreflightError as exc:
            outcome.fail(3, "CONFLICTING_DEPENDENCY_VERSIONS", str(exc))


def _conjuncts(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return [part for value in node.values for part in _conjuncts(value)]
    return [node]


def _precondition_contradictions(design: BuildSpec, workspace: Workspace | None, request: str, drafted: bool,
                                 outcome: AuditOutcome) -> None:
    """A unit whose preconditions admit no input has no behaviour to build or check.

    Each conjunct is a clause, so the minimal unsatisfiable core names exactly the bounds that collide. What
    linear arithmetic cannot express (text, records, a product of two inputs) is left out, which only admits
    more inputs. A repository patch declares no types: its quantities are taken as reals, so a core found
    there holds for integers as well."""
    stated = numbers_in(request)
    for spec in design.units:
        clauses: list[tuple[str, str]] = []  # (clause id, conjunct)
        for index, text in enumerate(spec.preconditions, 1):
            try:
                parts = _conjuncts(predicates.parse(text).body)
            except PreflightError:
                continue  # stage 4 reports it
            for part, node in enumerate(parts, 1):
                suffix = f".{part}" if len(parts) > 1 else ""
                clauses.append((f"{spec.name}.pre{index}{suffix}", ast.unparse(node)))
        if not clauses:
            continue
        if workspace is not None:
            sorts = formal.input_sorts(workspace, workspace.units[spec.name])
        else:
            sorts = {f"input_{node.attr}": "Real" for _, text in clauses for node in ast.walk(predicates.parse(text))
                     if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                     and node.value.id == "input"}
        lowered = {identifier: (term, text) for identifier, text in clauses
                   if (term := formal.lower_linear(text, sorts)) is not None}
        if not lowered:
            continue
        declarations = formal.declarations(sorts)
        solved = z3_worker.solve({
            "op": "muses", "declarations": declarations, "limit": 8,
            "clauses": [{"id": identifier, "smt2": term} for identifier, (term, _) in lowered.items()]}, 60)
        for mus in solved.get("muses", []):
            constants = {n for identifier in mus for n in numbers_in(lowered[identifier][1]) if Fraction(n) > 1}
            invented = sorted(constants - stated)
            if drafted and invented:
                outcome.fail(3, "CONTRADICTORY_PRECONDITIONS",
                             f"unit {spec.name}: no input satisfies {[lowered[i][1] for i in mus]}, and the request "
                             f"never states {invented}; correct or drop these preconditions")
                continue
            outcome.contradictions.append(Contradiction("Z3_MARCO_MUS", tuple(mus), canonical_jcs({
                "unit": spec.name, "declarations": declarations,
                "clauses": [{"id": i, "predicate": lowered[i][1], "smt2": lowered[i][0]} for i in mus]})))


_MAX_TERMS = 8
_TERM_CHARS = 80


def _term_nodes(node: ast.AST, found: list[ast.AST]) -> None:
    """The largest parts of a predicate that stand for a value: each `input.a.b` path, and each computed side of a
    comparison. Nothing inside a comprehension is listed, since its variable has no value outside it."""
    if isinstance(node, ast.Attribute):
        base = node
        while isinstance(base, ast.Attribute):
            base = base.value
        if isinstance(base, ast.Name) and base.id in ("input", "output"):
            found.append(node)
            return
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        _term_nodes(node.generators[0].iter, found)
        return
    if isinstance(node, ast.Compare):
        for side in (node.left, *node.comparators):
            names = {n.id for n in ast.walk(side) if isinstance(n, ast.Name)}
            computed = isinstance(side, (ast.BinOp, ast.Call)) and names & {"input", "output"} \
                and not any(isinstance(n, (ast.GeneratorExp, ast.ListComp)) for n in ast.walk(side))
            # len(input.x) is left to the path itself, which is listed as "input.x has len=N".
            measured = isinstance(side, ast.Call) and getattr(side.func, "id", "") == "len" and len(side.args) == 1 \
                and isinstance(side.args[0], ast.Attribute)
            if computed and not measured:
                found.append(side)
    for child in ast.iter_child_nodes(node):
        _term_nodes(child, found)


def evaluated_terms(text: str, input_value: Any, output_value: Any) -> str:
    """What the parts of the predicate `text` are worth on these values, so that whoever has to correct a case sees
    which number is off. "" when nothing can be said."""
    try:
        nodes: list[ast.AST] = []
        _term_nodes(predicates.parse(text).body, nodes)
    except PreflightError:
        return ""
    said: dict[str, str] = {}
    for node in nodes:
        source = ast.unparse(node)
        if source in said or len(said) >= _MAX_TERMS:
            continue
        try:
            value = predicates._evaluate(node, {"input": input_value, "output": output_value})
        except (PreflightError, TypeError, KeyError, IndexError, ZeroDivisionError, ValueError, OverflowError,
                AttributeError):
            continue
        if isinstance(value, list):
            said[source] = f"{source} has len={len(value)}"
            continue
        try:
            written = canonical_jcs(value)
        except (IntegrityError, TypeError, ValueError):
            written = str(value)
        said[source] = f"{source}={written[:_TERM_CHARS]}"
    return ", ".join(said.values())


def _exact(case: dict[str, Any]) -> tuple[str, str, str] | None:
    """One unit, input and answer, however each is written: a repeat marker is what it expands to, and an absent
    value is a null one. None when a value cannot be read, which the audit reports."""
    try:
        given, answer = (canonical_jcs(drop_nulls(expand_text(case[key]))) for key in ("input_jcs", "expect_jcs"))
    except (IntegrityError, RepeatError, ValueError, RecursionError):
        return None
    return case["unit"], given, answer


def without_repeats(cases: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """(`cases` with each exact repeat left out, what was left out). The first of a kind stays where it is, except
    that a case a person supplied is the one kept. Two answers for one input are not repeats: they stay, and the
    audit refuses them."""
    held: dict[tuple[str, str, str], int] = {}
    for number, case in enumerate(cases):
        key = _exact(case)
        if key is None:
            continue
        first = held.get(key)
        if first is None or (case.get("authority") == "HUMAN_SUPPLIED"
                             and cases[first].get("authority") != "HUMAN_SUPPLIED"):
            held[key] = number
    kept, dropped = [], []
    for number, case in enumerate(cases):
        key = _exact(case)
        if key is None or held[key] == number:
            kept.append(case)
        else:
            dropped.append(f"{case['case_id']} repeats {cases[held[key]]['case_id']}")
    return kept, dropped


def _distinct_cases(name: str, found: list[dict[str, Any]],
                    outcome: AuditOutcome) -> tuple[list[dict[str, Any]], list[str]]:
    """A unit is a pure function, so one input has one answer. Returns (distinct cases, notes on exact repeats).

    Two answers for one input can never both pass, so they block. An exact repeat proves nothing new and is left
    out of the counts."""
    seen: dict[str, tuple[str, str, str]] = {}
    distinct: list[dict[str, Any]] = []
    repeats: list[str] = []
    for case in found:
        try:
            given, answer = canonical_jcs(drop_nulls(case["input"])), canonical_jcs(drop_nulls(case["expect"]))
        except IntegrityError as exc:
            outcome.fail(4, "VACUOUS_ORACLE", f"{name}/{case['case_id']}: not canonical JSON: {exc}")
            continue
        first = seen.get(given)
        if first is None:
            seen[given] = (case["case_id"], case["kind"], answer)
            distinct.append(case)
        elif first[1:] != (case["kind"], answer):
            outcome.fail(4, "CONFLICTING_ORACLE_CASE",
                         f"{name}: cases {first[0]} and {case['case_id']} give the input {given[:160]} different "
                         f"answers ({first[1]} {first[2][:120]} against {case['kind']} {answer[:120]})")
        else:
            repeats.append(f"{case['case_id']} repeats {first[0]}")
    return distinct, repeats


def _predicate_types(design: BuildSpec, workspace: Workspace, outcome: AuditOutcome,
                     settled: frozenset[str]) -> dict[str, set[str]]:
    """{unit: its predicates that its declared types rule out}. These are faults of the contract, found before
    any case exists. A unit taken unchanged from a certified parent was judged with that parent."""
    designs = {u.name: u for u in design.units}
    broken: dict[str, set[str]] = {}
    for name, unit in workspace.units.items():
        if name in settled:
            continue
        spec = designs[name]
        for role, texts, out_type in (("precondition", spec.preconditions, None),
                                      ("postcondition", spec.postconditions, unit.out_type),
                                      ("invariant", spec.invariants, unit.out_type)):
            for text in texts:
                found = predicate_problems(text, workspace, unit.in_type, out_type)
                if found:
                    broken.setdefault(name, set()).add(text)
                    outcome.fail(2, "INVALID_PREDICATE_SYNTAX",
                                 f"unit {name}: {role} {text!r} cannot be used. {'; '.join(found[:4])}",
                                 {"unit": name, "predicate": text})
    return broken


def _oracle_adequacy(design: BuildSpec, workspace: Workspace, outcome: AuditOutcome, coverage: bool,
                     settled: frozenset[str] = frozenset(), broken: dict[str, set[str]] | None = None) -> None:
    by_unit: dict[str, list[dict[str, Any]]] = {name: [] for name in workspace.units}
    try:
        readable = []
        for drafted_case in design.cases:
            try:
                expand_text(drafted_case.input_jcs), expand_text(drafted_case.expect_jcs)
                readable.append(drafted_case)
            except RepeatError as exc:  # never cut to fit: the case is refused, and the reason names the bound
                outcome.fail(4, exc.code, f"{drafted_case.unit}/{drafted_case.case_id}: {exc.detail}")
        cases = oracle_cases(design.model_copy(update={"cases": tuple(readable)}))
    except ValueError as exc:
        outcome.fail(4, "VACUOUS_ORACLE", f"case JSON does not parse: {exc}")
        return
    for case in cases:
        if case["unit"] not in by_unit:
            outcome.fail(4, "UNBOUND_SPEC_PREDICATE", f"case {case['case_id']} names unknown unit {case['unit']}")
        else:
            by_unit[case["unit"]].append(case)
    designs = {u.name: u for u in design.units}
    for name, unit in workspace.units.items():
        spec = designs[name]
        unusable = (broken or {}).get(name, set())  # already reported: no case is judged by these
        for text in (*spec.preconditions, *spec.postconditions, *spec.invariants):
            if text in unusable:
                continue
            try:
                predicates.parse(text)
            except PreflightError as exc:
                outcome.fail(4, "UNBOUND_SPEC_PREDICATE", f"{name}: {exc}")
                return
        for text in spec.postconditions:
            if "output" not in text:
                outcome.fail(4, "TAUTOLOGICAL_ASSERTION", f"{name}: postcondition ignores output: {text}")
        found = by_unit[name]
        distinct, repeats = _distinct_cases(name, found, outcome)
        ok = [c for c in distinct if c["kind"] == "ok"]
        nok = [c for c in distinct if c["kind"] == "nok"]
        raised: set[str] = set()  # predicates already reported as not computable: once each is enough
        for case in found:
            label = f"{name}/{case['case_id']}"
            problems = violations(case["input"], workspace.schema(unit.in_type))
            if problems:
                outcome.fail(4, "VACUOUS_ORACLE", f"{label}: input breaks {unit.in_type}: {problems[:2]}")
                continue
            expect = case["expect"]
            if set(expect) == {"err"}:
                if expect["err"] not in unit.errors:
                    outcome.fail(2, "MISSING_ERROR_TAXONOMY",
                                 f"{label}: {expect['err']} is not declared; the signature of {name} declares "
                                 f"{', '.join(unit.errors) or 'no error codes'}")
            elif set(expect) == {"ok"}:
                problems = violations(drop_nulls(expect["ok"]), workspace.schema(unit.out_type))
                if problems:
                    outcome.fail(4, "VACUOUS_ORACLE",
                                 f"{label}: expected output breaks {unit.out_type}: {problems[:2]}")
                    continue
                for text in spec.postconditions:
                    if text in unusable:
                        continue
                    holds, error = judge(text, case["input"], expect["ok"])
                    if error:
                        # Not a verdict on the case: the contract has to change, so no case is recomputed for it.
                        if text not in raised:
                            raised.add(text)
                            outcome.fail(2, "PREDICATE_EVAL_ERROR",
                                         f"unit {name}: postcondition {text!r} cannot be computed on case "
                                         f"{case['case_id']}: {error}", {"unit": name, "predicate": text})
                    elif not holds:
                        seen = evaluated_terms(text, case["input"], expect["ok"])
                        outcome.fail(4, "VACUOUS_ORACLE",
                                     f"{label}: expected output contradicts postcondition {text!r}"
                                     + (f" where {seen}" if seen else ""),
                                     {"unit": name, "case_id": case["case_id"], "predicate": text})
            else:
                outcome.fail(4, "VACUOUS_ORACLE", f"{label}: expect must be {{\"ok\":..}} or {{\"err\":..}}")
        if unit.lane != "LLM_BLU_NARROW" or name in settled:
            continue
        # Too few cases does not hide what the ones there leave untested: both are reported at once, so a drafter
        # with a bounded number of rounds hears everything in the first.
        sound = not any(f.stage in (2, 4) and name in f.message for f in outcome.findings)
        if len(ok) < 2 or len(nok) < 2:
            if repeats:
                outcome.fail(4, "DUPLICATE_ORACLE_CASE",
                             f"{name}: repeated cases are not counted: {', '.join(repeats[:4])}")
            code = "NO_REJECTION_SCENARIO" if len(nok) < 2 else "VACUOUS_ORACLE"
            outcome.fail(4, code, f"{name}: needs at least 2 distinct ok and 2 distinct nok cases, "
                                  f"has {len(ok)} and {len(nok)}")
            _report_gaps(design, spec, unit, distinct, outcome, coverage and sound)
            continue
        answers = {canonical_jcs(c["expect"]) for c in distinct}
        if len(answers) < 2:
            outcome.fail(4, "STUB_PASSES_ORACLE", f"{name}: a constant stub would pass every case")
        samples = [c for c in distinct if "ok" in c["expect"]]
        if spec.postconditions and not unusable and samples and all(
                all(predicates.evaluate(p, c["input"], m) for p in spec.postconditions)
                for c in samples for m in _output_mutants(c["expect"]["ok"])):
            outcome.fail(4, "TAUTOLOGICAL_ASSERTION", f"{name}: postconditions accept every mutated output")
        _report_gaps(design, spec, unit, distinct, outcome,
                     coverage and not any(f.stage in (2, 4) and name in f.message for f in outcome.findings))


# A spec that raises a code itself writes it after an arrow or "return": "-> E_X". "returns an error E_X" names what
# a callee hands back.
_RAISED_HERE = r"(?:->|=>|\u2192|\breturn\b)\s*(?:error\s+|err\s+)?[\"'`(]*{code}\b"


def error_duties(design: BuildSpec, name: str) -> tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]]:
    """(the codes a case of `name` must return one by one, (callee, codes) of which one case must return one).

    A code a callee also declares reaches `name` through that call, and the callee's own cases pin it. The caller has
    to show once per callee that it hands an error on, not repeat every case of the whole chain below it. A code the
    caller's spec says it raises itself is its own."""
    units = {u.name: u for u in design.units}
    spec = units[name]
    errors = parse_signature(spec.signature)[3]
    shared = [(callee, [code for code in errors if code in parse_signature(units[callee].signature)[3]
                        and not re.search(_RAISED_HERE.format(code=code), spec.spec)])
              for callee in spec.callees if callee in units and callee != name]
    passed = {code for _, codes in shared for code in codes}
    return (tuple(code for code in errors if code not in passed),
            tuple((callee, tuple(codes)) for callee, codes in shared if codes))


def _report_gaps(design: BuildSpec, spec: UnitDesign, unit: Unit, distinct: list[dict[str, Any]],
                 outcome: AuditOutcome, wanted: bool) -> None:
    """What the cases leave untested. `wanted` is false while a case is itself wrong: it would not count."""
    needs = {}
    if wanted:
        own, passed_on = error_duties(design, unit.name)
        needs = coverage_needs(spec, design.types, unit.in_type, unit.out_type, own, distinct, passed_on)
    if needs:
        outcome.fail(4, COVERAGE_GAP, f"unit {unit.name} still needs " + "; ".join(needs["gaps"][:10]),
                     {"unit": unit.name, **needs})


def unit_needs(design: BuildSpec, name: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """What `cases`, all sound, still leave untested of the unit `name`, as `coverage_needs` says it, plus how many
    ok and nok cases it is short of. Empty when nothing is missing or the design cannot be read."""
    try:
        workspace = workspace_from_design(design)
        unit = workspace.units[name]
        held = BuildSpec.model_validate(
            {**design.model_dump(mode="json"), "cases": [c for c in cases if c["unit"] == name]})
        distinct, _ = _distinct_cases(name, oracle_cases(held), AuditOutcome())
        spec = next(u for u in design.units if u.name == name)
        own, passed_on = error_duties(design, name)
        needs = coverage_needs(spec, design.types, unit.in_type, unit.out_type, own, distinct, passed_on)
    except (PreflightError, ValueError, KeyError, TypeError):
        return {}
    counts = {kind: sum(c["kind"] == kind for c in distinct) for kind in ("ok", "nok")}
    lacking = {kind: 2 - count for kind, count in counts.items() if count < 2}
    if lacking:
        needs = {"gaps": [], "used_values": {}, "min_new_cases": 1, **needs, "short_of": lacking}
        needs["min_new_cases"] = max(needs["min_new_cases"], sum(lacking.values()))
    return needs


def _output_mutants(output: Any) -> list[Any]:
    """Type-directed single-field corruptions of an expected output."""
    if not isinstance(output, dict):
        return [None]
    mutants: list[Any] = [{}]
    for key, value in output.items():
        if isinstance(value, bool):
            replacements = [not value]
        elif isinstance(value, int):
            replacements = [value + 1, value - 1, -value - 1, min(value * 2 + 7, MAX_SAFE)]
        elif isinstance(value, float):
            replacements = [value + 1.0, -value - 1.0]
        elif isinstance(value, str):
            replacements = [value + "_x", ""]
        elif isinstance(value, list):
            replacements = [value[:-1], [*value, *value[:1]] or [None]]
        else:
            replacements = [None]
        mutants += [{**output, key: r} for r in replacements if r != value]
    return mutants


def handles_wire_overflow(unit: Unit, spec: UnitDesign) -> bool:
    """True when the unit declares an error code and explicitly specifies an overflow/wire-range rejection path."""
    if not unit.errors:
        return False
    return any(_OVERFLOW_CODE.search(code) for code in unit.errors) or bool(_OVERFLOW_SPEC.search(spec.spec))


def _has_int_output(ws: Workspace, type_name: str, depth: int = 0) -> bool:
    if depth > 4:
        return False
    for _, ref in ws.fields(type_name):
        if ref.kind == "int":
            return True
        if ref.kind == "struct" and _has_int_output(ws, ref.name, depth + 1):
            return True
    return False


def _has_int_arithmetic(postconditions: tuple[str, ...]) -> bool:
    for text in postconditions:
        try:
            tree = predicates.parse(text)
        except PreflightError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
                return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sum":
                return True
    return False


def _wire_range_audit(design: BuildSpec, workspace: Workspace, outcome: AuditOutcome,
                      broken: dict[str, set[str]] | None = None) -> None:
    """Reject contracts whose postconditions force an integer output outside ±(2^53 - 1) without an overflow branch,
    and numeric kernels whose own expressions do."""
    designs = {u.name: u for u in design.units}
    for name, unit in workspace.units.items():
        if unit.emitter_kind == "NUMERICAL_MATH_KERNEL":
            _kernel_range_audit(design, workspace, unit, designs[name], outcome)
        if unit.lane != "LLM_BLU_NARROW" or name in (broken or {}):
            continue
        spec = designs[name]
        if not spec.postconditions or handles_wire_overflow(unit, spec):
            continue
        if not _has_int_output(workspace, unit.out_type) or not _has_int_arithmetic(spec.postconditions):
            continue
        witnesses = wire_overflow_witnesses(
            design.types, unit.in_type, unit.out_type, spec.preconditions, spec.postconditions)
        if witnesses:
            outcome.fail(
                3, "WIRE_RANGE_OVERFLOW_UNHANDLED",
                f"unit {name}: allowed input {canonical_jcs(witnesses[0])[:240]} forces an integer output outside "
                f"the JCS wire range [{WIRE_INT_MIN}, {WIRE_INT_MAX}] (±(2^53 - 1)) with no overflow error branch. "
                "Bound input domains and collection lengths in preconditions so outputs stay in wire range, or "
                "declare an overflow error code (e.g. E_OVERFLOW) and state in spec that out-of-range results "
                "return it.")


def _kernel_range_audit(design: BuildSpec, workspace: Workspace, unit: Unit, spec: UnitDesign,
                        outcome: AuditOutcome) -> None:
    """A generated integer kernel computes exactly its spec and has no error branch, so inputs its preconditions
    allow must not take a result off the wire."""
    kernel = unit.emitter_spec
    if kernel.get("numeric", "float") != "int":
        return
    names = {field_name for field_name, _ in workspace.fields(unit.in_type)}
    claims = tuple(
        f"output.{field_name} == "
        f"{logic.kernel_expr(kernel['outputs'][field_name], 'python', 'int', names, lambda n: f'input.{n}')}"
        for field_name, ref in workspace.fields(unit.out_type) if ref.kind == "int")
    witnesses = claims and wire_overflow_witnesses(
        design.types, unit.in_type, unit.out_type, spec.preconditions, claims)
    if witnesses:
        outcome.fail(
            3, "WIRE_RANGE_OVERFLOW_UNHANDLED",
            f"unit {unit.name}: allowed input {canonical_jcs(witnesses[0])[:240]} makes its generated kernel return "
            f"an integer outside the JCS wire range [{WIRE_INT_MIN}, {WIRE_INT_MAX}] (±(2^53 - 1)). A generated "
            "unit has no overflow branch: bound the input domains in preconditions (for example input.a >= 0 and "
            "input.a <= 1000000) so that every result stays in range.")


# The workspace stops at the first name it refuses, which also hides every later stage from the drafter. The two
# functions below list all of them at once, and give a copy with plain names so those stages can still be run.
_PLAIN_SUFFIX = "_renamed"
_TAKEN_TYPES = frozenset({"Value", "PolyError", "Option", "Result", "String"})


def _reserved_field(name: str) -> bool:
    return name in RESERVED and name != "len"


def name_problems(design: BuildSpec) -> list[str]:
    """One line for every type, field and unit name the builder cannot use."""
    if design.mode != "GREENFIELD":
        return []
    said = []
    for type_name, fields in design.types.items():
        if not TYPE_RE.match(type_name) or type_name in _TAKEN_TYPES:
            said.append(f"bad type name {type_name!r}")
        said += [f"field name {type_name}.{name} is reserved or malformed" for name in fields
                 if not NAME_RE.match(name) or _reserved_field(name)]
    said += [f"unit name {u.name!r} is reserved or malformed" for u in design.units
             if not NAME_RE.match(u.name) or u.name in RESERVED]
    return [f"DANGLING_SYMBOL_REF: {line}; choose another name everywhere it is used" for line in said]


def dangling_references(design: BuildSpec) -> list[str]:
    """Every type and unit a greenfield design names and does not declare, all in one pass: building the workspace
    stops at the first, so each of the others would cost the planner one more redraft."""
    said = []
    for type_name, fields in design.types.items():
        for name, written in fields.items():
            try:
                parse_type(written, design.types)
            except PreflightError as exc:
                line = f"types {type_name}.{name}: {str(exc).removeprefix('DANGLING_SYMBOL_REF: ')}"
                if written.strip().rstrip("?") not in line:
                    line += f" in {written!r}"
                if re.search(r"(map|dict|Map|Record)\s*[<\[{][^>\]}]*,", written):
                    line += " (a map is written map<T>; its keys are always strings)"
                said.append(line)
    names = {u.name for u in design.units}
    for unit in design.units:
        try:
            _, in_type, out_type, _ = parse_signature(unit.signature)
        except PreflightError:
            continue  # building the workspace names a signature it cannot read
        said += [f"{unit.name} uses unknown type {type_name}; a unit takes and returns one record type declared in "
                 "types, never a bare scalar or list" for type_name in dict.fromkeys((in_type, out_type))
                 if type_name not in design.types]
        said += [f"{unit.name} calls unknown unit {callee}" for callee in unit.callees if callee not in names]
    return said


def _renamed_spec(value: Any, fields: dict[str, str]) -> Any:
    """An emitter spec names fields as the value of "name" or "var", and as the keys of "outputs"."""
    if isinstance(value, list):
        return [_renamed_spec(item, fields) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key in ("name", "var") and isinstance(item, str):
            out[key] = fields.get(item, item)
        elif key == "outputs" and isinstance(item, dict):
            out[key] = {fields.get(k, k): _renamed_spec(v, fields) for k, v in item.items()}
        else:
            out[key] = _renamed_spec(item, fields)
    return out


def with_plain_names(design: BuildSpec) -> tuple[BuildSpec, dict[str, str]]:
    """(`design` with every reserved name suffixed, {new name: the drafted one}). For reading only."""
    if design.mode != "GREENFIELD":
        return design, {}
    fields = {n: n + _PLAIN_SUFFIX for record in design.types.values() for n in record if _reserved_field(n)}
    types = {t: t + _PLAIN_SUFFIX.title().strip("_") for t in design.types if t in _TAKEN_TYPES}
    units = {u.name: u.name + _PLAIN_SUFFIX for u in design.units if u.name in RESERVED}
    if not (fields or types or units):
        return design, {}

    def words(text: str, mapping: dict[str, str]) -> str:
        for old, new in mapping.items():
            text = re.sub(rf"\b{re.escape(old)}\b", new, text)
        return text

    def members(text: str) -> str:
        for old, new in fields.items():
            text = re.sub(rf"(?<=\.){re.escape(old)}\b", new, text)
        return text

    data = design.model_dump(mode="json")
    data["types"] = {types.get(t, t): {fields.get(n, n): words(kind, types) for n, kind in record.items()}
                     for t, record in data["types"].items()}
    for unit in data["units"]:
        unit["name"] = units.get(unit["name"], unit["name"])
        unit["signature"] = words(words(unit["signature"], types), units)
        unit["callees"] = [units.get(c, c) for c in unit["callees"]]
        for key in ("preconditions", "postconditions", "invariants"):
            unit[key] = [members(p) for p in unit[key]]
        if unit["emitter_spec_jcs"] and fields:
            unit["emitter_spec_jcs"] = canonical_jcs(_renamed_spec(json.loads(unit["emitter_spec_jcs"]), fields))
    return BuildSpec.model_validate(data), {new: old for old, new in {**fields, **types, **units}.items()}


def _oversized(used: int, limit: int, shares: list[tuple[str, int]]) -> str:
    """The excess and where it sits, so that one redraft can remove enough of it."""
    over = used - limit
    trim = math.ceil((over + max(128, over // 4)) / 50) * 50  # past the limit, not onto it
    units = [f"{name} (~{tokens} tok)" for name, tokens in shares if name != "types"][:3]
    types = next((f"; types ~{tokens} tok" for name, tokens in shares if name == "types"), "")
    where = f", from the longest specs and types: {', '.join(units)}{types}" if units else ""
    return (f"the locked contract needs about {used} Block A tokens (limit {limit}, over by {over}); trim at least "
            f"~{trim} tokens in this one redraft{where}. Cut each spec to its rules and numbers, or split the request "
            "into smaller builds")


def audit(design: BuildSpec, request: str = "", *, coverage: bool = True, drafted: bool = False,
          block_a_check: Callable[[BuildSpec, dict[str, str]], tuple[int, int, list[tuple[str, int]]]] | None = None,
          settled: frozenset[str] = frozenset()) -> AuditOutcome:
    """`coverage=False` leaves out the boundary rubric: it judges a pack before it is locked, and a design that
    is already locked is re-audited by the builder on the terms it was approved on.

    `drafted` says the planner wrote the design from prose: a contradiction between preconditions that rests on
    numbers the request never states is then a drafting error to correct, not a result to certify.

    `settled` names units an extension takes from a certified parent with their cases unchanged: their cases must
    still fit, but their adequacy was judged when the parent was certified."""
    outcome = AuditOutcome()
    _contradictions(design, request, outcome)
    greenfield = design.mode == "GREENFIELD"
    workspace: Workspace | None = None

    cycle = find_cycle({u.name: u.callees for u in design.units})
    if cycle:
        cycle_str = " -> ".join(cycle)
        outcome.fail(
            1,
            "CYCLIC_DEPENDENCY_SCC",
            f"{cycle_str}. Units must form an acyclic DAG; merge the cyclic units ({cycle_str}) into a single "
            "unit with mutually recursive internal helper functions (recording this in assumptions), or remove "
            "the cyclic callee edge.",
        )
    elif not design.units:
        if not outcome.contradictions:
            outcome.fail(1, "DANGLING_SYMBOL_REF", "the design has no units")
    elif greenfield and (dangling := dangling_references(design)):
        for line in dangling:
            outcome.fail(1, "DANGLING_SYMBOL_REF", line[:400])
    elif greenfield:
        try:
            workspace = workspace_from_design(design)
        except (PreflightError, ValueError, KeyError, TypeError) as exc:
            head = str(exc).split(":")[0]
            code = head if re.fullmatch(r"[A-Z][A-Z0-9_]{5,}", head) else "DANGLING_SYMBOL_REF"
            # The finding carries the code itself, so a message that already opens with it loses that opening.
            outcome.fail(1, code, str(exc).removeprefix(f"{code}: ")[:400])
    else:
        per_file: dict[str, int] = {}
        for unit in design.units:
            if not unit.path or unit.path.startswith(("/", "..")) or "/../" in unit.path:
                outcome.fail(1, "DANGLING_SYMBOL_REF", f"{unit.name}: brownfield units need a relative path")
            per_file[unit.path] = per_file.get(unit.path, 0) + 1
        for path, count in per_file.items():
            if count > BLUS_PER_MODULE:
                outcome.fail(1, "SCOPE_CAP_EXCEEDED", f"{path}: {count} units (cap {BLUS_PER_MODULE})")
        if not design.test_files:
            outcome.fail(4, "VACUOUS_ORACLE", "a brownfield change needs at least one acceptance test file")

    if block_a_check is not None and design.units and not outcome.contradictions:
        uids = {u.name: unit_uid(u.name, u.language, u.signature) for u in design.units}
        used_tokens, limit_tokens, shares = block_a_check(design, uids)
        if used_tokens > limit_tokens:
            outcome.fail(1, "CONTRACT_TOO_LARGE_FOR_BLOCK_A", _oversized(used_tokens, limit_tokens, shares))

    if workspace is not None or (not greenfield and design.units and not cycle):
        _precondition_contradictions(design, workspace, request, drafted, outcome)
    broken = _predicate_types(design, workspace, outcome, settled) if workspace is not None else {}
    if workspace is not None and not outcome.contradictions:
        _wire_range_audit(design, workspace, outcome, broken)
    if workspace is not None:
        _oracle_adequacy(design, workspace, outcome, coverage, settled, broken)

    if request and not outcome.contradictions:
        body = canonical_jcs(design.model_dump(mode="json"))
        missing = sorted(request_numbers(request) - numbers_in(body))
        if missing:
            outcome.fail(5, "SILENT_REQUIREMENT_DROPPED",
                         f"numbers from the request appear nowhere in the design: {missing}")

    digest = seal_jcs(Tag.POLYFAX_SYSTEM_TOPOLOGY_IR, design.model_dump(mode="json"))

    def status(stage: int) -> str:
        if stage == 3 and outcome.contradictions:
            return "INFEASIBLE"
        return "FAIL" if any(f.stage == stage for f in outcome.findings) else "PASS"

    outcome.receipt = AutoSpecAuditReceipt(
        blueprint_digest_0x07=digest, stage1_structural=status(1), stage2_boundaries=status(2),
        stage3_z3_consistency=status(3), stage4_oracle_adequacy=status(4), stage5_assumptions_pinned=status(5),
        findings=tuple(f"{f.code}: {f.message}" for f in outcome.findings))
    return outcome


__all__ = ["COVERAGE_GAP", "AuditOutcome", "Contradiction", "Finding", "asks_for_stages", "audit", "error_duties",
           "evaluated_terms", "find_cycle", "states_call", "topology_mismatch", "topology_note", "uncalled",
           "unit_needs", "unit_uid", "wave_count"]
