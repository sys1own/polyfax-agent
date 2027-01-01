"""A closed expression language for pre/postconditions and invariants.

Syntax is a small subset of Python expressions over `input` and `output`. Nothing is ever compiled or executed:
the tree is walked here, and integer predicates can be lowered to SMT-LIB2 for Z3.
"""

from __future__ import annotations

import ast
from typing import Any

from polyfax_agent.emitters.model import drop_nulls
from polyfax_agent.schemas.errors import PreflightError

_FUNCTIONS = {"len": len, "abs": abs, "min": min, "max": max, "sum": sum, "sorted": sorted, "set": set,
              "all": all, "any": any, "implies": lambda a, b: (not a) or bool(b)}
_BINARY = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
           ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b, ast.Div: lambda a, b: a / b}
_COMPARE = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b, ast.Lt: lambda a, b: a < b,
            ast.LtE: lambda a, b: a <= b, ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
            ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
            ast.Is: lambda a, b: a is b, ast.IsNot: lambda a, b: a is not b}
_MAX_NODES = 300
# An absent optional field and a null one are one value on the wire, and only some sides write the null.
_BY_VALUE = (ast.Eq, ast.NotEq, ast.In, ast.NotIn)


def parse(text: str) -> ast.Expression:
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as exc:
        raise PreflightError(f"unparseable predicate: {text!r}") from exc
    if sum(1 for _ in ast.walk(tree)) > _MAX_NODES:
        raise PreflightError("predicate too large")
    _evaluate(tree.body, {"input": None, "output": None}, check_only=True)
    return tree


def evaluate(text: str, input_value: Any, output_value: Any = None) -> bool:
    """True/False. A predicate that cannot be evaluated on these values counts as False."""
    tree = parse(text)
    try:
        return bool(_evaluate(tree.body, {"input": input_value, "output": output_value}))
    except (TypeError, KeyError, IndexError, ZeroDivisionError, ValueError, OverflowError, AttributeError):
        return False


def _evaluate(node: ast.AST, env: dict[str, Any], check_only: bool = False) -> Any:
    recur = lambda child: _evaluate(child, env, check_only)  # noqa: E731
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str, bool, type(None))):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[node.id]
        raise PreflightError(f"unknown name in predicate: {node.id}")
    if isinstance(node, ast.Attribute) and not node.attr.startswith("_"):
        base = recur(node.value)
        return None if check_only or base is None else base.get(node.attr)
    if isinstance(node, ast.Subscript):
        base, key = recur(node.value), recur(node.slice)
        return None if check_only else base[key]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [recur(e) for e in node.elts]
    if isinstance(node, ast.BoolOp):
        if check_only:
            return [recur(v) for v in node.values] and True
        stop = isinstance(node.op, ast.Or)
        value: Any = not stop
        for child in node.values:
            value = recur(child)
            if bool(value) is stop:
                return value
        return value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub)):
        value = recur(node.operand)
        if check_only:
            return None
        return not value if isinstance(node.op, ast.Not) else -value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        left, right = recur(node.left), recur(node.right)
        return None if check_only else _BINARY[type(node.op)](left, right)
    if isinstance(node, ast.Compare) and all(type(o) in _COMPARE for o in node.ops):
        previous, left = node.left, _operand(node.left, node.comparators[0], env, check_only)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _operand(comparator, previous, env, check_only)
            if not check_only:
                sides = (drop_nulls(left), drop_nulls(right)) if type(op) in _BY_VALUE else (left, right)
                if not _COMPARE[type(op)](*sides):
                    return False
            previous, left = comparator, right
        return True
    if isinstance(node, ast.IfExp):
        test = recur(node.test)
        if check_only:
            recur(node.body)
            return recur(node.orelse)
        return recur(node.body) if test else recur(node.orelse)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCTIONS \
            and not node.keywords:
        if len(node.args) == 1 and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp)):
            return _comprehension(node.func.id, node.args[0], env, check_only)
        args = [recur(a) for a in node.args]
        return None if check_only else _FUNCTIONS[node.func.id](*args)
    raise PreflightError(f"predicate construct not allowed: {type(node).__name__}")


def _is_null(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and node.value is None) or (isinstance(node, ast.Name) and node.id == "null")


def _operand(node: ast.AST, other: ast.AST, env: dict[str, Any], check_only: bool) -> Any:
    """One side of a comparison. A field read as `record["name"]` and compared with null is null when the record
    leaves it out, as `record.name` is."""
    if not check_only and _is_null(other) and isinstance(node, ast.Subscript) \
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        base = _evaluate(node.value, env)
        if isinstance(base, dict):
            return base.get(node.slice.value)
    return _evaluate(node, env, check_only)


def _comprehension(function: str, node: ast.GeneratorExp | ast.ListComp, env: dict[str, Any],
                   check_only: bool) -> Any:
    if len(node.generators) != 1 or not isinstance(node.generators[0].target, ast.Name):
        raise PreflightError("only a single-variable comprehension is allowed")
    generator = node.generators[0]
    name = generator.target.id
    iterable = _evaluate(generator.iter, env, check_only)
    values = []
    for item in ([None] if check_only else iterable):
        inner = {**env, name: item}
        if all(_evaluate(c, inner, check_only) for c in generator.ifs) or check_only:
            values.append(_evaluate(node.elt, inner, check_only))
    return None if check_only else _FUNCTIONS[function](values)


_SMT_BINARY = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "div", ast.Mod: "mod"}
_SMT_COMPARE = {ast.Eq: "=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


def to_smt2(text: str) -> tuple[str, set[str]]:
    """Lower an integer/boolean predicate over input.f / output.f. Returns (term, symbols used).

    Raises PreflightError for anything outside linear integer arithmetic, so nothing unsupported is ever
    reported as formally checked.
    """
    symbols: set[str] = set()

    def lower(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and type(node.value) is bool:
            return "true" if node.value else "false"
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return str(node.value) if node.value >= 0 else f"(- {-node.value})"
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in ("input", "output"):
            symbol = f"{node.value.id}_{node.attr}"
            symbols.add(symbol)
            return symbol
        if isinstance(node, ast.BoolOp):
            op = "and" if isinstance(node.op, ast.And) else "or"
            return f"({op} {' '.join(lower(v) for v in node.values)})"
        if isinstance(node, ast.UnaryOp):
            return f"({'not' if isinstance(node.op, ast.Not) else '-'} {lower(node.operand)})"
        if isinstance(node, ast.BinOp) and type(node.op) in _SMT_BINARY:
            return f"({_SMT_BINARY[type(node.op)]} {lower(node.left)} {lower(node.right)})"
        if isinstance(node, ast.Compare):
            parts, left = [], lower(node.left)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = lower(comparator)
                if isinstance(op, ast.NotEq):
                    parts.append(f"(not (= {left} {right}))")
                elif type(op) in _SMT_COMPARE:
                    parts.append(f"({_SMT_COMPARE[type(op)]} {left} {right})")
                else:
                    raise PreflightError("membership is not lowerable")
                left = right
            return parts[0] if len(parts) == 1 else f"(and {' '.join(parts)})"
        if isinstance(node, ast.IfExp):
            return f"(ite {lower(node.test)} {lower(node.body)} {lower(node.orelse)})"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "implies":
            return f"(=> {lower(node.args[0])} {lower(node.args[1])})"
        raise PreflightError(f"not lowerable to SMT: {type(node).__name__}")

    return lower(parse(text).body), symbols
