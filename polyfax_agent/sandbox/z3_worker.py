"""Single-actor Z3 worker with MARCO enumeration of minimal unsatisfiable subsets.

Run as a child process (`python -m polyfax_agent.sandbox.z3_worker`): one JSON request on stdin, one JSON
reply on stdout. Callers go through `solve()`, which serializes queries and enforces the deadline.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import Any

from polyfax_agent.schemas.errors import ToolchainFault

_ACTOR = threading.Lock()


def solve(request: dict[str, Any], deadline_s: float = 60.0) -> dict[str, Any]:
    """Serialize one query through the worker. A timeout or crash is a toolchain fault, never a verdict."""
    with _ACTOR:
        try:
            done = subprocess.run(
                [sys.executable, "-m", "polyfax_agent.sandbox.z3_worker"], input=json.dumps(request),
                capture_output=True, text=True, timeout=deadline_s,
                env={"PYTHONPATH": _package_parent(), "PATH": "/usr/bin:/bin"},
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolchainFault("Z3 query exceeded its deadline", "SOLVER_TIMEOUT") from exc
    if done.returncode != 0:
        raise ToolchainFault(f"Z3 worker failed: {done.stderr[-600:]}", "SANDBOX_INIT_FAIL")
    return json.loads(done.stdout)


def _package_parent() -> str:
    import pathlib

    import pydantic
    import z3

    here = pathlib.Path(__file__).resolve().parents[2]
    extra = {str(pathlib.Path(m.__file__).resolve().parents[1]) for m in (z3, pydantic)}
    return ":".join([str(here), *sorted(extra)])


def _marco(z3: Any, decls: str, clauses: list[dict[str, str]], limit: int) -> list[list[str]]:
    """Enumerate MUSes: a map solver proposes seeds, unsat seeds shrink to a MUS, sat seeds grow to an MSS."""
    constraints = []
    for clause in clauses:
        parsed = z3.parse_smt2_string(f"{decls}(assert {clause['smt2']})")
        if len(parsed) != 1:
            raise ValueError(f"clause {clause['id']} did not parse as one assertion")
        constraints.append(parsed[0])
    n = len(constraints)

    def sat(indices: list[int]) -> bool:
        solver = z3.Solver()
        solver.set("timeout", 10_000)
        solver.add(*[constraints[i] for i in indices])
        verdict = solver.check()
        if verdict == z3.unknown:
            raise RuntimeError("solver returned unknown")
        return verdict == z3.sat

    picks = [z3.Bool(f"pick_{i}") for i in range(n)]
    seeds = z3.Solver()
    muses: list[list[str]] = []
    rounds = 0
    while len(muses) < limit and rounds < 2000 and seeds.check() == z3.sat:
        rounds += 1
        model = seeds.model()
        seed = [i for i in range(n) if not z3.is_false(model.evaluate(picks[i], model_completion=False))]
        if sat(seed):
            for i in range(n):
                if i not in seed and sat([*seed, i]):
                    seed.append(i)
            outside = [picks[i] for i in range(n) if i not in seed]
            seeds.add(z3.Or(*outside) if outside else z3.BoolVal(False))
        else:
            for i in list(seed):
                smaller = [j for j in seed if j != i]
                if not sat(smaller):
                    seed = smaller
            muses.append(sorted(clauses[i]["id"] for i in seed))
            seeds.add(z3.Or(*[z3.Not(picks[i]) for i in seed]))
    return sorted(muses)


def _witness(z3: Any, request: dict[str, Any]) -> dict[str, Any]:
    """Inputs that leave no output: by each quantified query, and where one is undecided, by trying samples."""
    decls = request["declarations"]

    def check(script: str) -> tuple[Any, Any]:
        solver = z3.Solver()
        solver.set("timeout", 3_000)
        solver.add(*z3.parse_smt2_string(script))
        return solver.check(), solver

    models, samples, undecided = [], [], False
    for query in request["queries"]:
        verdict, solver = check(decls + query)
        if verdict == z3.sat:
            model = solver.model()
            models.append({d.name(): str(model[d]) for d in model.decls()})
        elif verdict == z3.unknown:
            undecided = True
    if undecided and not models:
        unbounded = request.get("unbounded")
        for index, fixed in enumerate(request["samples"]):
            if check(decls + request["outputs"] + fixed + request["claimed"])[0] == z3.unsat:
                if not unbounded or check(decls + request["outputs"] + fixed + unbounded)[0] == z3.sat:
                    samples.append(index)
                    break
    return {"status": "ok", "models": models, "samples": samples, "undecided": undecided,
            "z3_version": z3.get_version_string()}


def _handle(request: dict[str, Any]) -> dict[str, Any]:
    import z3

    if request["op"] == "witness":
        return _witness(z3, request)
    decls = request["declarations"]
    if request["op"] == "muses":
        muses = _marco(z3, decls, request["clauses"], request.get("limit", 16))
        return {"status": "unsat" if muses else "sat", "muses": muses, "z3_version": z3.get_version_string()}
    if request["op"] == "check":
        solver = z3.Solver()
        solver.set("timeout", 15_000)
        solver.add(*z3.parse_smt2_string(decls + request["smt2"]))
        verdict = solver.check()
        reply: dict[str, Any] = {"status": str(verdict), "z3_version": z3.get_version_string()}
        if verdict == z3.sat:
            model = solver.model()
            reply["model"] = {d.name(): str(model[d]) for d in model.decls()}
        return reply
    raise ValueError(f"unknown op {request['op']}")


if __name__ == "__main__":
    print(json.dumps(_handle(json.loads(sys.stdin.read()))))
