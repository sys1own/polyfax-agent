"""Locked cases keep every space and write no nulls, and a dropped error is listed once. No network."""

from __future__ import annotations

import json
import re
from pathlib import Path

from support import case

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.planner.action_card_service import cases_from_reply
from polyfax_agent.planner.card_checks import with_removals_stated
from polyfax_agent.schemas.design import AssumptionDesign, BuildSpec, UnitDesign

STATIC = Path(__file__).resolve().parents[1] / "polyfax_agent" / "static"


def test_a_drafted_case_is_locked_as_the_wire_carries_it():
    node = {"kind": "Int", "value": 1, "left": None, "nodes": [{"name": None, "value": 2}]}
    reply = {"cases": [{"unit": "emit", "kind": "ok", "input": {"node": node, "v": {"$repeat": None, "count": 2}},
                        "expect": {"ok": {"arg1": "1", "arg2": None}}}]}
    [held] = cases_from_reply(reply, {"emit"})
    assert json.loads(held["input_jcs"]) == {"node": {"kind": "Int", "value": 1, "nodes": [{"value": 2}]},
                                             "v": {"$repeat": None, "count": 2}}
    assert held["expect_jcs"] == '{"ok":{"arg1":"1"}}'


def _cli(*rows) -> BuildSpec:
    unit = UnitDesign(name="cli", language="python", signature="cli(In) -> Out ! E_USAGE", spec="One space only.")
    cases = tuple(case("cli", n, kind, {"line": line}, expect) for n, (kind, line, expect) in enumerate(rows, 1))
    return BuildSpec(title="cli", mode="GREENFIELD", types={"In": {"line": "string"}, "Out": {"n": "int"}},
                     units=(unit,), cases=cases)


def test_inputs_that_differ_only_in_spacing_are_two_inputs():
    good, bad = ("ok", "LoadConst t0 5", {"ok": {"n": 1}}), ("nok", "LoadConst  t0 5", {"err": "E_USAGE"})

    def conflicts(design):
        return [f for f in audit(design, coverage=False, drafted=True).findings if f.code == "CONFLICTING_ORACLE_CASE"]

    assert not conflicts(_cli(good, bad))
    assert conflicts(_cli(good, ("nok", "LoadConst t0 5", {"err": "E_USAGE"})))


def test_the_page_shows_every_space_of_a_case():
    styles = (STATIC / "styles.css").read_text()
    [selectors] = re.findall(r"^([^{}\n]*\.case-text[^{}\n]*)\{ white-space: pre-wrap; overflow-wrap: anywhere; \}",
                             styles, re.M)
    assert {s.strip() for s in selectors.split(",")} \
        == {".scenario .case-text", ".assumption > span", ".check-row p"}


def _removed(*assumptions: str) -> tuple:
    units = tuple(UnitDesign(name=name, language="rust", signature=f"{name}(A) -> A ! E_KEPT")
                  for name in ("emit", "parse"))
    design = BuildSpec(title="t", mode="GREENFIELD", types={"A": {"x": "int"}}, units=units,
                       assumptions=tuple(AssumptionDesign(category="ERROR_SEMANTICS", statement=s)
                                         for s in assumptions))
    asked = {("emit", "E_INVALID_INDEX"), ("emit", "E_MALFORMED_NODE"), ("parse", "E_EMPTY_PROGRAM")}
    once = with_removals_stated(design, {("emit", "E_INVALID_INDEX")})
    return tuple(a.statement for a in with_removals_stated(once, asked).assumptions), design, asked


def test_dropped_errors_are_listed_once_a_unit():
    said, design, asked = _removed()
    assert [s.split(":")[0] for s in said] == ["emit no longer declares E_INVALID_INDEX, E_MALFORMED_NODE",
                                               "parse no longer declares E_EMPTY_PROGRAM"]
    twice = with_removals_stated(with_removals_stated(design, asked), asked)
    assert tuple(a.statement for a in twice.assumptions) == said


def test_the_contracts_own_note_of_a_removal_is_not_repeated():
    own = ("E_EMPTY_PROGRAM is unreachable from parse. E_INVALID_INDEX and E_MALFORMED_NODE are unreachable from "
           "emit. These error codes are omitted from the signatures.")
    assert _removed(own)[0] == (own,)
    # A note that only says what a code means does not say that it was dropped.
    meaning = "emit returns E_INVALID_INDEX and E_MALFORMED_NODE for a bad node; parse returns E_EMPTY_PROGRAM."
    assert len(_removed(meaning)[0]) == 3
