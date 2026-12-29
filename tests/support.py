"""Offline fixtures: a scripted transport (never used by live tests) and small design builders."""

from __future__ import annotations

import json
import re
from pathlib import Path

from polyfax_agent.consistency.blueprint_builder import lock_design
from polyfax_agent.control.builder_orchestrator import BuilderOrchestrator
from polyfax_agent.control.deepseek_provider import Completion, Provider, estimate_tokens
from polyfax_agent.control.run_model import RunConfig, RunResult
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.storage.state_db import StateDB

APPROVAL = "a" * 64


class ScriptedTransport:
    """Replies from a script keyed by unit name (or file path). Each key may hold a list consumed in order."""

    def __init__(self, compile=None, falsify=None, analyse=None, patch=None, planner=None):
        self.scripts = {"COMPILE": compile or {}, "FALSIFY": falsify or {}, "ANALYSE": analyse or {},
                        "PATCH": patch or {}, **{mode: {"planner": v} for mode, v in (planner or {}).items()}}
        self.seen: list[tuple[str, str]] = []
        self.payloads: list[dict] = []

    def complete(self, payload):
        self.payloads.append(payload)
        system, user = (m["content"] for m in payload["messages"])
        if user.startswith("ANALYSE"):
            mode, key = "ANALYSE", re.search(r"name=(\w+)", user).group(1)
        else:
            mode = re.match(r"MODE: (\w+)", user).group(1)
            found = re.search(r"^TARGET .*?(?:name|file)=([\w./-]+)", user, re.M)
            key = found.group(1) if found else "planner"
        self.seen.append((mode, key))
        script = self.scripts.get(mode, {}).get(key)
        if isinstance(script, list):
            script = script.pop(0) if len(script) > 1 else script[0]
        if script is None:
            # An unscripted critic probes the quota input shape; inputs that do not fit a unit are discarded.
            script = {"diagnosis": "d", "approach": "a"} if mode == "ANALYSE" \
                else {"inputs": [{"used": 1, "amount": 2, "limit": 10}]}
        text = script if isinstance(script, str) else json.dumps(script)
        prompt = estimate_tokens(system + user)
        return Completion(text, prompt, int(prompt * 0.8), estimate_tokens(text))


def body(code: str, imports: tuple[str, ...] = ()) -> dict:
    return {"uid": "x", "extra_std_imports": list(imports), "body_code": code}


def case(unit: str, number: int, kind: str, value, expect) -> OracleCase:
    return OracleCase(case_id=f"{unit}-{number}", unit=unit, kind=kind, input_jcs=json.dumps(value),
                      expect_jcs=json.dumps(expect))


QUOTA_TYPES = {"QIn": {"used": "int", "amount": "int", "limit": "int"},
               "QOut": {"allowed": "bool", "remaining": "int"}}

QUOTA_RUST = """if input.amount <= 0 { return Err("E_AMOUNT"); }
let total = input.used + input.amount;
if total > input.limit {
    Ok(QOut { allowed: false, remaining: input.limit - input.used })
} else {
    Ok(QOut { allowed: true, remaining: input.limit - total })
}"""
QUOTA_PYTHON = """if input.amount <= 0:
    raise PolyError("E_AMOUNT")
total = input.used + input.amount
if total > input.limit:
    return QOut(allowed=False, remaining=input.limit - input.used)
return QOut(allowed=True, remaining=input.limit - total)"""


def quota_unit(name="check_quota", language="rust", **extra) -> UnitDesign:
    return UnitDesign(
        name=name, language=language, signature=f"{name}(QIn) -> QOut ! E_AMOUNT",
        spec="Reject amount <= 0 with E_AMOUNT. allowed is true iff used + amount <= limit; remaining is the "
             "limit minus consumption after the decision.",
        preconditions=("input.used >= 0", "input.limit >= input.used"),
        postconditions=("implies(output.allowed, input.used + input.amount <= input.limit)",), **extra)


def quota_cases(name="check_quota") -> tuple[OracleCase, ...]:
    def q(used, amount):
        return {"used": used, "amount": amount, "limit": 10}

    def ok(allowed, remaining):
        return {"ok": {"allowed": allowed, "remaining": remaining}}

    return (case(name, 1, "ok", q(1, 2), ok(True, 7)), case(name, 2, "ok", q(8, 2), ok(True, 0)),
            case(name, 3, "ok", q(0, 1), ok(True, 9)), case(name, 4, "nok", q(8, 3), ok(False, 2)),
            case(name, 5, "nok", q(0, 0), {"err": "E_AMOUNT"}))


def quota_design(language="rust") -> BuildSpec:
    return BuildSpec(title="quota", types=QUOTA_TYPES, units=(quota_unit(language=language),),
                     cases=quota_cases())


def run_build(tmp: Path, design: BuildSpec, transport: ScriptedTransport | None = None, *, request: str = "",
              repo: Path | None = None, config: RunConfig | None = None, run_id: str = "run_test",
              tamper=None) -> RunResult:
    db = StateDB(tmp / "state.sqlite")
    config = config or RunConfig(budget_usd=1.0, max_mutants=16)
    provider = None
    if transport is not None:
        provider = Provider(BudgetGovernor(db, run_id, "builder", config.budget_usd), transport)
    locked = lock_design(design, APPROVAL, hidden_suite=list(config.hidden_cases))
    builder = BuilderOrchestrator(tmp / run_id, design, locked, db=db, run_id=run_id, provider=provider,
                                  config=config, repo=repo, request=request)
    if tamper:
        tamper(builder)
    return builder.run()
