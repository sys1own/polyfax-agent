"""`polyfax` command line. Exit codes are the unified 0-7 table; usage errors are 5."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click
from pydantic import ValidationError

from polyfax_agent.control import service
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.control.run_model import RunConfig, RunResult
from polyfax_agent.docs_writer.audit import audit_run
from polyfax_agent.docs_writer.dossier import finalize
from polyfax_agent.export import packager
from polyfax_agent.governance.budget import PLANNER_DAILY_USD, BudgetGovernor, Pricing
from polyfax_agent.planner.action_card_service import Approval, PlannerService, assumption_ids, card_blueprint_digest
from polyfax_agent.schemas.action_card import ActionCard
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import IntegrityError, PolyfaxError, PreflightError
from polyfax_agent.storage.sealing import canonical_jcs

DEFAULT_BUDGET = 0.50


class Context:
    def __init__(self, project: str, pricing: str | None, transport: Any = None):
        self.project = service.Project(Path(project))
        self.pricing = Pricing.load(pricing)
        self.transport = transport

    def planner(self) -> PlannerService:
        def provider_for(session_id: str) -> Provider:
            governor = BudgetGovernor(self.project.state_db(), session_id, "planner", PLANNER_DAILY_USD,
                                      self.pricing)
            return Provider(governor, self.transport)

        return PlannerService(self.project.home, self.project.planner_db(), provider_for, self.pricing)


def _examples(path: str | None) -> list[dict[str, Any]]:
    if not path:
        return []
    found = []
    for number, raw in enumerate(service.read_json(Path(path)), 1):
        try:
            found.append({"case_id": f"{raw['unit']}-h{number}", "unit": raw["unit"], "kind": raw["kind"],
                          "input_jcs": canonical_jcs(raw["input"]), "expect_jcs": canonical_jcs(raw["expect"]),
                          "authority": "HUMAN_SUPPLIED"})
        except (KeyError, TypeError) as exc:
            raise PreflightError(f"each example needs unit, kind, input and expect (entry {number})") from exc
    return found


def _acceptance(specs: tuple[str, ...]) -> list[dict[str, str]]:
    found = []
    for spec in specs:
        destination, _, source = spec.partition("=")
        source = source or destination
        if not source or not Path(source).is_file():
            raise PreflightError(f"acceptance test not found: {source}")
        if destination == source:
            destination = f"tests/{Path(source).name}"
        found.append({"path": destination, "content": Path(source).read_text(encoding="utf-8"),
                      "authority": "HUMAN_SUPPLIED"})
    return found


def _load_design(path: str) -> BuildSpec:
    try:
        return BuildSpec.model_validate(service.read_json(Path(path)))
    except ValidationError as exc:
        first = exc.errors()[0]
        raise PreflightError(f"{path} is not a polyfax.design.v1 document: {first['loc']}: {first['msg']}") from exc


def _show_card(card: ActionCard, as_json: bool) -> None:
    if as_json:
        click.echo(card.model_dump_json(indent=2))
        return
    summary = card.architecture_summary
    click.echo(f"Action card {card.plan_session_id} [{card.entry_flow}] state: {card.card_state}")
    click.echo(f"{summary['title']} ({summary['mode']})")
    for unit in summary["units"]:
        lane = unit["emitter"] or "model-compiled"
        click.echo(f"  unit {unit['language']} {unit['signature']}  [{lane}]")
        preview = card.oracle_preview.get(unit["name"])
        if preview and preview["scenarios"]:
            click.echo(f"    locked cases: {preview['ok']} ok, {preview['nok']} nok")
            for scenario in preview["scenarios"][:4]:
                click.echo(f"      {scenario['kind']:3} {scenario['input']} -> {scenario['expect']}")
    for name, preview in card.oracle_preview.items():
        if "content" in preview:
            click.echo(f"  acceptance test {name} ({preview['authority']})")
    for item in card.assumptions:
        click.echo(f"  assumption {item['id']} [{item['category']}] {item['statement']}")
    for question in card.open_questions:
        click.echo(f"  open question: {question}")
    if card.clarification_chips and card.card_state == "NEEDS_CLARIFICATION":
        click.echo("  suggested answers: " + " | ".join(card.clarification_chips))
    for finding in card.autospec_audit.get("findings", []):
        click.echo(f"  audit: {finding}")
    for found in card.autospec_audit.get("contradictions", []):
        click.echo(f"  contradiction [{found['backend']}]: {', '.join(found['clause_ids'])}")
    cost = card.cost_projection
    click.echo(f"  projected builder cost: {cost['expected_usd']} USD expected, {cost['worst_case_usd']} USD worst")
    if card.blueprint_digest:
        click.echo(f"  blueprint_digest   {card.blueprint_digest}")
        click.echo(f"  assumptions_digest {card.assumptions_digest}")


def _next_step(card: ActionCard) -> None:
    if card.card_state in ("READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL"):
        click.echo("To build, approve exactly these digests:")
        click.echo(f"  polyfax run --session {card.plan_session_id} --approve-blueprint {card.blueprint_digest} "
                   f"--approve-assumptions {card.assumptions_digest} --approve-all")
    elif card.card_state == "NEEDS_CLARIFICATION":
        click.echo(f'  polyfax plan --session {card.plan_session_id} --answer "..."')


def _report(context: Context, result: RunResult, as_json: bool) -> None:
    run_dir = context.project.run_dir(result.run_id)
    if as_json:
        click.echo(json.dumps({"run_id": result.run_id, "exit_code": int(result.exit_code),
                               "verdict": result.verdict, "tcb_tier": result.tcb_tier, "gates": result.gates,
                               "spent_usd": result.spent_usd, "message": result.message,
                               "certificates": result.certificates, "run_dir": str(run_dir)}, indent=2))
        return
    click.echo(f"{result.verdict} (exit {int(result.exit_code)}) run {result.run_id}")
    if int(result.exit_code) == 0:
        click.echo(f"  tier {result.tcb_tier}; hidden checks {result.hidden_passed}/{result.hidden_total}")
    if result.message:
        click.echo(f"  {result.message[:600]}")
    for certificate in result.certificates:
        if "mus_clause_ids" in certificate:
            click.echo(f"  unsatisfiable core [{certificate['prover_backend']}]: "
                       f"{', '.join(certificate['mus_clause_ids'])}")
    click.echo(f"  spent {result.spent_usd:.6f} USD; dossier {run_dir / 'BUILD_DOSSIER.md'}")


def _finish(context: Context, result: RunResult, session_id: str | None, as_json: bool) -> None:
    finalize(context.project.run_dir(result.run_id), result, context.project.state_db(), session_id)
    _report(context, result, as_json)
    sys.exit(int(result.exit_code))


def _run(context: Context, approval: Approval, *, run_id: str, session_id: str, repo: str | None,
         hidden: list[dict], budget: float, as_json: bool) -> None:
    run_dir = context.project.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({
        "run_id": run_id, "session_id": session_id, "repo": repo, "approval_digest": approval.approval_digest,
        "hidden_cases": hidden}), encoding="utf-8")
    locked = approval.locked
    if hidden:
        from polyfax_agent.consistency.blueprint_builder import lock_design

        locked = lock_design(approval.design, approval.approval_digest, hidden_suite=hidden)

    def progress(event: dict) -> None:
        if not as_json and event["type"] in ("mode", "wave_commit", "gates", "escalation"):
            detail = " ".join(f"{k}={v}" for k, v in event.items() if k not in ("type", "wave_root", "detail"))
            click.echo(f"  [{event['type']}] {detail}", err=True)

    result = service.execute(context.project, approval.design, locked, run_id=run_id, budget_usd=budget,
                             pricing=context.pricing, transport=context.transport,
                             repo=Path(repo) if repo else None, request=approval.request,
                             config=RunConfig(hidden_cases=tuple(hidden)), on_event=progress)
    _finish(context, result, session_id, as_json)


def _certify_infeasible(context: Context, design: BuildSpec, request: str, session_id: str, as_json: bool) -> None:
    """A contradiction is a result in its own right: seal it as a zero-build run."""
    from polyfax_agent.consistency.blueprint_builder import lock_design

    try:
        locked = lock_design(design, "0" * 64)
    except (PreflightError, ValueError, KeyError, TypeError):
        design = design.model_copy(update={"types": {}, "units": (), "cases": (), "test_files": ()})
        locked = lock_design(design, "0" * 64)
    result = service.execute(context.project, design, locked, run_id=service.new_run_id(), budget_usd=0.0,
                             pricing=context.pricing, request=request, model=False)
    _finish(context, result, session_id, as_json)


def _approve(context: Context, session_id: str, blueprint: str | None, assumptions: str | None,
             ids: tuple[str, ...], approve_all: bool, budget: float) -> Approval:
    planner = context.planner()
    chosen = list(ids)
    if approve_all:
        chosen = assumption_ids(planner.design(session_id))
    return planner.approve(session_id, blueprint, assumptions, chosen, budget)


@click.group()
@click.option("--project", default=".", show_default=True, help="Directory that holds .polyfax/ state and runs.")
@click.option("--pricing", default=None, type=click.Path(exists=True, dir_okay=False), help="Override pricing.json.")
@click.version_option(package_name="polyfax-agent")
@click.pass_context
def cli(ctx: click.Context, project: str, pricing: str | None) -> None:
    """Plan with a fast model, build in an isolated plane, certify with deterministic gates."""
    ctx.obj = Context(project, pricing, ctx.obj)


@cli.command()
@click.argument("request", required=False)
@click.option("--session", help="Continue an existing plan session.")
@click.option("--answer", help="Answer a clarification question (with --session).")
@click.option("--edit", "edit_file", type=click.Path(exists=True), help="Replace the card's design (with --session).")
@click.option("--design", "design_file", type=click.Path(exists=True), help="Audit a structured design; no model.")
@click.option("--file", "files", multiple=True, type=click.Path(exists=True), help="Spec, schema or code input.")
@click.option("--repo", type=click.Path(exists=True, file_okay=False), help="Plan a patch to this repository.")
@click.option("--examples", type=click.Path(exists=True), help="Your own ok/nok cases (JSON list).")
@click.option("--acceptance-test", "acceptance", multiple=True, help="DEST=FILE test for a repository patch.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_obj
def plan(context: Context, request, session, answer, edit_file, design_file, files, repo, examples, acceptance,
         as_json) -> None:
    """Draft or revise an Action Card. Never builds."""
    planner = context.planner()
    if session and answer:
        card = planner.clarify(session, answer)
    elif session and edit_file:
        planner.edit(session, _load_design(edit_file))
        card = planner.reaudit(session)
    elif session:
        card = planner.card(session)
    elif design_file:
        card = planner.import_design(_load_design(design_file), request or "", "INTERACTIVE_FLASH_PLANNER")
    elif request:
        card = planner.draft(request, files=[Path(f) for f in files], repo=Path(repo) if repo else None,
                             examples=_examples(examples), acceptance=_acceptance(acceptance))
    else:
        raise click.UsageError("give a request, --design, or --session")
    _show_card(card, as_json)
    if card.card_state == "INFEASIBLE":
        payload = context.project.planner_db().load_session(card.plan_session_id)[1]
        _certify_infeasible(context, planner.design(card.plan_session_id), payload["request"],
                            card.plan_session_id, as_json)
    if not as_json:
        _next_step(card)
    if card.card_state in ("NEEDS_CLARIFICATION", "REFUSED"):
        sys.exit(1)


@cli.command()
@click.argument("request", required=False)
@click.option("--session", help="Plan session to dispatch.")
@click.option("--design", "design_file", type=click.Path(exists=True), help="Structured design to build.")
@click.option("--file", "files", multiple=True, type=click.Path(exists=True))
@click.option("--repo", type=click.Path(exists=True, file_okay=False), help="Repository to patch.")
@click.option("--examples", type=click.Path(exists=True))
@click.option("--acceptance-test", "acceptance", multiple=True)
@click.option("--approve-blueprint", help="Exact blueprint_digest shown on the card.")
@click.option("--approve-assumptions", help="Exact assumptions_digest shown on the card.")
@click.option("--assumption", "approved", multiple=True, help="Approved assumption id (repeatable).")
@click.option("--approve-all", is_flag=True, help="Approve every assumption listed on that card.")
@click.option("--budget", type=float, default=DEFAULT_BUDGET, show_default=True, help="Builder cap in USD.")
@click.option("--hidden-cases", type=click.Path(exists=True), help="Host-only checks, never shown to a model.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_obj
def run(context: Context, request, session, design_file, files, repo, examples, acceptance, approve_blueprint,
        approve_assumptions, approved, approve_all, budget, hidden_cases, as_json) -> None:
    """Build an approved card. A prose request or a design with assumptions pauses first (exit 4)."""
    planner = context.planner()
    hidden = service.read_json(Path(hidden_cases)) if hidden_cases else []
    if session and (approve_blueprint or approve_assumptions):
        approval = _approve(context, session, approve_blueprint, approve_assumptions, approved, approve_all, budget)
        payload = context.project.planner_db().load_session(session)[1]
        _run(context, approval, run_id=service.new_run_id(), session_id=session, repo=repo or payload.get("repo"),
             hidden=hidden, budget=budget, as_json=as_json)
    if session:
        card = planner.card(session)
    elif design_file:
        card = planner.import_design(_load_design(design_file), request or "")
    elif request:
        card = planner.draft(request, "DIRECT_TO_BUILDER", files=[Path(f) for f in files],
                             repo=Path(repo) if repo else None, examples=_examples(examples),
                             acceptance=_acceptance(acceptance))
    else:
        raise click.UsageError("give a request, --design, or --session")
    if card.card_state == "INFEASIBLE":
        _show_card(card, as_json)
        payload = context.project.planner_db().load_session(card.plan_session_id)[1]
        _certify_infeasible(context, planner.design(card.plan_session_id), payload["request"],
                            card.plan_session_id, as_json)
    design_only = design_file and not session and not card.assumptions
    if design_only and card.card_state == "AWAITING_ASSUMPTIONS_APPROVAL":
        approval = planner.approve(card.plan_session_id, card.blueprint_digest, card.assumptions_digest, [], budget)
        _run(context, approval, run_id=service.new_run_id(), session_id=card.plan_session_id, repo=repo,
             hidden=hidden, budget=budget, as_json=as_json)
    _show_card(card, as_json)
    if not as_json:
        _next_step(card)
    sys.exit(4 if card.card_state == "AWAITING_ASSUMPTIONS_APPROVAL" else 1)


@cli.command()
@click.argument("run_id")
@click.option("--answer", help="Your decision for an escalated build; produces a revision card.")
@click.option("--approve-blueprint")
@click.option("--approve-assumptions")
@click.option("--assumption", "approved", multiple=True)
@click.option("--approve-all", is_flag=True)
@click.option("--budget", type=float, help="Raise the persisted cap. It is never lowered.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_obj
def resume(context: Context, run_id, answer, approve_blueprint, approve_assumptions, approved, approve_all, budget,
           as_json) -> None:
    """Continue a checkpointed run without paying again for verified waves."""
    run_dir = context.project.resolve_run(run_id)
    audit_run(run_dir)
    record = service.read_json(run_dir / "run.json")
    state = service.checkpoint(context.project, run_id)
    certificate = service.read_json(run_dir / "certificate.json")
    exit_code = certificate["exit_code"]
    if exit_code in (0, 2, 6):
        click.echo(f"run {run_id} is final: {certificate['verdict']}")
        sys.exit(exit_code)
    cap = max(state["budget_cap_usd"], budget or 0.0)
    session = record["session_id"]
    planner = context.planner()
    if certificate["certificate_tag"] == 0x27:
        if answer:
            card = planner.revise(session, certificate["certificates"][0], answer)
            _show_card(card, as_json)
            click.echo(f"  revises blueprint {card.parent_blueprint_digest}")
            click.echo(f"  polyfax resume {run_id} --approve-blueprint {card.blueprint_digest} "
                       f"--approve-assumptions {card.assumptions_digest} --approve-all")
            sys.exit(4)
        if not approve_blueprint:
            click.echo(f"run {run_id} is waiting for your decision:")
            click.echo(f"  {certificate['certificates'][0]['ambiguous_contract_or_uid']}")
            sys.exit(4)
        approval = _approve(context, session, approve_blueprint, approve_assumptions, approved, approve_all, cap)
    else:
        design = _load_design(str(run_dir / "design.json"))
        payload = context.project.planner_db().load_session(session)[1]
        from polyfax_agent.consistency.blueprint_builder import lock_design

        locked = lock_design(design, record["approval_digest"], hidden_suite=record["hidden_cases"])
        if locked.blueprint_digest != state["blueprint_digest"]:
            raise IntegrityError("the stored design or hidden suite no longer matches the locked blueprint")
        if card_blueprint_digest(design) != card_blueprint_digest(planner.design(session)):
            raise IntegrityError("the run design differs from the approved card")
        approval = Approval(design, locked, cap, payload["request"], None, record["approval_digest"])
    _run(context, approval, run_id=run_id, session_id=session, repo=record["repo"], hidden=record["hidden_cases"],
         budget=cap, as_json=as_json)


@cli.command()
@click.argument("target")
@click.pass_obj
def audit(context: Context, target) -> None:
    """Re-check every seal of a run. Exit 0 clean, 6 on any change to a sealed file."""
    run_dir = context.project.resolve_run(target)
    summary = audit_run(run_dir, context.project.home / "state.sqlite")
    click.echo(json.dumps(summary, indent=2))


@cli.command()
@click.argument("target")
@click.pass_obj
def verify(context: Context, target) -> None:
    """Audit, then rebuild the sealed code and run its locked checks again. No model is used."""
    run_dir = context.project.resolve_run(target)
    summary = audit_run(run_dir, context.project.home / "state.sqlite")
    outcome = service.replay(run_dir)
    click.echo(json.dumps({"audit": summary["verdict"], "replay": outcome}, indent=2))
    if not outcome["ok"]:
        sys.exit(1)


@cli.command()
@click.argument("target")
@click.pass_obj
def diff(context: Context, target) -> None:
    """Print the unified patch of a repository run, or the files of a greenfield run."""
    run_dir = context.project.resolve_run(target)
    audit_run(run_dir)
    if (run_dir / "baseline").is_dir():
        click.echo(packager.unified_patch(run_dir).decode("utf-8", "replace"), nl=False)
        return
    for path in sorted((run_dir / "workspace").rglob("*")):
        if path.is_file():
            click.echo(path.relative_to(run_dir / "workspace").as_posix())


@cli.command()
@click.argument("target")
@click.option("--mode", "mode", type=click.Choice(["archive", "patch", "merge"]), required=True)
@click.option("--out", type=click.Path(), help="Archive file, or directory for the patch.")
@click.option("--target", "destination", type=click.Path(exists=True, file_okay=False),
              help="Repository to merge into (mode merge).")
@click.pass_obj
def export(context: Context, target, mode, out, destination) -> None:
    """Deliver a certified run."""
    run_dir = context.project.resolve_run(target)
    if mode == "merge":
        if not destination:
            raise click.UsageError("--mode merge needs --target")
        click.echo(json.dumps({"merged": packager.merge_back(run_dir, Path(destination))}, indent=2))
        return
    if not out:
        raise click.UsageError(f"--mode {mode} needs --out")
    function = packager.export_archive if mode == "archive" else packager.export_patch
    click.echo(json.dumps(function(run_dir, Path(out)), indent=2))


@cli.command()
def capabilities() -> None:
    """Show languages, emitters, tools and the sandbox backend found on this machine."""
    click.echo(json.dumps(service.capabilities(), indent=2))


def main(argv: list[str] | None = None, transport: Any = None) -> None:
    try:
        sys.exit(cli.main(args=argv, standalone_mode=False, obj=transport, prog_name="polyfax") or 0)
    except click.ClickException as exc:
        exc.show()
        sys.exit(5)
    except click.Abort:
        sys.exit(5)
    except PolyfaxError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(int(exc.exit_code))


if __name__ == "__main__":
    main()
