"""Headless entry points over the builder. The CLI uses these today; a web service can use them unchanged."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.blueprint_builder import Locked, oracle_cases, workspace_from_design
from polyfax_agent.control.builder_orchestrator import BuilderOrchestrator
from polyfax_agent.control.deepseek_provider import Provider, Transport
from polyfax_agent.control.run_model import EventHook, RunConfig, RunResult
from polyfax_agent.emitters import logic
from polyfax_agent.emitters.router import BACKENDS
from polyfax_agent.governance.budget import BudgetGovernor, Pricing
from polyfax_agent.overlay.brownfield import BrownfieldHarness
from polyfax_agent.overlay.wave_harness import case_passes
from polyfax_agent.overlay.workspace import Runner, clone_tree
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.storage.sealing import canonical_jcs, canonical_jcs_text
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.toolchain import discovery, setup
from polyfax_agent.toolchain.discovery import REQUIRED, REQUIREMENT_NOTES, inventory
from polyfax_agent.verify_core import frozen


@dataclass(frozen=True)
class Project:
    root: Path

    @property
    def home(self) -> Path:
        return Path(self.root).resolve() / ".polyfax"

    def state_db(self) -> StateDB:
        self.home.mkdir(parents=True, exist_ok=True)
        return StateDB(self.home / "state.sqlite")

    def planner_db(self) -> StateDB:
        """Planner conversations live apart from anything the builder opens."""
        self.home.mkdir(parents=True, exist_ok=True)
        return StateDB(self.home / "planner.sqlite")

    def run_dir(self, run_id: str) -> Path:
        return self.home / "runs" / run_id

    def resolve_run(self, target: str) -> Path:
        path = Path(target)
        if (path / "run_manifest.json").is_file():
            return path.resolve()
        found = self.run_dir(target)
        if not found.is_dir():
            raise PreflightError(f"no run named {target!r} under {self.home / 'runs'}")
        return found


def new_run_id() -> str:
    return "run_" + uuid.uuid4().hex[:12]


def needs_model(design: BuildSpec) -> bool:
    return design.mode != "GREENFIELD" or any(u.emitter_kind == "" for u in design.units)


def execute(project: Project, design: BuildSpec, locked: Locked, *, run_id: str, budget_usd: float,
            pricing: Pricing | None = None, transport: Transport | None = None, repo: Path | None = None,
            request: str = "", config: RunConfig | None = None, on_event: EventHook | None = None,
            model: bool = True, observer: Callable[[str, dict[str, Any]], None] | None = None,
            halt_requested: Callable[[], str | None] | None = None,
            cancel_event: threading.Event | None = None,
            approved_resolutions: tuple[dict[str, str], ...] = ()) -> RunResult:
    db = project.state_db()
    config = config or RunConfig()
    config.budget_usd = budget_usd
    provider = None
    if model and needs_model(design):
        provider = Provider(BudgetGovernor(db, run_id, "builder", budget_usd, pricing), transport)
        provider.observer = observer
        provider.cancel_event = cancel_event
    builder = BuilderOrchestrator(project.run_dir(run_id), design, locked, db=db, run_id=run_id,
                                  provider=provider, config=config, on_event=on_event, repo=repo,
                                  request=request, halt_requested=halt_requested,
                                  approved_resolutions=approved_resolutions)
    return builder.run()


def checkpoint(project: Project, run_id: str) -> dict[str, Any]:
    found = project.state_db().load_checkpoint(run_id)
    if not found:
        raise PreflightError(f"no checkpoint for run {run_id!r}")
    return found


def replay(run_dir: Path) -> dict[str, Any]:
    """Rebuild a sealed tree in a fresh sandbox and run its locked checks again. No model is involved."""
    run_dir = Path(run_dir)
    if not (run_dir / "workspace").is_dir():
        return {"replayed": False, "reason": "this run produced no code", "ok": True}
    design = BuildSpec.model_validate_json((run_dir / "design.json").read_text(encoding="utf-8"))
    scratch = Path(tempfile.mkdtemp(prefix="polyfax_verify_"))
    try:
        runner = Runner(Sandbox(scratch / "sandbox"))
        tree = scratch / "tree"
        clone_tree(run_dir / "workspace", tree)
        if design.mode == "GREENFIELD":
            ws = workspace_from_design(design)
            built = runner.build(ws, tree)
            if not built.ok:
                return {"replayed": True, "ok": False, "reason": f"build failed: {built.log[-400:]}"}
            cases = oracle_cases(design)
            replies = runner.run_cases(ws, tree, cases)
            passed = sum(case_passes(r, c["expect"]) for r, c in zip(replies, cases, strict=True))
            return {"replayed": True, "ok": passed == len(cases), "passed": passed, "total": len(cases)}
        harness = BrownfieldHarness(run_dir / "baseline", design, runner, scratch / "brownfield")
        harness.prepare()
        outcome = harness.run_tests(tree)
        lost = sorted(harness.legacy.passed - outcome.passed)
        return {"replayed": True, "ok": outcome.ok and not lost, "passed": len(outcome.passed),
                "total": len(outcome.passed) + len(outcome.failed), "legacy_lost": lost}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def capabilities(*, refresh: bool = False) -> dict[str, Any]:
    if refresh:
        discovery.refresh()
    found = inventory()
    blocked = found["unavailable_languages"]
    languages = {}
    for name in sorted(BACKENDS):
        languages[name] = {"available": name not in blocked, "requires": list(REQUIRED[name])}
        if name in REQUIREMENT_NOTES:
            languages[name]["requirement"] = REQUIREMENT_NOTES[name]
        if name in blocked:
            languages[name]["reason"] = blocked[name]
    return {
        "languages": languages,
        "brownfield_languages": ["python", "rust"],
        "deterministic_emitters": list(logic.IMPLEMENTED),
        "toolchain": found,
        "frozen_core_root_0x19": frozen.verify_lock(),
        "exit_codes": {"0": "BUILD_CERTIFIED", "1": "INCONCLUSIVE_UNVERIFIED", "2": "SPEC_INFEASIBILITY_CERTIFIED",
                       "3": "BUDGET_EXHAUSTED_CHECKPOINTED", "4": "STALLED_OR_ESCALATION_HALT",
                       "5": "PREFLIGHT_OR_INTERNAL_ERROR", "6": "FATAL_INTEGRITY_OR_SECURITY_HALT",
                       "7": "FATAL_TOOLCHAIN_HALT"},
    }


def toolchain_known() -> bool:
    """Whether the planner can ask which languages this host builds without waiting on a probe."""
    return discovery.languages_known()


def warm_toolchain() -> None:
    """Answer the toolchain questions ahead of the first request that asks them."""
    discovery.unavailable_languages()
    inventory()


def setup_tools(*, check_only: bool = False, system: bool = True,
                log: Callable[[str], None] = lambda line: None) -> tuple[dict[str, Any], str]:
    """The tool report of this host, installing what is missing unless `check_only`, and its printable table."""
    report = setup.setup_tools(check_only=check_only, system=system, log=log)
    discovery.refresh()  # what was just installed is asked again
    return report, setup.table(report)


def admit_json(label: str, value: Any = None, *, text: str | None = None) -> str:
    """Canonical JSON of something the user wrote. A value the wire format refuses (-0.0, NaN, an integer beyond
    2^53 - 1, text that is not JSON) is bad input, not a sealed artifact that changed."""
    try:
        return canonical_jcs(value) if text is None else canonical_jcs_text(text)
    except (IntegrityError, ValueError) as exc:
        raise PreflightError(f"{label}: {exc}") from exc


def admit_design(design: BuildSpec, label: str = "design") -> BuildSpec:
    """`design`, once every value and every embedded JSON text in it has been admitted."""
    admit_json(label, design.model_dump(mode="json"))
    embedded = [(f"unit {u.name} emitter_spec_jcs", u.emitter_spec_jcs) for u in design.units]
    for case in design.cases:
        embedded += [(f"case {case.case_id} input_jcs", case.input_jcs),
                     (f"case {case.case_id} expect_jcs", case.expect_jcs)]
    for contract in design.wire_contracts:
        embedded += [(f"wire contract {contract.contract_id}", contract.producer_schema_jcs),
                     (f"wire contract {contract.contract_id}", contract.consumer_schema_jcs)]
    embedded += [("assumption value_jcs", a.value_jcs) for a in design.assumptions]
    for where, text in embedded:
        if text:
            admit_json(f"{label}: {where}", text=text)
    return design


def read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PreflightError(f"cannot read {path}: {exc}") from exc
