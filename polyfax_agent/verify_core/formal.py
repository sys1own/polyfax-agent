"""Tier-1 proofs for integer kernels: Z3 over linear integer arithmetic, with non-vacuity checks.

Only deterministic NUMERICAL_MATH_KERNEL units with integer expressions and linear predicates qualify,
because only there is the emitted code a direct image of the term the solver reasons about. No bounded model
checker is available, so model-written bodies are never reported as formally checked.

A product of two quantities that both depend on the input is outside linear arithmetic. It is never proved,
and never reported as proved: the unit is tiered on its other evidence.
"""

from __future__ import annotations

import ast
from typing import Any

from polyfax_agent.emitters.model import MAX_SAFE, Unit, Workspace
from polyfax_agent.sandbox import z3_worker
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.storage.sealing import Tag, seal_jcs
from polyfax_agent.verify_core import predicates

_OPS = {"add": "+", "sub": "-", "mul": "*", "lt": "<", "le": "<=", "gt": ">", "ge": ">=", "eq": "=",
        "and": "and", "or": "or"}
_SORTS = {"int": "Int", "bool": "Bool", "float": "Real"}
_NUMERIC = ("Int", "Real")


class PreconditionUnsat(PreflightError):
    """No input satisfies a unit's preconditions, so nothing said about its behaviour means anything."""


def _term(node: dict[str, Any]) -> tuple[str, bool]:
    """(the SMT term, whether it is a constant). Raises PreflightError outside linear arithmetic."""
    if "var" in node:
        return f"input_{node['var']}", False
    if "const" in node:
        value = node["const"]
        if type(value) is not int:
            raise PreflightError("only integer constants are provable")
        return (str(value) if value >= 0 else f"(- {-value})"), True
    op, lowered = node["op"], [_term(a) for a in node["args"]]
    args = [term for term, _ in lowered]
    constant = all(is_const for _, is_const in lowered)
    if op == "mul" and sum(not is_const for _, is_const in lowered) > 1:
        raise PreflightError("nonlinear multiplication is outside QF_LIA")
    if op in ("min", "max"):
        left, right = args
        return f"(ite ({'<=' if op == 'min' else '>='} {left} {right}) {left} {right})", constant
    if op == "neg":
        return f"(- {args[0]})", constant
    if op == "if":
        return f"(ite {args[0]} {args[1]} {args[2]})", constant
    if op in _OPS:
        return f"({_OPS[op]} {' '.join(args)})", constant
    raise PreflightError(f"operator {op} is not provable")


def _predicate_sort(node: ast.AST, sorts: dict[str, str]) -> str | None:
    """"Int", "Real" or "Bool" for a well-sorted term of linear arithmetic over `sorts`, else None."""

    def of(child: ast.AST) -> str | None:
        return _predicate_sort(child, sorts)

    if isinstance(node, ast.Constant):
        return {bool: "Bool", int: "Int"}.get(type(node.value))
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return sorts.get(f"{node.value.id}_{node.attr}")
    if isinstance(node, ast.BoolOp):
        return "Bool" if all(of(v) == "Bool" for v in node.values) else None
    if isinstance(node, ast.UnaryOp):
        inner = of(node.operand)
        if isinstance(node.op, ast.Not):
            return "Bool" if inner == "Bool" else None
        return inner if inner in _NUMERIC else None
    if isinstance(node, ast.BinOp):
        # Arithmetic on a float rounds, so only integer arithmetic means the same to the solver as to the code.
        if of(node.left) != "Int" or of(node.right) != "Int":
            return None
        if isinstance(node.op, (ast.Add, ast.Sub)):
            return "Int"
        if isinstance(node.op, ast.Mult):
            return "Int" if any(not any(isinstance(n, ast.Attribute) for n in ast.walk(side))
                                for side in (node.left, node.right)) else None
        # SMT's div and mod agree with Python's only for a divisor known to be positive.
        divisor = node.right.value if isinstance(node.right, ast.Constant) else None
        if isinstance(node.op, (ast.FloorDiv, ast.Mod)) and type(divisor) is int and divisor > 0:
            return "Int"
        return None
    if isinstance(node, ast.Compare):
        left = of(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = of(comparator)
            numeric = left in _NUMERIC and right in _NUMERIC
            if isinstance(op, (ast.Eq, ast.NotEq)):
                if not (numeric or left == right == "Bool"):
                    return None
            elif not (numeric and isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE))):
                return None
            left = right
        return "Bool"
    if isinstance(node, ast.IfExp):
        first, second = of(node.body), of(node.orelse)
        return first if of(node.test) == "Bool" and first == second else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "implies" \
            and len(node.args) == 2:
        return "Bool" if all(of(a) == "Bool" for a in node.args) else None
    return None


def lower_linear(text: str, sorts: dict[str, str]) -> str | None:
    """The SMT term of a predicate that lies inside linear arithmetic over `sorts`, else None."""
    try:
        if _predicate_sort(predicates.parse(text).body, sorts) != "Bool":
            return None
        return predicates.to_smt2(text)[0]
    except PreflightError:
        return None


def input_sorts(ws: Workspace, unit: Unit) -> dict[str, str]:
    """The solver sort of each input field that has one. Strings, records, lists and optional fields have none."""
    return {f"input_{name}": _SORTS[ref.kind] for name, ref in ws.fields(unit.in_type)
            if ref.kind in _SORTS and not ref.optional}


def declarations(sorts: dict[str, str]) -> str:
    return "".join(f"(declare-const {symbol} {sort})" for symbol, sort in sorted(sorts.items()))


def require_satisfiable_preconditions(ws: Workspace, unit: Unit, preconditions: tuple[str, ...]) -> None:
    """Raise PreconditionUnsat when the preconditions the solver can express already admit no input.

    Leaving a predicate out only admits more inputs, so "unsatisfiable" stays true whatever was left out."""
    sorts = input_sorts(ws, unit)
    terms = [term for term in (lower_linear(p, sorts) for p in preconditions) if term]
    if not terms:
        return
    reply = z3_worker.solve({"op": "check", "declarations": declarations(sorts),
                             "smt2": "".join(f"(assert {t})" for t in terms)}, 60)
    if reply["status"] == "unsat":
        raise PreconditionUnsat(f"PRECONDITION_UNSAT: no input satisfies the preconditions of {unit.name}: "
                                f"{'; '.join(preconditions)[:600]}")


def prove_kernel(ws: Workspace, unit: Unit, preconditions: tuple[str, ...], postconditions: tuple[str, ...]
                 ) -> dict[str, Any] | None:
    """A proof record when every obligation holds and is non-vacuous; None when the unit does not qualify.

    Raises PreconditionUnsat rather than returning None for unsatisfiable preconditions: that is not a unit
    the prover cannot reach, it is a unit no evidence can be about."""
    spec = unit.emitter_spec
    if unit.emitter_kind != "NUMERICAL_MATH_KERNEL" or spec.get("numeric") != "int":
        return None
    require_satisfiable_preconditions(ws, unit, preconditions)
    if not postconditions:
        return None
    inputs = [name for name, ref in ws.fields(unit.in_type) if ref.kind == "int" and not ref.optional]
    outputs = [name for name, ref in ws.fields(unit.out_type) if ref.kind == "int"]
    if len(inputs) != len(ws.fields(unit.in_type)) or len(outputs) != len(ws.fields(unit.out_type)):
        return None
    sorts = {**{f"input_{n}": "Int" for n in inputs}, **{f"output_{n}": "Int" for n in outputs}}
    pre = [lower_linear(p, sorts) for p in preconditions]
    post = [lower_linear(p, sorts) for p in postconditions]
    if None in pre or None in post:
        return None
    try:
        definitions = {name: _term(spec["outputs"][name])[0] for name in outputs}
    except (PreflightError, KeyError):
        return None
    symbols = declarations(sorts)
    bounds = "".join(f"(assert (and (>= input_{n} (- {MAX_SAFE})) (<= input_{n} {MAX_SAFE})))" for n in inputs)
    assumed = bounds + "".join(f"(assert {p})" for p in pre)
    defined = "".join(f"(assert (= output_{n} {t}))" for n, t in definitions.items())
    conjunction = post[0] if len(post) == 1 else f"(and {' '.join(post)})"
    in_range = " ".join(f"(<= output_{n} {MAX_SAFE}) (>= output_{n} (- {MAX_SAFE}))" for n in outputs)

    def status(assertions: str) -> str:
        return z3_worker.solve({"op": "check", "declarations": symbols, "smt2": assertions}, 60)["status"]

    satisfiable = status(assumed)
    if satisfiable == "unsat":  # no input within the safe integer range
        raise PreconditionUnsat(f"PRECONDITION_UNSAT: no safe integer input satisfies the preconditions of "
                                f"{unit.name}")
    obligations = {
        "precondition_satisfiable": satisfiable == "sat",
        "postcondition_not_tautological": status(assumed + f"(assert (not {conjunction}))") == "sat",
        "postcondition_holds": status(assumed + defined + f"(assert (not {conjunction}))") == "unsat",
        "no_overflow": status(assumed + defined + f"(assert (not (and {in_range})))") == "unsat",
    }
    if not all(obligations.values()):
        return None
    record = {"backend": "z3_qf_lia", "uid": unit.uid, "preconditions": list(preconditions),
              "postconditions": list(postconditions), "obligations": obligations, "kani_available": False}
    return {**record, "proof_digest": seal_jcs(Tag.POLYFAX_EVIDENCE_RECORD, record)}
