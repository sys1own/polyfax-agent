"""A caller of a chain is asked for its own error codes and one passed on from each callee, not for every code of every
stage below it. No network."""

from __future__ import annotations

from support import ScriptedTransport, case
from test_planner_airgap import service

from polyfax_agent.consistency.autospec_gate import error_duties, unit_needs
from polyfax_agent.planner.card_checks import unraised_errors
from polyfax_agent.schemas.design import BuildSpec, UnitDesign

CHAIN = {"tokenize": ("E_EMPTY_INPUT", "E_INVALID_CHAR", "E_NUMBER_OVERFLOW"),
         "parse": ("E_UNEXPECTED_TOKEN", "E_MISSING_SEMICOLON", "E_UNBALANCED_PAREN"),
         "type_check": ("E_DUPLICATE_VARIABLE", "E_UNDEFINED_VARIABLE"),
         "optimize": ("E_DIVISION_BY_ZERO", "E_CONSTANT_OVERFLOW"),
         "emit": ()}


def _design(raises: dict[str, str] | None = None) -> BuildSpec:
    units, carried, below = [], (), None
    for name, own in CHAIN.items():
        carried += own
        spec = [f"Call {below}(input). If it returns an error, propagate that exact error."] if below else []
        spec += [f"On this fault -> {code}." for code in own]
        spec.append((raises or {}).get(name, ""))
        units.append(UnitDesign(name=name, language="rust", signature=f"{name}(Src) -> Src ! {'|'.join(carried)}",
                                spec=" ".join(spec), callees=(below,) if below else ()))
        below = name
    return BuildSpec(title="chain", mode="GREENFIELD", types={"Src": {"text": "string"}}, units=tuple(units))


def _asked(design: BuildSpec, name: str, cases: list) -> list[str]:
    held = [c.model_dump(mode="json") for c in cases]
    return [gap for gap in unit_needs(design, name, held).get("gaps", []) if gap.startswith("a case that expects")]


def test_a_five_wave_chain_needs_its_own_codes_and_one_passed_on_per_callee():
    design = _design()
    duties = {name: error_duties(design, name) for name in CHAIN}
    assert {name: own for name, (own, _) in duties.items()} == CHAIN
    assert duties["tokenize"][1] == ()
    assert [callee for callee, _ in duties["emit"][1]] == ["optimize"] and len(duties["emit"][1][0][1]) == 10

    needed = sum(len(own) + len(passed_on) for own, passed_on in duties.values())
    every = sum(len(unit.signature.split("! ")[1].split("|")) for unit in design.units)
    assert (needed, every) == (14, 37) and needed < every / 2


def test_one_passed_on_error_answers_for_a_callee_and_the_units_own_codes_do_not():
    design = _design()
    asked = _asked(design, "parse", [])
    assert len(asked) == 4, asked
    assert asked[-1] == ("a case that expects the error E_EMPTY_INPUT (or another that tokenize passes on: "
                         "E_INVALID_CHAR, E_NUMBER_OVERFLOW)")
    any_of_them = case("parse", 1, "nok", {"text": "@"}, {"err": "E_INVALID_CHAR"})
    assert len(_asked(design, "parse", [any_of_them])) == 3
    assert [g.split()[6] for g in _asked(design, "emit", [])] == ["E_EMPTY_INPUT"]
    assert _asked(design, "emit", [case("emit", 1, "nok", {"text": "1/0"}, {"err": "E_DIVISION_BY_ZERO"})]) == []
    # The same words the drafter's unreachable-error path reads.
    assert unraised_errors([("BOUNDARY_GAP", f"unit emit still needs {_asked(design, 'emit', [])[0]}")]) \
        == {("emit", "E_EMPTY_INPUT")}


def test_a_code_the_caller_raises_itself_is_still_asked_for_by_name():
    design = _design({"type_check": "A literal past the range -> E_NUMBER_OVERFLOW.",
                      "optimize": "If type_check returns an error E_INVALID_CHAR, propagate it."})
    assert "E_NUMBER_OVERFLOW" in error_duties(design, "type_check")[0]
    assert "E_INVALID_CHAR" not in error_duties(design, "optimize")[0], "naming what is handed on raises nothing"


def test_case_calls_for_different_units_open_with_the_same_bytes(tmp_path):
    """Nothing about a batch, its notes or its held cases comes before the contract every case call shares."""
    design = _design()
    planner = service(tmp_path, ScriptedTransport())
    payload = {"request": "a chain", "session_id": "s"}
    held = [case("parse", 1, "nok", {"text": "@"}, {"err": "E_INVALID_CHAR"}).model_dump(mode="json")]
    jobs = [planner._case_job(payload, design, batch, notes, held, delta=delta, think=delta)
            for batch, notes, delta in ((["tokenize", "parse"], "", False), (["emit"], "", False),
                                        (["parse"], "VACUOUS_ORACLE: parse/parse-1: wrong", True))]
    parts = [planner._parts(mode, sections) for mode, sections, _ in jobs]
    assert len({head for head, _ in parts}) == 1 and len({task for _, task in parts}) == 3
    assert parts[0][0].startswith("## REQUEST\n") and "## DESIGN\n" in parts[0][0]
    assert [job[2]["case_ceilings"] for job in jobs] == [(32, 24)] * 3
