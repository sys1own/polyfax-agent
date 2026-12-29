"""Tier 1 stays inside linear integer arithmetic, and unsatisfiable preconditions certify nothing."""

from __future__ import annotations

import json
import shutil

import pytest
from support import case, run_build

from polyfax_agent.consistency import autospec_gate
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.verify_core import formal

TYPES = {"KIn": {"a": "int", "b": "int"}, "KOut": {"y": "int"}}
BOUNDS = ("input.a >= 0", "input.a <= 1000", "input.b >= 0", "input.b <= 1000")
NONNEGATIVE = ("output.y >= 0",)
A, B = {"var": "a"}, {"var": "b"}


def const(value: int) -> dict:
    return {"const": value}


def op(name: str, *args: dict) -> dict:
    return {"op": name, "args": list(args)}


def design(expr: dict, preconditions=BOUNDS, postconditions=NONNEGATIVE, language="python") -> BuildSpec:
    unit = UnitDesign(name="k", language=language, signature="k(KIn) -> KOut",
                      emitter_kind="NUMERICAL_MATH_KERNEL",
                      emitter_spec_jcs=json.dumps({"numeric": "int", "outputs": {"y": expr}}),
                      preconditions=preconditions, postconditions=postconditions)
    return BuildSpec(title="kernel", types=TYPES, units=(unit,))


def prove(expr: dict, preconditions=BOUNDS, postconditions=NONNEGATIVE):
    ws = workspace_from_design(design(expr, preconditions, postconditions))
    return formal.prove_kernel(ws, ws.units["k"], preconditions, postconditions)


@pytest.mark.parametrize("expr", [
    op("mul", A, B),
    op("mul", op("add", A, const(1)), op("add", B, const(1))),
    op("mul", A, A),
    op("min", op("mul", A, B), const(5)),
    op("mul", const(2), A, B),
], ids=["a*b", "(a+1)*(b+1)", "a*a", "min(a*b,5)", "2*a*b"])
def test_a_nonlinear_term_is_never_proved(expr):
    assert prove(expr) is None


@pytest.mark.parametrize("expr", [op("mul", const(3), A), op("mul", op("add", const(1), const(2)), A),
                                  op("mul", A, const(3))], ids=["3*a", "(1+2)*a", "a*3"])
def test_a_linear_term_is_still_proved(expr):
    record = prove(expr)
    assert record["backend"] == "z3_qf_lia" and len(record["proof_digest"]) == 64


@pytest.mark.parametrize("claim", ["output.y * output.y >= 0", "output.y >= input.a * input.b - input.a * input.b",
                                   "output.y // (input.a + 1) >= 0"])
def test_a_nonlinear_predicate_is_never_proved(claim):
    assert prove(op("add", A, B), postconditions=(claim,)) is None


@pytest.mark.parametrize("preconditions", [("input.a >= 10", "input.a <= 5"), ("input.a > 9007199254740992",)])
def test_unsatisfiable_preconditions_are_an_explicit_signal_not_a_fallback(preconditions):
    with pytest.raises(formal.PreconditionUnsat, match="PRECONDITION_UNSAT"):
        prove(A, preconditions)


def test_unsatisfiable_preconditions_are_seen_without_postconditions_or_a_kernel():
    unit = UnitDesign(name="f", language="python", signature="f(KIn) -> KOut", preconditions=("input.a >= 10",))
    ws = workspace_from_design(BuildSpec(title="t", types=TYPES, units=(unit,)))
    formal.require_satisfiable_preconditions(ws, ws.units["f"], ("input.a >= 10",))
    with pytest.raises(formal.PreconditionUnsat):
        formal.require_satisfiable_preconditions(ws, ws.units["f"], ("input.a >= 10", "input.a <= 5"))


needs = pytest.mark.skipif(not shutil.which("python3"), reason="needs python3")


def built(tmp_path, expr: dict, answer: int, preconditions=BOUNDS):
    cases = (case("k", 1, "ok", {"a": 20, "b": 30}, {"ok": {"y": answer}}),)
    return run_build(tmp_path, design(expr, preconditions).model_copy(update={"cases": cases}))


@needs
def test_a_nonlinear_kernel_certifies_below_tier_1(tmp_path):
    result = built(tmp_path, op("mul", A, B), 600)
    assert int(result.exit_code) == 0, result.message
    assert result.tcb_tier != "TIER_1_FORMAL_CHECKED"
    assert result.units[0]["formal_proof_digest"] is None


@needs
def test_a_linear_kernel_certifies_at_tier_1(tmp_path):
    result = built(tmp_path, op("mul", const(3), A), 60)
    assert (int(result.exit_code), result.tcb_tier) == (0, "TIER_1_FORMAL_CHECKED"), result.message


@needs
def test_a_build_that_got_past_stage_3_still_does_not_certify_unsatisfiable_preconditions(tmp_path, monkeypatch):
    monkeypatch.setattr(autospec_gate, "_precondition_contradictions", lambda *args: None)
    result = built(tmp_path, A, 20, ("input.a >= 10", "input.a <= 5"))
    assert int(result.exit_code) == 1 and result.verdict == "INCONCLUSIVE_UNVERIFIED", result.message
    assert result.gates["nonvac"] is False and result.tcb_tier != "TIER_1_FORMAL_CHECKED"
