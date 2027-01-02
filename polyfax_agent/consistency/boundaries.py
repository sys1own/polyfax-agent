"""Which edges of a unit's contract its locked cases never touch. Zero model calls.

A body that says `<` where the contract says `<=` differs on one input only: the one where both sides are equal.
The same holds for a returned literal that no case ever sees. So before a pack is locked, each comparison the
contract states (in a predicate, or spelled out in the spec) needs a case on every side of it that the
preconditions allow; numeric inputs need zero and more than two values; enums, booleans, error codes and status
fields need to be told apart.
"""

from __future__ import annotations

import ast
import re
from functools import lru_cache
from typing import Any

from polyfax_agent.sandbox import z3_worker
from polyfax_agent.schemas.errors import PreflightError, ToolchainFault
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import predicates

_MAX_GAPS = 10
_DISTINCT_VALUES = 3  # every numeric input takes at least this many
_ORDERED = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
_EQUALITY = {ast.Eq: "==", ast.NotEq: "!="}
# Which side of equality an operator admits: below (-1), equal (0), above (1).
_ADMITS = {"<": {-1}, "<=": {-1, 0}, ">": {1}, ">=": {0, 1}, "==": {0}, "!=": {-1, 1}}
_CALLS = frozenset({"len", "abs", "min", "max", "sum"})
_TERM = r"(?:input\.)?[A-Za-z_]\w*|\d+"
_EXPRESSION = rf"(?:{_TERM})(?:\s*[+\-*]\s*(?:{_TERM}))*"
_SPOKEN = re.compile(rf"(?<![\w.])({_EXPRESSION})\s*(<=|>=|==|!=|≤|≥|<|>)\s*(?=({_EXPRESSION})(?![\w(]|\.\w))")


def _fields(types: dict[str, dict[str, str]], record: str, prefix: str = "", depth: int = 0) -> dict[str, str]:
    """Every scalar field of a record as dotted path -> type, with the optional mark removed."""
    found: dict[str, str] = {}
    for name, kind in types.get(record, {}).items():
        kind = str(kind).removesuffix("?")
        if kind in types and depth < 3:
            found.update(_fields(types, kind, f"{prefix}{name}.", depth + 1))
        else:
            found[f"{prefix}{name}"] = kind
    return found


def _element_fields(types: dict[str, dict[str, str]], record: str, prefix: str = "", depth: int = 0
                    ) -> list[tuple[str, str]]:
    """(list field, numeric field of the records it holds) for every list of records the input carries."""
    found: list[tuple[str, str]] = []
    for name, kind in types.get(record, {}).items():
        kind = str(kind).removesuffix("?")
        if kind.startswith("[") and kind.endswith("]") and kind[1:-1] in types:
            found += [(f"{prefix}{name}", path) for path, inner in _fields(types, kind[1:-1]).items()
                      if inner in ("int", "float")]
        elif kind in types and depth < 3:
            found += _element_fields(types, kind, f"{prefix}{name}.", depth + 1)
    return found


def _zero_everywhere(pairs: list[tuple[str, str]], inputs: list[dict]) -> list[str]:
    """A number inside a list's records that is 0 in every case: there, adding and subtracting it look alike."""
    gaps = []
    for path, inner in pairs:
        numbers = []
        for value in inputs:
            items = _lookup(value, path)
            numbers += [_lookup(item, inner) for item in items] if isinstance(items, list) else []
        if numbers and all(n == 0 for n in numbers):
            gaps.append(f"a case where some item of {path} has {inner} other than 0 (it is 0 in every case)")
    return gaps


def _lookup(value: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _input_only(node: ast.AST) -> bool:
    """An arithmetic expression over `input` and constants, so a case's input alone decides it."""
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id != "input" and child.id not in _CALLS:
            return False
        if isinstance(child, (ast.GeneratorExp, ast.ListComp, ast.Compare, ast.BoolOp, ast.IfExp)):
            return False
        if isinstance(child, ast.Constant) and not isinstance(child.value, (int, float, str)):
            return False
    return True


def _comparisons(tree: ast.AST) -> list[tuple[str, str, str]]:
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        left = node.left
        for op, right in zip(node.ops, node.comparators, strict=True):
            symbol = _ORDERED.get(type(op)) or _EQUALITY.get(type(op))
            if symbol and _input_only(left) and _input_only(right):
                found.append((ast.unparse(left), symbol, ast.unparse(right)))
            left = right
    return found


def _spoken(spec: str, numeric: set[str]) -> list[tuple[str, str, str]]:
    """Comparisons written out in the spec, such as `used + amount <= limit`, over numeric input fields."""
    def lift(text: str) -> str | None:
        def name(match: re.Match[str]) -> str:
            return f"input.{match.group(1)}"

        lifted = re.sub(r"(?:input\.)?\b([A-Za-z_]\w*)", name, text)
        return lifted if all(n in numeric for n in re.findall(r"input\.(\w+)", lifted)) else None

    found, position = [], 0
    while match := _SPOKEN.search(spec, position):
        position = match.start(3)  # the right side may open the next comparison, as in `1 <= length <= 512`
        before = spec[:match.start()].rstrip()
        after = spec[match.end(2):].lstrip()[len(match.group(3)):].lstrip()
        if before.endswith(("+", "-", "*", "/", "%")) or after.startswith(("/", "%")):
            continue  # part of a larger expression this cannot read
        left, right = lift(match.group(1)), lift(match.group(3))
        if left and right and "input." in left + right:
            found.append((left, {"≤": "<=", "≥": ">="}.get(match.group(2), match.group(2)), right))
    return found


@lru_cache(maxsize=2048)
def _satisfiable(declarations: str, script: str) -> bool:
    try:
        reply = z3_worker.solve({"op": "check", "declarations": declarations, "smt2": script}, 30)
    except ToolchainFault:
        return False  # what cannot be shown possible is not demanded
    return reply.get("status") != "unsat"


def _input_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name) and cur.id == "input" and len(parts) >= 2:
        return list(reversed(parts))
    return None


class _Lengths(ast.NodeTransformer):
    """Lift len(x) and nested input.a.b paths into single-level input attributes that predicates.to_smt2 accepts."""

    def __init__(self):
        self.symbols: set[str] = set()

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if not (isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1):
            return node
        name = f"len_{ast.unparse(node.args[0]).encode().hex()}"
        self.symbols.add(f"input_{name}")
        return ast.Attribute(value=ast.Name(id="input", ctx=ast.Load()), attr=name, ctx=ast.Load())

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        chain = _input_chain(node)
        if chain is not None:
            return ast.Attribute(value=ast.Name(id="input", ctx=ast.Load()), attr="__".join(chain), ctx=ast.Load())
        return self.generic_visit(node)


def _lowered(text: str) -> tuple[str, set[str], set[str]]:
    """to_smt2 over `text` with its lengths and nested input paths lifted: the term, its symbols, and length symbols."""
    lengths = _Lengths()
    try:
        tree = lengths.visit(ast.parse(text.strip(), mode="eval"))
    except SyntaxError as exc:
        raise PreflightError(f"unparseable predicate: {text!r}") from exc
    term, used = predicates.to_smt2(ast.unparse(tree))
    return term, used, used & lengths.symbols


class _Domain:
    """What the preconditions leave reachable."""

    def __init__(self, preconditions: tuple[str, ...], fields: dict[str, str]):
        self.terms: list[str] = []
        self.symbols: set[str] = set()
        self.lengths: set[str] = set()
        self.floats = {f"input_{p.replace('.', '__')}" for p, kind in fields.items() if kind == "float"}
        for text in preconditions:
            try:
                term, used, lengths = _lowered(text)
            except PreflightError:
                continue
            self.terms.append(term)
            self.symbols |= used
            self.lengths |= lengths

    def allows(self, query: str) -> bool:
        """Whether some input meets the preconditions and `query`, a predicate over input."""
        try:
            term, used, lengths = _lowered(query)
        except PreflightError:
            return True
        if not used & self.symbols and not lengths:
            return True
        declarations = "".join(f"(declare-const {s} {'Real' if s in self.floats else 'Int'})"
                               for s in sorted(used | self.symbols))
        floor = [f"(>= {s} 0)" for s in sorted(self.lengths | lengths)]
        return _satisfiable(declarations, "".join(f"(assert {t})" for t in [*floor, *self.terms, term]))


def _bare(text: str) -> str:
    return text.replace("input.", "")


_LEN_CALL = re.compile(r"^len\(input\.[\w.]+\)$")
_MAX_LEN_FIXTURE = 16


def _is_large_len_cap(left: str, right: str) -> bool:
    """A large collection-length ceiling (e.g. len(input.items) <= 1000) cannot be materialized as a JSON case."""
    for expr, other in ((left, right), (right, left)):
        if _LEN_CALL.match(expr.strip()) and other.strip().isdigit() and int(other.strip()) > _MAX_LEN_FIXTURE:
            return True
    return False


def _comparison_gaps(spec: Any, fields: dict[str, str], inputs: list[dict], domain: _Domain) -> list[str]:
    numeric = {p for p, kind in fields.items() if kind in ("int", "float")}
    stated: list[tuple[str, str, str]] = []
    for text in (*spec.preconditions, *spec.postconditions, *spec.invariants):
        stated += _comparisons(predicates.parse(text))
    stated += _spoken(spec.spec, numeric)

    # A top-level precondition comparison rules out the other side of the same pair.
    admitted: dict[tuple[str, str], set[int]] = {}
    for text in spec.preconditions:
        body = predicates.parse(text).body
        conjuncts = body.values if isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And) else [body]
        for node in conjuncts:
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                for left, symbol, right in _comparisons(node):
                    admitted[left, right] = admitted.get((left, right), {-1, 0, 1}) & _ADMITS[symbol]
                    admitted[right, left] = admitted.get((right, left), {-1, 0, 1}) & {-s for s in _ADMITS[symbol]}

    gaps, seen = [], set()
    for left, symbol, right in stated:
        pair = tuple(sorted((left, right)))
        ordered = symbol in ("<", "<=", ">", ">=")
        if "input." not in left + right or (pair, ordered) in seen or _is_large_len_cap(left, right):
            continue
        seen.add((pair, ordered))
        probes = {-1: "<", 0: "==", 1: ">"} if ordered else {0: "==", 1: "!="}
        covered = {side for side, probe in probes.items() for value in inputs
                   if predicates.evaluate(f"({left}) {probe} ({right})", value)}
        if not covered:
            continue  # not something these inputs can decide, such as a comparison of unrelated types
        allowed = admitted.get((left, right), {-1, 0, 1})
        if not ordered:
            allowed = {0, 1} if allowed == {-1, 0, 1} else {0 if 0 in allowed else 1}
        for side, probe in probes.items():
            if side in allowed and side not in covered and domain.allows(f"({left}) {probe} ({right})"):
                gaps.append(f"a case with {_bare(left)} {probe} {_bare(right)}")
    return gaps


def _input_gaps(fields: dict[str, str], inputs: list[dict], domain: _Domain,
                short: dict[str, list[float]] | None = None) -> list[str]:
    """`short`, when given, collects the values already used by each number that has too few of them."""
    gaps = []
    for path, kind in fields.items():
        values = [v for v in (_lookup(value, path) for value in inputs) if v is not None]
        if kind in ("int", "float"):
            numbers = {v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)}
            if 0 not in numbers and domain.allows(f"input.{path} == 0"):
                gaps.append(f"a case with {path} == 0")
            if len(numbers) < _DISTINCT_VALUES:
                other = " and ".join(f"input.{path} != {v}" for v in sorted(numbers)) or f"input.{path} == 0"
                if domain.allows(other):
                    used = sorted(numbers)
                    gaps.append(f"at least 3 different values of {path} (it has {len(numbers)}: {canonical_jcs(used)})")
                    if short is not None:
                        short[path] = used
        elif kind == "bool" or kind.startswith("enum:"):
            choices = [True, False] if kind == "bool" else kind[5:].split("|")
            missing = [c for c in choices if c not in values]
            if missing:
                gaps.append(f"cases with {path} = {', '.join(canonical_jcs(c) for c in missing)}")
    return gaps


def _literal_jcs(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, bool, str)):
        return canonical_jcs(node.value)
    if isinstance(node, ast.Name):
        if node.id == "true":
            return "true"
        if node.id == "false":
            return "false"
        if node.id == "null":
            return "null"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        if isinstance(node.operand.value, (int, float)) and not isinstance(node.operand.value, bool):
            return canonical_jcs(-node.operand.value)
    return None


def _is_fixed_output(spec: Any, path: str, value_jcs: str) -> bool:
    """Whether `spec` already constrains output `path` to the single value `value_jcs` via postcondition or prose."""
    target = f"output.{path}"
    for text in (*spec.postconditions, *spec.invariants):
        try:
            body = predicates.parse(text).body
        except PreflightError:
            continue
        conjuncts = body.values if isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And) else [body]
        for node in conjuncts:
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                left, right = node.left, node.comparators[0]
                if ast.unparse(left) == target and _literal_jcs(right) == value_jcs:
                    return True
                if ast.unparse(right) == target and _literal_jcs(left) == value_jcs:
                    return True
    val_raw = value_jcs.strip('"')
    val_pat = re.escape(val_raw)
    names = [path]
    if "." in path:
        names.append(path.rsplit(".", 1)[1])
    for name in names:
        npat = re.escape(name)
        if re.search(rf"\b{npat}\b[^.;\n]*\balways\b|\balways\b[^.;\n]*\b{npat}\b", spec.spec, re.I):
            return True
        if re.search(
            rf"\bonly\s+(?:supported\s+|valid\s+|allowed\s+)?(?:output\.)?{npat}\s*(?:==|=|is\s+)?[\"']?{val_pat}(?!\w|\.\d)",
            spec.spec,
            re.I,
        ):
            return True
        if re.search(
            rf"\b(?:output\.)?{npat}\s+(?:must\s+be|is\s+(?:fixed\s+(?:to|at)|strictly|always|equal\s+to)|"
            rf"can\s+only\s+be|may\s+only\s+be|supports\s+only)\s+[\"']?{val_pat}(?!\w|\.\d)",
            spec.spec,
            re.I,
        ):
            return True
        if re.search(
            rf"(?<!\w)[\"']?{val_pat}(?!\w|\.\d)\s+is\s+the\s+only\s+(?:supported\s+|valid\s+|allowed\s+)?{npat}\b",
            spec.spec,
            re.I,
        ):
            return True
    return False


def _output_gaps(spec: Any, outputs: dict[str, str], errors: tuple[str, ...], cases: list[dict],
                 passed_on: tuple[tuple[str, tuple[str, ...]], ...] = ()) -> list[str]:
    raised = {c["expect"].get("err") for c in cases}
    gaps = [f"a case that expects the error {code}" for code in errors if code not in raised]
    for callee, codes in passed_on:  # the callee's own cases pin each code: this unit shows only that it hands one on
        if not raised.intersection(codes):
            others = f" (or another that {callee} passes on: {', '.join(codes[1:])})" if codes[1:] else ""
            gaps.append(f"a case that expects the error {codes[0]}{others}")
    answers = [c["expect"]["ok"] for c in cases if "ok" in c["expect"]]
    if len(answers) < 2:
        return gaps
    for path, kind in outputs.items():
        if not (kind in ("int", "float", "bool") or kind.startswith("enum:")):
            continue
        values = {canonical_jcs(_lookup(a, path)) for a in answers}
        if len(values) == 1:
            only_val = next(iter(values))
            if not _is_fixed_output(spec, path, only_val):
                gaps.append(f"a case where the output {path} is not {only_val} (if it can only be that, the "
                            f"spec must say {path} is always {only_val})")
    return gaps


def _all_gaps(spec: Any, types: dict[str, dict[str, str]], in_type: str, out_type: str, errors: tuple[str, ...],
              cases: list[dict[str, Any]], short: dict[str, list[float]] | None = None,
              passed_on: tuple[tuple[str, tuple[str, ...]], ...] = ()) -> list[str]:
    fields = _fields(types, in_type)
    inputs = [c["input"] for c in cases]
    domain = _Domain(spec.preconditions, fields)
    gaps = _comparison_gaps(spec, fields, inputs, domain) + _input_gaps(fields, inputs, domain, short) \
        + _zero_everywhere(_element_fields(types, in_type), inputs) \
        + _output_gaps(spec, _fields(types, out_type), errors, cases, passed_on)
    return list(dict.fromkeys(gaps))


def coverage_gaps(spec: Any, types: dict[str, dict[str, str]], in_type: str, out_type: str,
                  errors: tuple[str, ...], cases: list[dict[str, Any]],
                  passed_on: tuple[tuple[str, tuple[str, ...]], ...] = ()) -> list[str]:
    """What the cases of one model-written unit leave untested, each as the thing to add. Empty when complete.
    `errors` are the codes a case must return one by one; `passed_on` is (callee, codes) of which one is enough."""
    return _all_gaps(spec, types, in_type, out_type, errors, cases, passed_on=passed_on)[:_MAX_GAPS]


_COMPARISON_GAP = re.compile(r"a case with (.+) (?:<|==|!=|>) (.+)")
_CHOICE_GAP = re.compile(r"cases with [\w.]+ = (.+)")


def _min_new_cases(gaps: list[str], short: dict[str, list[float]]) -> int:
    """The fewest new cases that can close every gap: one case gives one value to each field and ends one way."""
    values = max((_DISTINCT_VALUES - len(used) for used in short.values()), default=0)
    refusals = sum(g.startswith("a case that expects the error ") for g in gaps)
    outputs = any(g.startswith("a case where the output ") for g in gaps)
    choices = max((len(found.group(1).split(", ")) for g in gaps if (found := _CHOICE_GAP.fullmatch(g))), default=0)
    sides: dict[tuple[str, str], int] = {}  # "a < b", "a == b" and "a > b" each need a case of their own
    for gap in gaps:
        if found := _COMPARISON_GAP.fullmatch(gap):
            sides[found.groups()] = sides.get(found.groups(), 0) + 1
    return max(1, values, refusals + outputs, choices, *sides.values())


def coverage_needs(spec: Any, types: dict[str, dict[str, str]], in_type: str, out_type: str,
                   errors: tuple[str, ...], cases: list[dict[str, Any]],
                   passed_on: tuple[tuple[str, tuple[str, ...]], ...] = ()) -> dict[str, Any]:
    """Every open gap, none left out, with what a drafter needs to close them in one reply: the values each short
    number already has, and the fewest cases that can do it. Empty when complete."""
    short: dict[str, list[float]] = {}
    gaps = _all_gaps(spec, types, in_type, out_type, errors, cases, short, passed_on)
    if not gaps:
        return {}
    return {"gaps": gaps, "used_values": short, "min_new_cases": _min_new_cases(gaps, short)}
