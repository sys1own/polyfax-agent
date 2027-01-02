"""Three things that cost a second draft of the contract for nothing a redraft decides: a name written without its
"input." or quotes, a required command line the first draft was never told about, and a contract a few tokens over
the builder's limit. No network."""

from __future__ import annotations

import pytest
from support import ScriptedTransport, user_text
from test_planner_airgap import planner_replies, service
from test_predicate_contract import GROWS, design, drafted, unenforced

from polyfax_agent.consistency.predicate_types import rooted
from polyfax_agent.control.context_compiler import (
    BLOCK_A_MAX,
    assumptions_left_out,
    block_a_text,
    block_a_token_count,
)
from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.planner.action_card_service import design_from_reply
from polyfax_agent.planner.request_parts import required_parts
from polyfax_agent.schemas.design import AssumptionDesign

FIELDS = {"input": {"nodes": "[Node]", "root": "int", "kind": "string", "statements": "[Node]"},
          "output": {"nodes": "[Node]", "total": "int", "items": "[Node]"}}
VALUES = frozenset({"Eof", "Number", "root"})


@pytest.mark.parametrize(("written", "read"), [
    # The list being walked, although the output holds one of the same name.
    ("all(nodes[n.left] != null for n in input.nodes)", "all((input.nodes[n.left] != null for n in input.nodes))"),
    # A list only one side has, read from inside a walk over the other.
    ("all(items[n.left] != null for n in input.nodes)", "all((output.items[n.left] != null for n in input.nodes))"),
    ("total >= 0", "output.total >= 0"),
    ("len(items) == len(input.nodes)", "len(output.items) == len(input.nodes)"),
    ("output.items[-1].kind == Eof", "output.items[-1].kind == 'Eof'"),
    ("all(n.kind in (Eof, Number) for n in output.items)",
     "all((n.kind in ('Eof', 'Number') for n in output.items))"),
    # A field of that name is the field, not the enum value spelled the same way.
    ("output.total != root", "output.total != input.root"),
])
def test_a_bare_name_that_can_mean_one_thing_is_read_as_that(written, read):
    assert rooted(written, FIELDS, VALUES) == read


@pytest.mark.parametrize("written", [
    "len(nodes) > 0",  # both records have one, and nothing says which
    "all(kind != 'x' for n in output.items)",  # inside a walk a bare scalar may be the item's own field
    "output.total == emitted_code",  # a name nothing declares
    "all(ord(c) < 128 for c in input.nodes)",
    "output.nodes is non-empty",
    "the total is never negative",
    "output.total >= 0",  # already runs
])
def test_anything_else_is_left_as_written(written):
    assert rooted(written, FIELDS, VALUES) == written


def test_a_precondition_is_never_given_an_output_name():
    assert rooted("total >= 0", {"input": FIELDS["input"]}, VALUES) == "total >= 0"


def test_a_bare_name_costs_no_second_contract_call(tmp_path):
    bare = "len(ledger.entries) >= 0"
    transport, card, said = drafted(tmp_path, lambda user, n: design(GROWS, preconditions=(bare,)))
    assert transport.steps().count("CONTRACT") == 1, (transport.steps(), said)
    assert any("Completed the names in 1 predicate(s)" in s for s in said), said
    assert unenforced(card) == [] and card.card_state == "READY_FOR_APPROVAL", card.autospec_audit


@pytest.mark.parametrize(("request_text", "said"), [
    ("Rust stages plus a Python CLI finalizer", ["Python command line", "argv: [string]"]),
    ("a command-line calculator", ["a command line", "argv: [string]"]),
    ("a C ABI library", ["FFI_PYO3_CBINDGEN_GLUE"]),
])
def test_the_first_draft_is_told_the_parts_that_will_be_looked_for(request_text, said):
    told = " ".join(required_parts(request_text))
    assert all(part in told for part in said), told


@pytest.mark.parametrize("request_text", ["add two numbers", "a Python library, not a CLI"])
def test_no_part_is_asked_for_that_the_request_does_not_name(request_text):
    assert required_parts(request_text) == []


def test_the_parts_reach_the_first_contract_call(tmp_path):
    transport = ScriptedTransport(planner=planner_replies())
    service(tmp_path, transport).draft("quota check with a Python CLI")
    first = user_text(transport.payloads[0])
    assert "## REQUIRED PARTS" in first and "argv: [string]" in first


def sized(over: int, sources: tuple[str, ...] = ()):
    """A design whose Block A is `over` tokens past the limit with all its assumptions, and short of it without."""
    assumptions = tuple(AssumptionDesign(category="ENV_CONTRACT", statement=f"{source} {number} " + "y" * 200,
                                         provenance=source) for number, source in enumerate(sources))
    unit = {"name": "one", "language": "python", "signature": "one(In) -> Out", "spec": "s"}
    reply = {"title": "t", "types": {"In": {"n": "int"}, "Out": {"n": "int"}}, "units": [unit]}
    built = design_from_reply(reply, "GREENFIELD", "t").model_copy(update={"assumptions": assumptions})
    uids = {"one": "u" * 64}
    low, high = 1, 60_000
    while low < high:  # the spec that puts the whole contract exactly `over` past the limit
        middle = (low + high) // 2
        grown = built.model_copy(update={"units": (built.units[0].model_copy(update={"spec": "x" * middle}),)})
        whole = estimate_tokens(block_a_text(grown.model_copy(update={"assumptions": ()}), uids)) + sum(
            estimate_tokens('"' + a.statement[:240] + '",') for a in grown.assumptions)
        low, high = (middle + 1, high) if whole < BLOCK_A_MAX + over else (low, middle)
    return built.model_copy(update={"units": (built.units[0].model_copy(update={"spec": "x" * low}),)}), uids


def test_a_contract_a_little_over_leaves_out_the_planners_last_assumptions():
    built, uids = sized(30, ("USER_EXPLICIT", "PLANNER_INFERRED_APPROVED", "PLANNER_INFERRED_APPROVED"))
    assert assumptions_left_out(built, uids) == 1
    text = block_a_text(built, uids)
    assert "USER_EXPLICIT 0" in text and "PLANNER_INFERRED_APPROVED 1" in text
    assert "PLANNER_INFERRED_APPROVED 2" not in text
    assert block_a_token_count(built, uids) <= BLOCK_A_MAX
    assert len(built.assumptions) == 3  # the card keeps them all


def test_the_users_own_assumptions_are_never_left_out():
    built, uids = sized(30, ("USER_EXPLICIT", "USER_EXPLICIT"))
    assert assumptions_left_out(built, uids) == 0
    assert block_a_token_count(built, uids) > BLOCK_A_MAX


def test_a_contract_far_over_is_still_refused_by_what_is_over_without_them():
    built, uids = sized(900, ("PLANNER_INFERRED_APPROVED",) * 2)
    assert assumptions_left_out(built, uids) == 2
    assert block_a_token_count(built, uids) > BLOCK_A_MAX
    assert "PLANNER_INFERRED_APPROVED 0" not in block_a_text(built, uids)


def test_a_contract_within_the_limit_keeps_every_assumption():
    built, uids = sized(-600, ("PLANNER_INFERRED_APPROVED",) * 2)
    assert assumptions_left_out(built, uids) == 0 and "PLANNER_INFERRED_APPROVED 1" in block_a_text(built, uids)
