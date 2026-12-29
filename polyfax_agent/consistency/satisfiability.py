"""Inputs for which a unit's postconditions admit no output at all. Zero model calls.

Postconditions are judged on every successful result. An input that the preconditions allow, that the unit does
not refuse and that no output satisfies is therefore one that no implementation can pass. The solver is asked for
such an input: `input` with `pre(input)` and, for every `output`, `not post(input, output)`. Where that quantified
question is beyond it (a product of two inputs, say), concrete inputs near the stated constants are tried instead.

A predicate the lowering cannot express is left out. Leaving out a postcondition only allows more outputs, so what
is found stays true. A precondition left out would widen the inputs, so every input found is evaluated against all
of them before it is reported. Whenever something was left out or left undecided and nothing was found, the answer
says so: "none found" is not "there is none".
"""

from __future__ import annotations

import ast
import itertools
import random
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from polyfax_agent.emitters.model import MAX_SAFE, TypeRef, parse_type, violations
from polyfax_agent.sandbox import z3_worker
from polyfax_agent.schemas.errors import PreflightError, ToolchainFault
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import predicates

# Small and positive first: an input a unit refuses is more often zero or negative, and an example is easier to read.
_RANGES = ((1, 1000), (0, 1000), (-1000, 1000), (-MAX_SAFE, MAX_SAFE))
_SAMPLES = 200
_SORTS = {"int": "Int", "float": "Real", "bool": "Bool", "string": "Str", "enum": "Str"}
_ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}
_ORDER = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


class _Unsupported(Exception):
    pass


@dataclass(frozen=True)
class _Leaf:
    path: tuple[str, ...]  # ("input", "bucket", "tokens")
    sort: str  # Int Real Bool Str
    values: tuple[str, ...] = ()  # of an enum

    @property
    def symbol(self) -> str:
        return "|" + ".".join(self.path) + "|"


def _leaves(types: dict[str, dict[str, str]], record: str, root: str) -> tuple[list[_Leaf], dict[str, Any]]:
    """The scalar fields of a record, and a value of it with every list and map empty, to fill the scalars into."""
    found: list[_Leaf] = []

    def walk(ref: TypeRef, path: tuple[str, ...], depth: int) -> Any:
        if ref.kind == "struct" and depth < 4:
            return {name: walk(parse_type(text, types), (*path, name), depth + 1)
                    for name, text in sorted(types[ref.name].items())}
        if ref.kind in _SORTS:
            found.append(_Leaf(path, _SORTS[ref.kind], ref.values))
            return None
        return [] if ref.kind == "list" else {}

    shape = walk(TypeRef("struct", name=record), (root,), 0)
    return found, shape


def _schema(types: dict[str, dict[str, str]], ref: TypeRef) -> dict[str, Any]:
    if ref.kind == "int":
        return {"type": "integer"}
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

    def __init__(self, leaves: list[_Leaf]):
        self.leaves = {leaf.path: leaf for leaf in leaves}
        self.strings: dict[str, int] = {}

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
        if isinstance(node, ast.Name) and node.id in ("true", "false"):
            return node.id, "Bool"
        if isinstance(node, ast.Attribute):
            path, base = [], node
            while isinstance(base, ast.Attribute):
                path.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name) and (leaf := self.leaves.get((base.id, *reversed(path)))):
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

    def _call(self, node: ast.Call) -> tuple[str, str]:
        name = node.func.id
        if name == "implies" and len(node.args) == 2:
            return f"(=> {self.condition(node.args[0])} {self.condition(node.args[1])})", "Bool"
        if name == "abs" and len(node.args) == 1:
            term, sort = self._numeric(node.args[0])
            return f"(ite (>= {term} 0) {term} (- {term}))", sort
        if name in ("min", "max") and len(node.args) >= 2:
            terms = [self._numeric(a) for a in node.args]
            best = terms[0][0]
            for term, _ in terms[1:]:
                best = f"(ite ({'<=' if name == 'min' else '>='} {best} {term}) {best} {term})"
            return best, "Real" if any(s == "Real" for _, s in terms) else "Int"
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


def _filled(shape: Any, path: tuple[str, ...], value: Any) -> None:
    for part in path[1:-1]:
        shape = shape[part]
    shape[path[-1]] = value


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
    return [v if leaf.sort == "Int" else float(v) for v in found if abs(v) <= MAX_SAFE]


def no_output_inputs(types: dict[str, dict[str, str]], in_type: str, out_type: str,
                     preconditions: tuple[str, ...], postconditions: tuple[str, ...]
                     ) -> tuple[list[dict[str, Any]], bool]:
    """(up to a few inputs the preconditions allow for which no output satisfies the postconditions, whether the
    question was put and answered in full)."""
    post = tuple(p for p in postconditions if "output" in p)
    if not post:
        return [], True
    try:
        inputs, shape = _leaves(types, in_type, "input")
        outputs, _ = _leaves(types, out_type, "output")
        schema = _schema(types, TypeRef("struct", name=in_type))
        lowering = _Lowering(inputs + outputs)
        required, whole_domain = _lowered(lowering, preconditions)
        claimed, whole_claim = _lowered(lowering, post)
    except (PreflightError, KeyError, ValueError, RecursionError):
        return [], False
    if not claimed:
        return [], False

    def domain(leaf: _Leaf) -> list[str]:
        if not leaf.values:
            return []
        return [f"(or false {' '.join(f'(= {leaf.symbol} {lowering.code(v)})' for v in leaf.values)})"]

    claimed += [term for leaf in outputs for term in domain(leaf)]
    required += [term for leaf in inputs for term in domain(leaf)]

    def declare(leaf: _Leaf) -> str:
        return f"(declare-const {leaf.symbol} {'Int' if leaf.sort == 'Str' else leaf.sort})"

    def asserts(terms: list[str]) -> str:
        return "".join(f"(assert {t})" for t in terms)

    body = f"(not (and true {' '.join(claimed)}))"
    if outputs:
        bound = " ".join(f"({leaf.symbol} {'Int' if leaf.sort == 'Str' else leaf.sort})" for leaf in outputs)
        body = f"(forall ({bound}) {body})"
    queries = [asserts([*required, *(f"(<= {_number(low)} {leaf.symbol} {_number(high)})"
                                     for leaf in inputs if leaf.sort in ("Int", "Real")), body])
               for low, high in _RANGES]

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
    samples, scripts = [], []
    for combo in combos:
        chosen = dict(zip((leaf.path for leaf in inputs), combo, strict=True))
        value = build(lambda leaf, chosen=chosen: chosen[leaf.path])
        if len(samples) < _SAMPLES and allowed(value):
            samples.append(value)
            scripts.append(asserts([
                f"(= {leaf.symbol} {_term(leaf, chosen[leaf.path], lowering)})" for leaf in inputs]))

    try:
        reply = z3_worker.solve({
            "op": "witness", "declarations": "".join(declare(leaf) for leaf in inputs),
            "outputs": "".join(declare(leaf) for leaf in outputs), "queries": queries,
            "claimed": asserts(claimed), "samples": scripts}, 60)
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


def _copy(shape: Any) -> Any:
    if isinstance(shape, dict):
        return {k: _copy(v) for k, v in shape.items()}
    return list(shape) if isinstance(shape, list) else shape


def _term(leaf: _Leaf, value: Any, lowering: _Lowering) -> str:
    if leaf.sort == "Bool":
        return "true" if value else "false"
    return lowering.code(value) if leaf.sort == "Str" else _number(value)
