"""Growing a certified build: the delta merger, the dirty cone, the parent guards and the incremental builder.
No network."""

from __future__ import annotations

import json
import shutil
import zipfile

import pytest
from support import QUOTA_RUST, QUOTA_TYPES, ScriptedTransport, body, quota_cases, quota_unit, user_text
from test_planner_airgap import planner_replies, raw_cases

from polyfax_agent.cli import main
from polyfax_agent.consistency.extension_merger import ExtensionRefused, apply_extension_delta
from polyfax_agent.control.builder_orchestrator import BuilderOrchestrator
from polyfax_agent.control.context_compiler import BLOCK_A_MAX, block_a_token_count
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.control.run_model import RunConfig
from polyfax_agent.docs_writer.dossier import finalize
from polyfax_agent.export.packager import export_archive
from polyfax_agent.governance.budget import BudgetGovernor
from polyfax_agent.governance.lineage import load_parent
from polyfax_agent.governance.run_audit import audit_run
from polyfax_agent.planner.action_card_service import PlannerService, assumption_ids
from polyfax_agent.schemas.action_card import ActionCard
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.schemas.extension import ExtensionDelta
from polyfax_agent.storage.state_db import StateDB

pytestmark = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")),
                                reason="needs cargo and python3")

NOTE_PYTHON = """r = check_quota(input)
return Note(text="ok" if r.allowed else "no", headroom=r.remaining)"""
NOTE_UNIT = {"name": "format_note", "language": "python", "signature": "format_note(QIn) -> Note ! E_AMOUNT",
             "spec": "Call check_quota. text is ok when allowed else no; headroom is its remaining. An amount of "
                     "zero or less is E_AMOUNT, as check_quota reports it.",
             "callees": ["check_quota"], "preconditions": ["input.used >= 0", "input.limit >= input.used"]}


def note_cases() -> list[dict]:
    out = []
    for case in raw_cases("format_note"):
        expect = case["expect"]
        if "ok" in expect:
            answer = expect["ok"]
            expect = {"ok": {"text": "ok" if answer["allowed"] else "no", "headroom": answer["remaining"]}}
        out.append({**case, "expect": expect})
    return out


def add_note_replies() -> dict:
    delta = {"title": "quota with notes", "summary": "Adds a note formatter.",
             "add_types": {"Note": {"text": "string", "headroom": "int"}}, "add_units": [NOTE_UNIT],
             "modify_units": [], "remove_units": [], "assumptions": []}
    return {"EXTEND_CONTRACT": delta, "CASES": {"cases": note_cases()}}


class Project:
    """One project directory with a planner and a builder over it, as the service lays them out."""

    def __init__(self, path):
        self.path = path
        self.runs = path / "runs"
        self.db = StateDB(path / "state.sqlite")
        self.planner_db = StateDB(path / "planner.sqlite")
        self.number = 0

    def planner(self, transport) -> PlannerService:
        def provider_for(session):
            return Provider(BudgetGovernor(self.db, session, "planner", 1.0), transport)

        return PlannerService(self.path, self.planner_db, provider_for)

    def approve(self, planner, card):
        assert card.card_state in ("READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL"), (
            card.card_state, card.autospec_audit, card.checks)
        design = planner.design(card.plan_session_id)
        return planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest,
                               assumption_ids(design), 1.0)

    def build(self, approval, transport, **how):
        self.number += 1
        run_id = f"run_v{self.number}"
        config = RunConfig(budget_usd=1.0, max_mutants=16)
        provider = Provider(BudgetGovernor(self.db, run_id, "builder", config.budget_usd), transport)
        builder = BuilderOrchestrator(self.runs / run_id, approval.design, approval.locked, db=self.db,
                                      run_id=run_id, provider=provider, config=config, **how)
        result = builder.run()
        finalize(self.runs / run_id, result, self.db)
        return result

    def first(self):
        transport = ScriptedTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
        planner = self.planner(transport)
        result = self.build(self.approve(planner, planner.draft("Check a quota.")), transport)
        assert result.verdict == "BUILD_CERTIFIED", result.message
        return self.runs / "run_v1"


def test_a_new_unit_reuses_the_certified_core(tmp_path):
    project = Project(tmp_path)
    v1 = project.first()

    planning = ScriptedTransport(planner=add_note_replies())
    planner = project.planner(planning)
    card = planner.draft_extension(v1, "Add a Python note formatter that calls check_quota.")
    summary = card.extension
    assert summary.revision_number == 2 and summary.pinned == ("check_quota",)
    assert [u.name for u in summary.added] == ["format_note"] and not summary.modified
    assert card.cost_projection["llm_units"] == 1 and card.cost_projection["reused_units"] == 1
    cases_asked = [m for m, _ in planning.seen if m == "CASES"]
    assert len(cases_asked) == 1

    building = ScriptedTransport(compile={"format_note": body(NOTE_PYTHON)})
    result = project.build(project.approve(planner, card), building)
    assert result.verdict == "BUILD_CERTIFIED", result.message
    assert load_parent(project.runs / "run_v2").certificate["tcb_tier"] == "TIER_2_EMPIRICAL_HARDENED"
    assert ("COMPILE", "check_quota") not in building.seen and ("FALSIFY", "check_quota") not in building.seen

    v2 = project.runs / "run_v2"
    parent, child = load_parent(v1), load_parent(v2)
    assert child.build.source_digests["check_quota"] == parent.build.source_digests["check_quota"]
    record = child.certificate["extension"]
    assert [r["name"] for r in record["reused_units"]] == ["check_quota"]
    assert record["lineage"]["parent_certificate_digest_0x0c"] == parent.build.certificate_digest
    assert (v2 / "changes.diff").read_text().count("format_note")
    audit_run(v1)
    audit_run(v2)
    dossier = (v2 / "BUILD_DOSSIER.md").read_text()
    assert "Extension lineage" in dossier and "run_v1" in dossier


def test_json_round_trip_of_the_session_keeps_the_digest(tmp_path):
    project = Project(tmp_path)
    v1 = project.first()
    transport = ScriptedTransport(planner=add_note_replies())
    card = project.planner(transport).draft_extension(v1, "Add a Python note formatter that calls check_quota.")
    again = project.planner(transport).card(card.plan_session_id)  # a new process: the parent is read again
    assert again.blueprint_digest == card.blueprint_digest
    assert json.loads(again.model_dump_json())["extension"]["pinned"] == ["check_quota"]


DRY_QUOTA_RUST = """if input.amount <= 0 { return Err("E_AMOUNT"); }
let simulated = input.dry_run.unwrap_or(false);
let total = input.used + input.amount;
if total > input.limit {
    Ok(QOut { allowed: false, remaining: input.limit - input.used, simulated })
} else {
    Ok(QOut { allowed: true, remaining: input.limit - total, simulated })
}"""
DRY_NOTE_PYTHON = """r = check_quota(input)
return Note(text="ok" if r.allowed else "no", headroom=r.remaining, simulated=r.simulated)"""


def dry_run_replies() -> dict:
    def with_flag(cases: list[dict]) -> list[dict]:
        out = []
        for case in cases:
            expect = case["expect"]
            if "ok" in expect:
                expect = {"ok": {**expect["ok"], "simulated": False}}
            out.append({**case, "expect": expect})
        dry = json.loads(json.dumps(out[:2]))
        for case in dry:
            case["input"]["dry_run"] = True
            case["expect"]["ok"]["simulated"] = True
        wet = json.loads(json.dumps(out[2]))
        wet["input"]["dry_run"] = False
        return out + dry + [wet]

    checked = "Amount zero or less is E_AMOUNT. allowed iff used + amount <= limit; remaining is what is left after "
    delta = {
        "title": "quota dry run", "summary": "Adds an optional dry_run flag.",
        "modify_types": {"QIn": {"used": "int", "amount": "int", "limit": "int", "dry_run": "bool?"},
                         "QOut": {"allowed": "bool", "remaining": "int", "simulated": "bool"},
                         "Note": {"text": "string", "headroom": "int", "simulated": "bool"}},
        "modify_units": [
            {"name": "check_quota", "spec": checked + "the decision. simulated is dry_run, false when absent."},
            {"name": "format_note", "spec": NOTE_UNIT["spec"] + " simulated is the one check_quota reports."}],
        "add_units": [], "remove_units": [], "assumptions": []}
    return {"EXTEND_CONTRACT": delta, "CASES": {"cases": with_flag(raw_cases()) + with_flag(note_cases())}}


def extend(project: Project, parent, request: str, replies: dict, bodies: dict):
    planner = project.planner(ScriptedTransport(planner=replies))
    card = planner.draft_extension(parent, request)
    building = ScriptedTransport(compile=bodies)
    result = project.build(project.approve(planner, card), building)
    return card, building, result


def test_a_changed_type_dirties_its_users_and_every_revision_stays_sealed(tmp_path):
    project = Project(tmp_path)
    v1 = project.first()
    card, _, result = extend(project, v1, "Add a note formatter.", add_note_replies(),
                             {"format_note": body(NOTE_PYTHON)})
    assert result.verdict == "BUILD_CERTIFIED", result.message
    v2 = project.runs / "run_v2"

    card, building, result = extend(project, v2, "Add an optional dry_run flag to check_quota.", dry_run_replies(),
                                    {"check_quota": body(DRY_QUOTA_RUST), "format_note": body(DRY_NOTE_PYTHON)})
    assert card.extension.revision_number == 3 and card.extension.pinned == ()
    assert {u.name for u in card.extension.modified} == {"check_quota", "format_note"}
    assert result.verdict == "BUILD_CERTIFIED", result.message
    assert ("COMPILE", "check_quota") in building.seen
    v3 = project.runs / "run_v3"
    for run in (v1, v2, v3):
        audit_run(run)
    assert "dry_run" in (v3 / "changes.diff").read_text()
    assert load_parent(v3).build.revision == 3


# ---- what a change dirties ---------------------------------------------------------------------------------------

def with_note(tmp_path) -> tuple[Project, object, object]:
    """A project certified at v1 (check_quota) and v2 (check_quota and the Python formatter that calls it)."""
    project = Project(tmp_path)
    v1 = project.first()
    _, _, result = extend(project, v1, "Add a note formatter.", add_note_replies(),
                          {"format_note": body(NOTE_PYTHON)})
    assert result.verdict == "BUILD_CERTIFIED", result.message
    return project, v1, project.runs / "run_v2"


def test_a_changed_callee_re_tests_its_caller_without_rewriting_it(tmp_path):
    project, _, v2 = with_note(tmp_path)
    delta = {"title": "quota", "summary": "Words the rule again.",
             "modify_units": [{"name": "check_quota", "spec": "Amount zero or less is E_AMOUNT. allowed iff used + "
                                                              "amount <= limit; remaining is what is left."}],
             "add_units": [], "remove_units": [], "assumptions": []}
    card, building, result = extend(project, v2, "Say the quota rule again.",
                                    {"EXTEND_CONTRACT": delta, "CASES": {"cases": raw_cases()}},
                                    {"check_quota": body(QUOTA_RUST)})
    assert result.verdict == "BUILD_CERTIFIED", result.message
    assert [u.name for u in card.extension.modified] == ["check_quota"]
    assert card.extension.rechecked == ("format_note",) and card.extension.pinned == ()
    assert ("COMPILE", "format_note") not in building.seen and ("COMPILE", "check_quota") in building.seen
    assert ("FALSIFY", "format_note") in building.seen  # audited against the new callee
    v3 = project.runs / "run_v3"
    assert load_parent(v3).build.source_digests["format_note"] == load_parent(v2).build.source_digests["format_note"]


def test_a_unit_that_is_still_called_cannot_be_removed(tmp_path):
    _, _, v2 = with_note(tmp_path)
    parent = load_parent(v2)
    with pytest.raises(ExtensionRefused, match="DANGLING_SYMBOL_REF: format_note still calls check_quota"):
        apply_extension_delta(parent.build, ExtensionDelta(title="t", summary="s", remove_units=("check_quota",)))
    with pytest.raises(ExtensionRefused, match="DUPLICATE_UNIT"):
        apply_extension_delta(parent.build, ExtensionDelta(title="t", summary="s",
                                                           add_units=(parent.build.design.units[0],)))
    gone = apply_extension_delta(parent.build, ExtensionDelta(title="t", summary="s", remove_units=("format_note",)))
    assert gone.cone.removed == ("format_note",) and gone.cone.untouched == ("check_quota",)


# ---- a parent that cannot be trusted -----------------------------------------------------------------------------

@pytest.mark.parametrize("relative", ["BUILD_DOSSIER.md", "workspace/rust/src/units/check_quota.rs"])
def test_one_altered_byte_stops_the_planner_and_the_builder(tmp_path, relative):
    project = Project(tmp_path)
    v1 = project.first()
    transport = ScriptedTransport(planner=add_note_replies())
    planner = project.planner(transport)
    approval = project.approve(planner, planner.draft_extension(v1, "Add a note formatter."))
    target = v1 / relative
    target.write_bytes(target.read_bytes() + b" ")

    asked = len(transport.seen)
    with pytest.raises(IntegrityError) as found:
        project.planner(transport).draft_extension(v1, "Add a note formatter.")
    assert found.value.exit_code == 6 and len(transport.seen) == asked

    building = ScriptedTransport(compile={"format_note": body(NOTE_PYTHON)})
    result = project.build(approval, building)
    assert result.exit_code == 6 and "parent build failed its audit" in result.message
    assert not building.seen


def test_only_a_certified_run_can_be_extended(tmp_path):
    project = Project(tmp_path)
    wrong = ScriptedTransport(planner=planner_replies(), compile={"check_quota": body('Err("E_AMOUNT")')},
                              patch={"check_quota": body('Err("E_AMOUNT")')})
    planner = project.planner(wrong)
    result = project.build(project.approve(planner, planner.draft("Check a quota.")), wrong)
    assert result.verdict != "BUILD_CERTIFIED"
    transport = ScriptedTransport(planner=add_note_replies())
    with pytest.raises(PreflightError, match="only a certified build can be extended") as found:
        project.planner(transport).draft_extension(project.runs / "run_v1", "Add a note formatter.")
    assert found.value.exit_code == 5 and not transport.seen


# ---- what the builder is shown -----------------------------------------------------------------------------------

def test_pinned_units_keep_the_contract_block_small_and_carry_no_chat(tmp_path):
    names = [f"check_quota_{n}" for n in range(12)]
    # specifications of the length a planner writes: twelve of them in full do not fit the block
    rules = quota_unit().spec + " Each rule is applied in the order given." * 40
    design = BuildSpec(title="quota", types=QUOTA_TYPES,
                       units=tuple(quota_unit(n).model_copy(update={"spec": rules}) for n in names),
                       cases=tuple(c for n in names for c in quota_cases(n)))
    uids = {n: f"u_{number:010d}" for number, n in enumerate(names)}
    full = block_a_token_count(design, uids)
    compact = block_a_token_count(design, uids, pinned=frozenset(names[1:]))
    assert full > BLOCK_A_MAX and compact < BLOCK_A_MAX * 0.7

    project = Project(tmp_path)
    v1 = project.first()
    said = "Please add a note formatter for the ZEBRA ticket, as we discussed on Tuesday."
    _, building, result = extend(project, v1, said, add_note_replies(), {"format_note": body(NOTE_PYTHON)})
    assert result.verdict == "BUILD_CERTIFIED", result.message
    shown = "\n".join(m["content"] for payload in building.payloads for m in payload["messages"])
    assert building.payloads and "ZEBRA" not in shown and "Tuesday" not in shown
    compiling = next(user_text(p) for p in building.payloads if "TARGET" in user_text(p))
    assert "format_note" in compiling
    assert quota_unit().spec not in shown  # the pinned core is shown by its signature, not its specification


# ---- what leaves the machine -------------------------------------------------------------------------------------

def cli(path, transport, *args) -> int:
    with pytest.raises(SystemExit) as found:
        main(["--project", str(path), *args], transport)
    return found.value.code


def test_every_revision_exports_as_a_system_that_audits_and_replays_on_its_own(tmp_path):
    project, v1, v2 = with_note(tmp_path / "project")
    _, _, result = extend(project, v2, "Add an optional dry_run flag to check_quota.", dry_run_replies(),
                          {"check_quota": body(DRY_QUOTA_RUST), "format_note": body(DRY_NOTE_PYTHON)})
    assert result.verdict == "BUILD_CERTIFIED", result.message
    for number, run in enumerate((v1, v2, project.runs / "run_v3"), start=1):
        export_archive(run, tmp_path / f"v{number}.zip")
        clean = tmp_path / f"clean_v{number}"
        with zipfile.ZipFile(tmp_path / f"v{number}.zip") as archive:
            archive.extractall(clean)
        assert cli(tmp_path, None, "audit", str(clean)) == 0
        assert cli(tmp_path, None, "verify", str(clean)) == 0


def test_the_command_line_grows_a_certified_run(tmp_path, capsys):
    replies = planner_replies()
    delta = add_note_replies()
    transport = ScriptedTransport(
        planner={"CONTRACT": replies["CONTRACT"], "CASES": [replies["CASES"], delta["CASES"]],
                 "EXTEND_CONTRACT": delta["EXTEND_CONTRACT"]},
        compile={"check_quota": body(QUOTA_RUST), "format_note": body(NOTE_PYTHON)})

    def approve(card) -> None:
        assert cli(tmp_path, transport, "run", "--session", card.plan_session_id, "--approve-blueprint",
                   card.blueprint_digest, "--approve-assumptions", card.assumptions_digest, "--approve-all") == 0

    def card_of() -> object:
        planner_db = StateDB(tmp_path / ".polyfax" / "planner.sqlite")
        newest = "SELECT session_id FROM planner_sessions ORDER BY rowid DESC LIMIT 1"
        session = planner_db.query(newest)[0]["session_id"]
        capsys.readouterr()
        assert cli(tmp_path, transport, "plan", "--session", session, "--json") == 0
        return ActionCard.model_validate_json(capsys.readouterr().out)

    assert cli(tmp_path, transport, "plan", "Check a quota.") == 0
    approve(card_of())
    (first,) = (tmp_path / ".polyfax" / "runs").iterdir()
    capsys.readouterr()
    assert cli(tmp_path, transport, "run", "--extend", first.name, "Add a note formatter.") == 4  # pauses
    shown = capsys.readouterr().out
    assert "EXTENSION v1 -> v2" in shown and "= pinned, 0 model calls: check_quota" in shown
    assert "+ added format_note [python, calls check_quota]" in shown
    approve(card_of())
    (second,) = [r for r in (tmp_path / ".polyfax" / "runs").iterdir() if r != first]
    for run in (first.name, second.name):
        assert cli(tmp_path, transport, "audit", run) == 0
    capsys.readouterr()
    assert cli(tmp_path, transport, "diff", second.name) == 0
    assert "format_note" in capsys.readouterr().out
    assert cli(tmp_path, transport, "plan", "--extend", second.name, "--session", "x", "more") == 5
