"""A state passed in that the contract does not settle: found before approval, fuzzed by the builder, told to the case
writer and reported once. The unit is an append to a ledger whose postcondition holds every returned entry to its
checksum while nothing says what the entries passed in must look like."""

from __future__ import annotations

import json
import shutil
import time

import pytest
from fastapi.testclient import TestClient
from support import QUOTA_RUST, ScriptedTransport, body, case, run_build, user_text
from test_card_trust import Reviewer, quota_truth
from test_multi_project_and_caps import _running_server
from test_planner_airgap import planner_replies, service
from test_web_api_and_sse import BASE, TOKEN, approval, build, events, new_project

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler
from polyfax_agent.control.deepseek_provider import PRO, Provider
from polyfax_agent.control.inner_wave_loop import Synthesizer
from polyfax_agent.docs_writer.dossier import _counterexample_rows
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.overlay.wave_harness import Harness
from polyfax_agent.planner.action_card_service import refuted_inputs
from polyfax_agent.planner.rehearsal import rehearse
from polyfax_agent.schemas.blueprint import MutationAdequacyPolicy
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.service.studio import Studio
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import dual_falsifier, predicates
from polyfax_agent.web.app import create_app

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo and python3")

TYPES = {"Entry": {"sequence_number": "int", "payload": "[int]", "checksum": "int"}, "State": {"entries": "[Entry]"},
         "AppendIn": {"state": "State", "payload": "[int]"}, "AppendOut": {"state": "State"}}
INVARIANT = "all(e.checksum == sum(e.payload) for e in output.state.entries)"
PRECONDITION = "all(e.checksum == sum(e.payload) for e in input.state.entries)"
SPEC = ("Append the payload as a new entry, numbered one past the last entry (1 when there is none), whose checksum is "
        "the sum of its bytes. A byte outside 0..255 in the payload is E_BYTE.")
REFUSING = SPEC + " An entry passed in whose checksum is not the sum of its payload is E_CORRUPT, checked first."

SIGNATURE = "append_entries(AppendIn) -> AppendOut ! E_BYTE"
APPEND = """if any(b < 0 or b > 255 for b in input.payload):
    raise PolyError("E_BYTE")
entries = list(input.state.entries)
number = entries[-1].sequence_number if entries else 0
entries.append(Entry(sequence_number=number + 1, payload=list(input.payload), checksum=sum(input.payload)))
return AppendOut(state=State(entries=entries))"""
# Drops what is corrupt instead of keeping it: no postcondition can fail, and the contract still says nothing.
DROPPING = APPEND.replace("entries = list(input.state.entries)",
                          "entries = [e for e in input.state.entries if e.checksum == sum(e.payload)]")
CHECKING = 'if any(e.checksum != sum(e.payload) for e in input.state.entries):\n    raise PolyError("E_CORRUPT")\n' \
    + APPEND


def _entry(number: int, payload: list[int], checksum: int | None = None) -> dict:
    return {"sequence_number": number, "payload": payload, "checksum": sum(payload) if checksum is None else checksum}


def _in(payload: list[int], *entries: dict) -> dict:
    return {"state": {"entries": list(entries)}, "payload": payload}


def _out(*entries: dict) -> dict:
    return {"ok": {"state": {"entries": list(entries)}}}


ONE = _entry(1, [5, 2])
CASES = [("ok", _in([1, 2]), _out(_entry(1, [1, 2]))), ("ok", _in([0], ONE), _out(ONE, _entry(2, [0]))),
         ("ok", _in([255], ONE), _out(ONE, _entry(2, [255]))), ("nok", _in([256]), {"err": "E_BYTE"}),
         ("nok", _in([-1], ONE), {"err": "E_BYTE"}), ("ok", _in([], ONE), _out(ONE, _entry(2, [])))]


def _raw_cases(rows=CASES) -> list[dict]:
    return [{"unit": "append_entries", "kind": kind, "input": value, "expect": expect} for kind, value, expect in rows]


def _unit(**extra) -> dict:
    return {"name": "append_entries", "language": "python", "signature": SIGNATURE, "spec": SPEC, "preconditions": [],
            "postconditions": [INVARIANT], **extra}


def _design(rows=CASES, **extra) -> BuildSpec:
    cases = tuple(case("append_entries", n, kind, value, expect) for n, (kind, value, expect) in enumerate(rows, 1))
    return BuildSpec(title="ledger", types=TYPES, units=(UnitDesign(**_unit(**extra)),), cases=cases)


def _provider(tmp_path, transport) -> Provider:
    return Provider(BudgetGovernor(StateDB(tmp_path / "ledger.sqlite"), "s", "planner", 0.5), transport)


def _corrupt(value: dict) -> bool:
    return any(e["checksum"] != sum(e["payload"]) for e in value["state"]["entries"])


# ---- found in the rehearsal ----------------------------------------------------------------------------------

@needs
@pytest.mark.parametrize("throwaway", [APPEND, DROPPING], ids=["the body breaks it", "no case covers it"])
def test_rehearsal_finds_the_state_the_contract_does_not_settle(tmp_path, throwaway):
    transport = ScriptedTransport(compile={"append_entries": body(throwaway)})
    began = time.monotonic()
    found = rehearse(_design(), _provider(tmp_path, transport), seconds=0)
    assert time.monotonic() - began < 30
    [gap] = found.gaps["append_entries"]
    assert gap["violated"] == INVARIANT and _corrupt(gap["input"])
    assert '"checksum":' not in "".join(user_text(p) for p in transport.payloads).partition("LOCKED CONTRACT")[2], \
        "the throwaway body is still written without a locked case"


@needs
def test_a_contract_that_settles_the_state_has_no_gap(tmp_path):
    assumed = rehearse(_design(preconditions=[PRECONDITION]),
                       _provider(tmp_path / "a", ScriptedTransport(compile={"append_entries": body(APPEND)})),
                       seconds=0)
    assert not assumed.gaps and not assumed.skipped
    rows = [*CASES, ("nok", _in([1], _entry(1, [5], 4)), {"err": "E_CORRUPT"})]
    refused = _design(rows, signature="append_entries(AppendIn) -> AppendOut ! E_BYTE|E_CORRUPT", spec=REFUSING)
    checked = rehearse(refused, _provider(tmp_path / "b",
                                          ScriptedTransport(compile={"append_entries": body(CHECKING)})), seconds=0)
    assert not checked.gaps and not checked.skipped


# ---- what the planner does with it ---------------------------------------------------------------------------

def _truth(unit: str, value: dict) -> dict:
    if _corrupt(value):
        return {"kind": "nok", "expect": {"err": "E_CORRUPT"}}
    if any(b < 0 or b > 255 for b in value["payload"]):
        return {"kind": "nok", "expect": {"err": "E_BYTE"}}
    entries = value["state"]["entries"]
    number = entries[-1]["sequence_number"] if entries else 0
    return {"kind": "ok", "expect": _out(*entries, _entry(number + 1, value["payload"]))}


def _planned(tmp_path, tighten, compiled, cases=None):
    contract = {"title": "ledger", "types": TYPES, "units": [_unit()], "open_questions": [],
                "assumptions": [{"category": "ERROR_SEMANTICS", "statement": "Bytes are checked first."}]}
    transport = Reviewer(_truth, compile={"append_entries": compiled}, planner={
        "CONTRACT": contract, "TIGHTEN": tighten, "CASES": cases or [{"cases": _raw_cases()}]})
    planner = service(tmp_path, transport)
    planner.rehearsal = True
    said: list[str] = []
    planner.notify = lambda _, text: said.append(text)
    card = planner.draft("an append-only ledger with checksums")
    return transport, card, planner.design(card.plan_session_id), said


def _modes(transport) -> list[str]:
    return [mode for mode, _ in transport.seen]


@needs
def test_the_contract_is_tightened_once_by_a_precondition_before_the_card(tmp_path):
    # As a live planner answered: beside the usable precondition, two that the host cannot evaluate.
    unusable = ["all(e.sequence_number == i for i, e in enumerate(input.state.entries, 1))",
                "all(0 <= b <= 255 for e in input.state.entries for b in e.payload)"]
    reply = {"units": [{"name": "append_entries", "preconditions": [*unusable, PRECONDITION]}]}
    transport, card, design, said = _planned(tmp_path, reply, body(APPEND))
    assert design.units[0].preconditions == (PRECONDITION,) and design.units[0].postconditions == (INVARIANT,)
    assert card.card_state == "READY_FOR_APPROVAL", card.autospec_audit["findings"]
    assert _modes(transport).count("TIGHTEN") == 1
    assert any("host fuzzer found a contract gap on append_entries" in line for line in said)
    assert "Tightened the contract of append_entries" in " ".join(card.checks["notes"])
    asked = user_text(transport.payloads[_modes(transport).index("TIGHTEN")])
    assert "## GAPS" in asked and INVARIANT in asked and "body_code" not in asked


@needs
def test_an_error_code_for_a_corrupt_state_gets_its_own_locked_case(tmp_path):
    reply = {"units": [{"name": "append_entries", "errors": ["E_CORRUPT"], "spec": REFUSING}]}
    corrupt = [("nok", _in([1], _entry(1, [5], 4)), {"err": "E_CORRUPT"}),
               ("nok", _in([1], ONE, _entry(2, [3], 9)), {"err": "E_CORRUPT"})]
    transport, card, design, _ = _planned(tmp_path, reply, [body(APPEND), body(CHECKING)],
                                          [{"cases": _raw_cases()}, {"cases": _raw_cases(corrupt)}])
    unit = design.units[0]
    assert unit.signature.endswith("! E_BYTE|E_CORRUPT") and unit.spec == REFUSING
    assert sum("E_CORRUPT" in c.expect_jcs for c in design.cases) == 2
    assert card.card_state == "READY_FOR_APPROVAL", (card.autospec_audit["findings"], card.checks)
    assert audit(design).passed
    modes = _modes(transport)
    at = modes.index("TIGHTEN")
    assert modes[at + 1:at + 3] == ["CASES", "REVIEW"], "the new cases are read again without their answers"


@needs
@pytest.mark.parametrize("reply", [
    {"units": []},
    {"units": [{"name": "append_entries", "preconditions": ["len(input.state.entries) == 0"]}]},  # drops locked cases
    {"units": [{"name": "append_entries", "preconditions": ["len(input.payload) <= 8"]}]},  # excludes nothing shown
    {"units": [{"name": "append_entries", "errors": ["E_CORRUPT"], "spec": SPEC}]},  # the spec never names it
], ids=["declines", "narrows a locked case", "misses the gap", "unexplained code"])
def test_an_answer_that_does_not_close_the_gap_changes_nothing_and_is_said(tmp_path, reply):
    transport, card, design, _ = _planned(tmp_path, reply, body(APPEND))
    assert design.units[0].preconditions == () and design.units[0].signature == _unit()["signature"]
    assert card.card_state == "READY_FOR_APPROVAL"
    assert "may not settle" in " ".join(card.checks["notes"])
    assert _modes(transport).count("TIGHTEN") == 1


# ---- the builder's host fuzzer -------------------------------------------------------------------------------

def test_a_comprehension_precondition_filters_fuzzed_states_and_locked_cases_still_reach_them():
    design = _design(preconditions=[PRECONDITION])
    workspace = workspace_from_design(design)
    unit = workspace.units["append_entries"]
    seeds = [value for kind, value, _ in CASES if kind == "ok"]
    inputs = dual_falsifier.boundary_probes(workspace.schema(unit.in_type), seeds, [])
    usable = dual_falsifier.admitted(workspace, unit, inputs, (PRECONDITION,))
    assert usable and all(predicates.evaluate(PRECONDITION, value) for value in usable)
    assert any(len(value["state"]["entries"]) >= 2 for value in usable)
    assert any(_corrupt(value) for value in inputs if value not in usable) or len(usable) == len(inputs)


@needs
def test_the_host_fuzzer_reaches_states_that_random_inputs_never_build(tmp_path, monkeypatch):
    """Random arrays this deep hold one item at most; a doubled entry of a locked case holds two."""
    # Adds nothing to the first entry's checksum until two entries were passed in.
    wrong = APPEND.replace("return AppendOut(state=State(entries=entries))",
                           "entries[0].checksum += len(input.state.entries) // 2\n"
                           "return AppendOut(state=State(entries=entries))")
    # The fault no locked case sees also leaves mutants alive. The mutation gate runs first, so it is set aside here
    # to reach the host fuzzer behind it.
    build = Harness.__init__

    def lenient(harness, *args, **kwargs):
        build(harness, *args, **kwargs)
        harness.policy = MutationAdequacyPolicy(min_eff_mutation_score=0.0)

    monkeypatch.setattr(Harness, "__init__", lenient)
    result = run_build(tmp_path, _design(preconditions=[PRECONDITION]),
                       ScriptedTransport(compile={"append_entries": body(wrong)}))
    assert result.verdict != "BUILD_CERTIFIED"
    found = [w for w in result.witnesses if w["source"] == "HOST_FUZZER"]
    assert found and all(w["unit"] == "append_entries" for w in found)
    assert all(not _corrupt(json.loads(w["input_jcs"])) for w in found)


# ---- the architect -------------------------------------------------------------------------------------------

def _is_architect(payload) -> bool:
    return user_text(payload).startswith("ANALYSE")


@needs
def test_a_local_repair_is_analysed_briefly_on_the_prefix_the_compiler_uses(tmp_path):
    transport = ScriptedTransport(compile={"append_entries": [body(APPEND), body(APPEND), body(CHECKING)]})
    run_build(tmp_path, _design(), transport)
    architect = next(p for p in transport.payloads if _is_architect(p))
    compiler = next(p for p in transport.payloads if user_text(p).startswith("MODE: COMPILE"))
    assert architect["model"] == PRO and architect["reasoning_effort"] == "low"
    assert "Decide at once" in user_text(architect)
    system = architect["messages"][0]["content"]
    assert system.split("=== EPOCH")[0] == compiler["messages"][0]["content"].split("=== EPOCH")[0]


def test_a_change_of_architecture_gets_more_effort_and_room_and_is_not_hurried(tmp_path):
    design = _design()
    workspace = workspace_from_design(design)
    transport = ScriptedTransport()
    compiler = SoftwareEpochContextCompiler(design, {n: u.uid for n, u in workspace.units.items()})
    synthesizer = Synthesizer(_provider(tmp_path, transport), compiler)
    synthesizer.analyse(workspace.units["append_entries"], "failed", "body", pivot=True)
    synthesizer.analyse(workspace.units["append_entries"], "failed", "body", weigh=True)
    pivot, weighed = transport.payloads
    assert pivot["reasoning_effort"] == "medium" and pivot["max_tokens"] > 6144
    assert weighed["reasoning_effort"] == "low" and "Decide at once" not in user_text(weighed)
    assert "Decide at once" not in user_text(pivot)


# ---- what enrichment and the dossier are told ----------------------------------------------------------------

def _witness(uid: str, value: dict, observed: str = '{"ok":"SECRET-OUTPUT"}') -> dict:
    return {"unit_uid": uid, "unit": "append_entries", "source": "HOST_FUZZER", "input_jcs": json.dumps(value),
            "observed_jcs": observed, "violated_id": "POSTCONDITION:0"}


def test_the_case_writer_hears_inputs_and_obligations_and_no_answer_of_a_body():
    design = _design()
    uid = workspace_from_design(design).units["append_entries"].uid
    values = [_in([1], _entry(1, [5], n)) for n in range(6)]
    told = refuted_inputs(design, [_witness(uid, v) for v in [*values, values[0]]] + [_witness("u_other", values[0])])
    assert len(told) == 4 and all(set(item) == {"unit", "input", "broke"} for item in told)
    assert told[0]["broke"] == f"postcondition {INVARIANT}" and "SECRET" not in json.dumps(told)


def test_the_dossier_counts_the_inputs_of_one_broken_obligation_in_one_row(tmp_path):
    (tmp_path / "design.json").write_text(_design().model_dump_json())
    short, long = _in([], _entry(1, [], 1)), _in([1, 2, 3], _entry(1, [9], 1))
    witnesses = [_witness("u_1", v) for v in (long, short, long, _in([2], _entry(3, [4], 1)))]
    [row] = _counterexample_rows(tmp_path, witnesses)
    assert row[0] == "append_entries" and row[1] == "HOST_FUZZER" and INVARIANT[:40] in row[2]
    assert row[3] == 3 and row[4] == json.dumps(short)


# ---- the progress readout ------------------------------------------------------------------------------------

@needs
def test_the_top_bar_keeps_the_verified_progress_of_a_run_that_ended_without_a_certificate(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    pytest.importorskip("uvicorn")
    wrong = QUOTA_RUST.replace("total > input.limit", "total >= input.limit")
    transport = Reviewer(quota_truth, planner=planner_replies(), compile={"check_quota": body(wrong)})
    studio = Studio(tmp_path / "projects", transport=transport)
    with _running_server(studio) as base, pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:
            pytest.skip(f"Chromium unavailable: {exc}")
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{base}/?token={TOKEN}", wait_until="networkidle")
        page.fill("#prompt", "quota check")
        page.click("#send")
        page.click("#approve-run")
        readout = page.locator("#hud-progress")
        pw.expect(page.locator("#phase-badge")).to_contain_text("UNVERIFIED", timeout=60000)
        shown = readout.inner_text()
        assert float(shown) > 0, shown
        page.reload(wait_until="networkidle")
        pw.expect(readout).to_have_text(shown, timeout=15000)
        assert not problems, problems
        browser.close()


# ---- enrichment of a card drafted without the rehearsal ------------------------------------------------------

COUNT = {"name": "count_entries", "language": "python", "signature": "count_entries(State) -> Total ! E_LONG",
         "spec": "count is the number of entries passed in. More than 2 entries is E_LONG.", "preconditions": [],
         "postconditions": ["output.count == len(input.entries)"]}
COUNT_BODY = """if len(input.entries) > 2:
    raise PolyError("E_LONG")
return Total(count=len(input.entries))"""
# Guards a body added for states the contract never mentions. No locked case reaches one of them.
GUARDS = """for e in input.state.entries:
    if e.checksum != sum(e.payload):
        raise PolyError("E_BYTE")
    if len(e.payload) > 64:
        raise PolyError("E_BYTE")
    if not isinstance(e.sequence_number, int) or isinstance(e.sequence_number, bool):
        raise PolyError("E_BYTE")
    if not isinstance(e.checksum, int) or isinstance(e.checksum, bool):
        raise PolyError("E_BYTE")
    if e.sequence_number < 1:
        raise PolyError("E_BYTE")
    for b in e.payload:
        if b < 0 or b > 255:
            raise PolyError("E_BYTE")
""" + APPEND


def _ledger_truth(unit: str, value: dict) -> dict:
    if unit == "count_entries":
        held = len(value["entries"])
        return {"kind": "nok", "expect": {"err": "E_LONG"}} if held > 2 else \
            {"kind": "ok", "expect": {"ok": {"count": held}}}
    return _truth(unit, value)


def _two_units(tmp_path, tighten, more, again=APPEND):
    """A build that ends 0x24 on the guards above, and the enrichment card drafted from it. A body written after that
    is `again`."""
    two = [ONE, _entry(2, [0])]
    count = [{"unit": "count_entries", "input": {"entries": entries},
              **_ledger_truth("count_entries", {"entries": entries})}
             for entries in ([], [ONE], two, [*two, _entry(3, [])], [*two, _entry(3, []), _entry(4, [9])])]
    contract = {"title": "ledger", "types": {**TYPES, "Total": {"count": "int"}}, "units": [_unit(), COUNT],
                "open_questions": [],
                "assumptions": [{"category": "ERROR_SEMANTICS", "statement": "Bytes are checked first."}]}
    transport = Reviewer(_ledger_truth, compile={"append_entries": [body(APPEND), body(GUARDS)],
                                                 "count_entries": body(COUNT_BODY)},
                         planner={"CONTRACT": contract, "CASES": {"cases": [*_raw_cases(), *count]},
                                  "TIGHTEN": tighten, "ENRICH": {"cases": _raw_cases(more)}})
    studio = Studio(tmp_path / "projects", transport=transport)
    client = TestClient(create_app(studio, token=TOKEN), base_url=BASE, headers={"x-polyfax-token": TOKEN})
    project = new_project(client)
    first, run_id = build(studio, client, project)
    run = client.get(f"/api/v1/projects/{project}").json()["run"]
    assert run["certificate_tag"] == 0x24, run["message"]
    view = client.post(f"/api/v1/projects/{project}/enrich-oracles", json={}).json()
    transport.scripts["COMPILE"]["append_entries"] = body(again)
    return transport, studio, client, project, first, run_id, view["card"]


def _rebuild(studio, client, project, run_id, card):
    launched = client.post("/api/v1/runs", json={**approval(project, card), "resume_run_id": run_id})
    assert launched.status_code == 200, launched.text
    studio.runs.wait(run_id)
    return client.get(f"/api/v1/projects/{project}").json()["run"]


def _bought(transport, unit: str) -> int:
    return transport.seen.count(("COMPILE", unit))


FRESH = [("ok", _in([3, 4], ONE), _out(ONE, _entry(2, [3, 4])))]


@needs
def test_enrichment_settles_a_refuted_state_by_a_precondition_and_only_that_unit_is_written_again(tmp_path):
    transport, studio, client, project, first, run_id, card = _two_units(
        tmp_path, {"units": [{"name": "append_entries", "preconditions": [PRECONDITION]}]}, FRESH)
    planner = studio.plans.planner(project)
    before, after = planner.dispatched_design(first["plan_session_id"]), planner.design(card["plan_session_id"])
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    assert after.units[0].preconditions == (PRECONDITION,) and after.units[1] == before.units[1]
    assert after.units[0].postconditions == (INVARIANT,) and after.units[0].signature == SIGNATURE
    assert after.cases[:len(before.cases)] == before.cases, "a locked case is neither altered nor removed"
    assert "Changed the contract of append_entries" in " ".join(card["checks"]["notes"])
    asked = user_text(transport.payloads[_modes(transport).index("TIGHTEN")])
    assert INVARIANT in asked and "answered" not in asked and "PolyError" not in asked
    assert "does not settle" in json.dumps(events(client, project)), "the run log says why the contract changes"

    counted, appended = _bought(transport, "count_entries"), _bought(transport, "append_entries")
    done = _rebuild(studio, client, project, run_id, card)
    assert done["verdict"] == "BUILD_CERTIFIED", done["message"]
    assert _bought(transport, "count_entries") == counted, "the unchanged unit was verified, not bought"
    assert _bought(transport, "append_entries") == appended + 1
    studio.close()


@needs
def test_enrichment_can_settle_it_by_an_error_code_with_its_own_case(tmp_path):
    refuse = {"units": [{"name": "append_entries", "errors": ["E_CORRUPT"], "spec": REFUSING}]}
    corrupt = [("nok", _in([1], _entry(1, [5], 4)), {"err": "E_CORRUPT"}),
               ("nok", _in([1], ONE, _entry(2, [3], 9)), {"err": "E_CORRUPT"})]
    transport, studio, client, project, _, run_id, card = _two_units(
        tmp_path, refuse, [*FRESH, *corrupt], again=CHECKING)
    after = studio.plans.planner(project).design(card["plan_session_id"])
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    assert after.units[0].signature.endswith("! E_BYTE|E_CORRUPT")
    enrich = next(user_text(p) for p, mode in zip(transport.payloads, _modes(transport), strict=True)
                  if mode == "ENRICH")
    assert "E_CORRUPT for a state passed in that is wrong" in enrich
    done = _rebuild(studio, client, project, run_id, card)
    assert done["verdict"] == "BUILD_CERTIFIED", done["message"]
    studio.close()


@needs
def test_a_tightened_contract_is_rebuilt_even_when_no_case_could_be_added(tmp_path):
    _, studio, client, project, _, run_id, card = _two_units(
        tmp_path, {"units": [{"name": "append_entries", "preconditions": [PRECONDITION]}]}, [])
    assert card["card_state"] == "READY_FOR_APPROVAL", card["autospec_audit"]["findings"]
    done = _rebuild(studio, client, project, run_id, card)
    assert done["verdict"] == "BUILD_CERTIFIED", done["message"]
    studio.close()


@needs
def test_an_enrichment_the_planner_cannot_tighten_says_so_and_keeps_the_contract(tmp_path):
    _, studio, client, project, first, _, card = _two_units(
        tmp_path, {"units": []}, FRESH)
    planner = studio.plans.planner(project)
    assert planner.design(card["plan_session_id"]).units == planner.dispatched_design(first["plan_session_id"]).units
    assert "the planner changed nothing" in " ".join(card["checks"]["notes"])
    studio.close()
