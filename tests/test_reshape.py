"""A body whose removed checks only crash is written once more; nothing about what counts as a kill changes."""

from __future__ import annotations

import shutil

import pytest
from support import ScriptedTransport, body, case, run_build

from polyfax_agent.schemas.design import BuildSpec, UnitDesign

needs = pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")

TYPES = {"PIn": {"items": "[int]", "index": "int"}, "POut": {"value": "int"}}
# Without its guard this indexes out of bounds and panics, so no locked case can answer for the guard.
ASSERTING = """if input.index < 0 || input.index >= input.items.len() as i64 {
    return Err("E_RANGE");
}
Ok(POut { value: input.items[input.index as usize] })"""
# The same behaviour, and without its guard it answers 0 where E_RANGE is locked.
ANSWERING = """if input.index < 0 || input.index >= input.items.len() as i64 {
    return Err("E_RANGE");
}
Ok(POut { value: input.items.get(input.index as usize).copied().unwrap_or(0) })"""


def design() -> BuildSpec:
    def c(number, items, index, expect, kind="ok"):
        return case("pick", number, kind, {"items": items, "index": index}, expect)

    missing = {"err": "E_RANGE"}
    unit = UnitDesign(name="pick", language="rust", signature="pick(PIn) -> POut ! E_RANGE",
                      spec="Return the item at index. Refuse an index outside the list with E_RANGE.")
    return BuildSpec(title="pick", types=TYPES, units=(unit,), cases=(
        c(1, [5, 6, 7], 0, {"ok": {"value": 5}}), c(2, [5, 6, 7], 2, {"ok": {"value": 7}}),
        c(3, [8, 9], 1, {"ok": {"value": 9}}), c(4, [5, 6, 7], 3, missing, "nok"),
        c(5, [5, 6, 7], -1, missing, "nok"), c(6, [], 0, missing, "nok")))


def compiles(transport: ScriptedTransport) -> list[str]:
    return [p["messages"][1]["content"] for p, (mode, _) in zip(transport.payloads, transport.seen, strict=True)
            if mode == "COMPILE"]


def said(events: list[dict]) -> list[str]:
    return [e["reason"] for e in events if e["type"] == "retry"]


@needs
def test_a_body_that_only_crashes_without_its_checks_is_written_once_more(tmp_path):
    events: list[dict] = []
    transport = ScriptedTransport(compile={"pick": [body(ASSERTING), body(ANSWERING)]})
    result = run_build(tmp_path, design(), transport,
                       tamper=lambda builder: setattr(builder, "hook", events.append))

    assert int(result.exit_code) == 0, result.summary
    assert result.mutation["pick"]["eff_ms"] >= result.mutation["pick"]["required"]
    first, second = compiles(transport)
    assert "crashed" in second and "CONTRACT_GUARD_DROP" in second and "crashed" not in first
    assert [r for r in said(events) if "writing the body once more" in r]


@needs
def test_it_is_written_once_more_only_once(tmp_path):
    transport = ScriptedTransport(compile={"pick": body(ASSERTING)})
    result = run_build(tmp_path, design(), transport)

    assert (int(result.exit_code), result.certificate_tag) == (1, 0x24)
    assert result.certificates[0]["reason"] == "LOW_EFF_MUTATION_SCORE"
    assert len(compiles(transport)) == 2
