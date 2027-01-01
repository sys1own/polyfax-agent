"""`polyfax` command line. Exit codes are the unified 0-7 table; usage errors are 5."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import sys
import threading
import webbrowser
from pathlib import Path, PurePosixPath
from typing import Any

import click
from pydantic import ValidationError

from polyfax_agent.control import credentials, resume_guard, service
from polyfax_agent.control.deepseek_provider import Provider, cases_model, planner_model, pulse_text
from polyfax_agent.control.run_model import RunResult
from polyfax_agent.docs_writer.audit import audit_run
from polyfax_agent.docs_writer.dossier import CHANGES
from polyfax_agent.export import packager
from polyfax_agent.governance.budget import BudgetGovernor, Pricing, planner_daily_cap
from polyfax_agent.planner import workspace_context
from polyfax_agent.planner.action_card_service import Approval, PlannerService, assumption_ids
from polyfax_agent.planner.context_vault import ContextVault
from polyfax_agent.schemas.action_card import ActionCard
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import PolyfaxError, PreflightError
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode
from polyfax_agent.service import builds
from polyfax_agent.storage.manifest import verify_manifest
from polyfax_agent.storage.sealing import Tag, seal_jcs

DEFAULT_BUDGET = 0.50


class Context:
    def __init__(self, project: str, pricing: str | None, transport: Any = None):
        self.project = service.Project(Path(project))
        self.pricing = Pricing.load(pricing)
        self.transport = transport
        self.model: str | None = None
        self.cases: str | None = None
        self.daily_cap_usd: float | None = None

    def plan_with(self, model: str | None, daily_cap_usd: float | None, cases: str | None = None) -> None:
        """The planner models and daily allowance for this command; None leaves the environment or default."""
        self.model, self.cases = planner_model(model), cases_model(cases)
        self.daily_cap_usd = planner_daily_cap(daily_cap_usd)
        self.pricing.cost(self.model, 0, 0, 0)  # an unpriced model is refused before any work
        self.pricing.cost(self.cases, 0, 0, 0)

    def planner(self) -> PlannerService:
        model, case_mdl, cap = planner_model(self.model), cases_model(self.cases), planner_daily_cap(self.daily_cap_usd)

        def provider_for(session_id: str) -> Provider:
            governor = BudgetGovernor(self.project.state_db(), session_id, "planner", cap, self.pricing)
            provider = Provider(governor, self.transport, planner=model, cases=case_mdl)
            provider.pulse = lambda label, stage, seconds: click.echo(pulse_text(label, stage, seconds), err=True)
            return provider

        return PlannerService(self.project.home, self.project.planner_db(), provider_for, self.pricing,
                              model=model, cases_model=case_mdl, daily_cap_usd=cap,
                              notify=lambda _, text: click.echo(text, err=True))


def _planner_options(command):
    command = click.option("--planner-daily-cap", type=float, metavar="USD",
                           help="Planner spend allowed per UTC day. Default: POLYFAX_PLANNER_DAILY_CAP_USD, "
                                "else 1.50.")(command)
    command = click.option("--cases-model", metavar="MODEL",
                           help="Model used for plan:cases / enrich-oracles. Default: POLYFAX_CASES_MODEL, "
                                "else deepseek-flash.")(command)
    return click.option("--planner-model", metavar="MODEL",
                        help="Model the planner uses for contracts. Default: POLYFAX_PLANNER_MODEL, "
                             "else deepseek-v4-pro.")(command)


def _examples(path: str | None) -> list[dict[str, Any]]:
    if not path:
        return []
    found = []
    for number, raw in enumerate(_json_list(path), 1):
        try:
            label = f"{path}: example {number}"
            found.append({"case_id": f"{raw['unit']}-h{number}", "unit": raw["unit"], "kind": raw["kind"],
                          "input_jcs": service.admit_json(label, raw["input"]),
                          "expect_jcs": service.admit_json(label, raw["expect"]),
                          "authority": "HUMAN_SUPPLIED"})
        except (KeyError, TypeError) as exc:
            raise PreflightError(f"each example needs unit, kind, input and expect (entry {number})") from exc
    return found


def _json_list(path: str) -> list[Any]:
    data = service.read_json(Path(path))
    if not isinstance(data, list):
        raise PreflightError(f"{path} must hold a JSON list")
    return data


def _hidden_cases(path: str | None) -> list[dict[str, Any]]:
    """Host-only cases, checked for shape before anything is built or paid for."""
    if not path:
        return []
    cases = _json_list(path)
    for number, case in enumerate(cases, 1):
        if not (isinstance(case, dict) and isinstance(case.get("unit"), str) and isinstance(case.get("input"), dict)
                and isinstance(case.get("expect"), dict) and set(case["expect"]) in ({"ok"}, {"err"})):
            raise PreflightError(f"hidden case {number} needs unit (text), input (object) and expect "
                                 '({"ok": ...} or {"err": ...})')
        service.admit_json(f"{path}: hidden case {number}", case)
    return cases


def _test_path(destination: str) -> str:
    """A test is written into the copied repository, so its destination has to stay inside it."""
    path = PurePosixPath(destination)
    if not path.parts or path.is_absolute() or ".." in path.parts or ".git" in path.parts or "\\" in destination:
        raise PreflightError(f"acceptance test destination must be a relative path inside the repository: "
                             f"{destination!r}")
    return path.as_posix()


def _acceptance(specs: tuple[str, ...]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for spec in specs:
        destination, _, source = spec.partition("=")
        source = source or destination
        if not source or not Path(source).is_file():
            raise PreflightError(f"acceptance test not found: {source}")
        if destination == source:
            destination = f"tests/{Path(source).name}"
        destination = _test_path(destination)
        if any(test["path"] == destination for test in found):
            raise PreflightError(f"two acceptance tests would be written to {destination}")
        found.append({"path": destination, "content": Path(source).read_text(encoding="utf-8"),
                      "authority": "HUMAN_SUPPLIED"})
    return found


def _load_design(path: str) -> BuildSpec:
    try:
        return service.admit_design(BuildSpec.model_validate(service.read_json(Path(path))), path)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise PreflightError(f"{path} is not a polyfax.design.v1 document: {first['loc']}: {first['msg']}") from exc


def _with_inputs(design: BuildSpec, acceptance: tuple[str, ...], examples: str | None) -> BuildSpec:
    """The design with `--acceptance-test` and `--examples` added to it, as locked inputs of the same card.

    A flag the build would not check is refused: a repository patch is judged by test files and a new build by
    cases, so the other kind would be accepted and then ignored."""
    tests, cases = _acceptance(acceptance), _examples(examples)
    if tests and design.mode == "GREENFIELD":
        raise PreflightError("--acceptance-test applies to a repository patch; a new build is checked by cases "
                             "(--examples)")
    if cases and design.mode != "GREENFIELD":
        raise PreflightError("--examples applies to a new build; a repository patch is checked by --acceptance-test")
    if not (tests or cases):
        return design
    taken = {PurePosixPath(t.path).as_posix() for t in design.test_files}
    for test in tests:
        if test["path"] in taken:
            raise PreflightError(f"--acceptance-test: the design already has a test file at {test['path']}")
    known = {c.case_id for c in design.cases}
    for case in cases:
        if case["case_id"] in known:
            raise PreflightError(f"--examples: the design already has a case {case['case_id']}")
    data = design.model_dump(mode="json")
    data["test_files"] += tests
    data["cases"] += cases
    try:
        return BuildSpec.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise PreflightError(f"--examples does not fit the design: {first['loc']}: {first['msg']}") from exc


def _resolve_attach_source(context: Context, spec: str) -> tuple[str, Path, dict[str, Any]]:
    """Resolve --attach-project PROJECT_DIR_OR_ID to (source_id, source_dir, meta)."""
    candidate = Path(spec).expanduser()
    if candidate.is_dir() and (candidate / ".polyfax").is_dir():
        source_dir = candidate.resolve()
    else:
        sibling = context.project.root.resolve().parent / spec
        if sibling.is_dir() and (sibling / ".polyfax").is_dir():
            source_dir = sibling.resolve()
        else:
            raise PreflightError(f"--attach-project: project not found: {spec}")
    if source_dir == context.project.root.resolve():
        raise PreflightError("--attach-project: cannot attach a project to itself")
    meta_path = source_dir / "project.json"
    meta = service.read_json(meta_path) if meta_path.is_file() else {}
    source_id = str(meta.get("project_id") or source_dir.name)
    return source_id, source_dir, meta


def _cli_vault_context(context: Context, attach_specs: tuple[str, ...]) -> tuple[str, str, dict[str, Any]]:
    """Attach any --attach-project sources (fail-closed) and load this project's own Context Vault."""
    vault = ContextVault(context.project.home)
    for spec in attach_specs:
        source_id, source_dir, meta = _resolve_attach_source(context, spec)
        source_project = service.Project(source_dir)
        runs = list(meta.get("runs") or [])
        if runs:
            run_id = runs[-1]
            run_dir = source_project.run_dir(run_id)
        else:
            runs_root = source_project.home / "runs"
            candidates = sorted(
                (p for p in runs_root.iterdir() if p.is_dir()),
                key=lambda p: (p.stat().st_mtime, p.name),
            ) if runs_root.is_dir() else []
            if not candidates:
                raise PreflightError(f"--attach-project {spec}: no certified build found")
            run_dir = candidates[-1]
            run_id = run_dir.name
        if not run_dir.is_dir() or not (run_dir / "run_manifest.json").is_file():
            raise PreflightError(f"--attach-project {spec}: run {run_id} is not sealed/certified")
        audit_run(run_dir)  # fail-closed: IntegrityError -> exit 6 on tamper
        cert_path = run_dir / "certificate.json"
        if not cert_path.is_file():
            raise PreflightError(f"--attach-project {spec}: run {run_id} has no certificate")
        record = service.read_json(cert_path)
        if not (record.get("exit_code") == 0 and record.get("certificate_tag") == 0x0C and record.get("certificates")):
            verdict = record.get("verdict", "UNVERIFIED")
            raise PreflightError(
                f"--attach-project {spec}: run {run_id} is {verdict}, not BUILD_CERTIFIED"
            )
        build = record["certificates"][0]
        design = service.read_json(run_dir / "design.json") if (run_dir / "design.json").is_file() else {}
        raw_units = design.get("units") if isinstance(design.get("units"), list) else []
        languages = sorted({str(u.get("language", "")).strip() for u in raw_units
                            if isinstance(u, dict) and u.get("language")})
        name = str(meta.get("name") or design.get("title") or source_id)
        summary_text = workspace_context.format_attached_project_summary(
            project_id=source_id,
            name=name,
            run_id=run_id,
            verdict=str(record.get("verdict") or "BUILD_CERTIFIED"),
            tcb_tier=build.get("tcb_tier"),
            design=design,
        )
        vault.attach_project_summary(
            source_project_id=source_id,
            source_name=name,
            source_run_id=run_id,
            source_verdict=str(record.get("verdict") or "BUILD_CERTIFIED"),
            source_tcb_tier=build.get("tcb_tier"),
            source_languages=languages,
            source_unit_count=sum(1 for u in raw_units if isinstance(u, dict) and u.get("name")),
            source_certificate_digest_0x0c=seal_jcs(Tag.POLYFAX_BUILD_CERTIFICATE, build),
            summary_text=summary_text,
        )
    attached_text, attached_report = vault.attached_references()
    repo_budget = max(0, workspace_context.VAULT_POOL_TOKENS - attached_report["attached_project_tokens_injected"])
    ref_text, ref_report = vault.references(budget=repo_budget)
    return attached_text, ref_text, {**ref_report, **attached_report}


def _show_card(card: ActionCard, as_json: bool) -> None:
    if as_json:
        click.echo(card.model_dump_json(indent=2))
        return
    summary = card.architecture_summary
    click.echo(f"Action card {card.plan_session_id} [{card.entry_flow}] state: {card.card_state}")
    click.echo(f"{summary['title']} ({summary['mode']})")
    if card.extension:
        _show_extension(card)
    for unit in summary["units"]:
        lane = unit["emitter"] or "model-compiled"
        click.echo(f"  unit {unit['language']} {unit['signature']}  [{lane}]")
        preview = card.oracle_preview.get(unit["name"])
        if preview and preview["scenarios"]:
            click.echo(f"    locked cases: {preview['ok']} ok, {preview['nok']} nok")
            for scenario in preview["scenarios"][:4]:
                sizes = f" ({scenario['sizes']})" if scenario.get("sizes") else ""
                click.echo(f"      {scenario['case_id']}  {scenario['kind']:3} {scenario['input']}{sizes} -> "
                           f"{scenario['expect']}")
    for name, preview in card.oracle_preview.items():
        if "content" in preview:
            click.echo(f"  acceptance test {name} ({preview['authority']})")
    for item in card.assumptions:
        click.echo(f"  assumption {item['id']} [{item['category']}] {item['statement']}")
    for question in card.open_questions:
        click.echo(f"  open question: {question}")
    if card.clarification_chips:
        label = "suggested answers" if card.card_state == "NEEDS_CLARIFICATION" else "optional refinements"
        click.echo(f"  {label}: " + " | ".join(card.clarification_chips))
    for finding in card.autospec_audit.get("findings", []):
        click.echo(f"  audit: {finding}")
    for found in card.autospec_audit.get("contradictions", []):
        click.echo(f"  contradiction [{found['backend']}]: {', '.join(found['clause_ids'])}")
    for flag in card.checks.get("flags", []):
        how = "cannot be accepted" if flag["blocking"] else "needs your decision"
        click.echo(f"  CHECK {flag['id']} [{flag['code']}, {how}] {flag['message']}")
        if flag.get("other_expect"):
            click.echo(f"    to use the second answer: polyfax plan --session {card.plan_session_id} "
                       f"--correct {shlex.quote(flag['case_id'] + '=' + flag['other_expect'])}")
    for note in card.checks.get("notes", []):
        click.echo(f"  note: {note}")
    cost = card.cost_projection
    click.echo(f"  projected builder cost ({cost['builder_model']}): {cost['expected_usd']} USD expected, "
               f"{cost['worst_case_usd']} USD worst")
    click.echo(f"  planner {cost['planner_model']}: at most {cost['planner_call_worst_case_usd']} USD per call, "
               f"{cost['planner_daily_allowance_usd']:.2f} USD per UTC day")
    if card.blueprint_digest:
        click.echo(f"  blueprint_digest   {card.blueprint_digest}")
        click.echo(f"  assumptions_digest {card.assumptions_digest}")


def _show_extension(card: ActionCard) -> None:
    grown = card.extension
    click.echo(f"  EXTENSION v{grown.revision_number - 1} -> v{grown.revision_number} of {grown.parent_run_id}")
    if grown.pinned:
        again = f" (re-verified against changed callees: {', '.join(grown.rechecked)})" if grown.rechecked else ""
        click.echo(f"    = pinned, 0 model calls: {', '.join(grown.pinned)}{again}")
    for change in grown.modified:
        click.echo(f"    ~ modified {change.name}: {', '.join(change.change_reasons)}")
    for unit in grown.added:
        calls = f", calls {', '.join(unit.callees)}" if unit.callees else ""
        click.echo(f"    + added {unit.name} [{unit.language}{calls}]")
    for name in grown.removed:
        click.echo(f"    - removed {name}")
    cost = card.cost_projection
    if "reused_units" in cost:
        click.echo(f"    reusing {cost['reused_units']} certified unit(s); building everything again was projected "
                   f"at {cost['full_rebuild_expected_usd']} USD")


def _extension_usage(extend_run: str | None, request: str | None, session: str | None, design_file: str | None,
                     repo: str | None, examples: str | None, acceptance: tuple[str, ...]) -> None:
    if not extend_run:
        return
    if not request or session:
        raise click.UsageError("--extend takes a request; continue the card it prints with --session alone")
    if design_file or repo or examples or acceptance:
        raise click.UsageError("--extend grows a certified build: it takes no --design, --repo, --examples or "
                               "--acceptance-test")


def _next_step(card: ActionCard) -> None:
    if card.card_state in ("READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL"):
        flags = card.checks.get("flags", [])
        if flags:
            click.echo(f"{len(flags)} check(s) above need a decision. Correct a case with "
                       f"`polyfax plan --session {card.plan_session_id} --correct CASE_ID=JSON`, remove one with "
                       "`--drop-case CASE_ID`, or accept each check by id when you approve.")
        click.echo("To build, approve exactly these digests:")
        click.echo(f"  polyfax run --session {card.plan_session_id} --approve-blueprint {card.blueprint_digest} "
                   f"--approve-assumptions {card.assumptions_digest} --approve-all"
                   + "".join(f" --accept-flag {flag['id']}" for flag in flags))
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


def _finish(context: Context, result: RunResult, as_json: bool) -> None:
    _report(context, result, as_json)
    sys.exit(int(result.exit_code))


def _run(context: Context, approval: Approval, *, run_id: str, session_id: str, repo: str | None,
         hidden: list[dict], budget: float, as_json: bool) -> None:
    def progress(event: dict) -> None:
        if not as_json and event["type"] == "stage":
            click.echo(f"  [stage] {event['text']}", err=True)
        elif not as_json and event["type"] in ("mode", "wave_commit", "gates", "repair_attempt", "escalation"):
            detail = " ".join(f"{k}={v}" for k, v in event.items() if k not in ("type", "wave_root", "detail"))
            click.echo(f"  [{event['type']}] {detail}", err=True)

    result = builds.run_approved(context.project, approval, run_id=run_id, session_id=session_id, repo=repo,
                                 hidden=hidden, budget=budget, pricing=context.pricing,
                                 transport=context.transport, on_event=progress)
    _finish(context, result, as_json)


def _certify_infeasible(context: Context, design: BuildSpec, request: str, session_id: str, as_json: bool) -> None:
    result = builds.certify_infeasible(context.project, design, request, session_id, context.pricing)
    _finish(context, result, as_json)


def _approve(context: Context, session_id: str, blueprint: str | None, assumptions: str | None,
             ids: tuple[str, ...], approve_all: bool, budget: float, accepted: tuple[str, ...] = ()) -> Approval:
    planner = context.planner()
    chosen = list(ids)
    if approve_all:
        chosen = assumption_ids(planner.design(session_id))
    return planner.approve(session_id, blueprint, assumptions, chosen, budget, accepted)


@click.group()
@click.option("--project", default=".", show_default=True, help="Directory that holds .polyfax/ state and runs.")
@click.option("--pricing", default=None, type=click.Path(exists=True, dir_okay=False), help="Override pricing.json.")
@click.version_option(package_name="polyfax-agent")
@click.pass_context
def cli(ctx: click.Context, project: str, pricing: str | None) -> None:
    """Plan with a reasoning model, build in an isolated plane, certify with deterministic gates."""
    credentials.load_dotenv([Path.cwd()])
    ctx.obj = Context(project, pricing, ctx.obj)


@cli.command()
@click.argument("request", required=False)
@click.option("--session", help="Continue an existing plan session.")
@click.option("--answer", help="Answer a clarification question (with --session).")
@click.option("--edit", "edit_file", type=click.Path(exists=True), help="Replace the card's design (with --session).")
@click.option("--correct", "corrections", multiple=True, metavar="CASE_ID=JSON",
              help='Set what a locked case expects, as {"ok": ..} or {"err": ..} (with --session, repeatable).')
@click.option("--drop-case", "dropped", multiple=True, metavar="CASE_ID",
              help="Remove a locked case (with --session, repeatable).")
@click.option("--design", "design_file", type=click.Path(exists=True), help="Audit a structured design; no model.")
@click.option("--file", "files", multiple=True, type=click.Path(exists=True), help="Spec, schema or code input.")
@click.option("--repo", type=click.Path(exists=True, file_okay=False), help="Plan a patch to this repository.")
@click.option("--attach-project", "attach_projects", multiple=True, metavar="PROJECT_DIR_OR_ID",
              help="Attach a verified project into this project's Context Vault (repeatable).")
@click.option("--examples", type=click.Path(exists=True), help="Your own ok/nok cases (JSON list).")
@click.option("--acceptance-test", "acceptance", multiple=True, help="DEST=FILE test for a repository patch.")
@click.option("--extend", "extend_run", metavar="RUN_ID",
              help="Grow this certified run of the project: only what the request changes is drafted and built.")
@click.option("--json", "as_json", is_flag=True)
@_planner_options
@click.pass_obj
def plan(context: Context, request, session, answer, edit_file, corrections, dropped, design_file, files, repo,
         attach_projects, examples, acceptance, extend_run, as_json, planner_model, cases_model,
         planner_daily_cap) -> None:
    """Draft or revise an Action Card. Never builds."""
    _extension_usage(extend_run, request, session, design_file, repo, examples, acceptance)
    if session and (examples or acceptance):
        raise click.UsageError("--examples and --acceptance-test are given with a request or --design, "
                               "not with --session")
    context.plan_with(planner_model, planner_daily_cap, cases=cases_model)
    attached_text, ref_text, ref_report = _cli_vault_context(context, attach_projects)
    planner = context.planner()
    if (corrections or dropped) and (not session or answer or edit_file):
        raise click.UsageError("--correct and --drop-case go with --session alone")
    if corrections or dropped:
        for text in corrections:
            case_id, _, expected = text.partition("=")
            try:
                value = json.loads(expected)
            except ValueError as exc:
                raise PreflightError(f"--correct {case_id}: the expected result is not JSON") from exc
            card = planner.correct_case(session, case_id, expect=value)
        for case_id in dropped:
            card = planner.correct_case(session, case_id, drop=True)
    elif session and answer:
        card = planner.clarify(session, answer, reference=ref_text, reference_report=ref_report,
                               workspace_projects=attached_text)
    elif session and edit_file:
        planner.edit(session, _load_design(edit_file))
        card = planner.reaudit(session)
    elif session:
        card = planner.card(session)
    elif design_file:
        card = planner.import_design(_with_inputs(_load_design(design_file), acceptance, examples), request or "",
                                     "INTERACTIVE_PLANNER")
    elif extend_run:
        card = planner.draft_extension(context.project.resolve_run(extend_run), request,
                                       files=[Path(f) for f in files], reference=ref_text,
                                       reference_report=ref_report, workspace_projects=attached_text)
    elif request:
        card = planner.draft(request, files=[Path(f) for f in files], repo=Path(repo) if repo else None,
                             examples=_examples(examples), acceptance=_acceptance(acceptance),
                             reference=ref_text, reference_report=ref_report, workspace_projects=attached_text)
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
@click.option("--attach-project", "attach_projects", multiple=True, metavar="PROJECT_DIR_OR_ID",
              help="Attach a verified project into this project's Context Vault (repeatable).")
@click.option("--examples", type=click.Path(exists=True))
@click.option("--acceptance-test", "acceptance", multiple=True)
@click.option("--approve-blueprint", help="Exact blueprint_digest shown on the card.")
@click.option("--approve-assumptions", help="Exact assumptions_digest shown on the card.")
@click.option("--assumption", "approved", multiple=True, help="Approved assumption id (repeatable).")
@click.option("--approve-all", is_flag=True, help="Approve every assumption listed on that card.")
@click.option("--accept-flag", "accepted", multiple=True,
              help="Accept one check listed on the card, by id (repeatable). --approve-all does not cover checks.")
@click.option("--budget", type=float, default=DEFAULT_BUDGET, show_default=True, help="Builder cap in USD.")
@click.option("--hidden-cases", type=click.Path(exists=True), help="Host-only checks, never shown to a model.")
@click.option("--extend", "extend_run", metavar="RUN_ID", help="Grow this certified run of the project.")
@click.option("--json", "as_json", is_flag=True)
@_planner_options
@click.pass_obj
def run(context: Context, request, session, design_file, files, repo, attach_projects, examples, acceptance,
        approve_blueprint, approve_assumptions, approved, approve_all, accepted, budget, hidden_cases, extend_run,
        as_json, planner_model, cases_model, planner_daily_cap) -> None:
    """Build an approved card. A prose request or a design with assumptions pauses first (exit 4)."""
    _extension_usage(extend_run, request, session, design_file, repo, examples, acceptance)
    if session and (examples or acceptance):
        raise click.UsageError("--examples and --acceptance-test are given with a request or --design, "
                               "not with --session")
    context.plan_with(planner_model, planner_daily_cap, cases=cases_model)
    attached_text, ref_text, ref_report = _cli_vault_context(context, attach_projects)
    planner = context.planner()
    hidden = _hidden_cases(hidden_cases)
    if session and (approve_blueprint or approve_assumptions):
        approval = _approve(context, session, approve_blueprint, approve_assumptions, approved, approve_all, budget,
                            accepted)
        payload = context.project.planner_db().load_session(session)[1]
        _run(context, approval, run_id=service.new_run_id(), session_id=session, repo=repo or payload.get("repo"),
             hidden=hidden, budget=budget, as_json=as_json)
    if session:
        card = planner.card(session)
    elif design_file:
        card = planner.import_design(_with_inputs(_load_design(design_file), acceptance, examples), request or "")
    elif extend_run:
        card = planner.draft_extension(context.project.resolve_run(extend_run), request, "DIRECT_TO_BUILDER",
                                       files=[Path(f) for f in files], reference=ref_text,
                                       reference_report=ref_report, workspace_projects=attached_text)
    elif request:
        card = planner.draft(request, "DIRECT_TO_BUILDER", files=[Path(f) for f in files],
                             repo=Path(repo) if repo else None, examples=_examples(examples),
                             acceptance=_acceptance(acceptance), reference=ref_text,
                             reference_report=ref_report, workspace_projects=attached_text)
    else:
        raise click.UsageError("give a request, --design, or --session")
    if card.card_state == "INFEASIBLE":
        _show_card(card, as_json)
        payload = context.project.planner_db().load_session(card.plan_session_id)[1]
        _certify_infeasible(context, planner.design(card.plan_session_id), payload["request"],
                            card.plan_session_id, as_json)
    design_only = design_file and not session and not card.assumptions and not card.checks.get("flags")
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
@click.option("--accept-flag", "accepted", multiple=True)
@click.option("--budget", type=float, help="Raise the persisted cap. A lower value is refused.")
@click.option("--json", "as_json", is_flag=True)
@_planner_options
@click.pass_obj
def resume(context: Context, run_id, answer, approve_blueprint, approve_assumptions, approved, approve_all,
           accepted, budget, as_json, planner_model, cases_model, planner_daily_cap) -> None:
    """Continue a checkpointed run without paying again for verified waves."""
    context.plan_with(planner_model, planner_daily_cap, cases=cases_model)
    run_dir = context.project.resolve_run(run_id)
    audit_run(run_dir)
    record = service.read_json(run_dir / "run.json")
    state = service.checkpoint(context.project, run_id)
    certificate = service.read_json(run_dir / "certificate.json")
    exit_code = certificate["exit_code"]
    if exit_code in (0, 2, 6):
        click.echo(f"run {run_id} is final: {certificate['verdict']}")
        sys.exit(exit_code)
    persisted = state["budget_cap_usd"]
    if budget is not None and budget < persisted - 1e-9:
        raise PreflightError(f"--budget {budget:g} is below the persisted cap {persisted:g}; "
                             "a resume can keep or raise the cap, never lower it")
    cap = persisted if budget is None else budget
    session = record["session_id"]
    planner = context.planner()
    # A run that ended on weak checks is bought again only against other checks, on a card approved here.
    refusal = resume_guard.resume_refusal(run_dir, certificate)
    enriching = bool(refusal and approve_blueprint and planner.pending_enrichment(session, run_id))
    if refusal and not enriching:
        raise PreflightError(refusal)
    rewritten = planner.recontracted(session, run_id)  # read before the approval dispatches the card
    if certificate["certificate_tag"] == 0x27:
        if answer:
            card = planner.revise(session, certificate["certificates"][0], answer)
            _show_card(card, as_json)
            click.echo(f"  revises blueprint {card.parent_blueprint_digest}")
            click.echo(f"  polyfax resume {run_id} --approve-blueprint {card.blueprint_digest} "
                       f"--approve-assumptions {card.assumptions_digest} --approve-all"
                       + "".join(f" --accept-flag {flag['id']}" for flag in card.checks.get("flags", [])))
            sys.exit(4)
        if not approve_blueprint:
            click.echo(f"run {run_id} is waiting for your decision:")
            click.echo(f"  {certificate['certificates'][0]['ambiguous_contract_or_uid']}")
            sys.exit(4)
    if certificate["certificate_tag"] == 0x27 or enriching:
        approval = _approve(context, session, approve_blueprint, approve_assumptions, approved, approve_all, cap,
                            accepted)
    else:
        approval = builds.resume_approval(context.project, planner, run_id, cap)
    refusal = resume_guard.resume_refusal(run_dir, certificate, approval.locked.oracle_pack.model_dump(mode="json"))
    if refusal and not rewritten:
        raise PreflightError(refusal)
    _run(context, approval, run_id=run_id, session_id=session, repo=record["repo"], hidden=record["hidden_cases"],
         budget=cap, as_json=as_json)


@cli.command()
@click.argument("target")
@click.pass_obj
def audit(context: Context, target) -> None:
    """Re-check every seal of a run. Exit 0 clean, 6 on any change to a sealed file."""
    run_dir = context.project.resolve_run(target)
    click.echo(json.dumps(audit_run(run_dir), indent=2))


@cli.command()
@click.argument("target")
@click.pass_obj
def verify(context: Context, target) -> None:
    """Audit, then rebuild the sealed code and run its locked checks again. No model is used."""
    run_dir = context.project.resolve_run(target)
    summary = audit_run(run_dir)
    outcome = service.replay(run_dir)
    click.echo(json.dumps({"audit": summary["verdict"], "replay": outcome}, indent=2))
    if not outcome["ok"]:
        sys.exit(1)


@cli.command()
@click.argument("target")
@click.pass_obj
def diff(context: Context, target) -> None:
    """Print the unified patch of a repository run or of an extension, or the files of a greenfield run."""
    run_dir = context.project.resolve_run(target)
    audit_run(run_dir)
    if (run_dir / CHANGES).is_file() and CHANGES in verify_manifest(run_dir)["sealed_files"]:
        click.echo((run_dir / CHANGES).read_text(encoding="utf-8", errors="replace"), nl=False)
        return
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


def _setup_tools(*, check_only: bool, system: bool) -> tuple[dict[str, Any], str]:
    return service.setup_tools(check_only=check_only, system=system,
                               log=lambda line: click.echo(f"setup-tools: {line}", err=True))


@cli.command("setup-tools")
@click.option("--check-only", is_flag=True, help="Report what is there and what is missing; install nothing.")
@click.option("--no-system", is_flag=True, help="Never run apt-get for operating system packages.")
def setup_tools(check_only: bool, no_system: bool) -> None:
    """Find the build tools and install the missing ones. Exit 0 when every required tool is ready, else 7."""
    report, table = _setup_tools(check_only=check_only, system=not no_system)
    click.echo(table)
    for command in report["commands"]:
        click.echo(f"to install what is still missing: {command}")
    if not report["ready"]:
        click.echo("Required tools are missing.")
        sys.exit(int(PolyfaxExitCode.FATAL_TOOLCHAIN_HALT))
    click.echo("Every required tool is ready.")


@cli.command()
def capabilities() -> None:
    """Show languages, emitters, tools and the sandbox backend found on this machine."""
    click.echo(json.dumps(service.capabilities(refresh=True), indent=2))


@cli.command()
@click.option("--projects-dir", default="polyfax-projects", show_default=True, type=click.Path(file_okay=False),
              help="Directory that holds web workspace projects.")
@click.option("--provider", type=click.Choice(["deepseek"]), default="deepseek", show_default=True)
@click.option("--pricing", default=None, type=click.Path(exists=True, dir_okay=False), help="Override pricing.json.")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int)
@click.option("--open", "open_browser", is_flag=True, help="Open the workspace in a browser.")
@click.option("--allow-cloud-preview", is_flag=True,
              help="Also answer to Cloud Shell and Colab port preview addresses. The token stays required.")
@click.option("--allow-origin", "allow_origins", multiple=True, metavar="URL",
              help="Also answer to this reverse proxy origin, such as https://dev.example.com (repeatable).")
@click.option("--auto-setup", is_flag=True, help="Run `setup-tools` before the server starts.")
@_planner_options
@click.pass_context
def serve(ctx: click.Context, projects_dir: str, provider: str, pricing: str | None, host: str, port: int,
          open_browser: bool, allow_cloud_preview: bool, allow_origins: tuple[str, ...], auto_setup: bool,
          planner_model: str | None, cases_model: str | None, planner_daily_cap: float | None) -> None:
    """Run the local web workspace."""
    try:
        import uvicorn

        from polyfax_agent.service.studio import Studio
        from polyfax_agent.web.app import LOCAL_HOSTS, PREVIEW_DOMAINS, create_app, parse_origin
    except ImportError as exc:
        raise PreflightError(f"the web workspace needs its dependencies installed: {exc}") from exc
    if host not in LOCAL_HOSTS:
        click.echo(f"warning: binding to {host} exposes a shell to the network; use 127.0.0.1", err=True)
    try:
        proxies = [parse_origin(url)[0] for url in allow_origins]
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--allow-origin") from exc
    credentials.load_dotenv([Path.cwd(), Path(projects_dir).resolve().parent])
    if auto_setup:
        report, table = _setup_tools(check_only=False, system=True)
        if report["ready"] and all(t["state"] == "present" for t in report["tools"]):
            click.echo("Tools: all present")
        else:
            click.echo(table)
            for command in report["commands"]:
                click.echo(f"to install what is still missing: {command}")
        if not report["ready"]:
            click.echo("warning: required tools are missing; builds that need them will fail", err=True)
    context = ctx.parent.obj
    studio = Studio(projects_dir, provider=provider, pricing=pricing or ctx.parent.params.get("pricing"),
                    transport=context.transport, planner_model=planner_model, cases_model=cases_model,
                    planner_daily_cap_usd=planner_daily_cap)
    # Probing the build tools takes as long as the slowest of them, so it starts now rather than on the first request.
    threading.Thread(target=service.warm_toolchain, name="polyfax-toolchain", daemon=True).start()
    token = os.environ.get("POLYFAX_WEB_TOKEN") or secrets.token_urlsafe(24)
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else (f"[{host}]" if ":" in host else host)
    url = f"http://{shown}:{port}/?token={token}"
    click.echo(f"Polyfax workspace: {url}")
    click.echo(f"Projects: {studio.store.root}")
    click.echo(f"Planner model: {studio.plans.model} (cases: {studio.plans.cases_model}, "
               f"daily cap {studio.plans.daily_cap_usd:.2f} USD per project)")
    key = studio.keys.status()
    if key["configured"]:
        click.echo(f"DeepSeek API key: configured (source: {'.env' if key['source'] == 'dotenv' else key['source']})")
    else:
        click.echo("DeepSeek API key: NOT SET (deterministic --design runs work; set DEEPSEEK_API_KEY or configure "
                   "in UI for prose planning)")
    if allow_cloud_preview:
        names = ", ".join(f"*.{domain}" for domain in PREVIEW_DOMAINS)
        click.echo(f"Cloud preview mode: also answering to {names}; the access token is still required")
        preview = os.environ.get("WEB_HOST")  # Cloud Shell's preview address is https://PORT-WEB_HOST
        if preview:
            click.echo(f"Cloud Shell preview: https://{port}-{preview}/?token={token}")
    if proxies:
        click.echo(f"Also answering to: {', '.join(proxies)}")
    if open_browser:
        webbrowser.open(url)
    hosts = LOCAL_HOSTS | ({host} - {"0.0.0.0", "::"})
    try:
        app = create_app(studio, token=token, hosts=hosts, cloud_preview=allow_cloud_preview,
                         allow_origins=allow_origins)
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        studio.close()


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
        if "--json" in (sys.argv[1:] if argv is None else argv):
            click.echo(json.dumps({"exit_code": int(exc.exit_code), "error": {
                "code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}}, indent=2))
        sys.exit(int(exc.exit_code))


if __name__ == "__main__":
    main()
