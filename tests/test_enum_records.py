"""A record that only names an enum. The type format has no named enums, so a planner wraps one in a record and
the builder writes `TokenKind::Plus`, which does not compile."""

from __future__ import annotations

import json

from polyfax_agent.control.context_compiler import contract_text, enum_record_notes
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.schemas.design import BuildSpec, UnitDesign

TYPES = {"TokenKind": {"kind": "enum:num|plus"}, "Token": {"kind": "TokenKind", "value": "int?"},
         "In": {"mode": "enum:a|b"}, "Out": {"tokens": "[Token]"}}


def test_the_builder_is_told_that_a_record_naming_an_enum_is_not_one():
    design = BuildSpec(title="t", types=TYPES,
                       units=(UnitDesign(name="lex", language="rust", signature="lex(In) -> Out", spec="s"),))
    notes = json.loads(contract_text(design, {"lex": "u1"}))["type_notes"]
    assert len(notes) == 1 and notes[0].startswith('TokenKind is a record with one string field "kind"')
    assert 'value.kind == "num"' in notes[0]


def test_only_a_nested_one_enum_record_gets_a_note():
    assert enum_record_notes({"In": TYPES["In"], "Out": {"n": "int"}}) == []  # a unit's own input
    assert enum_record_notes({"P": {"kind": "enum:a|b", "n": "int"}, "Out": {"p": "P"}}) == []
    assert enum_record_notes({"K": {"k": "enum:a|b?"}, "Out": {"all": "map<K>"}})[0].count('value.k == "a"') == 1
    assert "type_notes" not in contract_text(BuildSpec(title="t", types={"Out": {"n": "int"}}), {})


def test_the_planner_is_told_not_to_make_one():
    assert "Never make a record just to name an enum" in PLANNER_PROTOCOL
