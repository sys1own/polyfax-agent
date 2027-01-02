"""A rehearsal of a multi-wave Rust chain beside a Python command line: every wave is written, and a unit that cannot
be written costs only itself and its callers, never the program the other units run in. No network."""

from __future__ import annotations

import shutil

import pytest
from support import ScriptedTransport, body, case
from test_rehearsal import _provider

from polyfax_agent.planner.rehearsal import rehearse
from polyfax_agent.schemas.design import BuildSpec, UnitDesign

pytestmark = pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")

STAGES = ("stage_one", "stage_two", "stage_three", "stage_four", "stage_five")
BROKEN = body('let before: i64 = "text";\nOk(Num { value: before })')


def _step(number: int) -> dict:
    if not number:
        return body('if input.value < 0 { return Err("E_NEG"); }\nOk(Num { value: input.value + 1 })')
    return body(f"let before = {STAGES[number - 1]}(input)?;\nOk(Num {{ value: before.value + 1 }})")


def _unit(name: str, language: str, callees: tuple[str, ...] = ()) -> UnitDesign:
    return UnitDesign(name=name, language=language, signature=f"{name}(Num) -> Num ! E_NEG", callees=callees,
                      spec=" ".join([*(f"Call {c}(input)." for c in callees), "Refuse a negative value with E_NEG."]),
                      preconditions=("input.value <= 1000",), postconditions=("output.value >= 0",))


def _design(*extra: UnitDesign) -> BuildSpec:
    units = [_unit(name, "rust", (STAGES[n - 1],) if n else ()) for n, name in enumerate(STAGES)]
    units += [_unit("finish", "python"), *extra]
    steps = {name: n + 1 for n, name in enumerate(STAGES)} | {"finish": 1, **{u.name: 1 for u in extra}}
    cases = []
    for name, added in steps.items():
        cases += [case(name, 1, "ok", {"value": 2}, {"ok": {"value": 2 + added}}),
                  case(name, 2, "ok", {"value": 0}, {"ok": {"value": added}}),
                  case(name, 3, "nok", {"value": -1}, {"err": "E_NEG"})]
    return BuildSpec(title="chain", mode="GREENFIELD", types={"Num": {"value": "int"}}, units=tuple(units),
                     cases=tuple(cases))


def _bodies(**changed) -> dict:
    python = body('if input.value < 0:\n    raise PolyError("E_NEG")\nreturn Num(value=input.value + 1)')
    return {**{name: _step(n) for n, name in enumerate(STAGES)}, "finish": python, **changed}


def _rehearsed(tmp_path, design, bodies):
    said: list[str] = []
    transport = ScriptedTransport(compile=bodies)
    found = rehearse(design, _provider(tmp_path, transport), notify=said.append,
                     confirmed=frozenset(c.case_id for c in design.cases))
    return found, said, [key for mode, key in transport.seen if mode == "COMPILE"]


def test_every_wave_of_a_rust_chain_is_written_built_and_probed(tmp_path):
    found, said, written = _rehearsed(tmp_path, _design(), _bodies())
    assert found.broken == {} and found.skipped == [] and found.unmet == {} and found.gaps == {}
    assert sorted(written) == sorted([*STAGES, "finish"]), written
    assert set(found.scores) == {*STAGES, "finish"}
    assert found.answers["stage_five-1"] == '{"ok":{"value":7}}'
    assert not any("missing binary" in line or "left out" in line for line in said)


def test_a_higher_wave_that_does_not_build_leaves_the_lower_waves_rehearsed(tmp_path):
    found, said, written = _rehearsed(tmp_path, _design(), _bodies(stage_four=BROKEN))
    assert found.skipped == ["stage_four", "stage_five"]
    assert found.broken["stage_four"].startswith("it does not build: error"), found.broken
    assert found.broken["stage_five"] == "it calls stage_four, which has no working throwaway"
    assert "stage_five" not in written, "a body that can only reach a trap is not paid for"
    assert set(found.scores) == {"stage_one", "stage_two", "stage_three", "finish"}
    assert found.answers["stage_three-1"] == '{"ok":{"value":5}}'
    assert any(line.startswith("Rehearsal: stage_four is left out: it does not build") for line in said)


@pytest.mark.parametrize("second", ["no JSON here", BROKEN], ids=["no second body", "second body broken too"])
def test_a_unit_that_cannot_be_written_leaves_its_neighbour_runnable(tmp_path, second):
    """"aside" shares the Rust program with the chain and is written after stage_one has failed."""
    aside = _unit("aside", "rust")
    found, _, _ = _rehearsed(tmp_path, _design(aside), _bodies(stage_one=[BROKEN, second], aside=_step(0)))
    assert "aside" in found.scores and "finish" in found.scores and "aside" not in found.broken
    assert found.skipped == list(STAGES)


def test_a_body_that_contradicts_confirmed_cases_leaves_the_program_built(tmp_path):
    wrong = body("Ok(Num { value: 0 })")
    found, _, _ = _rehearsed(tmp_path, _design(), _bodies(stage_two=wrong))
    assert found.broken["stage_two"] == "its body contradicts confirmed cases"
    assert set(found.scores) == {"stage_one", "finish"} and found.unmet["stage_two"]


def test_a_unit_that_reaches_a_missing_one_through_generated_glue_is_not_written(tmp_path):
    """"shown" calls a unit the host generates, which calls the chain: a trap all the way down."""
    glue = _unit("finish", "python", ("stage_five",)).model_copy(
        update={"emitter_kind": "FFI_PYO3_CBINDGEN_GLUE", "emitter_spec_jcs": "{}"})
    design = _design()
    design = design.model_copy(update={
        "units": (*design.units[:-1], glue, _unit("shown", "python", ("finish",))),
        "cases": (*(c for c in design.cases if c.unit != "finish"),
                  case("shown", 1, "ok", {"value": 2}, {"ok": {"value": 8}}))})
    found, _, written = _rehearsed(tmp_path, design, _bodies(stage_one=BROKEN, shown=body("return finish(input)")))
    assert found.broken["shown"] == "it calls finish, which has no working throwaway", (found.broken, found.unmet)
    assert "shown" not in written and "shown" not in found.unmet
