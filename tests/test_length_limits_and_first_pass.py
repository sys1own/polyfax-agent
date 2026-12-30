"""Length limits tested through repeat markers, a resumable escalation, a cut-off builder reply, one cached prefix
for every reading of a contract, and the first-pass card and dossier details."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import threading
import time

import httpx
import pytest
from support import user_text

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import oracle_cases
from polyfax_agent.control.deepseek_provider import Completion
from polyfax_agent.control.inner_wave_loop import clip_sentences, external_crate
from polyfax_agent.planner.card_checks import respaced
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.repeats import MAX_EXPANDED_BYTES, RepeatError, expand, marked_sizes
from tests.support import QUOTA_PYTHON, ScriptedTransport, body, case, quota_cases, quota_design, run_build
from tests.test_builder_pivot import CLAIM, OTHER_SIDE, contradictory_cases
from tests.test_card_trust import Reviewer, err, ok, quota_truth
from tests.test_planner_airgap import CORE, TYPES, service
from tests.test_planner_polish import QUOTA, _free_port

# ---- repeat markers ---------------------------------------------------------------------------------------------


def test_markers_expand_to_the_stated_length():
    value = {"payload": {"$repeat": 0, "count": 65536}, "name": {"$repeat_str": "ab", "count": 3},
             "row": {"$repeat_join": "1", "sep": ",", "count": 101}}
    written = expand(value)
    assert written["payload"] == [0] * 65536 and written["name"] == "ababab"
    assert written["row"].split(",") == ["1"] * 101
    assert marked_sizes(value) == "len(payload)=65536, len(name)=6, len(row)=201"
    assert expand({"plain": [1, 2]}) == {"plain": [1, 2]}
    # As an item of a list the copies join it, which is how a model writes a header followed by a long run.
    framed = {"bytes": [1, 0, {"$repeat": 7, "count": 64}, 9]}
    assert expand(framed)["bytes"] == [1, 0, *[7] * 64, 9] and marked_sizes(framed) == "len(bytes)=67"
    assert expand([{"$repeat": [1, 2], "count": 2}]) == [[1, 2], [1, 2]]


@pytest.mark.parametrize(("value", "code"), [
    ({"$repeat": 0, "count": 70_001}, "REPEAT_LIMIT_EXCEEDED"),
    ({"$repeat": 0, "count": 0}, "REPEAT_LIMIT_EXCEEDED"),
    ({"$repeat": 0, "count": True}, "REPEAT_LIMIT_EXCEEDED"),
    ({"$repeat": "x" * 8, "count": 70_000}, "REPEAT_LIMIT_EXCEEDED"),
    ({"$repeat_str": "abcd", "count": 70_000}, "REPEAT_LIMIT_EXCEEDED"),
    ([{"$repeat": 0, "count": 70_000}] * 2, "REPEAT_LIMIT_EXCEEDED"),
    ({"$repeat": {"$repeat": 0, "count": 2}, "count": 2}, "BAD_REPEAT_MARKER"),
    ({"$repeat": 0, "count": 2, "extra": 1}, "BAD_REPEAT_MARKER"),
    ({"$repeat_str": "", "count": 2}, "BAD_REPEAT_MARKER"),
])
def test_markers_fail_closed(value, code):
    assert MAX_EXPANDED_BYTES == 256 * 1024
    with pytest.raises(RepeatError) as found:
        expand(value)
    assert found.value.code == code


# A limit of 65535 bytes: the refused input cannot be written out in a drafted case.
FRAME_TYPES = {"FIn": {"payload": "[int]"}, "FOut": {"length": "int"}}
FRAME_BODY = {
    "python": """if len(input.payload) > 65535:
    raise PolyError("E_PAYLOAD_TOO_LONG")
return FOut(length=len(input.payload))""",
    "cpp20": """if (input.payload.size() > 65535) throw PolyError("E_PAYLOAD_TOO_LONG");
const In& frame = input;
Out out;
out.length = static_cast<std::int64_t>(frame.payload.size());
return out;""",
}


def frame_unit(language: str) -> dict:
    return {"name": "frame_length", "language": language,
            "signature": "frame_length(FIn) -> FOut ! E_PAYLOAD_TOO_LONG",
            "spec": "length is the number of bytes in payload. More than 65535 bytes is refused with "
                    "E_PAYLOAD_TOO_LONG.", "preconditions": [], "postconditions": []}


def frame_cases() -> list[dict]:
    def one(kind, payload, expect):
        return {"unit": "frame_length", "kind": kind, "input": {"payload": payload}, "expect": expect}

    long = {"err": "E_PAYLOAD_TOO_LONG"}
    return [one("ok", [], {"ok": {"length": 0}}), one("ok", [1], {"ok": {"length": 1}}),
            one("ok", [1, 2, 3], {"ok": {"length": 3}}),
            one("ok", {"$repeat": 7, "count": 65535}, {"ok": {"length": 65535}}),
            one("nok", {"$repeat": 0, "count": 65536}, long), one("nok", {"$repeat": 1, "count": 66000}, long),
            one("ok", [0, 0], {"ok": {"length": 2}}), one("ok", [255], {"ok": {"length": 1}}),
            one("nok", {"$repeat": 2, "count": 70000}, long)]


def frame_truth(unit, value):
    payload = value["payload"]
    length = payload["count"] if isinstance(payload, dict) else len(payload)
    return err("E_PAYLOAD_TOO_LONG") if length > 65535 else ok({"length": length})


def frame_design(language: str) -> BuildSpec:
    cases = tuple(case("frame_length", n, c["kind"], c["input"], c["expect"]) for n, c in enumerate(frame_cases(), 1))
    return BuildSpec(title="frame", types=FRAME_TYPES, units=(UnitDesign(**frame_unit(language)),), cases=cases)


def test_a_length_limit_card_stays_small_and_locks_the_written_out_inputs(tmp_path):
    contract = {"title": "frame", "types": FRAME_TYPES, "units": [frame_unit("python")]}
    transport = Reviewer(frame_truth, planner={"CONTRACT": contract, "CASES": {"cases": frame_cases()}})
    planner = service(tmp_path, transport)
    card = planner.draft("Refuse a payload of more than 65535 bytes.")

    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], (card.checks, card.open_questions)
    assert all(len(user_text(p)) < 60_000 for p in transport.payloads), "no expanded input reaches a model"
    shown = [s for s in card.oracle_preview["frame_length"]["scenarios"] if "65536" in s["sizes"]]
    assert shown and '"$repeat"' in shown[0]["input"] and shown[0]["sizes"] == "len(payload)=65536"
    assert len(json.dumps(card.oracle_preview)) < 10_000

    design = planner.design(card.plan_session_id)
    assert 65536 in {len(c["input"]["payload"]) for c in oracle_cases(design)}


def test_the_audit_names_a_marker_it_will_not_expand():
    design = frame_design("python")
    bad = case("frame_length", 10, "nok", {"payload": {"$repeat": 0, "count": 70001}},
               {"err": "E_PAYLOAD_TOO_LONG"})
    report = audit(design.model_copy(update={"cases": (*design.cases, bad)}))
    assert any("REPEAT_LIMIT_EXCEEDED" in str(f) and "frame_length-10" in str(f) for f in report.findings), \
        report.findings


@pytest.mark.parametrize("language", ["python", "cpp20"])
def test_the_locked_tests_run_on_the_real_length(tmp_path, language):
    if language == "cpp20" and not shutil.which("g++"):
        pytest.skip("needs g++")
    transport = ScriptedTransport(compile={"frame_length": body(FRAME_BODY[language])})
    result = run_build(tmp_path, frame_design(language), transport)
    assert result.exit_code == 0, (result.message, [e for e in result.events if e["type"] == "gates"])
    # One body, accepted on the first attempt: `Out out;` and `In` compile as written.
    assert [mode for mode, _ in transport.seen if mode == "COMPILE"] == ["COMPILE"]
    assert all(len(user_text(p)) < 60_000 for p in transport.payloads)


# ---- the builder ------------------------------------------------------------------------------------------------

class CutOff(ScriptedTransport):
    """The first compile reply stops at its output limit."""

    def complete(self, payload):
        done = super().complete(payload)
        if len(self.payloads) == 1:
            return Completion(done.text[:12], done.prompt_tokens, done.cached_tokens, payload["max_tokens"], "length")
        return done


def test_a_cut_off_body_is_asked_for_once_more_with_more_room(tmp_path):
    transport = CutOff(compile={"check_quota": body(QUOTA_PYTHON)})
    result = run_build(tmp_path, quota_design("python"), transport)
    assert result.exit_code == 0, result.message
    assert [p["max_tokens"] for p in transport.payloads][:2] == [4096, 8192]
    [said] = [e for e in result.events if e["type"] == "retry"]
    assert said["reason"] == "TRUNCATED_JSON: cut off at 4096 output tokens; retrying with 8192"


def test_an_outside_crate_is_found_in_code_and_not_in_text():
    assert external_crate("let v: serde_json::Value = serde_json::from_str(&s)?;", ()) == "serde_json"
    assert external_crate("", ("use regex::Regex",)) == "regex"
    assert external_crate('let s = "serde_json::Value"; // use regex\nstd::mem::drop(s);', ()) == ""
    assert external_crate("mod sha2 { pub fn f() {} }\nsha2::f();", ()) == ""


def test_a_body_using_an_outside_crate_is_not_compiled(tmp_path):
    transport = ScriptedTransport(compile={"check_quota": [
        body("let v = serde_json::json!({});\nOk(QOut { allowed: true, remaining: 0 })"), body("Ok(Out)")]})
    result = run_build(tmp_path, quota_design("rust"), transport)
    said = [e["reason"] for e in result.events if e["type"] == "retry"]
    assert said and "serde_json" in said[0] and "std only" in said[0]
    assert "serde_json" in user_text(transport.payloads[1])
    assert "NO external crate" in transport.payloads[0]["messages"][0]["content"]


# ---- one prefix, and spacing inside JSON ------------------------------------------------------------------------

def test_every_reading_of_a_contract_opens_with_the_same_bytes(tmp_path):
    from tests.test_planner_polish import quota_cases_with_a_miscalculated_input, replies, verdict

    script = replies(quota_cases_with_a_miscalculated_input(), verdict(kind="GENUINE_SPEC_AMBIGUITY"))
    script["CONTRACT"] = {**script["CONTRACT"],
                          "assumptions": [{"category": "ERROR_SEMANTICS", "statement": "Amount is checked first."}]}
    transport = Reviewer(quota_truth, planner=script)
    service(tmp_path, transport).draft(QUOTA)

    def stage(mode):
        return [p for p in transport.payloads if f"MODE: {mode}\n" in user_text(p)]

    calls = [*stage("CASES"), *stage("REVIEW"), *stage("RECONCILE")]
    assert stage("CASES") and stage("REVIEW") and stage("RECONCILE")
    heads = {(p["messages"][0]["content"], p["messages"][1]["content"]) for p in calls}
    assert len(heads) == 1, "system message and contract are byte for byte the same"
    [(_, shared)] = heads
    assert shared.rstrip().splitlines()[-2] == "## DESIGN" and "MODE:" not in shared
    assert all(p["messages"][2]["content"].startswith("MODE: ") for p in calls)


class Cached(Reviewer):
    """A transport that keeps a prefix cache, so the warm-up request is sent to it."""

    supports_prefix_cache = True

    def complete(self, payload):
        if len(payload["messages"]) == 2 and payload["max_tokens"] == 16:
            self.payloads.append(payload)
            return Completion("", 900, 0, 16, "length")
        return super().complete(payload)


def test_the_contract_is_cached_before_the_readings_that_share_it(tmp_path):
    units = [{**CORE, "name": name, "signature": f"{name}(QIn) -> QOut ! E_AMOUNT", "postconditions": []}
             for name in ("first", "second", "third")]
    cases = [{"unit": u["name"], "kind": c.kind, "input": json.loads(c.input_jcs), "expect": json.loads(c.expect_jcs)}
             for u in units for c in quota_cases(u["name"])]
    transport = Cached(quota_truth, planner={"CONTRACT": {"title": "quota", "types": TYPES, "units": units},
                                             "CASES": {"cases": cases}})
    service(tmp_path, transport).draft(QUOTA)

    sent = transport.payloads
    [warm] = [p for p in sent if len(p["messages"]) == 2 and p["max_tokens"] == 16]
    readings = [p for p in sent if "MODE: REVIEW\n" in user_text(p)]
    assert len(readings) > 1 and sent.index(warm) < sent.index(readings[0])
    for reading in readings:
        assert reading["messages"][:2] == warm["messages"]
        assert (reading["model"], reading["thinking"], reading["reasoning_effort"]) \
            == (warm["model"], warm["thinking"], warm["reasoning_effort"])


STDOUT_TYPES = {"AIn": {"name": "string"}, "AOut": {"stdout": "string"}}
STDOUT_UNIT = {"name": "audit_line", "language": "python", "signature": "audit_line(AIn) -> AOut ! E_EMPTY",
               "spec": "stdout is a JSON object with the one key name holding the input name. A name that is empty "
                       "or all spaces is refused with E_EMPTY.", "preconditions": [], "postconditions": []}


def test_spacing_inside_a_json_string_is_settled_without_a_call(tmp_path):
    def written(name, gap):
        return f'{{"name":{gap}"{name}"}}'

    def locked(name):
        kind, expect = ("ok", {"ok": {"stdout": written(name, " ")}}) if name.strip() else ("nok", {"err": "E_EMPTY"})
        return {"unit": "audit_line", "kind": kind, "input": {"name": name}, "expect": expect}

    def second(unit, value):
        return ok({"stdout": written(value["name"], "")}) if value["name"].strip() else err("E_EMPTY")

    contract = {"title": "audit", "types": STDOUT_TYPES, "units": [STDOUT_UNIT]}
    cases = [locked(n) for n in ("a", "bb", "ccc", "dddd", "e e", "f", "", " ")]
    transport = Reviewer(second, planner={"CONTRACT": contract, "CASES": {"cases": cases}})
    planner = service(tmp_path, transport)
    card = planner.draft("Report a name as JSON.")

    assert card.card_state == "READY_FOR_APPROVAL" and not card.checks["flags"], (card.checks, card.open_questions)
    assert not [p for p in transport.payloads if "MODE: RECONCILE\n" in user_text(p)]
    kept = json.loads(planner.design(card.plan_session_id).cases[0].expect_jcs)
    assert kept == {"ok": {"stdout": '{"name":"a"}'}}


def test_spacing_that_is_asked_for_or_passed_through_is_left_alone():
    unit = UnitDesign(**STDOUT_UNIT)
    case_ = {"input_jcs": json.dumps({"name": "a"}), "expect_jcs": json.dumps({"ok": {"stdout": '{"a": 1}'}})}
    other = json.dumps({"ok": {"stdout": '{"a":1}'}})
    assert respaced(unit, "", case_, other)
    assert respaced(unit, "Print pretty-printed JSON.", case_, other) is None
    assert respaced(unit, "", case_, json.dumps({"ok": {"stdout": '{"a":2}'}})) is None
    echoed = {**case_, "input_jcs": json.dumps({"name": '{"a": 1}'})}
    assert respaced(unit, "", echoed, other) is None


# ---- first pass, the escalation card and the dossier ------------------------------------------------------------

def test_an_emitter_finding_names_its_code_once():
    unit = UnitDesign(name="math", language="python", signature="math(QIn) -> QOut ! E_AMOUNT", spec="s",
                      emitter_kind="NUMERICAL_MATH_KERNEL", emitter_spec_jcs='{"ops":"nonsense"}')
    design = BuildSpec(title="quota", types=TYPES, units=(unit,), cases=quota_cases("math"))
    report = audit(design)
    [finding] = [str(f) for f in report.findings if "INVALID_EMITTER_SPEC" in str(f)]
    assert finding.count("INVALID_EMITTER_SPEC") == 1, finding


def test_long_explanations_end_on_a_sentence():
    text = "The first sentence states the rule. " * 30
    clipped = clip_sentences(text, 500)
    assert len(clipped) <= 500 and clipped.endswith("rule. …")


WHY = ("Case check_quota-10 expects a refusal of an amount of 3. The contract refuses only amounts of zero or less, "
       "so an implementation that grants it fails case check_quota-10 and one that refuses it fails case "
       "check_quota-1. " + "Both cannot hold for one body. " * 14 + "That is the whole conflict.")


def test_a_conflict_offers_choices_in_the_browser_and_the_dossier_keeps_the_whole_reason(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    from polyfax_agent.service.studio import Studio
    from polyfax_agent.web.app import create_app

    def second(unit, value):
        return err("E_AMOUNT") if value["amount"] == 3 and value["used"] == 1 else quota_truth(unit, value)

    cases = [{"unit": c.unit, "kind": c.kind, "input": json.loads(c.input_jcs), "expect": json.loads(c.expect_jcs)}
             for c in contradictory_cases()]
    unit = {**CORE, "language": "python"}
    contract = {"title": "quota", "types": TYPES, "units": [unit]}
    transport = Reviewer(second, planner={"CONTRACT": contract, "CASES": {"cases": cases}},
                         compile={"check_quota": [body(QUOTA_PYTHON), body(OTHER_SIDE)]},
                         analyse={"check_quota": {**CLAIM, "why": WHY}})
    token, port = "conflict-test-token", _free_port()
    studio = Studio(tmp_path / "projects", transport=transport)
    server = uvicorn.Server(uvicorn.Config(create_app(studio, token=token), host="127.0.0.1", port=port,
                                           log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                if httpx.get(f"{base}/?token={token}", follow_redirects=False, timeout=1.0).status_code in (200, 303):
                    break
            time.sleep(0.05)
        with pw.sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as exc:
                pytest.skip(f"Chromium unavailable: {exc}")
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            problems: list[str] = []
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
            page.goto(f"{base}/?token={token}", wait_until="networkidle")
            page.fill("#prompt", QUOTA)
            page.click("#send")
            page.click("#approve-run")
            witness = page.locator("#escalation-card")
            witness.wait_for(timeout=60000)
            chips = witness.locator(".resolutions .chip")
            assert chips.all_inner_texts() == ["Follow the contract rule (fix the conflicting case)",
                                               "Keep the locked case (update the contract rule)",
                                               "Remove conflicting case & adjust spec"]
            chips.first.click()
            answer = page.input_value("#escalation-answer")
            assert "check_quota-10" in answer
            page.fill("#escalation-answer", answer + " And keep the other cases.")
            assert page.locator("#escalation-card .primary-btn").is_enabled()
            assert not problems, problems
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()

    [dossier] = tmp_path.glob("projects/**/BUILD_DOSSIER.md")
    text = dossier.read_text()
    assert "That is the whole conflict." in re.search(r"^.*Detail:.*$", text, re.M).group(0)
    ledger = text[text.index("Reconciled cost ledger"):]
    ledger = ledger[:ledger.index("\n## ")] if "\n## " in ledger else ledger
    seqs = [int(n) for n in re.findall(r"^\| *(\d+) *\|", ledger, re.M)]
    assert len(seqs) > 3 and seqs == sorted(seqs), seqs
