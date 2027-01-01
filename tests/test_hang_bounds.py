"""No unit, faulty copy or rehearsal body may hold a build up: bounded runs, clean process trees, prompt Stop.

A live build once sat for thirty minutes on a scheduler that stepped through time one tick at a time: the mutation
audit ran it on two hundred probe inputs, and each one it did not answer was run again alone for thirty seconds.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from support import ScriptedTransport, body, case, run_build
from test_length_limits_and_first_pass import TYPES, Cached
from test_planner_airgap import service

from polyfax_agent.consistency.autospec_gate import audit
from polyfax_agent.consistency.blueprint_builder import oracle_cases, workspace_from_design
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.overlay.wave_harness import Harness
from polyfax_agent.overlay.workspace import Runner, UnitCode, clone_tree, diagnostic_span, unit_source, write_text
from polyfax_agent.planner import rehearsal
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import CallCancelled
from polyfax_agent.service import run_manager
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import mutation_audit

needs_node = pytest.mark.skipif(not (shutil.which("node") and shutil.which("tsc")), reason="needs node and tsc")
needs_rust = pytest.mark.skipif(not shutil.which("cargo"), reason="needs cargo")


def _left_behind(root: Path) -> list[int]:
    """Processes still working inside `root`: whatever a run started there and did not end."""
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                if os.readlink(entry / "cwd").startswith(str(root)):
                    found.append(int(entry.name))
            except OSError:
                continue
    return found


# ---- a one-unit workspace with a built staging tree --------------------------------------------------------

NUMBER_TYPES = {"In": {"n": "int"}, "Out": {"m": "int"}}
CANDIDATE = {"typescript": "return { m: input.n * 2 };", "rust": "Ok(Out { m: input.n * 2 })"}
LOOPS = {"typescript": "while (true) {}", "rust": "loop {}"}
FLOODS = {"typescript": 'const s = "x".repeat(1 << 20);\n'
                        "for (let i = 0; i < 10; i++) { (process as any).stdout.write(s); }\n"
                        "return { m: input.n * 2 };",
          "rust": 'let s = "x".repeat(1 << 20);\nfor _ in 0..10 { println!("{s}"); }\nOk(Out { m: input.n * 2 })'}
WRONG = {"typescript": "return { m: input.n + 2 };", "rust": "Ok(Out { m: input.n + 2 })"}


def _number_design(language: str = "typescript") -> BuildSpec:
    unit = UnitDesign(name="twice", language=language, signature="twice(In) -> Out", spec="m is twice n.",
                      preconditions=("input.n >= -1000", "input.n <= 1000"))
    cases = tuple(case("twice", i, "ok", {"n": n}, {"ok": {"m": 2 * n}}) for i, n in enumerate((0, 1, 3, 7, -4), 1))
    return BuildSpec(title="twice", types=NUMBER_TYPES, units=(unit,), cases=cases)


def _harness(tmp_path: Path, design: BuildSpec, source: str, *, cancelled=None, notify=None) -> Harness:
    ws = workspace_from_design(design)
    runner = Runner(Sandbox(tmp_path / "sandbox", cancelled=cancelled))
    harness = Harness(ws, design, runner, tmp_path / "overlay", oracle_cases(design), notify=notify)
    harness.skeleton()
    name = design.units[0].name
    clone_tree(harness.current, harness.staging)
    write_text(harness.staging, *unit_source(ws, ws.units[name], UnitCode(source)))
    assert runner.build(ws, harness.staging).ok
    return harness


def _handmade(monkeypatch, *bodies: str) -> None:
    mutants = [mutation_audit.Mutant(f"m{i:03d}", "RETURN_VALUE", "handmade", text) for i, text in enumerate(bodies)]
    monkeypatch.setattr(mutation_audit, "generate_mutants", lambda *args, **kwargs: mutants)


@pytest.mark.parametrize("language", [pytest.param("typescript", marks=needs_node),
                                      pytest.param("rust", marks=needs_rust)])
def test_looping_and_flooding_mutants_are_crash_kills_found_in_seconds(tmp_path, monkeypatch, language):
    harness = _harness(tmp_path, _number_design(language), CANDIDATE[language])
    _handmade(monkeypatch, LOOPS[language], FLOODS[language], WRONG[language])

    started = time.monotonic()
    report = harness._mutation("twice", UnitCode(CANDIDATE[language]))

    assert time.monotonic() - started < (15 if language == "typescript" else 30)
    assert (report.contract_kills, report.crash_only_kills) == (1, 2), report
    assert report.eff_ms == pytest.approx(1 / 3, abs=1e-6), "a hang or a flood is never a contract kill"
    assert not _left_behind(tmp_path)


@needs_node
def test_a_mutant_that_hangs_on_some_cases_is_still_caught_by_a_wrong_answer_on_a_later_one(tmp_path, monkeypatch):
    harness = _harness(tmp_path, _number_design(), CANDIDATE["typescript"])
    # Hangs on the first two cases (n = 0 and 1), and is wrong on the ones after them.
    _handmade(monkeypatch, "if (input.n === 0 || input.n === 1) { while (true) {} }\nreturn { m: input.n + 2 };")

    report = harness._mutation("twice", UnitCode(CANDIDATE["typescript"]))

    assert (report.contract_kills, report.crash_only_kills) == (1, 0), report


@needs_node
def test_a_copy_that_only_crashed_on_the_cases_is_still_probed_for_a_wrong_answer(tmp_path, monkeypatch):
    harness = _harness(tmp_path, _number_design(), CANDIDATE["typescript"])
    # Dies on one locked case (n = 7), and answers wrongly only on an input no case holds.
    _handmade(monkeypatch, 'if (input.n === 7) { throw new Error("x"); }\n'
                           "if (input.n === 2) { return { m: 5 }; }\nreturn { m: input.n * 2 };")

    report = harness._mutation("twice", UnitCode(CANDIDATE["typescript"]))

    assert (report.contract_kills, report.crash_only_kills) == (0, 1), report
    assert '{"n":2}' in harness.separating["twice"]


@needs_node
def test_each_runaway_run_ends_within_five_seconds(tmp_path):
    for source, expected in ((LOOPS["typescript"], "timeout"), (FLOODS["typescript"], "crash")):
        harness = _harness(tmp_path / expected, _number_design(), source)
        cases = harness.cases_for(("twice",))[:1]
        started = time.monotonic()
        [reply] = harness.runner.run_cases(harness.ws, harness.staging, cases)
        assert time.monotonic() - started < 5 and expected in reply, reply
        assert not _left_behind(tmp_path)


@needs_node
def test_a_mutant_that_does_not_type_check_is_found_by_one_compiler_run(tmp_path):
    harness = _harness(tmp_path, _number_design(), CANDIDATE["typescript"])
    unit = harness.ws.units["twice"]
    codes = [UnitCode(WRONG["typescript"]), UnitCode('return { m: "text" };'), UnitCode("return { m: ;"),
             UnitCode(CANDIDATE["typescript"]), UnitCode("return input.n;")]
    tree = tmp_path / "typed"
    clone_tree(harness.staging, tree)
    launches = []
    run = harness.runner.sandbox.run
    harness.runner.sandbox.run = lambda argv, *a, **k: (launches.append(argv[0]), run(argv, *a, **k))[1]

    assert harness.runner.unviable_bodies(harness.ws, tree, unit, codes) == {1, 2, 4}
    assert launches.count("tsc") <= 3 and not list(tree.rglob("*__m*"))


@needs_node
def test_stop_ends_a_looping_mutant_at_once_and_leaves_nothing_behind(tmp_path, monkeypatch):
    stop = threading.Event()
    harness = _harness(tmp_path, _number_design(), CANDIDATE["typescript"], cancelled=stop.is_set)
    _handmade(monkeypatch, LOOPS["typescript"])
    pressed: list[float] = []
    run_cases = harness.runner.run_cases

    def press() -> None:
        pressed.append(time.monotonic())
        stop.set()

    def watched(ws, root, cases, *args, **kwargs):
        if root == harness.mutants and not stop.is_set():
            threading.Timer(0.8, press).start()
        return run_cases(ws, root, cases, *args, **kwargs)

    harness.runner.run_cases = watched
    with pytest.raises(CallCancelled):
        harness._mutation("twice", UnitCode(CANDIDATE["typescript"]))

    assert time.monotonic() - pressed[0] < 1.0
    assert not _left_behind(tmp_path)


@needs_node
def test_a_program_that_leaves_a_child_behind_is_cleaned_up(tmp_path):
    (tmp_path / "parent.js").write_text(
        'require("child_process").spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], '
        '{stdio: "inherit"});\nconsole.log("done");\nsetTimeout(() => process.exit(0), 100);\n')
    started = time.monotonic()
    result = Sandbox(tmp_path / "sandbox").run(["node", "parent.js"], tmp_path, timeout=20)

    assert result.ok and "done" in result.stdout and time.monotonic() - started < 5
    assert not _left_behind(tmp_path)


@needs_node
def test_output_is_bounded_whether_or_not_the_program_is_killed_for_it(tmp_path):
    (tmp_path / "loud.js").write_text(
        'const s = "x".repeat(1 << 20);\nfor (let i = 0; i < 10; i++) process.stdout.write(s);\n'
        'process.stderr.write("last words\\n");\n')
    sandbox = Sandbox(tmp_path / "sandbox")

    kept = sandbox.run(["node", "loud.js"], tmp_path)  # a build log: its end is kept, the program is left alone
    assert kept.ok and not kept.flooded and len(kept.stdout) == 400_000 and "last words" in kept.stderr

    cut = sandbox.run(["node", "loud.js"], tmp_path, output_limit=2 * 1024 * 1024)
    assert cut.flooded and not cut.ok and len(cut.raw_stdout) == 2 * 1024 * 1024

    # A program that never reads what it is sent does not block the writer.
    (tmp_path / "deaf.js").write_text("setTimeout(() => {}, 200);\n")
    assert sandbox.run(["node", "deaf.js"], tmp_path, stdin="y" * (8 << 20), timeout=10).ok


@needs_node
def test_a_hang_in_a_batch_costs_that_input_and_after_three_the_rest_is_not_paid_for(tmp_path):
    source = "if (input.n === 3) { while (true) {} }\nreturn { m: input.n * 2 };"
    harness = _harness(tmp_path, _number_design(), source)
    cases = [{"unit": "twice", "input": {"n": n}} for n in (1, 2, 3, 4, 3, 5, 3, 6, 7)]

    replies = harness.runner.run_cases(harness.ws, harness.staging, cases, timeout=1.5)

    assert [r.get("ok", {}).get("m") for r in replies[:6]] == [2, 4, None, 8, None, 10]
    assert "timeout" in replies[2] and "timeout" in replies[4] and "timeout" in replies[6]
    assert all(r.get("not_run") for r in replies[7:]), replies


# ---- the harness on a unit that hangs ----------------------------------------------------------------------

SCHEDULE_TYPES = {"SIn": {"durations": "[int]", "cap": "int"}, "SOut": {"makespan": "int"}}
# Right on every locked case, and endless on a large duration.
TICKING = """if (input.cap <= 0) { throw new PolyError("E_CAP"); }
let t = 0;
let i = 0;
let running: number[] = [];
while (i < input.durations.length || running.length > 0) {
  while (i < input.durations.length && running.length < input.cap) { running.push(input.durations[i]); i += 1; }
  t += 1;
  running = running.map((left) => left - 1).filter((left) => left > 0);
}
return { makespan: t };"""


def _schedule_design(*names: str) -> BuildSpec:
    rows = [([3], 1, {"ok": {"makespan": 3}}), ([3, 2], 1, {"ok": {"makespan": 5}}),
            ([3, 2], 2, {"ok": {"makespan": 3}}), ([2, 2, 2], 2, {"ok": {"makespan": 4}}),
            ([], 1, {"ok": {"makespan": 0}}), ([1], 0, {"err": "E_CAP"}),
            ([4, 1, 1], 2, {"ok": {"makespan": 4}}), ([1, 1, 1, 1], 4, {"ok": {"makespan": 1}})]
    names = names or ("scheduler",)
    units = tuple(UnitDesign(name=name, language="typescript", signature=f"{name}(SIn) -> SOut ! E_CAP",
                             spec="Run jobs in order, at most cap at a time; a cap below one is E_CAP.",
                             preconditions=("input.cap <= 1000",)) for name in names)
    cases = tuple(case(name, i, "ok" if "ok" in expect else "nok", {"durations": d, "cap": c}, expect)
                  for name in names for i, (d, c, expect) in enumerate(rows, 1))
    return BuildSpec(title="schedule", types=SCHEDULE_TYPES, units=units, cases=cases)


@needs_node
def test_a_candidate_that_hangs_on_an_admitted_input_fails_the_wave_with_that_input(tmp_path):
    said: list[str] = []
    harness = _harness(tmp_path, _schedule_design(), TICKING, notify=lambda text, **data: said.append(text))

    started = time.monotonic()
    outcome = harness.verify_wave(["scheduler"], {"scheduler": UnitCode(TICKING)})

    assert time.monotonic() - started < 30
    assert not outcome.ok and outcome.failure.stage == "STAGE_4"
    [witness] = outcome.witnesses
    assert witness.violated_id == "TIMEOUT" and max(json.loads(witness.input_jcs)["durations"]) > 10**6
    assert "violates=TIMEOUT" in outcome.failure.slice and "never loop once per unit of time" in outcome.failure.slice
    assert said[0] == "Wave 0: compiling unified workspace (typescript)..."
    assert said[1] == "Wave 0: running 8 locked cases..." and said[2].startswith("Wave 0: mutation audit on scheduler")
    assert not _left_behind(tmp_path)


@needs_node
def test_the_fuzzer_stops_at_the_first_input_that_hangs(tmp_path):
    harness = _harness(tmp_path, _schedule_design(), TICKING)
    clone_tree(harness.staging, harness.current)
    shutil.copytree(harness.staging / "ts", harness.current / "ts", dirs_exist_ok=True)
    hang = {"durations": [2**31], "cap": 1}

    started = time.monotonic()
    [witness] = harness.falsify("scheduler", [{"durations": [1], "cap": 1}, hang, {"durations": [2], "cap": 1}])

    assert time.monotonic() - started < 8
    assert witness.violated_id == "TIMEOUT" and json.loads(witness.input_jcs) == hang


@needs_node
def test_a_large_nested_integer_exposes_a_unit_that_steps_through_time(tmp_path):
    jobs = {"SIn": {"jobs": "[Job]", "cap": "int"}, "Job": {"duration": "int"}, "SOut": {"makespan": "int"}}
    unit = UnitDesign(name="makespan", language="typescript", signature="makespan(SIn) -> SOut",
                      spec="The total duration of the jobs run one after another.")
    rows = [([], 1, 0), ([3], 1, 3), ([3, 2], 2, 5), ([1, 1], 1, 2), ([4], 3, 4)]
    cases = tuple(case("makespan", i, "ok", {"jobs": [{"duration": d} for d in ds], "cap": c},
                       {"ok": {"makespan": m}}) for i, (ds, c, m) in enumerate(rows, 1))
    design = BuildSpec(title="m", types=jobs, units=(unit,), cases=cases)
    # One step per unit of time, and 64 exact additions a step: one addition a step finishes 10**9 steps inside the
    # run limit on a fast machine, and a unit that answers in time has not hung.
    source = ("let t = 0;\nfor (const job of input.jobs) { for (let i = 0; i < job.duration; i++) {\n"
              "  for (let k = 0; k < 64; k++) { t += 0.015625; }\n} }\nreturn { makespan: t };")
    harness = _harness(tmp_path, design, source)
    clone_tree(harness.staging, harness.current)
    shutil.copytree(harness.staging / "ts", harness.current / "ts", dirs_exist_ok=True)

    found = harness.near_max_violations("makespan")

    assert [w.violated_id for w in found] == ["TIMEOUT"], found
    assert max(job["duration"] for job in json.loads(found[0].input_jcs)["jobs"]) == 10**9
    assert not _left_behind(tmp_path)


@needs_node
def test_a_rehearsal_is_bounded_per_unit_and_no_unit_takes_anothers_time(tmp_path, monkeypatch):
    monkeypatch.setattr(rehearsal, "UNIT_SECONDS", 8.0)
    design = _schedule_design("first", "second")
    provider = Provider(BudgetGovernor(StateDB(tmp_path / "s.sqlite"), "r", "planner", 0.5),
                        ScriptedTransport(compile={"first": body(TICKING), "second": body(TICKING)}))

    started = time.monotonic()
    found = rehearsal.rehearse(design, provider)

    assert time.monotonic() - started < 40
    assert set(found.scores) == {"first", "second"} and all(tried for tried, _, _ in found.scores.values()), found


# ---- what the log says while it waits -----------------------------------------------------------------------

@needs_rust
def test_a_build_reports_each_stage_as_it_runs(tmp_path):
    from support import QUOTA_RUST, quota_design

    result = run_build(tmp_path, quota_design(), ScriptedTransport(compile={"check_quota": body(QUOTA_RUST)}))

    assert result.exit_code == 0, result.message
    said = [e["text"] for e in result.events if e["type"] == "stage"]
    for start in ("Wave 0: compiling unified workspace (rust)...", "Wave 0: running 9 locked cases...",
                  "Wave 0: mutation audit on check_quota (0/", "Wave 0: host fuzzer on check_quota...",
                  "Certifying: running all 9 locked cases"):
        assert any(text.startswith(start) for text in said), (start, said)


def test_the_still_working_line_names_the_stage_in_progress():
    published: list[tuple[str, dict]] = []

    class Broker:
        def publish(self, project, run, kind, data):
            published.append((kind, data))

    manager = run_manager.RunManager.__new__(run_manager.RunManager)
    manager.broker, manager.heartbeat_seconds = Broker(), 0.1
    active = run_manager._Active("p", "r", 1.0, 0.0)
    manager._publish(active, "model_call", {"text": "deepseek-flash call finished (role2 translator)"})
    manager._on_event(active, {"type": "stage", "stage": "mutation:validate_schedule", "wave": 0,
                               "text": "Wave 0: mutation audit on validate_schedule (8/24 mutants, 12s)..."})
    thread = threading.Thread(target=manager._beat, args=(active,))
    thread.start()
    time.sleep(0.4)
    active.finished.set()
    thread.join(5)

    beats = [data["text"] for kind, data in published if kind == "heartbeat"]
    assert beats and all("mutation audit on validate_schedule (8/24" in text for text in beats), beats


# ---- one pass over every dangling name ----------------------------------------------------------------------

def test_every_dangling_reference_is_reported_at_once():
    unit = UnitDesign(name="scheduler", language="typescript", signature="scheduler(Schedule) -> Out ! E_CYCLE",
                      spec="s", callees=("missing",))
    design = BuildSpec(title="t", types={"Job": {"resources": "map<string,int>", "needs": "[Resource]"},
                                         "Out": {"n": "int"}}, units=(unit,))

    report = audit(design, coverage=False)
    said = [f.message for f in report.findings if f.code == "DANGLING_SYMBOL_REF"]

    assert any("Job.resources" in m and "'string,int'" in m and "map<T>" in m for m in said), said
    assert any("Job.needs" in m and "'Resource'" in m for m in said), said
    assert any("scheduler uses unknown type Schedule" in m for m in said), said
    assert any("scheduler calls unknown unit missing" in m for m in said), said


# ---- compiler errors that survive a bounded excerpt ---------------------------------------------------------

E0308 = """   Compiling pfx_rust v0.1.0
error[E0308]: mismatched types
   --> src/units/validate_schedule.rs:121:1
    |
  6 | pub fn validate_schedule(input: ValidationInput) -> Result<ValidationResult, &'static str> {
    |                                                     ---------------------- expected `Result<_, E>` here
...
119 |     Ok(ValidationResult { ok: true, violations });
    |                                                  - help: consider removing this semicolon
121 | }
    | ^ expected `Result<ValidationResult, &str>`, found `()`
    |
    = note:   expected enum `Result<ValidationResult, &'static str>`
            found unit type `()`
"""


def test_a_long_underline_does_not_push_the_answer_out_of_the_excerpt():
    excerpt = diagnostic_span(E0308, 600)
    assert excerpt.startswith("error[E0308]: mismatched types") and "-----" not in excerpt
    for kept in ("expected `Result<ValidationResult, &str>`, found `()`", "help: consider removing this semicolon",
                 "src/units/validate_schedule.rs:121:1"):
        assert kept in excerpt, excerpt


# ---- the second reading runs side by side -------------------------------------------------------------------

class Overlapping(Cached):
    """Holds each reading until the others have started, and records how many ran at once."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lock, self.running, self.most = threading.Lock(), 0, 0

    def complete(self, payload):
        if len(payload["messages"]) == 2 or "MODE: REVIEW\n" not in payload["messages"][-1]["content"]:
            return super().complete(payload)
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        time.sleep(0.4)
        try:
            return super().complete(payload)
        finally:
            with self.lock:
                self.running -= 1


def _two_readings(tmp_path):
    from support import quota_cases
    from test_card_trust import QUOTA, quota_truth

    core = {"language": "python", "spec": "Reject amount <= 0 with E_AMOUNT.", "preconditions": [],
            "postconditions": []}
    units = [{**core, "name": name, "signature": f"{name}(QIn) -> QOut ! E_AMOUNT"} for name in ("first", "second")]
    cases = [{"unit": u["name"], "kind": c.kind, "input": json.loads(c.input_jcs), "expect": json.loads(c.expect_jcs)}
             for u in units for c in quota_cases(u["name"])]
    transport = Overlapping(quota_truth, planner={"CONTRACT": {"title": "quota", "types": TYPES, "units": units},
                                                  "CASES": {"cases": cases}})
    service(tmp_path, transport).draft(QUOTA)
    warm = [p for p in transport.payloads if len(p["messages"]) == 2 and p["max_tokens"] == 16]
    return transport, warm


def test_readings_run_together_once_the_contract_is_cached(tmp_path):
    transport, warm = _two_readings(tmp_path)
    assert len(warm) == 1 and transport.most == 2


def test_no_warm_up_is_paid_when_the_readings_must_take_turns(tmp_path, monkeypatch):
    monkeypatch.setattr(PlannerService, "_width", lambda self, payload, jobs: 1)
    transport, warm = _two_readings(tmp_path)
    assert not warm and transport.most == 1
