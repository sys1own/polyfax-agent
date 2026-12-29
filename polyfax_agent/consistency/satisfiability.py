"""Inputs for which a unit's postconditions admit no output at all. Zero model calls.

Postconditions are judged on every successful result. An input that the preconditions allow, that the unit does
not refuse and that no wire-valid output satisfies is therefore one that no implementation can pass. The solver is
asked for such an input: `input` with `pre(input)` and, for every wire-valid `output`, `not post(input, output)`.
Where that quantified question is beyond it (a product of two inputs, say), concrete inputs near the stated
constants and wire bounds are tried instead.

For postconditions that aggregate over input lists (`sum`, `len`, `all`, `any`, `min`, `max`), bounded 1–2 element
instantiations are also checked so wire-range overflow on list aggregates is caught before INIT_LOCK.

A predicate the lowering cannot express is left out. Leaving out a postcondition only allows more outputs, so what
is found stays true. A precondition left out would widen the inputs, so every input found is evaluated against all
of them before it is reported. Whenever something was left out or left undecided and nothing was found, the answer
says so: "none found" is not "there is none".
"""

from __future__ import annotations

import ast
import itertools
import json
import random
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from typing import Any

from polyfax_agent.emitters.model import MAX_SAFE, TypeRef, parse_type, violations
from polyfax_agent.sandbox import z3_worker
from polyfax_agent.schemas.errors import PreflightError, ToolchainFault
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import predicates

# Small and positive first: an input a unit refuses is more often zero or negative, and an example is easier to read.
_RANGES = ((1, 1000), (0, 1000), (-1000, 1000), (-MAX_SAFE, MAX_SAFE))
_OVERFLOW_RANGES = ((-MAX_SAFE, MAX_SAFE),)
_SAMPLES = 200
_SORTS = {"int": "Int", "float": "Real", "bool": "Bool", "string": "Str", "enum": "Str"}
_ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}
_ORDER = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
_MAX_EXPANDED_LISTS = 2


class _Unsupported(Exception):
    pass


@dataclass(frozen=True)
class _Leaf:
    path: tuple[str | int, ...]  # ("input", "bucket", "tokens") or ("input", "txs", 0, "amount_cents")
    sort: str  # Int Real Bool Str
    values: tuple[str, ...] = ()  # of an enum

    @property
    def symbol(self) -> str:
        return "|" + ".".join(str(part) for part in self.path) + "|"


def _leaves(types: dict[str, dict[str, str]], record: str, root: str,
            list_lengths: dict[tuple[str | int, ...], int] | None = None
            ) -> tuple[list[_Leaf], dict[str, Any]]:
    """The scalar fields of a record (and any bounded list elements), plus a template value to fill them into."""
    found: list[_Leaf] = []
    lengths = list_lengths or {}

    def walk(ref: TypeRef, path: tuple[str | int, ...], depth: int) -> Any:
        if ref.kind == "struct" and depth < 4:
            return {name: walk(parse_type(text, types), (*path, name), depth + 1)
                    for name, text in sorted(types[ref.name].items())}
        if ref.kind in _SORTS:
            found.append(_Leaf(path, _SORTS[ref.kind], ref.values))
            return None
        if ref.kind == "list":
            count = lengths.get(path, 0)
            if count > 0 and ref.item is not None and depth < 4:
                return [walk(ref.item, (*path, index), depth + 1) for index in range(count)]
            return []
        return {}

    shape = walk(TypeRef("struct", name=record), (root,), 0)
    return found, shape


def _list_paths(types: dict[str, dict[str, str]], record: str) -> set[tuple[str | int, ...]]:
    """Every list-typed field path reachable from `input`."""
    found: set[tuple[str | int, ...]] = set()

    def walk(ref: TypeRef, path: tuple[str | int, ...], depth: int) -> None:
        if ref.kind == "struct" and depth < 4:
            for name, text in sorted(types[ref.name].items()):
                walk(parse_type(text, types), (*path, name), depth + 1)
        elif ref.kind == "list":
            found.add(path)

    walk(TypeRef("struct", name=record), ("input",), 0)
    return found


def _referenced_list_paths(types: dict[str, dict[str, str]], in_type: str, texts: tuple[str, ...]
                           ) -> list[tuple[str | int, ...]]:
    """Input list paths that appear in `texts`, capped to keep bounded instantiation small."""
    known = _list_paths(types, in_type)
    if not known:
        return []
    seen: list[tuple[str | int, ...]] = []
    for text in texts:
        try:
            tree = predicates.parse(text)
        except PreflightError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            parts: list[str] = []
            base: ast.AST = node
            while isinstance(base, ast.Attribute):
                parts.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name) and base.id == "input":
                path = ("input", *reversed(parts))
                if path in known and path not in seen:
                    seen.append(path)
    return seen[:_MAX_EXPANDED_LISTS]


def _schema(types: dict[str, dict[str, str]], ref: TypeRef) -> dict[str, Any]:
    if ref.kind == "int":
        return {"type": "integer", "minimum": -MAX_SAFE, "maximum": MAX_SAFE}
    if ref.kind == "float":
        return {"type": "number"}
    if ref.kind == "bool":
        return {"type": "boolean"}
    if ref.kind in ("string", "enum"):
        return {"type": "string", **({"enum": list(ref.values)} if ref.kind == "enum" else {})}
    if ref.kind == "list":
        return {"type": "array", "items": _schema(types, ref.item)}
    if ref.kind == "map":
        return {"type": "object", "additionalProperties": _schema(types, ref.item)}
    parsed = {name: parse_type(text, types) for name, text in types[ref.name].items()}
    return {"type": "object", "additionalProperties": False,
            "required": [name for name, sub in parsed.items() if not sub.optional],
            "properties": {name: _schema(types, sub) for name, sub in parsed.items()}}


def _number(value: int | float) -> str:
    exact = Fraction(str(value))
    size = abs(exact.numerator) if exact.denominator == 1 else \
        f"(/ {abs(exact.numerator)}.0 {exact.denominator}.0)"
    return f"(- {size})" if exact < 0 else str(size)


class _Lowering:
    """A predicate as an SMT-LIB term over the leaves. Strings are numbered: equality is all that is asked of them."""

    def __init__(self, leaves: list[_Leaf], list_lengths: dict[tuple[str | int, ...], int] | None = None,
                 strings: dict[str, int] | None = None,
                 bindings: dict[str, tuple[str | int, ...]] | None = None):
        self.leaves = {leaf.path: leaf for leaf in leaves}
        self.list_lengths = list_lengths or {}
        self.strings = strings if strings is not None else {}
        self.bindings = bindings or {}

    def _with_binding(self, name: str, path: tuple[str | int, ...]) -> _Lowering:
        return _Lowering(list(self.leaves.values()), self.list_lengths, self.strings, {**self.bindings, name: path})

    def _resolve_path(self, node: ast.AST) -> tuple[str | int, ...] | None:
        if isinstance(node, ast.Name):
            if node.id in self.bindings:
                return self.bindings[node.id]
            return None
        if isinstance(node, ast.Attribute):
            parts: list[str] = []
            base: ast.AST = node
            while isinstance(base, ast.Attribute):
                parts.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name):
                if base.id in self.bindings:
                    return (*self.bindings[base.id], *reversed(parts))
                return (base.id, *reversed(parts))
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and type(node.slice.value) is int:
            parent = self._resolve_path(node.value)
            if parent is not None and parent in self.list_lengths:
                index = node.slice.value
                length = self.list_lengths[parent]
                if index < 0:
                    index += length
                if 0 <= index < length:
                    return (*parent, index)
        return None

    def code(self, text: str) -> str:
        return str(self.strings.setdefault(text, len(self.strings) + 1))

    def condition(self, node: ast.AST) -> str:
        term, sort = self.lower(node)
        if sort != "Bool":
            raise _Unsupported
        return term

    def _numeric(self, node: ast.AST) -> tuple[str, str]:
        term, sort = self.lower(node)
        if sort not in ("Int", "Real"):
            raise _Unsupported
        return term, sort

    def _equal(self, left: ast.AST, right: ast.AST) -> str:
        (a, first), (b, second) = self.lower(left), self.lower(right)
        if first != second and not {first, second} <= {"Int", "Real"}:
            raise _Unsupported
        return f"(= {a} {b})"

    def lower(self, node: ast.AST) -> tuple[str, str]:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                return "true" if node.value else "false", "Bool"
            if isinstance(node.value, (int, float)):
                return _number(node.value), "Int" if isinstance(node.value, int) else "Real"
            if isinstance(node.value, str):
                return self.code(node.value), "Str"
        if isinstance(node, ast.Name):
            if node.id in ("true", "false"):
                return node.id, "Bool"
            if (path := self._resolve_path(node)) is not None and (leaf := self.leaves.get(path)):
                return leaf.symbol, leaf.sort
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            if (path := self._resolve_path(node)) is not None and (leaf := self.leaves.get(path)):
                return leaf.symbol, leaf.sort
        if isinstance(node, ast.BoolOp):
            op = "and" if isinstance(node.op, ast.And) else "or"
            return f"({op} {' '.join(self.condition(v) for v in node.values)})", "Bool"
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return f"(not {self.condition(node.operand)})", "Bool"
            term, sort = self._numeric(node.operand)
            return f"(- {term})", sort
        if isinstance(node, ast.BinOp):
            return self._binary(node)
        if isinstance(node, ast.Compare):
            return self._compare(node)
        if isinstance(node, ast.IfExp):
            (a, first), (b, second) = self.lower(node.body), self.lower(node.orelse)
            if first != second and not {first, second} <= {"Int", "Real"}:
                raise _Unsupported
            return f"(ite {self.condition(node.test)} {a} {b})", "Real" if "Real" in (first, second) else first
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            return self._call(node)
        raise _Unsupported

    def _binary(self, node: ast.BinOp) -> tuple[str, str]:
        (a, first), (b, second) = self._numeric(node.left), self._numeric(node.right)
        real = "Real" in (first, second)
        if type(node.op) in _ARITHMETIC:
            return f"({_ARITHMETIC[type(node.op)]} {a} {b})", "Real" if real else "Int"
        # SMT's division agrees with the evaluator's only for a divisor known to be positive.
        divisor = node.right.value if isinstance(node.right, ast.Constant) else None
        if isinstance(divisor, (int, float)) and divisor > 0:
            if isinstance(node.op, ast.Div):
                return f"(/ {a if first == 'Real' else f'(to_real {a})'} {b})", "Real"
            if not real and isinstance(node.op, (ast.FloorDiv, ast.Mod)):
                return f"({'div' if isinstance(node.op, ast.FloorDiv) else 'mod'} {a} {b})", "Int"
        raise _Unsupported

    def _compare(self, node: ast.Compare) -> tuple[str, str]:
        parts, left = [], node.left
        for op, right in zip(node.ops, node.comparators, strict=True):
            if type(op) in _ORDER:
                parts.append(f"({_ORDER[type(op)]} {self._numeric(left)[0]} {self._numeric(right)[0]})")
            elif isinstance(op, (ast.Eq, ast.NotEq)):
                same = self._equal(left, right)
                parts.append(same if isinstance(op, ast.Eq) else f"(not {same})")
            elif isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, (ast.List, ast.Tuple, ast.Set)) \
                    and right.elts:
                any_of = f"(or false {' '.join(self._equal(left, item) for item in right.elts)})"
                parts.append(any_of if isinstance(op, ast.In) else f"(not {any_of})")
            else:
                raise _Unsupported
            left = right
        return parts[0] if len(parts) == 1 else f"(and {' '.join(parts)})", "Bool"

    def _expand_comprehension(self, comp: ast.GeneratorExp | ast.ListComp
                              ) -> tuple[list[tuple[str, str, list[str]]], str]:
        if len(comp.generators) != 1 or not isinstance(comp.generators[0].target, ast.Name):
            raise _Unsupported
        gen = comp.generators[0]
        path = self._resolve_path(gen.iter)
        if path is None or path not in self.list_lengths:
            raise _Unsupported
        length = self.list_lengths[path]
        items: list[tuple[str, str, list[str]]] = []
        for index in range(length):
            child = self._with_binding(gen.target.id, (*path, index))
            conds = [child.condition(guard) for guard in gen.ifs]
            term, sort = child.lower(comp.elt)
            items.append((term, sort, conds))
        return items, gen.target.id

    def _call(self, node: ast.Call) -> tuple[str, str]:
        name = node.func.id
        if name == "implies" and len(node.args) == 2:
            return f"(=> {self.condition(node.args[0])} {self.condition(node.args[1])})", "Bool"
        if name == "abs" and len(node.args) == 1:
            term, sort = self._numeric(node.args[0])
            return f"(ite (>= {term} 0) {term} (- {term}))", sort
        if name == "len" and len(node.args) == 1:
            path = self._resolve_path(node.args[0])
            if path is not None and path in self.list_lengths:
                return str(self.list_lengths[path]), "Int"
            raise _Unsupported
        if name == "sum" and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, (ast.GeneratorExp, ast.ListComp)):
                items, _ = self._expand_comprehension(arg)
                if not items:
                    return "0", "Int"
                real = any(sort == "Real" for _, sort, _ in items)
                if any(sort not in ("Int", "Real") for _, sort, _ in items):
                    raise _Unsupported
                zero = "0.0" if real else "0"
                terms = []
                for term, _, conds in items:
                    if conds:
                        guard = conds[0] if len(conds) == 1 else f"(and {' '.join(conds)})"
                        terms.append(f"(ite {guard} {term} {zero})")
                    else:
                        terms.append(term)
                return (terms[0] if len(terms) == 1 else f"(+ {' '.join(terms)})"), "Real" if real else "Int"
            path = self._resolve_path(arg)
            if path is not None and path in self.list_lengths:
                length = self.list_lengths[path]
                if length == 0:
                    return "0", "Int"
                leaves = [self.leaves.get((*path, i)) for i in range(length)]
                if any(leaf is None or leaf.sort not in ("Int", "Real") for leaf in leaves):
                    raise _Unsupported
                real = any(leaf.sort == "Real" for leaf in leaves if leaf is not None)
                terms = [leaf.symbol for leaf in leaves if leaf is not None]
                return (terms[0] if len(terms) == 1 else f"(+ {' '.join(terms)})"), "Real" if real else "Int"
            raise _Unsupported
        if name in ("all", "any") and len(node.args) == 1 \
                and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp)):
            items, _ = self._expand_comprehension(node.args[0])
            if any(sort != "Bool" for _, sort, _ in items):
                raise _Unsupported
            if not items:
                return ("true" if name == "all" else "false"), "Bool"
            clauses = []
            for term, _, conds in items:
                if conds:
                    guard = conds[0] if len(conds) == 1 else f"(and {' '.join(conds)})"
                    clauses.append(f"(=> {guard} {term})" if name == "all" else f"(and {guard} {term})")
                else:
                    clauses.append(term)
            op = "and" if name == "all" else "or"
            return (clauses[0] if len(clauses) == 1 else f"({op} {' '.join(clauses)})"), "Bool"
        if name in ("min", "max") and len(node.args) >= 2:
            terms = [self._numeric(a) for a in node.args]
            best = terms[0][0]
            for term, _ in terms[1:]:
                best = f"(ite ({'<=' if name == 'min' else '>='} {best} {term}) {best} {term})"
            return best, "Real" if any(s == "Real" for _, s in terms) else "Int"
        if name in ("min", "max") and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, (ast.GeneratorExp, ast.ListComp)):
                items, _ = self._expand_comprehension(arg)
                if not items or any(conds or sort not in ("Int", "Real") for _, sort, conds in items):
                    raise _Unsupported
                best = items[0][0]
                for term, _, _ in items[1:]:
                    best = f"(ite ({'<=' if name == 'min' else '>='} {best} {term}) {best} {term})"
                return best, "Real" if any(sort == "Real" for _, sort, _ in items) else "Int"
            path = self._resolve_path(arg)
            if path is not None and path in self.list_lengths and self.list_lengths[path] >= 1:
                leaves = [self.leaves.get((*path, i)) for i in range(self.list_lengths[path])]
                if any(leaf is None or leaf.sort not in ("Int", "Real") for leaf in leaves):
                    raise _Unsupported
                best = leaves[0].symbol  # type: ignore[union-attr]
                for leaf in leaves[1:]:
                    best = f"(ite ({'<=' if name == 'min' else '>='} {best} {leaf.symbol}) {best} {leaf.symbol})"  # type: ignore[union-attr]
                return best, "Real" if any(leaf.sort == "Real" for leaf in leaves if leaf is not None) else "Int"
        raise _Unsupported


def _conjuncts(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return [c for value in node.values for c in _conjuncts(value)]
    return [node]


def _lowered(lowering: _Lowering, texts: tuple[str, ...]) -> tuple[list[str], bool]:
    """(terms, whether every conjunct could be expressed)."""
    terms, whole = [], True
    for text in texts:
        for node in _conjuncts(predicates.parse(text).body):
            try:
                terms.append(lowering.condition(node))
            except _Unsupported:
                whole = False
    return terms, whole


def _filled(shape: Any, path: tuple[str | int, ...], value: Any) -> None:
    target = shape
    for part in path[1:-1]:
        target = target[part]
    target[path[-1]] = value


def _value(leaf: _Leaf, text: str | None, strings: dict[int, str]) -> Any:
    if leaf.sort == "Bool":
        return text == "True"
    if leaf.sort == "Str":
        if text is None:
            return leaf.values[0] if leaf.values else ""
        return strings.get(int(text), f"s{text}")
    if text is None:
        return 0 if leaf.sort == "Int" else 0.0
    return int(text) if leaf.sort == "Int" else float(Fraction(text.rstrip("?")))


def _candidates(leaf: _Leaf, constants: set[int], strings: dict[str, int]) -> list[Any]:
    if leaf.sort == "Bool":
        return [True, False]
    if leaf.sort == "Str":
        return list(leaf.values) or [*strings, "x"]
    found = sorted({-1, 0, 1, 2} | {c + d for c in constants for d in (-1, 0, 1)}, key=abs)
    found = [v for v in found if abs(v) <= MAX_SAFE]
    for edge in (MAX_SAFE, -MAX_SAFE):
        if edge not in found:
            found.append(edge)
    return [v if leaf.sort == "Int" else float(v) for v in found]


def _solve_instance(types: dict[str, dict[str, str]], in_type: str, out_type: str,
                    preconditions: tuple[str, ...], post: tuple[str, ...], *,
                    list_lengths: dict[tuple[str | int, ...], int] | None = None,
                    enforce_wire_bounds: bool = True,
                    overflow_only: bool = False) -> tuple[list[dict[str, Any]], bool]:
    try:
        inputs, shape = _leaves(types, in_type, "input", list_lengths)
        outputs, _ = _leaves(types, out_type, "output")
        schema = _schema(types, TypeRef("struct", name=in_type))
        lowering = _Lowering(inputs + outputs, list_lengths)
        required, whole_domain = _lowered(lowering, preconditions)
        claimed_base, whole_claim = _lowered(lowering, post)
    except (PreflightError, KeyError, ValueError, RecursionError):
        return [], False
    if not claimed_base:
        return [], False
    if overflow_only and not any(leaf.sort == "Int" for leaf in outputs):
        return [], True

    def domain(leaf: _Leaf) -> list[str]:
        if not leaf.values:
            return []
        return [f"(or false {' '.join(f'(= {leaf.symbol} {lowering.code(v)})' for v in leaf.values)})"]

    def wire_bounds(leaf: _Leaf) -> list[str]:
        if enforce_wire_bounds and leaf.sort == "Int":
            return [f"(<= {_number(-MAX_SAFE)} {leaf.symbol} {_number(MAX_SAFE)})"]
        return []

    unbounded_claimed = [*claimed_base, *(term for leaf in outputs for term in domain(leaf))]
    claimed = [*unbounded_claimed, *(term for leaf in outputs for term in wire_bounds(leaf))]
    required += [term for leaf in inputs for term in domain(leaf)]

    def declare(leaf: _Leaf, prefix: str = "") -> str:
        symbol = leaf.symbol if not prefix else f"|{prefix}{leaf.symbol.strip('|')}|"
        return f"(declare-const {symbol} {'Int' if leaf.sort == 'Str' else leaf.sort})"

    def asserts(terms: list[str]) -> str:
        return "".join(f"(assert {t})" for t in terms)

    body = f"(not (and true {' '.join(claimed)}))"
    if outputs:
        bound = " ".join(f"({leaf.symbol} {'Int' if leaf.sort == 'Str' else leaf.sort})" for leaf in outputs)
        body = f"(forall ({bound}) {body})"

    # For overflow_only, require that a mathematical output DOES satisfy postconditions without wire bounds,
    # while NO wire-valid output satisfies them. This cleanly separates wire overflow from logic contradictions.
    skolem_decls = ""
    skolem_asserts: list[str] = []
    if overflow_only and outputs:
        skolem_decls = "".join(declare(leaf, "u.") for leaf in outputs)
        for term in unbounded_claimed:
            renamed = term
            for leaf in outputs:
                renamed = renamed.replace(leaf.symbol, f"|u.{leaf.symbol.strip('|')}|")
            skolem_asserts.append(renamed)

    ranges = _OVERFLOW_RANGES if overflow_only else _RANGES
    queries = [asserts([*required, *skolem_asserts,
                        *(f"(<= {_number(low)} {leaf.symbol} {_number(high)})"
                          for leaf in inputs if leaf.sort in ("Int", "Real")), body])
               for low, high in ranges]

    def allowed(value: dict[str, Any]) -> bool:
        return not violations(value, schema) and all(predicates.evaluate(p, value) for p in preconditions)

    def build(choose) -> dict[str, Any]:
        value = _copy(shape)
        for leaf in inputs:
            _filled(value, leaf.path, choose(leaf))
        return value

    constants = {int(n.value) for text in (*preconditions, *post) for n in ast.walk(predicates.parse(text))
                 if isinstance(n, ast.Constant) and type(n.value) in (int, float) and abs(n.value) <= MAX_SAFE}
    pools = [_candidates(leaf, constants, lowering.strings) for leaf in inputs]
    total = 1
    for pool in pools:
        total *= len(pool)
    if total <= 4 * _SAMPLES:
        combos = list(itertools.product(*pools))
    else:
        chooser = random.Random(0)  # the same inputs every time
        combos = [tuple(chooser.choice(pool) for pool in pools) for _ in range(4 * _SAMPLES)]
    # When checking overflow specifically, ensure wire-boundary combos are always tried first in samples.
    if overflow_only and inputs:
        edge_pools = [[v for v in (MAX_SAFE, -MAX_SAFE, 2, -2, 1, 0) if v in pool] or pool[:2] for pool in pools]
        edge_combos = list(itertools.islice(itertools.product(*edge_pools), _SAMPLES // 2))
        combos = [*edge_combos, *combos]
    samples, scripts = [], []
    seen_samples: set[str] = set()
    for combo in combos:
        chosen = dict(zip((leaf.path for leaf in inputs), combo, strict=True))
        value = build(lambda leaf, chosen=chosen: chosen[leaf.path])
        if len(samples) < _SAMPLES and allowed(value):
            key = canonical_jcs(value)
            if key in seen_samples:
                continue
            seen_samples.add(key)
            samples.append(value)
            scripts.append(asserts([
                f"(= {leaf.symbol} {_term(leaf, chosen[leaf.path], lowering)})" for leaf in inputs]))

    try:
        request: dict[str, Any] = {
            "op": "witness",
            "declarations": "".join(declare(leaf) for leaf in inputs) + skolem_decls,
            "outputs": "".join(declare(leaf) for leaf in outputs),
            "queries": queries,
            "claimed": asserts(claimed),
            "samples": scripts,
        }
        if overflow_only:
            request["unbounded"] = asserts(unbounded_claimed)
        reply = z3_worker.solve(request, 60)
    except ToolchainFault:
        return [], False
    strings = {code: text for text, code in lowering.strings.items()}
    found, unread = {}, False
    for model in reply.get("models", []):
        try:
            value = build(lambda leaf, model=model: _value(leaf, model.get(leaf.symbol.strip("|")), strings))
        except (ValueError, ZeroDivisionError):  # a value the solver wrote in a form that is not a number
            unread = True
            continue
        if allowed(value):
            found.setdefault(canonical_jcs(value), value)
    for index in reply.get("samples", []):
        found.setdefault(canonical_jcs(samples[index]), samples[index])
    complete = whole_domain and whole_claim and not unread and not reply.get("undecided")
    return list(found.values())[:3], complete


@lru_cache(maxsize=256)
def _cached_no_output(types_json: str, in_type: str, out_type: str, preconditions: tuple[str, ...],
                      post: tuple[str, ...], enforce_wire_bounds: bool) -> tuple[tuple[str, ...], bool]:
    types = json.loads(types_json)
    found, complete = _solve_instance(
        types, in_type, out_type, preconditions, post, enforce_wire_bounds=enforce_wire_bounds)
    if found or complete:
        return tuple(canonical_jcs(v) for v in found), complete
    list_paths = _referenced_list_paths(types, in_type, post)
    if list_paths:
        for count in (2, 1):
            bounded, _ = _solve_instance(
                types, in_type, out_type, preconditions, post,
                list_lengths={path: count for path in list_paths},
                enforce_wire_bounds=enforce_wire_bounds)
            if bounded:
                return tuple(canonical_jcs(v) for v in bounded), False
    return (), False


@lru_cache(maxsize=256)
def _cached_wire_overflow(types_json: str, in_type: str, out_type: str, preconditions: tuple[str, ...],
                          post: tuple[str, ...]) -> tuple[str, ...]:
    types = json.loads(types_json)
    found, complete = _solve_instance(
        types, in_type, out_type, preconditions, post, enforce_wire_bounds=True, overflow_only=True)
    if found:
        return tuple(canonical_jcs(v) for v in found)
    list_paths = _referenced_list_paths(types, in_type, post)
    if list_paths and not complete:
        for count in (2, 1):
            bounded, _ = _solve_instance(
                types, in_type, out_type, preconditions, post,
                list_lengths={path: count for path in list_paths},
                enforce_wire_bounds=True, overflow_only=True)
            if bounded:
                return tuple(canonical_jcs(v) for v in bounded)
    return ()


def no_output_inputs(types: dict[str, dict[str, str]], in_type: str, out_type: str,
                     preconditions: tuple[str, ...], postconditions: tuple[str, ...],
                     *, enforce_wire_bounds: bool = True
                     ) -> tuple[list[dict[str, Any]], bool]:
    """(up to a few inputs the preconditions allow for which no output satisfies the postconditions, whether the
    question was put and answered in full)."""
    post = tuple(p for p in postconditions if "output" in p)
    if not post:
        return [], True
    encoded, complete = _cached_no_output(
        canonical_jcs(types), in_type, out_type, tuple(preconditions), post, enforce_wire_bounds)
    return [json.loads(v) for v in encoded], complete


def wire_overflow_witnesses(types: dict[str, dict[str, str]], in_type: str, out_type: str,
                            preconditions: tuple[str, ...], postconditions: tuple[str, ...]
                            ) -> list[dict[str, Any]]:
    """Allowed inputs whose postconditions have a mathematical solution, but EVERY solution exceeds ±(2^53 - 1)."""
    post = tuple(p for p in postconditions if "output" in p)
    if not post:
        return []
    encoded = _cached_wire_overflow(canonical_jcs(types), in_type, out_type, tuple(preconditions), post)
    return [json.loads(v) for v in encoded]


def _copy(shape: Any) -> Any:
    if isinstance(shape, dict):
        return {k: _copy(v) for k, v in shape.items()}
    return [_copy(v) for v in shape] if isinstance(shape, list) else shape


def _term(leaf: _Leaf, value: Any, lowering: _Lowering) -> str:
    if leaf.sort == "Bool":
        return "true" if value else "false"
    return lowering.code(value) if leaf.sort == "Str" else _number(value)
