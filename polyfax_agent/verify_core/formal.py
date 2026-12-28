"""Tier-1 proofs for integer kernels: Z3 over linear integer arithmetic, with non-vacuity checks.

Only deterministic NUMERICAL_MATH_KERNEL units with integer expressions and lowerable predicates qualify,
because only there is the emitted code a direct image of the term the solver reasons about. No bounded model
checker is available, so model-written bodies are never reported as formally checked.
"""

from __future__ import annotations

from typing import Any

from polyfax_agent.emitters.model import MAX_SAFE, Unit, Workspace
from polyfax_agent.sandbox import z3_worker
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.storage.sealing import Tag, seal_jcs
from polyfax_agent.verify_core import predicates

_OPS = {"add": "+", "sub": "-", "mul": "*", "lt": "<", "le": "<=", "gt": ">", "ge": ">=", "eq": "=",
        "and": "and", "or": "or"}


def _term(node: dict[str, Any]) -> str:
    if "var" in node:
        return f"input_{node['var']}"
    if "const" in node:
        value = node["const"]
        if type(value) is not int:
            raise PreflightError("only integer constants are provable")
        return str(value) if value >= 0 else f"(- {-value})"
    op, args = node["op"], [_term(a) for a in node["args"]]
    if op in ("min", "max"):
        left, right = args
        return f"(ite ({'<=' if op == 'min' else '>='} {left} {right}) {left} {right})"
    if op == "neg":
        return f"(- {args[0]})"
    if op == "if":
        return f"(ite {args[0]} {args[1]} {args[2]})"
    if op in _OPS:
        return f"({_OPS[op]} {' '.join(args)})"
    raise PreflightError(f"operator {op} is not provable")


def prove_kernel(ws: Workspace, unit: Unit, preconditions: tuple[str, ...], postconditions: tuple[str, ...]
                 ) -> dict[str, Any] | None:
    """A proof record when every obligation holds and is non-vacuous; None when the unit does not qualify."""
    spec = unit.emitter_spec
    if unit.emitter_kind != "NUMERICAL_MATH_KERNEL" or spec.get("numeric") != "int" or not postconditions:
        return None
    inputs = [name for name, ref in ws.fields(unit.in_type) if ref.kind == "int" and not ref.optional]
    outputs = [name for name, ref in ws.fields(unit.out_type) if ref.kind == "int"]
    if len(inputs) != len(ws.fields(unit.in_type)) or len(outputs) != len(ws.fields(unit.out_type)):
        return None
    try:
        pre = [predicates.to_smt2(p)[0] for p in preconditions]
        post = [predicates.to_smt2(p)[0] for p in postconditions]
        definitions = {name: _term(spec["outputs"][name]) for name in outputs}
    except (PreflightError, KeyError):
        return None
    symbols = [f"input_{n}" for n in inputs] + [f"output_{n}" for n in outputs]
    declarations = "".join(f"(declare-const {s} Int)" for s in symbols)
    bounds = "".join(f"(assert (and (>= input_{n} (- {MAX_SAFE})) (<= input_{n} {MAX_SAFE})))" for n in inputs)
    assumed = bounds + "".join(f"(assert {p})" for p in pre)
    defined = "".join(f"(assert (= output_{n} {t}))" for n, t in definitions.items())
    conjunction = post[0] if len(post) == 1 else f"(and {' '.join(post)})"
    in_range = " ".join(f"(<= output_{n} {MAX_SAFE}) (>= output_{n} (- {MAX_SAFE}))" for n in outputs)

    def status(assertions: str) -> str:
        return z3_worker.solve({"op": "check", "declarations": declarations, "smt2": assertions}, 60)["status"]

    obligations = {
        "precondition_satisfiable": status(assumed) == "sat",
        "postcondition_not_tautological": status(assumed + f"(assert (not {conjunction}))") == "sat",
        "postcondition_holds": status(assumed + defined + f"(assert (not {conjunction}))") == "unsat",
        "no_overflow": status(assumed + defined + f"(assert (not (and {in_range})))") == "unsat",
    }
    if not all(obligations.values()):
        return None
    record = {"backend": "z3_qf_lia", "uid": unit.uid, "preconditions": list(preconditions),
              "postconditions": list(postconditions), "obligations": obligations, "kani_available": False}
    return {**record, "proof_digest": seal_jcs(Tag.POLYFAX_EVIDENCE_RECORD, record)}
