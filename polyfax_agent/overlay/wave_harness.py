"""Bottom-up Kahn-wave verification over a copy-on-write unified build.

A wave is verified in a staging tree and becomes the committed tree only when all six stages pass:
1 interface parity, verbatim/emitted hash and AST purity; 2 boundary contracts; 3 unified native build;
4 wave-local locked cases, shortcut detection and incremental mutation audit; 5 cumulative integration,
dual witness pool and host fuzzer; 6 outbound leak scan.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.autospec_gate import handles_wire_overflow
from polyfax_agent.emitters.model import WIRE_INT_MAX, Unit, Workspace, drop_nulls
from polyfax_agent.overlay.cycle0 import build_skeleton, kahn_waves
from polyfax_agent.overlay.workspace import (
    RUN_SECONDS,
    Runner,
    UnitCode,
    clone_tree,
    diagnostic_span,
    tree_root,
    unit_source,
    write_text,
)
from polyfax_agent.schemas.blueprint import MutationAdequacyPolicy
from polyfax_agent.schemas.control_contracts import DualFalsifierWitness
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import ToolchainFault
from polyfax_agent.storage.sealing import Tag, canonical_jcs, seal_bytes, seal_jcs
from polyfax_agent.verify_core import ast_guard, dq_router, dual_falsifier, leak_scanner, mutation_audit, predicates
from polyfax_agent.verify_core.compare import values_equal
from polyfax_agent.verify_core.gates import UnitEvidence

_DEAD = ("crash", "sentinel", "timeout")
MUTANT_SECONDS = 2.5  # one batch against a faulty copy: one that loops for ever is found out at once
MUTATION_SECONDS = 120.0  # the whole mutation audit of one unit
FUZZ_SECONDS = 45.0  # the host fuzzer on one unit
PROGRESS_MUTANTS, PROGRESS_SECONDS = 4, 5.0
# Too large to loop up to in time, and far from any overflow: what a nested integer is set to by the last probes.
LARGE_VALUE, LARGE_PROBES = 10**9, 60
TIMEOUT_GUIDANCE = (f" TIMEOUT: the unit did not answer within {RUN_SECONDS:g}s. Every input its contract admits must "
                    "be answered quickly, however large its numbers are: never loop once per unit of time or up to a "
                    "value taken from the input; go from one event to the next, and stop with a result or a declared "
                    "error when nothing can change any more.")


# What is kept for the case writer from a unit that fell short: so many inputs, none longer, so many crashing copies.
SEPARATING_INPUTS, SEPARATING_CHARS, SEPARATING_CRASHED = 6, 600, 8
SEPARATING_PROBES, SEPARATING_SECONDS = 80, 10.0  # what the copies that crashed may cost between them


def separating_input(probes: list[dict[str, Any]], expected: list[dict[str, Any]], observed: list[dict[str, Any]],
                     shown: set[str]) -> str | None:
    """The shortest input among `shown` that the candidate and a changed copy both answered, and differently."""
    found = []
    for probe, a, b in zip(probes, expected, observed, strict=True):
        if any(k in reply for reply in (a, b) for k in (*_DEAD, "not_run", "schema_violation")):
            continue
        text = canonical_jcs(probe["input"])
        if text in shown and len(text) <= SEPARATING_CHARS and not dual_falsifier.same_reply(a, b):
            found.append(text)
    return min(found, key=lambda t: (len(t), t), default=None)


class _Hang(Exception):
    """The unit under test did not answer one input in time."""

    def __init__(self, value: Any):
        super().__init__("the unit hung")
        self.value = value


def _int_paths(value: Any, at: tuple[str | None, ...] = ()) -> set[tuple[str | None, ...]]:
    """Where the integers of an input are; None stands for every element of a list."""
    if isinstance(value, dict):
        return {path for key, item in value.items() for path in _int_paths(item, (*at, key))}
    if isinstance(value, list):
        return {path for item in value for path in _int_paths(item, (*at, None))}
    return {at} if type(value) is int else set()


def _with_large(value: Any, path: tuple[str | None, ...]) -> Any:
    if not path:
        return LARGE_VALUE if type(value) is int else value
    step, rest = path[0], path[1:]
    if step is None:
        return [_with_large(item, rest) for item in value] if isinstance(value, list) else value
    if isinstance(value, dict) and step in value:
        return {**value, step: _with_large(value[step], rest)}
    return value


def _out_of_time(what: str, name: str) -> ToolchainFault:
    return ToolchainFault(f"{what} of {name} did not finish within its time limit on this machine",
                          "WALL_CLOCK_EXCEEDED", (what, name))


@dataclass
class Failure:
    stage: str
    route: dq_router.Route
    unit_names: tuple[str, ...]
    slice: str
    counterexample: str | None = None

    @property
    def fingerprint(self) -> str:
        """Diagnostic fingerprint (0x0D) used to stop identical repair attempts."""
        return seal_jcs(Tag.POLYFAX_DIAGNOSTIC_FINGERPRINT,
                        [self.stage, list(self.unit_names), self.counterexample or self.slice[:400]])


@dataclass
class WaveOutcome:
    units: tuple[str, ...]
    failure: Failure | None = None
    evidence: dict[str, UnitEvidence] = field(default_factory=dict)
    mutation: dict[str, mutation_audit.MutationReport] = field(default_factory=dict)
    witnesses: tuple[DualFalsifierWitness, ...] = ()
    stages_passed: int = 0
    wave_root: str = ""
    refuted: tuple[dict[str, Any], ...] = ()  # every locked case Stage 4 found wrong, not only the first

    @property
    def ok(self) -> bool:
        return self.failure is None


def case_passes(reply: dict[str, Any], expect: dict[str, Any]) -> bool:
    if "ok" in expect:
        return "ok" in reply and values_equal(drop_nulls(reply["ok"]), drop_nulls(expect["ok"]))
    return reply.get("err") == expect["err"]


def compact(value: Any, limit: int = 160) -> str:
    """One value on one line. A long list or string is shortened inside, so what follows it is never lost."""
    def short(item: Any) -> Any:
        if isinstance(item, str):
            if len(item) > 48 and item == item[0] * len(item):
                return f"[{item[0]!r} repeated {len(item)} times]"
            return item if len(item) <= 48 else f"{item[:40]}..({len(item)} chars)"
        if isinstance(item, list):
            if len(item) > 16 and isinstance(item[0], (int, float, str, type(None))) \
                    and all(type(x) is type(item[0]) and x == item[0] for x in item):
                return f"[{json.dumps(short(item[0]), ensure_ascii=False)} repeated {len(item)} times] len={len(item)}"
            if len(item) <= 16:
                return [short(x) for x in item]
            return [*(short(x) for x in item[:8]), f"..{len(item) - 12} more..", *(short(x) for x in item[-4:])]
        if isinstance(item, dict):
            return {key: short(x) for key, x in item.items()}
        return item

    text = json.dumps(short(value), ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= limit else f"{text[:limit * 2 // 3]}..{text[-limit // 3:]}"


def case_line(item: dict[str, Any]) -> str:
    """The log's account of one refuted case: the unit, the input, what was expected and what came back."""
    return (f"unit {item['unit']}, case {item['case_id']}: input {compact(item['input'])} "
            f"expected {compact(item['expect'])} observed {compact(item['observed'])}")


def failure_line(outcome: WaveOutcome) -> str:
    """A failed wave in one bounded line. Only the text of a failure with no case is cut from the end."""
    if outcome.failure is None:
        return ""
    if outcome.failure.stage == "STAGE_4" and outcome.refuted:
        more = len(outcome.refuted) - 1
        return case_line(outcome.refuted[0]) + (f" (and {more} more case(s))" if more else "")
    found = re.match(r"(?s)counterexample input=(.*?) observed=(.*?) violates=(\S*.*)", outcome.failure.slice)
    if found:
        value, observed, rest = found.groups()
        return (f"unit {', '.join(outcome.failure.unit_names)}: input {value[:200]} observed {observed[:200]} "
                f"violates {rest[:160]}")
    # A compiler error needs its `expected .., found ..` and `help:` lines, which follow the first 300 characters.
    return outcome.failure.slice[:900 if outcome.failure.stage == "STAGE_3" else 300]


def _wire_violation_guidance(observed: str, unit: Unit | None = None) -> str:
    """Actionable wire-bound diagnostics injected whenever a unit returns a SCHEMA_VIOLATION."""
    lower = observed.lower()
    errors = ", ".join(unit.errors) if unit and unit.errors else "none declared"
    if any(tok in lower for tok in ("float", "nan", "inf", "number")):
        return (
            " WIRE INVARIANT: every float output must be finite (no NaN, +Infinity, or -Infinity). "
            "Guard division by zero and extreme magnitudes before returning. "
            f"Declared error codes for this unit: {errors}."
        )
    if any(tok in lower for tok in ("int", "wire range", "range")):
        if unit and unit.emitter_kind == "NUMERICAL_MATH_KERNEL":
            return (" WIRE INVARIANT: every int output must be in [-9007199254740991, 9007199254740991]. This unit "
                    "is generated from its emitter spec, so there is no body to change: bound the input domains in "
                    "preconditions so that every intermediate and result stays in range.")
        return (
            " WIRE INVARIANT: every int output must be in [-9007199254740991, 9007199254740991] "
            "(WIRE_INT_MIN..=WIRE_INT_MAX, i.e. ±(2^53 - 1)). "
            "Native widths (Rust i64::checked_add/checked_mul/from_str, C++ int64_t, Go int64, Python int) "
            "do NOT enforce this 53-bit JCS wire bound: check intermediates/results in wider arithmetic "
            "(e.g. i128 in Rust) against WIRE_INT_MIN..=WIRE_INT_MAX before returning. "
            f"Declared error codes for this unit: {errors}."
        )
    return f" WIRE INVARIANT: output violated the wire schema. Declared error codes for this unit: {errors}."


def refutation(witness: DualFalsifierWitness, postconditions: tuple[str, ...], *, unit: Unit | None = None) -> str:
    """A confirmed counterexample, naming the clause it breaks: a repair cannot work from a clause's number."""
    shown = witness.input_jcs if len(witness.input_jcs) <= 600 else compact(json.loads(witness.input_jcs), 600)
    text = f"counterexample input={shown} observed={witness.observed_jcs} violates={witness.violated_id}"
    kind, _, index = witness.violated_id.partition(":")
    if kind == "POSTCONDITION" and index.isdigit() and int(index) < len(postconditions):
        text += f", which requires: {postconditions[int(index)]}"
    elif witness.violated_id == "SCHEMA_VIOLATION" or "schema_violation" in witness.observed_jcs:
        text += _wire_violation_guidance(witness.observed_jcs, unit)
    elif witness.violated_id == "TIMEOUT":
        text += TIMEOUT_GUIDANCE
    return text


def describe(case: dict[str, Any], reply: dict[str, Any], *, unit: Unit | None = None) -> str:
    record = {"unit": case["unit"], "input": case["input"], "expected": case["expect"], "observed": reply}
    text = json.dumps(record)
    # A large input is shortened inside, so what was expected and what came back are never cut off.
    text = text[:700] if len(text) <= 700 else "{" + ", ".join(
        f'"{key}": {compact(value, 200)}' for key, value in record.items()) + "}"
    if "schema_violation" in reply:
        text += _wire_violation_guidance(str(reply["schema_violation"]), unit)
    if "timeout" in reply:
        text += TIMEOUT_GUIDANCE
    return text


class Harness:
    """Owns the committed tree and the staging tree of one greenfield run."""

    def __init__(self, ws: Workspace, design: BuildSpec, runner: Runner, workdir: Path,
                 cases: list[dict[str, Any]], *, policy: MutationAdequacyPolicy | None = None,
                 extra_imports: tuple[str, ...] = (), max_mutants: int | None = None,
                 notify: Callable[..., None] | None = None):
        self.ws, self.design, self.runner, self.cases = ws, design, runner, cases
        self.notify = notify
        self.policy = policy or MutationAdequacyPolicy()
        if max_mutants:
            self.policy = self.policy.model_copy(update={"max_mutants_per_unit": max_mutants})
        self.extra_imports = extra_imports
        self.current = workdir / "current"
        self.staging = workdir / "staging"
        self.mutants = workdir / "mutants"
        self.code: dict[str, UnitCode] = {}
        self.committed: list[str] = []
        self.locked_hashes: dict[str, str] = {}
        self.specs = {u.name: u for u in design.units}
        # Per unit whose mutation score fell short: inputs on which a change nothing caught answers differently.
        self.separating: dict[str, list[str]] = {}

    # ---- setup -----------------------------------------------------------------------------------------

    def waves(self) -> list[list[str]]:
        return kahn_waves(self.ws)

    def skeleton(self) -> None:
        build_skeleton(self.ws, self.runner, self.current)
        for name, unit in self.ws.units.items():
            if unit.lane == "DETERMINISTIC_EMITTER":
                _, content = unit_source(self.ws, unit, None)
                self.locked_hashes[name] = seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, content.encode())

    def restore(self, code: dict[str, UnitCode], committed: list[str]) -> None:
        """Rebuild the committed tree from checkpointed bodies. No model is involved."""
        self.skeleton()
        for name in committed:
            relative, content = unit_source(self.ws, self.ws.units[name], code.get(name))
            write_text(self.current, relative, content)
        self.code = {name: code[name] for name in committed if name in code}
        self.committed = list(committed)

    def cases_for(self, names: list[str] | tuple[str, ...]) -> list[dict[str, Any]]:
        wanted = set(names)
        return [c for c in self.cases if c["unit"] in wanted]

    def _stage(self, names: list[str] | tuple[str, ...], stage: str, said: str) -> None:
        """Say what is being checked now, so that minutes of verification are never silent."""
        if self.notify:
            wave = next((i for i, wave in enumerate(self.waves()) if set(names) & set(wave)), 0)
            self.notify(f"Wave {wave}: {said}", stage=stage, wave=wave)

    def falsify(self, name: str, inputs: list[Any], source: str = "HOST_FUZZER", *, root: Path | None = None,
                deadline: float | None = None) -> list[DualFalsifierWitness]:
        """`dual_falsifier.replay` against a built tree. The first input the unit hangs on is its counterexample,
        and no further input is paid for."""
        unit, spec = self.ws.units[name], self.specs[name]

        def execute(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
            replies = self.runner.run_cases(self.ws, root or self.current, cases, max_hangs=1, deadline=deadline)
            for case, reply in zip(cases, replies, strict=True):
                if "timeout" in reply:
                    raise _Hang(case["input"])
            if any("not_run" in reply for reply in replies):
                raise _out_of_time("host_fuzzer", name)
            return replies

        try:
            return dual_falsifier.replay(self.ws, unit, inputs, execute, source, spec.preconditions,
                                         spec.postconditions)
        except _Hang as hang:
            return [self._hung(name, hang.value, source)]

    def _hung(self, name: str, value: Any, source: str = "HOST_FUZZER") -> DualFalsifierWitness:
        return DualFalsifierWitness(unit_uid=self.ws.units[name].uid, source=source, input_jcs=canonical_jcs(value),
                                    observed_jcs=canonical_jcs({"timeout": True}), violated_id="TIMEOUT")

    # ---- ladder ----------------------------------------------------------------------------------------

    def _fail(self, outcome: WaveOutcome, stage: str, names: tuple[str, ...], text: str,
              counterexample: str | None = None, **evidence: Any) -> WaveOutcome:
        uids = tuple(self.ws.units[n].uid for n in names)
        route = dq_router.route(dq_router.Evidence(failing_uids=uids, **evidence),
                                tuple(self.ws.units[n].uid for n in outcome.units))
        outcome.failure = Failure(stage, route, names, text[:1600], counterexample)
        return outcome

    def verify_wave(self, names: list[str], codes: dict[str, UnitCode],
                    pool: tuple[DualFalsifierWitness, ...] = (), *, fuzz_seeds: tuple[int, ...] = (101, 211)
                    ) -> WaveOutcome:
        outcome = WaveOutcome(tuple(names))
        ws = self.ws
        clone_tree(self.current, self.staging)

        # Stage 1: locked hashes and purity.
        findings: dict[str, tuple[str, ...]] = {}
        for name in names:
            unit = ws.units[name]
            relative, content = unit_source(ws, unit, codes.get(name))
            if unit.lane == "DETERMINISTIC_EMITTER":
                if seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, content.encode()) != self.locked_hashes[name]:
                    return self._fail(outcome, "STAGE_1", (name,), "emitted kernel hash mismatch",
                                      security_violation="VERBATIM_KERNEL_TAMPER")
            else:
                if name not in codes:
                    return self._fail(outcome, "STAGE_1", (name,), "no body was produced")
                code = codes[name]
                leaks = leak_scanner.scan_text("\n".join([code.body, *code.imports]), relative)
                if leaks:
                    return self._fail(outcome, "STAGE_1", (name,), f"{leaks[0].violation} in the body of {name}",
                                      security_violation=leaks[0].violation)
                found = ast_guard.purity_violations(unit.language, code.body, code.imports, self.extra_imports)
                findings[name] = tuple(found)
                if found:
                    text = "purity: " + "; ".join(found)
                    escape = any(f.startswith("escape:") for f in found)
                    return self._fail(outcome, "STAGE_1", (name,), text, counterexample=text,
                                      security_violation="AST_PURITY_ESCAPE" if escape else None)
            write_text(self.staging, relative, content)
        outcome.stages_passed = 1

        # Stage 2: every call edge of the wave must land on an already committed or same-wave unit.
        for name in names:
            missing = [c for c in ws.units[name].callees if c not in self.committed]
            if missing:
                return self._fail(outcome, "STAGE_2", (name, *missing), f"{name} calls uncommitted {missing}",
                                  boundary_contract_failed=f"{name}->{missing[0]}")
        outcome.stages_passed = 2

        # Stage 3: unified native build.
        self._stage(names, "compile", f"compiling unified workspace ({', '.join(ws.languages)})...")
        built = self.runner.build(ws, self.staging)
        if not built.ok:
            blamed = tuple(n for n in names if unit_source(ws, ws.units[n], codes.get(n))[0].split("/")[-1]
                           in built.log) or tuple(names)
            return self._fail(outcome, "STAGE_3", blamed,
                              f"{built.language} build failed:\n{diagnostic_span(built.log, 1500)}")
        outcome.stages_passed = 3

        # Stage 4: wave-local locked cases.
        local = self.cases_for(names)
        self._stage(names, "cases", f"running {len(local)} locked cases...")
        replies = self.runner.run_cases(ws, self.staging, local)
        wrong = []
        for case, reply in zip(local, replies, strict=True):
            post = self.specs[case["unit"]].postconditions
            bad_post = "ok" in reply and not all(predicates.evaluate(p, case["input"], reply["ok"]) for p in post)
            if "not_run" not in reply and (not case_passes(reply, case["expect"]) or bad_post):
                wrong.append((case, reply))
        if wrong:
            outcome.refuted = tuple({"unit": c["unit"], "case_id": c.get("case_id", ""), "input": c["input"],
                                     "expect": c["expect"], "observed": r} for c, r in wrong)
            case, reply = wrong[0]
            detail = describe(case, reply, unit=ws.units[case["unit"]])
            return self._fail(outcome, "STAGE_4", (case["unit"],), detail,
                              counterexample=detail, sentinel_reached="sentinel" in reply,
                              interface_parity=0.0 if "schema_violation" in reply else 1.0)
        # Every unit of the wave is measured before any is refused, so one repair of the pack can cover them all.
        weak: list[tuple[str, mutation_audit.MutationReport]] = []
        for name in names:
            unit = ws.units[name]
            if unit.lane != "LLM_BLU_NARROW":
                continue
            shortcut = self._shortcut(name, codes[name])
            if shortcut:
                return self._fail(outcome, "STAGE_4", (name,), f"hard-coded fixture values: {shortcut}",
                                  counterexample=f"lookup table over {shortcut}")
            try:
                report = self._mutation(name, codes[name])
            except _Hang as hang:  # the candidate itself, on an input its contract admits
                witness = self._hung(name, hang.value)
                outcome.witnesses = (witness,)
                text = refutation(witness, self.specs[name].postconditions, unit=unit)
                return self._fail(outcome, "STAGE_4", (name,), text[:1200], counterexample=text[:1200])
            outcome.mutation[name] = report
            if not report.adequate:
                weak.append((name, report))
        if weak:
            name, report = weak[0]
            return self._fail(
                outcome, "STAGE_4", (name,),
                f"{name}: EffMS {report.eff_ms} < {report.required}; "
                + mutation_audit.survivor_report(report.survivors),
                oracle_inadequate="LOW_EFF_MUTATION_SCORE")
        outcome.stages_passed = 4

        # Stage 5: cumulative integration, witness pool, host fuzzer.
        earlier = self.cases_for(self.committed)
        for case, reply in zip(earlier, self.runner.run_cases(ws, self.staging, earlier), strict=True):
            if "not_run" not in reply and not case_passes(reply, case["expect"]):
                detail = describe(case, reply, unit=ws.units[case["unit"]])
                return self._fail(outcome, "STAGE_5", (case["unit"],), "integration regression: " + detail,
                                  counterexample=detail,
                                  interface_parity=0.0 if "schema_violation" in reply else 1.0)
        found: list[DualFalsifierWitness] = []
        fuzzed: set[str] = set()
        for name in names:
            unit, spec = ws.units[name], self.specs[name]
            self._stage(names, f"fuzz:{name}", f"host fuzzer on {name}...")
            deadline = time.monotonic() + FUZZ_SECONDS
            replay = [json.loads(w.input_jcs) for w in pool if w.unit_uid == unit.uid]
            found += self.falsify(name, replay, root=self.staging, deadline=deadline)
            # Random inputs rarely satisfy a precondition that ties fields together, a state's checksums say, so the
            # locked inputs and changes of one field of them are fuzzed as well.
            seeds = [case["input"] for case in self.cases_for((name,)) if "ok" in case["expect"]]
            inputs = [*dual_falsifier.fuzz_inputs(ws, unit, fuzz_seeds, 30),
                      *dual_falsifier.boundary_probes(ws.schema(unit.in_type), seeds, [])]
            inputs = list({json.dumps(value): value for value in inputs}.values())
            if dual_falsifier.admitted(ws, unit, inputs, spec.preconditions):
                fuzzed.add(name)
                found += self.falsify(name, inputs, root=self.staging, deadline=deadline)
        if found:
            first = min(found, key=lambda w: len(w.input_jcs))
            outcome.witnesses = tuple(found[:4])
            name = next(n for n in names if ws.units[n].uid == first.unit_uid)
            text = refutation(first, self.specs[name].postconditions, unit=ws.units[name])
            parity = 0.0 if first.violated_id == "SCHEMA_VIOLATION" else 1.0
            return self._fail(outcome, "STAGE_5", (name,), text[:1200], counterexample=text[:1200],
                              interface_parity=parity)
        outcome.stages_passed = 5

        # Stage 6: outbound leak scan of everything newly written.
        written = dict(unit_source(ws, ws.units[n], codes.get(n)) for n in names)
        leaks = leak_scanner.scan_files(written)
        if leaks:
            return self._fail(outcome, "STAGE_6", tuple(names), f"{leaks[0].violation} in {leaks[0].path}",
                              security_violation=leaks[0].violation)
        outcome.stages_passed = 6

        for name in names:
            unit = ws.units[name]
            report = outcome.mutation.get(name)
            required = self.policy.min_security_eff_score if self.specs[name].security_boundary \
                else self.policy.min_eff_mutation_score
            outcome.evidence[name] = UnitEvidence(
                uid=unit.uid, lane=unit.lane, eff_ms=report.eff_ms if report else None, required_eff_ms=required,
                spr=report.spr if report else None, purity_findings=findings.get(name, ()),
                exercised=bool(self.cases_for((name,))) or unit.lane != "LLM_BLU_NARROW",
                # The adversarial critic runs after all waves; the builder records its survival then.
                dual_survived=unit.lane != "LLM_BLU_NARROW", pbt_passed=name in fuzzed)
        return outcome

    # ---- sibling parity --------------------------------------------------------------------------------

    def _contract(self, name: str) -> str | None:
        """What a unit promises, without its name or language. None when no specification states the behaviour."""
        unit, spec = self.ws.units[name], self.specs[name]
        text = " ".join(spec.spec.split())
        callees = [self._contract(callee) for callee in unit.callees]
        if not text or None in callees:
            return None
        return canonical_jcs([text, self.ws.schema(unit.in_type), self.ws.schema(unit.out_type), sorted(unit.errors),
                              sorted(spec.preconditions), sorted(spec.postconditions), sorted(spec.invariants),
                              spec.emitter_kind, spec.emitter_spec_jcs, sorted(callees)])

    def sibling_groups(self) -> list[list[str]]:
        """Committed units that share one contract, where at least one body was written by a model."""
        groups: dict[str, list[str]] = {}
        for name in sorted(self.committed):
            contract = self._contract(name)
            if contract is not None:
                groups.setdefault(contract, []).append(name)
        return [names for names in groups.values()
                if len(names) > 1 and any(self.ws.units[n].lane == "LLM_BLU_NARROW" for n in names)]

    def sibling_split(self, names: list[str], fuzz_seeds: tuple[int, ...], extra: list[Any]
                      ) -> tuple[Any, list[tuple[list[str], dict[str, Any]]]] | None:
        """Run the same inputs through every sibling; see `dual_falsifier.split_answers`."""
        unit, spec = self.ws.units[names[0]], self.specs[names[0]]
        seeds = [case["input"] for case in self.cases_for(tuple(names))]
        inputs = [*seeds, *extra, *dual_falsifier.fuzz_inputs(self.ws, unit, fuzz_seeds, 30),
                  *dual_falsifier.boundary_probes(self.ws.schema(unit.in_type), seeds, [])]
        usable = dual_falsifier.admitted(self.ws, unit, inputs, spec.preconditions)
        distinct = list({json.dumps(value): value for value in usable}.values())  # one run per spelling
        # A hang is an answer here, so every input is run: one left out would look like a disagreement.
        return dual_falsifier.split_answers(
            names, distinct,
            lambda cases: self.runner.run_cases(self.ws, self.current, cases, max_hangs=len(cases)))

    def near_max_violations(self, name: str) -> list[DualFalsifierWitness]:
        """Host probes at the top of the safe integer range: a crash, a timeout, a false postcondition or an
        undeclared error there is a defect. A declared code used for the wrong reason cannot be seen from outside."""
        unit, spec = self.ws.units[name], self.specs[name]
        found = self.falsify(name, self._near_max_inputs(name))
        # A result beyond the wire range is the contract's fault unless it declares a code for that.
        return [w for w in found if handles_wire_overflow(unit, spec)
                or w.violated_id not in ("SCHEMA_VIOLATION", "OUTPUT_SCHEMA")]

    def _large_inputs(self, name: str) -> list[Any]:
        """Each integer inside a list or a record of a locked case made large, one place at a time: a unit that steps
        once per unit of time answers small cases at once and never comes back from these."""
        probes: dict[str, Any] = {}
        for case in self.cases_for((name,)):
            if "ok" in case["expect"]:
                for path in sorted(_int_paths(case["input"]), key=repr):
                    if len(path) > 1:  # top-level fields are probed at the top of the safe range below
                        value = _with_large(case["input"], path)
                        probes.setdefault(canonical_jcs(value), value)
        return list(probes.values())[:LARGE_PROBES]

    def _near_max_inputs(self, name: str) -> list[Any]:
        """Each pair of integer fields at the top of the safe range, the rest as in a locked case: an intermediate
        that overflows, or a clamp applied too late, only shows there. Nested integers are made large instead."""
        fields = [f for f, ref in self.ws.fields(self.ws.units[name].in_type) if ref.kind == "int"]
        cases = self.cases_for((name,))
        if not fields or not cases:
            return self._large_inputs(name)
        base = next((c["input"] for c in cases if "ok" in c["expect"]), cases[0]["input"])
        probes = []
        for first in fields:
            for second in [f for f in fields if f != first] or [first]:
                probes += [{**base, first: WIRE_INT_MAX, second: other} for other in (1, WIRE_INT_MAX)]
        return probes[:40] + self._large_inputs(name)

    def commit(self, outcome: WaveOutcome, codes: dict[str, UnitCode]) -> str:
        """Atomically promote the verified staging tree."""
        assert outcome.ok
        previous = self.current.with_name("previous")
        shutil.rmtree(previous, ignore_errors=True)
        self.current.rename(previous)
        self.staging.rename(self.current)
        shutil.rmtree(previous, ignore_errors=True)
        self.code.update({n: codes[n] for n in outcome.units if n in codes})
        self.committed += [n for n in outcome.units if n not in self.committed]
        outcome.wave_root = tree_root(self.current)
        return outcome.wave_root

    # ---- anti-shortcut and mutation --------------------------------------------------------------------

    def _spec_text(self, name: str) -> str:
        spec = self.specs[name]
        return " ".join([spec.spec, spec.signature, *spec.preconditions, *spec.postconditions, *spec.invariants,
                         json.dumps(self.ws.types)])

    def _shortcut(self, name: str, code: UnitCode) -> list[str]:
        """Lookup-table heuristic, confirmed by renaming string identifiers when the evidence is thin."""
        cases = self.cases_for((name,))
        text = self._spec_text(name)
        fingerprints = ast_guard.case_fingerprints(self.ws.units[name].language, code.body,
                                                   [c["input"] for c in cases], text)
        if fingerprints:
            return fingerprints
        evidence = ast_guard.lookup_table_evidence(code.body, [c["input"] for c in cases], text)
        if len(evidence) >= ast_guard.LOOKUP_THRESHOLD:
            return evidence
        strings = [v for v in evidence if not v.isdigit()]
        if not strings:
            return []
        mapping = {v: v + "_q7" for v in strings}

        def rename(value: Any) -> Any:
            if isinstance(value, dict):
                return {mapping.get(k, k): rename(v) for k, v in value.items()}
            if isinstance(value, list):
                return [rename(v) for v in value]
            return mapping.get(value, value) if isinstance(value, str) else value

        renamed = [{**c, "input": rename(c["input"]), "expect": rename(c["expect"])} for c in cases]
        replies = self.runner.run_cases(self.ws, self.staging, renamed)
        diverged = any(not case_passes(r, c["expect"]) for c, r in zip(renamed, replies, strict=True))
        return evidence if diverged else []

    def _mutation(self, name: str, code: UnitCode) -> mutation_audit.MutationReport:
        unit, spec = self.ws.units[name], self.specs[name]
        cases = self.cases_for((name,))

        constants = sorted({int(n) for n in re.findall(r"(?<![\w.])\d{1,12}(?![\w.])", code.body)})
        probes = [{"unit": name, "input": v} for v in dual_falsifier.boundary_probes(
            self.ws.schema(unit.in_type), [c["input"] for c in cases], constants)
            if all(predicates.evaluate(p, v) for p in spec.preconditions)]

        unevaluated: list[str] = []
        # Made without the constants read out of the body, so an input handed on says nothing about its text.
        shown = {canonical_jcs(v) for v in dual_falsifier.boundary_probes(
            self.ws.schema(unit.in_type), [c["input"] for c in cases], [])}
        separating: set[str] = set()
        crashed: list[mutation_audit.Mutant] = []
        answers: list[dict[str, Any]] = []

        def evaluate(mutants: list[mutation_audit.Mutant]) -> list[str]:
            began = time.monotonic()
            deadline = began + MUTATION_SECONDS
            said, at = 0, began

            def progress(done: int) -> None:
                nonlocal said, at
                now = time.monotonic()
                if done in (0, len(mutants)) or done - said >= PROGRESS_MUTANTS or now - at >= PROGRESS_SECONDS:
                    said, at = done, now
                    self._stage((name,), f"mutation:{name}",
                                f"mutation audit on {name} ({done}/{len(mutants)} mutants, {now - began:.0f}s)...")

            progress(0)
            expected = self.runner.run_cases(self.ws, self.staging, probes, max_hangs=1, deadline=deadline)
            for probe, reply in zip(probes, expected, strict=True):
                if "timeout" in reply:
                    raise _Hang(probe["input"])
            # A faulty copy is only called equivalent when the candidate answered every probe it is compared on.
            complete = bool(probes) and not any("not_run" in reply for reply in expected)
            answers[:] = expected
            clone_tree(self.staging, self.mutants)
            # Callees in other languages are called as built programs, which the clone leaves out.
            if (self.staging / "bin").is_dir():
                shutil.copytree(self.staging / "bin", self.mutants / "bin", dirs_exist_ok=True)
            codes = [UnitCode(mutant.body, code.imports) for mutant in mutants]
            refused = self.runner.unviable_bodies(self.ws, self.mutants, unit, codes)
            ordered_cases = sorted(cases, key=lambda c: len(canonical_jcs(c["input"])))
            results: list[str] = []
            for number, mutant in enumerate(mutants):
                progress(number)
                if time.monotonic() > deadline:  # counted against the cases, never for them
                    unevaluated.append(mutant.mutant_id)
                    results.append("survived")
                    continue
                if refused is not None and number in refused:
                    results.append("unviable")
                    continue
                relative, content = unit_source(self.ws, unit, codes[number])
                write_text(self.mutants, relative, content)
                if refused is None and not self.runner.build(
                        self.ws, self.mutants, (unit.language,), ffi_cdylib=False).ok:
                    results.append("unviable")
                    continue
                # Run shortest cases first and cap per-mutant hangs so an infinite-loop mutant on an enriched unit
                # cannot burn the entire audit window before other mutants are evaluated.
                patient = time.monotonic() - began < MUTATION_SECONDS / 2
                replies = self.runner.run_cases(self.ws, self.mutants, ordered_cases, timeout=MUTANT_SECONDS,
                                                max_hangs=4 if patient else 2, deadline=deadline)
                wrong = dead = ill_typed = False
                for case, reply in zip(ordered_cases, replies, strict=True):
                    if "schema_violation" in reply:
                        ill_typed = True  # a static language would have refused to compile this mutant
                    elif any(k in reply for k in _DEAD):
                        dead = True  # a hang is a death: it is never counted as a contract kill
                    elif not case_passes(reply, case["expect"]) or ("ok" in reply and not all(
                            predicates.evaluate(p, case["input"], reply["ok"]) for p in spec.postconditions)):
                        wrong = True
                if wrong or dead:
                    results.append("contract_kill" if wrong else "crash_kill")
                    # One that died on every case has no answer to tell apart from the candidate's.
                    if not wrong and any(not any(k in reply for k in (*_DEAD, "not_run")) for reply in replies):
                        crashed.append(mutant)
                    continue
                if ill_typed:
                    results.append("unviable")
                    continue
                observed = self.runner.run_cases(self.ws, self.mutants, probes, timeout=MUTANT_SECONDS,
                                                 max_hangs=1, deadline=deadline)
                identical = complete and all(
                    "not_run" not in b and dual_falsifier.same_reply(a, b)
                    for a, b in zip(expected, observed, strict=True))
                results.append("equivalent" if identical else "survived")
                if not identical and (found := separating_input(probes, expected, observed, shown)):
                    separating.add(found)
            progress(len(mutants))
            return results

        report = mutation_audit.audit(unit.language, code.body, unit.errors, 1.0, evaluate, self.policy,
                                      security_boundary=spec.security_boundary)
        if unevaluated and not report.adequate:  # an unfinished audit may pass a unit, never fail its code
            raise _out_of_time("mutation_audit", name)
        self.separating.pop(name, None)
        if not report.adequate:
            # A copy a case noticed only because it crashed may still answer some other input wrongly.
            deadline = time.monotonic() + SEPARATING_SECONDS
            few = sorted((i for i, p in enumerate(probes[:len(answers)]) if canonical_jcs(p["input"]) in shown),
                         key=lambda i: len(canonical_jcs(probes[i]["input"])))[:SEPARATING_PROBES]
            asked, answered = [probes[i] for i in few], [answers[i] for i in few]
            for mutant in crashed[:SEPARATING_CRASHED]:
                if time.monotonic() > deadline:
                    break
                relative, content = unit_source(self.ws, unit, UnitCode(mutant.body, code.imports))
                write_text(self.mutants, relative, content)
                if not self.runner.build(self.ws, self.mutants, (unit.language,), ffi_cdylib=False).ok:
                    continue
                observed = self.runner.run_cases(self.ws, self.mutants, asked, timeout=MUTANT_SECONDS,
                                                 max_hangs=1, deadline=deadline)
                if found := separating_input(asked, answered, observed, shown):
                    separating.add(found)
            self.separating[name] = sorted(separating, key=lambda t: (len(t), t))[:SEPARATING_INPUTS]
        return report
