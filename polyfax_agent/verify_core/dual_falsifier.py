"""Host-owned dual falsifier. A counterexample exists only once the host has replayed it.

Inputs come from a seeded schema fuzzer or from the blind LLM critic. Either way the only accepted violations
are ones the host can observe itself: a dead or hung process, an output that breaks its schema, an undeclared
error code, a false postcondition or invariant, or two different answers to the same input. A critic's
opinion about the expected value is never evidence.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from typing import Any

from polyfax_agent.emitters.model import Unit, Workspace, drop_nulls, violations
from polyfax_agent.schemas.control_contracts import DualFalsifierWitness
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import predicates
from polyfax_agent.verify_core.compare import values_equal

Execute = Callable[[list[dict[str, Any]]], list[dict[str, Any]]]

_INTS = (0, 1, -1, 2, 3, 7, 10, 100, 101, 1000, -1000, 2**31 - 1, -(2**31), 2**31)
_FLOATS = (0.0, 1.0, -1.0, 0.5, 2.5, 1e-9, 1e9, 3.141592653589793)
_STRINGS = ("", "a", "b", "ab", "A", " ", "0", "-1", "éü", "x" * 64, "a,b", "\"q\"", "idle", "k1", "k2",
            # Outside the BMP (two UTF-16 units each) and the separators some line splitters break on.
            "\U0001f680", "\U0001f680" * 4, "a\u2028b", "a\u2029b", "a\u0085b")


def generate(schema: dict[str, Any], rng: random.Random, depth: int = 0) -> Any:
    kind = schema.get("type")
    if "enum" in schema:
        return rng.choice(schema["enum"])
    if kind == "integer":
        return rng.choice(_INTS) if rng.random() < 0.6 else rng.randint(-50, 500)
    if kind == "number":
        return rng.choice(_FLOATS) if rng.random() < 0.5 else round(rng.uniform(-1000, 1000), 6)
    if kind == "string":
        return rng.choice(_STRINGS)
    if kind == "boolean":
        return rng.random() < 0.5
    if kind == "array":
        return [generate(schema["items"], rng, depth + 1) for _ in range(rng.choice((0, 1, 2, 3, 5) if depth < 2
                                                                                   else (0, 1)))]
    if "properties" not in schema:
        return {rng.choice(_STRINGS[1:5]): generate(schema["additionalProperties"], rng, depth + 1)
                for _ in range(rng.randint(0, 3))}
    required = set(schema.get("required", []))
    return {k: generate(v, rng, depth + 1) for k, v in schema["properties"].items()
            if k in required or rng.random() < 0.6}


def boundary_probes(schema: dict[str, Any], seeds_inputs: list[Any], constants: list[int], count: int = 160
                    ) -> list[Any]:
    """Seeded schema inputs plus single-field perturbations around known inputs and code constants."""
    rng = random.Random(977)
    probes = [generate(schema, rng) for _ in range(count)]
    pool = sorted({c + d for c in [0, *constants] for d in (-1, 0, 1)})[:40]

    def variants(value: Any) -> list[Any]:
        if isinstance(value, bool):
            return [not value]
        if isinstance(value, int):
            return [value - 1, value + 1, *pool]
        if isinstance(value, float):
            return [value - 1.0, value + 1.0, 0.0]
        if isinstance(value, str):
            return ["", value + "a", value[:-1], value.upper()]
        if isinstance(value, list):
            return [[], value[:-1], value + value[-1:], value[::-1]]
        if isinstance(value, dict):
            return [{**value, k: v} for k, item in value.items() for v in variants(item)]
        return []

    for seed in map(drop_nulls, seeds_inputs[:8]):
        probes += [seed, *variants(seed)]
    return [p for p in probes if not violations(p, schema)][:600]


def check_reply(ws: Workspace, unit: Unit, value: Any, reply: dict[str, Any],
                postconditions: tuple[str, ...], preconditions: tuple[str, ...]) -> str | None:
    """Id of the violated obligation, or None."""
    for key in ("crash", "sentinel", "timeout", "schema_violation"):
        if key in reply:
            return key.upper()
    if "err" in reply:
        if reply["err"] == "E_SCHEMA" or reply["err"] not in unit.errors:
            return f"UNDECLARED_ERROR:{reply['err']}"
        return None
    output = reply.get("ok")
    if violations(drop_nulls(output), ws.schema(unit.out_type)):
        return "OUTPUT_SCHEMA"
    for index, predicate in enumerate(postconditions):
        if not predicates.evaluate(predicate, value, output):
            return f"POSTCONDITION:{index}"
    return None


def _witness(unit: Unit, source: str, value: Any, reply: dict[str, Any], violated: str) -> DualFalsifierWitness:
    return DualFalsifierWitness(unit_uid=unit.uid, source=source, input_jcs=canonical_jcs(value),
                                observed_jcs=canonical_jcs(reply), violated_id=violated)


def admitted(ws: Workspace, unit: Unit, inputs: list[Any], preconditions: tuple[str, ...] = ()) -> list[Any]:
    """The inputs a host check can use: valid for the input type and allowed by the preconditions, each in its wire
    form, where an absent optional field is left out and never written as null."""
    schema = ws.schema(unit.in_type)
    return [v for v in map(drop_nulls, inputs)
            if not violations(v, schema) and all(predicates.evaluate(p, v) for p in preconditions)]


def replay(ws: Workspace, unit: Unit, inputs: list[Any], execute: Execute, source: str,
           preconditions: tuple[str, ...] = (), postconditions: tuple[str, ...] = ()
           ) -> list[DualFalsifierWitness]:
    """Run candidate inputs on the host, twice, and keep only confirmed violations."""
    usable = admitted(ws, unit, inputs, preconditions)
    if not usable:
        return []
    cases = [{"unit": unit.name, "input": v} for v in usable]
    first, second = execute(cases), execute(list(reversed(cases)))[::-1]
    found = []
    for value, a, b in zip(usable, first, second, strict=True):
        violated = check_reply(ws, unit, value, a, postconditions, preconditions)
        if violated is None and not same_reply(a, b):
            violated = "NONDETERMINISM"
        if violated:
            found.append(_witness(unit, source, value, a, violated))
    return found


def same_reply(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if "ok" in a and "ok" in b:
        return values_equal(a["ok"], b["ok"])
    return a.get("err") == b.get("err") and a.keys() == b.keys()


def split_answers(names: list[str], inputs: list[Any], execute: Execute
                  ) -> tuple[Any, list[tuple[list[str], dict[str, Any]]]] | None:
    """For units that share one contract: the shortest input they answer differently, with the units grouped by
    answer, largest group first. None when they agree on every input."""
    if len(names) < 2 or not inputs:
        return None
    answers = execute([{"unit": name, "input": value} for name in names for value in inputs])
    for index in sorted(range(len(inputs)), key=lambda i: len(json.dumps(inputs[i]))):
        groups: list[tuple[list[str], dict[str, Any]]] = []
        for number, name in enumerate(names):
            reply = answers[number * len(inputs) + index]
            if "ok" in reply:
                reply = {"ok": drop_nulls(reply["ok"])}
            for members, answer in groups:
                if same_reply(answer, reply):
                    members.append(name)
                    break
            else:
                groups.append(([name], reply))
        if len(groups) > 1:
            return inputs[index], sorted(groups, key=lambda group: -len(group[0]))
    return None


def fuzz_inputs(ws: Workspace, unit: Unit, seeds: tuple[int, ...], count: int = 40) -> list[Any]:
    schema = ws.schema(unit.in_type)
    inputs = []
    for seed in seeds:
        rng = random.Random(seed)
        inputs += [generate(schema, rng) for _ in range(count)]
    return inputs


def fuzz(ws: Workspace, unit: Unit, execute: Execute, seeds: tuple[int, ...], count: int = 40,
         preconditions: tuple[str, ...] = (), postconditions: tuple[str, ...] = ()) -> list[DualFalsifierWitness]:
    return replay(ws, unit, fuzz_inputs(ws, unit, seeds, count), execute, "HOST_FUZZER", preconditions,
                  postconditions)
