"""Case replies that loop or run to their ceiling: stopped early, salvaged, retried, or routed back to the contract."""

from __future__ import annotations

import json
import shutil

import httpx
import pytest
from support import (
    QUOTA_RUST,
    TAKE_BOUNDARY_CASES,
    TAKE_TYPES,
    TAKE_UNIT,
    TAKE_WEAK_CASES,
    ScriptedTransport,
    body,
    quota_design,
    run_build,
    take_replies,
    user_text,
)
from test_card_trust import _approve
from test_multi_project_and_caps import _running_server
from test_planner_airgap import service
from test_web_api_and_sse import TOKEN

from polyfax_agent.consistency.blueprint_builder import oracle_cases
from polyfax_agent.control.deepseek_provider import FLASH, LOOPED, Completion, DeepSeekTransport, Provider
from polyfax_agent.control.degeneration import DegenerationGuard, case_ceilings
from polyfax_agent.control.json_recovery import salvage_items
from polyfax_agent.governance.budget import BudgetGovernor, ledger_rows
from polyfax_agent.planner.action_card_service import cases_from_reply, design_from_reply
from polyfax_agent.schemas.errors import ProviderError
from polyfax_agent.schemas.repeats import expand, marked_sizes
from polyfax_agent.service.studio import Studio
from polyfax_agent.storage.state_db import StateDB

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo and python3")


def dumped(value) -> str:
    return json.dumps(value, separators=(",", ":"))


# ---- the guard, through the real streaming transport --------------------------------------------------------

def _case(number: int, argv=None) -> str:
    value = {"argv": argv} if argv is not None else {"x1": 0, "y1": number, "x2": 9, "y2": 9}
    return dumped({"unit": "cli", "kind": "ok", "input": value, "expect": {"ok": {"den": 1}}})


LOOPS = {
    "whitespace_flood": '{"cases":[' + " \n" * 4000,
    "repetition_cycle": '{"cases":[' + (_case(2) + ",") * 400,
    # Items that differ, so that only the count of them gives the loop away.
    "runaway_array": '{"cases":[{"unit":"cli","kind":"nok","input":{"argv":["area",'
    + "".join(f'"{n * 7}",' for n in range(4000)),
    "runaway_cases": '{"cases":[' + ",".join(_case(n) for n in range(400)),
}


def _streaming(text: str, consumed: list[str]) -> DeepSeekTransport:
    def chunks():
        for start in range(0, len(text), 4):
            consumed.append(text[start:start + 4])
            yield ("data: " + json.dumps({"choices": [{"delta": {"content": consumed[-1]}}]}) + "\n\n").encode()
        usage = {"usage": {"prompt_tokens": 100, "completion_tokens": 8192},
                 "choices": [{"delta": {}, "finish_reason": "length"}]}
        yield ("data: " + json.dumps(usage) + "\n\ndata: [DONE]\n\n").encode()

    transport = DeepSeekTransport("https://model.invalid", api_key="sk-offline-test-key")
    transport._client = httpx.Client(base_url="https://model.invalid", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=chunks())))
    return transport


def _provider(tmp_path, transport, cap=0.5):
    db = StateDB(tmp_path / "ledger.sqlite")
    return db, Provider(BudgetGovernor(db, "plan_x", "planner", cap), transport, planner=FLASH)


def _dangling(db):
    rows = db.query("SELECT hold_id, kind FROM billing_hash_chain")
    held = {r["hold_id"] for r in rows if r["kind"] == "HOLD"}
    return held - {r["hold_id"] for r in rows if r["kind"] != "HOLD"}


@pytest.mark.parametrize("loop", sorted(LOOPS))
def test_a_looping_stream_is_closed_within_a_few_hundred_tokens_and_settled(tmp_path, loop):
    consumed: list[str] = []
    db, provider = _provider(tmp_path, _streaming(LOOPS[loop], consumed))
    assert provider.call("planner_cases", "system", "MODE: CASES", label="plan:cases") is None
    record = provider.calls[-1]
    assert record.diagnostic == "DEGENERATE_LOOP" and record.finish_reason == LOOPED
    assert record.detail.startswith(f"{loop}: ") and "; ended " in record.detail
    assert record.completion_tokens < 1000, record.completion_tokens
    assert len("".join(consumed)) < len(LOOPS[loop]) / 2, "the rest of the stream was never read"
    # No usage arrives on a closed stream: the prompt is estimated, and the hold is settled, not left open.
    assert record.prompt_tokens > 0 and record.usd > 0 and not _dangling(db)
    assert [r["completion_tokens"] for r in ledger_rows(db)] == [record.completion_tokens]


def test_a_list_of_seventy_items_is_stopped_and_one_of_sixty_is_not():
    def fed(count):
        guard = DegenerationGuard(cases=True)
        return guard.feed(dumped({"cases": [{"unit": "u", "input": {"v": list(range(1000, 1000 + count))}}]}))

    assert fed(70) == "runaway_array" and fed(60) == ""


def test_an_ordinary_reply_is_not_taken_for_a_loop():
    cases = [{"unit": unit, "kind": "ok", "input": {"argv": ["area", *(str(n * k) for k in range(11))],
                                                    "data": {"$repeat": {"x": 1, "y": 2}, "count": 500}},
              "expect": {"ok": {"stdout": dumped({"n": n, "flags": [False] * 12})}}}
             for unit in ("cli", "area") for n in range(12)]
    for text in (dumped({"cases": cases}), json.dumps({"cases": cases}, indent=2)):
        guard = DegenerationGuard(cases=True)
        assert not any(guard.feed(text[i:i + 3]) for i in range(0, len(text), 3)), guard.reason


def test_a_tail_that_looks_private_is_not_kept(tmp_path):
    text = '{"cases":[' + '"/home/alice/notes",' * 200
    db, provider = _provider(tmp_path, _streaming(text, []))
    provider.call("planner_cases", "system", "MODE: CASES")
    assert "alice" not in provider.calls[-1].detail and "withheld" in provider.calls[-1].detail


# ---- salvage ------------------------------------------------------------------------------------------------

def test_only_whole_cases_are_salvaged():
    one, two = TAKE_WEAK_CASES[0], TAKE_WEAK_CASES[1]
    cut = '{"cases":[' + dumped(one) + "," + dumped(two) + ',{"unit":"take","kind":"ok","input":{"id":"bro'
    assert salvage_items(cut, "cases") == [one, two]
    assert salvage_items('{"cases":[1,' + dumped(one), "cases") == [] and salvage_items("no", "cases") == []


class Scripted(ScriptedTransport):
    """The case calls answer as `told` says, in order; each entry is (text, finish reason). Then the script."""

    def __init__(self, *told, **kwargs):
        super().__init__(**kwargs)
        self.told = list(told)

    def complete(self, payload):
        if self.told and ("MODE: CASES" in user_text(payload) or "MODE: ENRICH" in user_text(payload)):
            text, finish = self.told.pop(0)
            self.payloads.append(payload)
            self.seen.append(("CASES", finish))
            return Completion(text, 500, 0, 900, finish, loop="repetition_cycle" if finish == LOOPED else "")
        return super().complete(payload)

    def cases_payloads(self):
        return [p for p in self.payloads if "MODE: CASES" in user_text(p)]


def test_whole_cases_that_already_satisfy_the_audit_are_used_without_another_call(tmp_path):
    cut = dumped({"cases": TAKE_WEAK_CASES})[:-2] + ',{"unit":"take","kind":"ok","input":{"available":'
    transport = Scripted((cut, "length"), planner=take_replies())
    planner = service(tmp_path, transport)
    card = planner.draft("take from a count")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert len(transport.cases_payloads()) == 1
    assert len(planner.design(card.plan_session_id).cases) == len(TAKE_WEAK_CASES)


# ---- the ladder ---------------------------------------------------------------------------------------------

LOOPING = ('{"cases":[' + dumped(TAKE_WEAK_CASES[0]) + ",", LOOPED)


def test_a_unit_that_loops_twice_is_drawn_with_reasoning(tmp_path):
    transport = Scripted(LOOPING, LOOPING, planner=take_replies())
    card = service(tmp_path, transport).draft("take from a count")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    first, second, third = transport.cases_payloads()
    assert [p.get("temperature") for p in (first, second, third)] == [0.0, 0.2, None]
    assert first["thinking"] == second["thinking"] == {"type": "disabled"}
    assert third["thinking"] == {"type": "enabled"} and third["max_tokens"] == 8192
    assert third["model"] == FLASH and third["reasoning_effort"] == "low"
    assert "unreachable_errors" in user_text(second) and "frequency_penalty" not in second


def test_a_pair_that_loops_is_split_and_only_the_failing_unit_reasons(tmp_path):
    replies = take_replies()
    other = {**TAKE_UNIT, "name": "take_again", "signature": "take_again(TIn) -> TOut ! E_NEG|E_BIG"}
    replies["CONTRACT"]["units"] = [TAKE_UNIT, other]

    def drawn(unit):
        return (dumped({"cases": [{**c, "unit": unit} for c in TAKE_WEAK_CASES]}), "stop")

    # The pair fails twice; then `take` draws at once, and `take_again` needs all three steps.
    transport = Scripted(LOOPING, LOOPING, drawn("take"), LOOPING, LOOPING, drawn("take_again"), planner=replies)
    card = service(tmp_path, transport).draft("take from a count twice")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    asked = [(user_text(p).split("## UNITS\n")[1].split("\n")[0], p["thinking"]["type"])
             for p in transport.cases_payloads()]
    assert asked == [("take, take_again", "disabled")] * 2 + [("take", "disabled")] \
        + [("take_again", "disabled")] * 2 + [("take_again", "enabled")]


def test_every_step_failing_names_the_unit_and_how_each_try_ended(tmp_path):
    nothing = ('{"cases":[', LOOPED)
    transport = Scripted(nothing, nothing, ('{"cases":[', "length"), planner=take_replies())
    with pytest.raises(ProviderError) as refused:
        service(tmp_path, transport).draft("take from a count")
    said = str(refused.value)
    assert said.startswith("TRUNCATED_JSON: plan:cases for take gave no usable reply")
    assert "the same text was repeating" in said and "with reasoning was cut off at 8192" in said
    assert len(transport.cases_payloads()) == 3


def test_a_repair_asks_for_one_unit_at_a_time_with_a_small_ceiling(tmp_path):
    replies = take_replies()
    other = {**TAKE_UNIT, "name": "take_again", "signature": "take_again(TIn) -> TOut ! E_NEG|E_BIG"}
    spec = "Refuse with E_NEG if requested < 0, with E_BIG if requested > 100. Granted iff requested <= available."
    replies["CONTRACT"]["units"] = [{**TAKE_UNIT, "spec": spec}, {**other, "spec": spec}]

    def renamed(cases, unit):
        return [{**c, "unit": unit} for c in cases]

    replies["CASES"] = [{"cases": [*TAKE_WEAK_CASES, *renamed(TAKE_WEAK_CASES, "take_again")]},
                        {"cases": TAKE_BOUNDARY_CASES}, {"cases": renamed(TAKE_BOUNDARY_CASES, "take_again")}]
    transport = ScriptedTransport(planner=replies)
    card = service(tmp_path, transport).draft("take from a count twice")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    calls = [(user_text(p).split("## UNITS\n")[1].split("\n")[0], p["max_tokens"])
             for p in transport.payloads if "MODE: CASES" in user_text(p)]
    assert calls == [("take, take_again", 4096), ("take", 2048), ("take_again", 2048)]


def test_coverage_left_after_the_last_round_gets_one_more_cheap_call(tmp_path):
    spec = "Refuse with E_NEG if requested < 0, with E_BIG if requested > 100. Granted iff requested <= available."
    replies = take_replies()
    replies["CONTRACT"]["units"] = [{**TAKE_UNIT, "spec": spec}]
    # Three rounds that close nothing, then the top-up brings the missing boundaries.
    nothing = {"cases": []}
    replies["CASES"] = [{"cases": TAKE_WEAK_CASES}, nothing, nothing, {"cases": TAKE_BOUNDARY_CASES}]
    transport = ScriptedTransport(planner=replies)
    card = service(tmp_path, transport).draft("take from a count")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert sum("MODE: CONTRACT" in user_text(p) for p in transport.payloads) == 1
    assert [p["max_tokens"] for p in transport.payloads if "MODE: CASES" in user_text(p)] == [4096, 2048, 2048, 2048]


# ---- errors that nothing can cause --------------------------------------------------------------------------

def test_an_error_the_case_writer_calls_unreachable_goes_back_to_the_contract(tmp_path):
    ghost = {**TAKE_UNIT, "signature": "take(TIn) -> TOut ! E_NEG|E_BIG|E_GHOST"}
    replies = take_replies()
    replies["CONTRACT"] = [{**replies["CONTRACT"], "units": [ghost]}, replies["CONTRACT"]]
    replies["CASES"] = [{"cases": TAKE_WEAK_CASES, "unreachable_errors": [
        {"unit": "take", "error": "E_GHOST", "reason": "no rule returns it"}, {"error": "E_NOT_DECLARED"}]},
        {"cases": TAKE_WEAK_CASES}]
    transport = ScriptedTransport(planner=replies)
    planner = service(tmp_path, transport)
    card = planner.draft("take from a count")
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    first, second = [user_text(p) for p in transport.payloads if "MODE: CONTRACT" in user_text(p)]
    assert "no input can return E_GHOST (no rule returns it)" in second and "E_NOT_DECLARED" not in second
    assert planner.design(card.plan_session_id).units[0].signature == TAKE_UNIT["signature"]
    assert any("no longer declares E_GHOST" in a.statement for a in planner.design(card.plan_session_id).assumptions)


def test_a_report_about_an_error_some_case_already_raises_changes_nothing(tmp_path):
    replies = take_replies()
    replies["CASES"] = {"cases": TAKE_WEAK_CASES, "unreachable_errors": ["E_NEG"]}
    transport = ScriptedTransport(planner=replies)
    assert service(tmp_path, transport).draft("take from a count").card_state == "READY_FOR_APPROVAL"
    assert sum("MODE: CONTRACT" in user_text(p) for p in transport.payloads) == 1


def test_generated_glue_declares_the_errors_it_forwards():
    core = {**TAKE_UNIT, "name": "take"}
    glue = {"name": "take_ffi", "language": "python", "signature": "take_ffi(TIn) -> TOut", "spec": "calls take",
            "emitter_kind": "FFI_PYO3_CBINDGEN_GLUE", "callees": ["take"]}
    design = design_from_reply({"types": TAKE_TYPES, "units": [core, glue]}, "GREENFIELD", "take")
    assert design.units[1].signature == "take_ffi(TIn) -> TOut ! E_NEG|E_BIG"
    assert design.units[0].signature == TAKE_UNIT["signature"]


# ---- repeat markers over records ----------------------------------------------------------------------------

def test_a_repeated_record_expands_for_the_tests_and_stays_compact_on_the_card():
    value = {"segments": {"$repeat": {"x": 1000, "y": 2000}, "count": 500}}
    written = expand(value)["segments"]
    assert written == [{"x": 1000, "y": 2000}] * 500 and written[0] is not written[1]
    assert marked_sizes(value) == "len(segments)=500"
    drawn = cases_from_reply({"cases": [{"unit": "area", "kind": "ok", "input": value,
                                         "expect": {"ok": {"n": 500}}}]}, {"area"})
    assert "$repeat" in drawn[0]["input_jcs"] and len(drawn[0]["input_jcs"]) < 100
    design = quota_design()
    design = design.model_copy(update={"cases": (design.cases[0].model_copy(update={
        "input_jcs": dumped(value)}),)})
    assert len(oracle_cases(design)[0]["input"]["segments"]) == 500
    assert '{"$repeat": {"x1": 0' in __import__("polyfax_agent.planner.protocol").planner.protocol.PLANNER_PROTOCOL


# ---- oracle enrichment -----------------------------------------------------------------------------------------

SURVIVED = {"take": ("take BOUNDARY_RELATIONAL line 2: '<' -> '<='",)}
SPEC = "Refuse with E_NEG if requested < 0, with E_BIG if requested > 100. Granted iff requested <= available."


def _dispatched(tmp_path, transport):
    planner = service(tmp_path, transport)
    card = planner.draft("take from a count")
    _approve(planner, card)
    return planner, card


def test_enrichment_keeps_the_whole_cases_of_a_reply_that_looped(tmp_path):
    transport = Scripted(planner=take_replies())
    planner, card = _dispatched(tmp_path, transport)
    new = {"unit": "take", "kind": "ok", "input": {"available": 7, "requested": 7},
           "expect": {"ok": {"granted": True, "remaining": 0}}}
    transport.told = [(dumped({"cases": [new]})[:-2] + ',{"unit":"take","kind":"ok","input":{', LOOPED)]
    enriched = planner.enrich(card.plan_session_id, "run_1", card.blueprint_digest, SURVIVED)
    assert enriched.card_state == "READY_FOR_APPROVAL", enriched.autospec_audit["findings"]
    assert [c.unit for c in planner.design(card.plan_session_id).cases if '"available":7' in c.input_jcs] == ["take"]
    asked = [p for p in transport.payloads if "MODE: ENRICH" in user_text(p)]
    assert asked and all(p["temperature"] == 0.0 for p in asked), "a reply that was salvaged is not asked for again"


def test_a_unit_enrichment_cannot_draw_for_does_not_lose_the_others(tmp_path):
    replies = take_replies()
    other = {**TAKE_UNIT, "name": "take_again", "signature": "take_again(TIn) -> TOut ! E_NEG|E_BIG"}
    replies["CONTRACT"]["units"] = [{**TAKE_UNIT, "spec": SPEC}, {**other, "spec": SPEC}]
    replies["CASES"] = {"cases": [{**c, "unit": unit} for unit in ("take", "take_again")
                                  for c in TAKE_WEAK_CASES + TAKE_BOUNDARY_CASES]}
    more = {"unit": "take", "kind": "ok", "input": {"available": 7, "requested": 7},
            "expect": {"ok": {"granted": True, "remaining": 0}}}

    class OneLost(ScriptedTransport):
        def complete(self, payload):
            user = user_text(payload)
            if "MODE: ENRICH" in user and "## UNITS\ntake_again" in user:
                return Completion('{"cases":[', 500, 0, 900, LOOPED, loop="repetition_cycle")
            return super().complete(payload)

    transport = OneLost(planner={**replies, "ENRICH": {"cases": [more]}})
    planner, card = _dispatched(tmp_path, transport)
    both = {**SURVIVED, "take_again": ("take_again BOUNDARY_RELATIONAL line 2: '<' -> '<='",)}
    enriched = planner.enrich(card.plan_session_id, "run_1", card.blueprint_digest, both)
    assert [f for f in enriched.autospec_audit["findings"] if "take_again" in str(f)], "the gap is stated"
    added = [c for c in planner.design(card.plan_session_id).cases if '"available":7' in c.input_jcs]
    assert [c.unit for c in added] == ["take"]


# ---- the builder --------------------------------------------------------------------------------------------

@needs
def test_a_code_reply_that_loops_is_asked_for_again_with_a_little_temperature(tmp_path):
    class Looping(ScriptedTransport):
        looped = False

        def complete(self, payload):
            if not self.looped and "MODE: COMPILE" in user_text(payload):
                self.looped = True
                self.payloads.append(payload)
                return Completion('{"body_code":"', 500, 0, 300, LOOPED, loop="repetition_cycle")
            return super().complete(payload)

    transport = Looping(compile={"check_quota": body(QUOTA_RUST)})
    result = run_build(tmp_path, quota_design(), transport)
    assert result.verdict == "BUILD_CERTIFIED", result.message
    first, second = [p for p in transport.payloads if "MODE: COMPILE" in user_text(p)][:2]
    assert (first["temperature"], second["temperature"]) == (0.0, 0.2) and second["max_tokens"] == first["max_tokens"]


# ---- the page -----------------------------------------------------------------------------------------------

def test_a_failed_plan_is_shown_once(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    replies = take_replies()

    class AlwaysLooping(Scripted):
        def complete(self, payload):
            self.told = [('{"cases":[', LOOPED)]
            return super().complete(payload)

    studio = Studio(tmp_path / "projects", transport=AlwaysLooping(planner={**replies, "CONTRACT": {
        **replies["CONTRACT"], "types": TAKE_TYPES}}))
    with _running_server(studio) as base, pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(f"{base}/?token={TOKEN}")
        page.wait_for_selector("#active-project-name")
        page.fill("#prompt", "Take from a count.")
        page.press("#prompt", "Enter")
        page.wait_for_selector("#stream .msg.error", timeout=20000)
        page.wait_for_function("() => !document.getElementById('send').disabled")
        page.wait_for_timeout(500)
        shown = page.locator("#stream").inner_text()
        assert shown.count("TRUNCATED_JSON") == 1 and "ProviderError" not in shown, shown
        assert "plan:cases for take" in shown and not errors
        browser.close()
    studio.close()


def _fed(guard: DegenerationGuard, counts: dict[str, int]) -> str:
    cases = [{"unit": unit, "kind": "ok", "input": {"x": n}, "expect": {"ok": {"y": n}}}
             for unit, count in counts.items() for n in range(count)]
    text = dumped({"cases": cases})
    for start in range(0, len(text), 5):
        guard.feed(text[start:start + 5])
    return guard.reason


@pytest.mark.parametrize("errors,counts", [
    ([6], {"parse": 12}), ([6, 8], {"parse": 10, "type_check": 10}), ([30], {"lex": 34}),
    ([12, 12], {"a": 16, "b": 16}),
])
def test_the_case_ceilings_leave_room_for_what_a_batch_is_asked_to_cover(errors, counts):
    assert _fed(DegenerationGuard(cases=True, ceilings=case_ceilings(errors)), counts) == ""


def test_the_case_ceilings_never_go_below_the_floor_and_still_stop_a_runaway():
    assert case_ceilings([0]) == case_ceilings([]) == (32, 24)
    for errors in ([3], [6, 8]):
        ceilings = case_ceilings(errors)
        assert _fed(DegenerationGuard(cases=True, ceilings=ceilings), {"parse": ceilings[1] + 1}) == "runaway_cases"
        both = {"a": ceilings[0] // 2 + 1, "b": ceilings[0] // 2 + 1}
        assert _fed(DegenerationGuard(cases=True, ceilings=ceilings), both) == "runaway_cases"


def test_a_wider_ceiling_reaches_the_stream_guard(tmp_path):
    reply = '{"cases":[' + ",".join(_case(n) for n in range(30)) + "]}"
    for number, (ceilings, stopped) in enumerate(((None, True), (case_ceilings([20, 20]), False))):
        _, provider = _provider(tmp_path / str(number), _streaming(reply, []))
        provider.call("planner_cases", "system", "MODE: CASES", case_ceilings=ceilings)
        assert (provider.calls[-1].diagnostic == "DEGENERATE_LOOP") is stopped
