"""A throwaway implementation, written before approval, that shows where the locked cases are weak.

The compiler writes each unit from the contract alone: no locked case is in its prompt. What that first body answers
is an independent reading of every drafted case. It must then agree with the cases already confirmed, mended once if
it does not, so that nothing it proposes contradicts them. The host plants in it the faults the builder's mutation
audit will plant and searches for inputs that tell a faulty copy from the original. Each such input, with the body's
answer, is a candidate case. The caller locks one only when a second reader, which sees neither the code nor that
answer, gives the same one. The code is never saved and never reaches the builder.

That body is also run the way the builder's host fuzzer will run the real one, so that an input the contract allows but
cannot settle (a state passed in that already breaks what every returned state must keep) is found before approval.
"""

from __future__ import annotations

import ast
import json
import random
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.blueprint_builder import oracle_cases, workspace_from_design
from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler
from polyfax_agent.control.deepseek_provider import (
    CASES_REASONING_FLOOR,
    CASES_REASONING_TOKENS,
    Provider,
    estimate_tokens,
)
from polyfax_agent.control.inner_wave_loop import Synthesizer
from polyfax_agent.emitters.model import Unit, Workspace, drop_nulls, parse_signature, violations
from polyfax_agent.overlay.cycle0 import build_skeleton, kahn_waves
from polyfax_agent.overlay.wave_harness import case_passes, describe
from polyfax_agent.overlay.workspace import (
    Runner,
    UnitCode,
    clone_tree,
    diagnostic_span,
    unit_source,
    write_text,
)
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.blueprint import MutationAdequacyPolicy
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import IntegrityError, PreflightError, ProviderError
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import ast_guard, dual_falsifier, leak_scanner, mutation_audit, predicates

SECONDS = 60.0  # for all the faulty copies of one draft; what is found by then is used
UNIT_SECONDS = 15.0  # and for those of one unit, so that no unit takes another's time
MUTANT_SECONDS = 2.0  # one batch against a faulty copy
MAX_NEW_CASES = 10  # per unit
NEAR_INPUTS = 2500
MAX_SEED_CHARS = 4000  # a case that spells out a length limit is not worth thousands of variations
FUZZ_SECONDS = 5.0  # for the run of one unit's throwaway body against its postconditions
FUZZ_SEEDS = (11, 23, 47)


@dataclass
class Rehearsal:
    cases: list[dict[str, str]] = field(default_factory=list)  # candidates, in the shape of a locked case
    answers: dict[str, str] = field(default_factory=dict)  # case id -> what the first body returns for it
    scores: dict[str, tuple[int, int, int]] = field(default_factory=dict)  # unit -> (faults, unnoticed, told apart)
    skipped: list[str] = field(default_factory=list)
    unmet: dict[str, list[str]] = field(default_factory=dict)  # unit -> confirmed cases its body still got wrong
    got: dict[str, str] = field(default_factory=dict)  # for each of those cases, what that body returned
    instead: dict[str, str] = field(default_factory=dict)  # and, where a case could hold it, as an expected value
    gaps: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # unit -> inputs its contract does not settle
    broken: dict[str, str] = field(default_factory=dict)  # unit -> why it has no throwaway body
    written: dict[str, UnitCode] = field(default_factory=dict)  # unit -> verified throwaway body for incremental reuse


def _near(value: Any, pool: list[int], rate: float, rng: random.Random) -> Any:
    """`value` with some of its numbers, flags and items changed. Small numbers from one small pool make points fall
    on lines, lengths meet limits and two fields coincide, which uniformly random values almost never do."""
    if isinstance(value, bool):
        return not value if rng.random() < rate / 3 else value
    if isinstance(value, int):
        return rng.choice(pool) if rng.random() < rate else value
    if isinstance(value, dict):
        return {k: _near(v, pool, rate, rng) for k, v in value.items()}
    if isinstance(value, list):
        items = [_near(v, pool, rate, rng) for v in value]
        if items and rng.random() < rate / 3:
            at = rng.randrange(len(items))
            items = items[:at] + items[at + 1:] if rng.random() < 0.5 else [*items, items[at]]
        return items
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return str(rng.choice(pool)) if rng.random() < rate else value
    return value


def _numbers(value: Any) -> set[int]:
    if isinstance(value, bool):
        return set()
    if isinstance(value, int):
        return {value}
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return set().union(*map(_numbers, children)) if children else set()


def probe_inputs(schema: dict[str, Any], seeds: list[Any], body: str, preconditions: tuple[str, ...],
                 count: int = NEAR_INPUTS) -> list[Any]:
    """Inputs the schema and the preconditions admit, most of them a few changes away from a locked case."""
    rng = random.Random(4177)
    seeds = [drop_nulls(s) for s in seeds if len(json.dumps(s)) <= MAX_SEED_CHARS]  # a case may write a null out
    constants = sorted({int(n) for n in re.findall(r"(?<![\w.])\d{1,12}(?![\w.])", body)})
    pool = sorted({-2, -1, 0, 1, 2, 3} | {n + d for n in [*constants, *(n for s in seeds for n in _numbers(s))]
                                          if abs(n) <= 2**53 - 2 for d in (-1, 0, 1)})
    small = [n for n in pool if -3 <= n <= 6]
    probes = dual_falsifier.boundary_probes(schema, seeds, constants)
    for _ in range(count if seeds else 0):
        probes.append(_near(rng.choice(seeds), small if rng.random() < 0.6 else pool, rng.choice((0.1, 0.3, 1.0)), rng))
    distinct = {json.dumps(p): p for p in probes}
    return [p for p in distinct.values()
            if not violations(p, schema) and all(predicates.evaluate(c, p) for c in preconditions)]


def _over_input(predicate: str) -> str:
    """An invariant on the returned state, read over the state passed in instead, or "". Only a postcondition that
    reads `output` alone and goes through a list or a map has such a reading."""
    tree = predicates.parse(predicate)
    nodes = list(ast.walk(tree))
    names = [n for n in nodes if isinstance(n, ast.Name) and n.id in ("input", "output")]
    if not names or any(n.id == "input" for n in names) \
            or not any(isinstance(n, (ast.GeneratorExp, ast.ListComp)) for n in nodes):
        return ""
    for name in names:
        name.id = "input"
    return ast.unparse(tree.body)


def contract_gaps(ws: Workspace, spec: UnitDesign, probes: list[Any], replies: list[dict[str, Any]],
                  held: list[Any]) -> list[dict[str, Any]]:
    """For each postcondition of `spec`, the smallest allowed input that shows the contract may not settle it: the
    host fuzzer's own judgement of the throwaway body says it is broken, or the input already breaks the invariant
    it states and no case in `held` (the inputs of the locked cases) says what becomes of such an input."""
    unit = ws.units[spec.name]
    found: dict[int, dict[str, Any]] = {}

    def keep(index: int, value: Any, observed: dict[str, Any] | None) -> None:
        if index not in found or len(json.dumps(value)) < len(json.dumps(found[index]["input"])):
            found[index] = {"input": value, "observed": observed, "violated": spec.postconditions[index]}

    for value, reply in zip(probes, replies, strict=True):
        violated = dual_falsifier.check_reply(ws, unit, value, reply, spec.postconditions, spec.preconditions) \
            if "ok" in reply else None
        if violated and violated.startswith("POSTCONDITION:"):
            keep(int(violated.partition(":")[2]), value, reply)
    for index, predicate in enumerate(spec.postconditions):
        over = _over_input(predicate)
        if not over or index in found or not held or not all(predicates.evaluate(over, v) for v in held):
            continue
        for value, reply in zip(probes, replies, strict=True):
            if not predicates.evaluate(over, value):
                keep(index, value, reply if "ok" in reply or "err" in reply else None)
    return [found[index] for index in sorted(found)]


def refuted_gaps(ws: Workspace, spec: UnitDesign, inputs: list[Any], held: list[Any]) -> list[dict[str, Any]]:
    """`contract_gaps` for inputs a run's host refuted a body on. No answer of that body is looked at, so only an input
    that already breaks what every returned state must keep, where no case in `held` is of its kind, counts."""
    probes = dual_falsifier.admitted(ws, ws.units[spec.name], inputs, spec.preconditions)
    return contract_gaps(ws, spec, probes, [{} for _ in probes], held)


def _fuzz_unit(runner: Runner, ws: Workspace, root: Path, spec: UnitDesign, code: UnitCode,
               cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The zero-model check of one throwaway body: inputs near the locked cases and seeded ones, as the builder's host
    fuzzer draws them, all allowed by the preconditions."""
    unit = ws.units[spec.name]
    held = [c["input"] for c in cases]
    seeded = dual_falsifier.admitted(ws, unit, dual_falsifier.fuzz_inputs(ws, unit, FUZZ_SEEDS, 30),
                                     spec.preconditions)
    probes = [*probe_inputs(ws.schema(unit.in_type), held, code.body, spec.preconditions), *seeded]
    replies = runner.run_cases(ws, root, [{"unit": spec.name, "input": v} for v in probes], max_hangs=1,
                               deadline=time.monotonic() + FUZZ_SECONDS)
    return contract_gaps(ws, spec, probes, replies, held)


def _answer(reply: dict[str, Any], spec: UnitDesign, unit: Unit, value: Any) -> str | None:
    """A reply as the expected value of a case, or None when no case could hold it."""
    if "ok" in reply:
        if not all(predicates.evaluate(p, value, reply["ok"]) for p in spec.postconditions):
            return None
        kept = {"ok": reply["ok"]}
    elif reply.get("err") in unit.errors:
        kept = {"err": reply["err"]}
    else:
        return None
    try:
        return canonical_jcs(kept)
    except IntegrityError:
        return None


def _stub(runner: Runner, ws: Workspace, root: Path, unit: Unit) -> None:
    """The trap stub back in place of `unit`, and its language built again with it. A build that failed leaves no
    program behind, so without this every unit that shares one with `unit` could no longer be run."""
    write_text(root, *unit_source(ws, unit, None))
    built = runner.build(ws, root, (unit.language,))
    if not built.ok:
        raise PreflightError(f"the {unit.language} workspace does not build even with {unit.name} stubbed: "
                             f"{_reason(built.log)}")


def _reason(log: str) -> str:
    """A compiler log as one short line: its first diagnostic and where that points."""
    return " ".join(diagnostic_span(log, 300).split())


def _can_think(synthesizer: Synthesizer, unit: Unit, failure: str, previous: str) -> bool:
    role, header, details = synthesizer._compile_request(unit, failure, previous, "")
    estimated = estimate_tokens(synthesizer.compiler.prefix + synthesizer.compiler.task(header, details)) + 64
    return synthesizer.provider.governor.affordable_output(
        role, synthesizer.provider.model(role), estimated, CASES_REASONING_TOKENS) >= CASES_REASONING_FLOOR


def _write(synthesizer: Synthesizer, runner: Runner, ws: Workspace, root: Path, name: str, found: Rehearsal,
           failure: str = "", previous: str = "", *, reasoning: bool = False) -> UnitCode | None:
    """A body for `name` that is safe to run and builds, with one chance to mend a build error (or escalate once
    to reasoning Flash on degeneration/truncation). With none, the stub is left built in its place and
    `found.broken` says why."""
    unit = ws.units[name]
    why = "no body came back"
    kept = None
    think = reasoning and _can_think(synthesizer, unit, failure, previous)
    try:
        for _ in range(2):
            ceiling = CASES_REASONING_TOKENS if think else 4096
            code, _reply = synthesizer.compile(unit, failure=failure, previous=previous,
                                               reasoning=think, max_tokens=ceiling)
            if code is None:
                last_diag = synthesizer.provider.calls[-1].diagnostic if synthesizer.provider.calls else ""
                if not think and last_diag in ("DEGENERATE_LOOP", "TRUNCATED_JSON") \
                        and _can_think(synthesizer, unit, failure, previous):
                    think = True
                    continue
                break
            relative, content = unit_source(ws, unit, code)
            # The same two checks a build makes before it runs a body.
            if leak_scanner.scan_text("\n".join([code.body, *code.imports]), relative) \
                    or ast_guard.purity_violations(unit.language, code.body, code.imports):
                why = "its body was refused by the safety checks"
                break
            write_text(root, relative, content)
            built = runner.build(ws, root, (unit.language,))
            if built.ok:
                kept = code
                break
            why = f"it does not build: {_reason(built.log)}"
            failure, previous = f"build failed:\n{diagnostic_span(built.log, 1500)}", code.body
            if not think and _can_think(synthesizer, unit, failure, previous):
                think = True
    finally:  # a provider error must not leave a body that does not build, or no program, behind
        if kept is None:
            _stub(runner, ws, root, unit)
    if kept is None:
        found.broken[name] = why
    return kept


def _probe_unit(runner: Runner, ws: Workspace, root: Path, scratch: Path, spec: UnitDesign, code: UnitCode,
                cases: list[dict[str, Any]], deadline: float, found: Rehearsal) -> None:
    unit = ws.units[spec.name]
    began = time.monotonic()
    deadline = min(deadline, began + UNIT_SECONDS)
    if began >= deadline:
        return
    agreed = [case for case, reply in zip(cases, runner.run_cases(ws, root, cases), strict=True)
              if case_passes(reply, case["expect"])]

    probes = [{"unit": spec.name, "input": v} for v in probe_inputs(
        ws.schema(unit.in_type), [c["input"] for c in cases], code.body, spec.preconditions)]
    replies = runner.run_cases(ws, root, probes, max_hangs=2, deadline=began + (deadline - began) / 2)
    original = [_answer(reply, spec, unit, probe["input"]) for probe, reply in zip(probes, replies, strict=True)]
    # A faulty copy is only asked what the first body answered: nothing else could tell the two apart.
    answered = [at for at, text in enumerate(original) if text is not None]
    asked = [probes[at] for at in answered]

    mutants = mutation_audit.generate_mutants(unit.language, code.body, unit.errors, MutationAdequacyPolicy())
    tree = scratch / "mutant"
    clone_tree(root, tree)
    codes = [UnitCode(mutant.body, code.imports) for mutant in mutants]
    refused = runner.unviable_bodies(ws, tree, unit, codes)
    tells: list[set[int]] = []  # for each unnoticed fault, the probes on which it answers differently
    tried = 0
    for number, mutated in enumerate(codes):
        if time.monotonic() > deadline:
            break
        if refused is not None and number in refused:
            continue
        clone_tree(root, tree)
        if (root / "bin").is_dir():  # callees in other languages are called as built programs
            shutil.copytree(root / "bin", tree / "bin", dirs_exist_ok=True)
        write_text(tree, *unit_source(ws, unit, mutated))
        if refused is None and not runner.build(ws, tree, (unit.language,), ffi_cdylib=False).ok:
            continue
        tried += 1
        replies = runner.run_cases(ws, tree, agreed, timeout=MUTANT_SECONDS, max_hangs=1)
        if any(("ok" in r or "err" in r) and not case_passes(r, c["expect"])
               for c, r in zip(agreed, replies, strict=True)):
            continue  # the locked cases already notice it
        differs = set()
        replies = runner.run_cases(ws, tree, asked, timeout=MUTANT_SECONDS, retry=False)
        for at, reply in zip(answered, replies, strict=True):
            if ("ok" in reply or "err" in reply) and not case_passes(reply, json.loads(original[at])):
                differs.add(at)
        tells.append(differs)

    held = {canonical_jcs(c["input"]) for c in cases}
    texts: dict[int, str] = {}
    for at in set().union(*tells) if tells else set():
        try:
            text = canonical_jcs(probes[at]["input"])
        except IntegrityError:
            continue
        if text not in held:
            texts[at] = text
    open_faults = {n for n, differs in enumerate(tells) if differs & texts.keys()}
    found.scores[spec.name] = (tried, len(tells), len(open_faults))
    number = 0
    while open_faults and number < MAX_NEW_CASES:
        best = max(texts, key=lambda at: (sum(at in tells[n] for n in open_faults), -len(texts[at]), -at))
        closes = {n for n in open_faults if best in tells[n]}
        open_faults -= closes
        number += 1
        expect = original[best]
        found.cases.append({"case_id": f"{spec.name}-r{number}", "unit": spec.name,
                            "kind": _kind(spec, expect),
                            "input_jcs": texts.pop(best), "expect_jcs": expect})


# The boolean fields by which a unit that declares no error code says it refused.
_GRANTS = frozenset({"valid", "ok", "is_valid", "allowed", "accepted", "success", "passed", "verified"})


def _kind(spec: UnitDesign, expect: str) -> str:
    """"nok" for an error, and for the refusal of a unit that can only refuse through a flag of its answer."""
    value = json.loads(expect)
    if "ok" not in value:
        return "nok"
    answer = value["ok"]
    try:
        coded = bool(parse_signature(spec.signature)[3])
    except PreflightError:
        coded = True
    refused = isinstance(answer, dict) and any(answer.get(name) is False for name in _GRANTS)
    return "nok" if refused and not coded else "ok"


def _consistent(synthesizer: Synthesizer, runner: Runner, ws: Workspace, root: Path, spec: UnitDesign,
                cases: list[dict[str, Any]], confirmed: frozenset[str], found: Rehearsal) -> UnitCode | None:
    """A body for one unit that agrees with every confirmed case, or None. The first one's answers are kept: it was
    written without having seen any case."""
    name = spec.name
    unit = ws.units[name]
    code = _write(synthesizer, runner, ws, root, name, found)
    for attempt in range(2):
        if code is None:
            return None
        replies = runner.run_cases(ws, root, cases)
        if attempt == 0:
            for case, reply in zip(cases, replies, strict=True):
                answer = _answer(reply, spec, unit, case["input"])
                if answer is not None:
                    found.answers[case["case_id"]] = answer
        wrong = [(case, reply) for case, reply in zip(cases, replies, strict=True)
                 if case["case_id"] in confirmed and not case_passes(reply, case["expect"])]
        if not wrong:
            return code
        if attempt == 1:
            found.unmet[name] = [case["case_id"] for case, _ in wrong]
            found.got.update({case["case_id"]: json.dumps(reply, separators=(",", ":"))[:300]
                              for case, reply in wrong})
            found.instead.update({case["case_id"]: answer for case, reply in wrong
                                  if (answer := _answer(reply, spec, unit, case["input"])) is not None})
        else:
            shown = "\n".join(describe(case, reply, unit=unit) for case, reply in wrong[:4])[:1500]
            code = _write(synthesizer, runner, ws, root, name, found, shown, code.body, reasoning=True)
    found.broken[name] = "its body contradicts confirmed cases"
    _stub(runner, ws, root, unit)
    return None


def rehearse(design: BuildSpec, provider: Provider, *, confirmed: frozenset[str] = frozenset(),
             only: frozenset[str] | None = None, cached: dict[str, UnitCode] | None = None,
             notify: Callable[[str], None] | None = None,
             seconds: float = SECONDS) -> Rehearsal:
    """Candidate cases for the model-written units of an audited design, none of which contradicts a case named in
    `confirmed`. A unit that cannot be written so is left as it is, with the trap stub standing in for it while the
    others are built and run; nothing here can refuse the design. `only` limits the rehearsal to those units and the
    ones they call; `cached` reuses already-verified bodies for untouched upstream callees."""
    found = Rehearsal()
    ws = workspace_from_design(design)
    wanted = [name for name, unit in ws.units.items() if unit.lane == "LLM_BLU_NARROW"]
    targets = set(only) if only is not None else None
    if only is not None:
        asked = set(only)
        for name in reversed([n for wave in kahn_waves(ws) for n in wave]):
            if name in asked:
                asked.update(ws.units[name].callees)
        wanted = [name for name in wanted if name in asked]
    if not wanted:
        return found
    specs = {u.name: u for u in design.units}
    cases = oracle_cases(design)
    compiler = SoftwareEpochContextCompiler(design.model_copy(update={"cases": ()}),
                                            {name: unit.uid for name, unit in ws.units.items()})
    synthesizer = Synthesizer(provider, compiler)
    synthesizer.label = "rehearsal:"
    with tempfile.TemporaryDirectory(prefix="polyfax_rehearsal_") as temporary:
        scratch = Path(temporary)
        cancel = getattr(provider, "cancel_event", None)
        runner = Runner(Sandbox(scratch / "sandbox", cancelled=cancel.is_set if cancel else None))
        root = scratch / "tree"
        build_skeleton(ws, runner, root)
        written: dict[str, UnitCode] = {}
        reused: set[str] = set()
        dirty_langs: set[str] = set()
        dead: set[str] = set()  # units a call to which reaches a trap, generated glue over one included
        for wave in kahn_waves(ws):  # callees first: a body can only be run on callees that have one
            for name in wave:
                stubbed = [c for c in ws.units[name].callees if c in dead]
                if name not in wanted:
                    if stubbed:
                        dead.add(name)
                    continue
                if stubbed:  # its calls would only reach a trap, which proves nothing about it
                    found.broken[name] = f"it calls {', '.join(stubbed)}, which has no working throwaway"
                elif cached and name in cached and (targets is None or name not in targets):
                    unit = ws.units[name]
                    write_text(root, *unit_source(ws, unit, cached[name]))
                    written[name] = cached[name]
                    reused.add(name)
                    dirty_langs.add(unit.language)
                else:
                    if dirty_langs:
                        built = runner.build(ws, root, tuple(sorted(dirty_langs)))
                        dirty_langs.clear()
                        if not built.ok:
                            raise PreflightError(f"cached rehearsal bodies do not build: {_reason(built.log)}")
                    if notify:
                        notify(f"Rehearsal: writing a throwaway {name}.")
                    mine = [c for c in cases if c["unit"] == name]
                    try:
                        code = _consistent(synthesizer, runner, ws, root, specs[name], mine, confirmed, found)
                    except ProviderError as exc:
                        code, found.broken[name] = None, str(exc)[:200]
                    if code is not None:
                        written[name] = code
                if name not in written:
                    dead.add(name)
                if notify and name in found.broken:
                    notify(f"Rehearsal: {name} is left out: {found.broken[name]}")
        if dirty_langs:
            built = runner.build(ws, root, tuple(sorted(dirty_langs)))
            dirty_langs.clear()
            if not built.ok:
                raise PreflightError(f"cached rehearsal bodies do not build: {_reason(built.log)}")
        found.written = dict(written)
        found.skipped = [n for n in wanted if n not in written]
        for name, code in written.items():
            if name in reused or not specs[name].postconditions:
                continue
            if notify:
                notify(f"Rehearsal: fuzzing the throwaway {name} against its postconditions.")
            gaps = _fuzz_unit(runner, ws, root, specs[name], code, [c for c in cases if c["unit"] == name])
            if gaps:
                found.gaps[name] = gaps
        deadline = time.monotonic() + seconds
        for name, code in written.items():
            if name in reused:
                continue
            mine = [c for c in cases if c["unit"] == name]
            if notify:
                notify(f"Rehearsal: planting faults in {name} and looking for inputs that expose them.")
            _probe_unit(runner, ws, root, scratch, specs[name], code, mine, deadline, found)
    return found
