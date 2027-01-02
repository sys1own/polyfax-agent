"""Plane 2: the six-mode builder. It takes a locked design and never anything from the planner's conversation."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from polyfax_agent.consistency.autospec_gate import AuditOutcome, audit
from polyfax_agent.consistency.blueprint_builder import Locked, oracle_cases, unit_uid, workspace_from_design
from polyfax_agent.consistency.extension_merger import lineage_for
from polyfax_agent.contracts.cbir_bridge import CbirBridge
from polyfax_agent.control import resume_guard
from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.control.inner_wave_loop import Escalation, Synthesizer, clip_sentences, parse_escalation
from polyfax_agent.control.run_model import EventHook, Mode, RunConfig, RunResult
from polyfax_agent.governance.lineage import BODIES_SCHEMA, UNIT_BODIES, ParentRun, load_parent, pinned_bodies
from polyfax_agent.governance.primal_dual_engine import BeliefMeter, Elite, MomeArchive, StallDetector
from polyfax_agent.governance.progress import ProgressTracker
from polyfax_agent.governance.refutation_ledger import RefutationLedger, normalized_ast_hash
from polyfax_agent.overlay.brownfield import BrownfieldHarness
from polyfax_agent.overlay.wave_harness import (
    Failure,
    Harness,
    WaveOutcome,
    case_passes,
    compact,
    failure_line,
    refutation,
    unit_source,
)
from polyfax_agent.overlay.workspace import (
    Runner,
    UnitCode,
    clone_tree,
    scan_workspace,
    tree_digests,
    tree_root,
)
from polyfax_agent.sandbox.runner import Sandbox
from polyfax_agent.schemas import certificates as cert
from polyfax_agent.schemas.design import BuildSpec
from polyfax_agent.schemas.errors import (
    BudgetExhausted,
    CallCancelled,
    IntegrityError,
    PolyfaxError,
    PreflightError,
    ProviderError,
    SecurityError,
    ToolchainFault,
)
from polyfax_agent.schemas.exit_codes import PolyfaxExitCode
from polyfax_agent.storage.sealing import Tag, canonical_jcs, seal_file, seal_jcs
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.toolchain.discovery import inventory, require_languages
from polyfax_agent.verify_core import dual_falsifier, formal, frozen, gates, leak_scanner, mutation_audit

MAX_REPEATS = 2  # refuted bodies returned in a row before repair stops


def _repeat_note(body: str, item: dict[str, Any] | None) -> str:
    """What makes the next prompt differ after a repeat: which body was refused and what has to change."""
    note = ("REJECTED UNRUN: your last reply is the same code, after normalising names and layout, as a body "
            "already refuted. Do not return it again.")
    if item:
        note += (f" For input {compact(item['input'])} it gave {compact(item['observed'])} and "
                 f"{compact(item['expect'])} is required: change the logic that decides this. If the contract itself "
                 "requires what it gave, keep that behaviour and write it with a different structure instead. Never "
                 "special-case an input.")
    return f"{note} The refused body begins: {body[:400]}"


SECOND_BODY = ("A contradiction is accepted only after a second, different body has been refuted. Implement the "
               "contract again with a different structure (other control flow, decomposition or order of computation "
               "where the contract allows it). Follow the contract exactly and never special-case an input.")


Witnesses = dict[tuple[str, str, str], dict[str, Any]]  # (refuted body, case, what came back) -> the refutation


def _witness(body_hash: str, item: dict[str, Any]) -> tuple[str, str, str]:
    return body_hash, item["case_id"], canonical_jcs(compact(item["observed"], 2000))


RESHAPE = ("Your body passed every locked case but is not accepted yet: with one of its checks removed or changed, "
           "it fails on a later line with an exception instead of answering wrongly, so the cases cannot tell that "
           "the check matters. Write it again with the same behaviour, so that each change below would show as a "
           "wrong answer: the lines after a check must still run on the input it refuses, with no `!`, `unwrap`, "
           "`expect` or unchecked indexing on what only an earlier check made safe, and replace manual index loops "
           "(while i < n { i += 1 }) with iterators (for x in ..., .chars(), .split(), .next()) so counter mutations "
           "cannot panic or hang. Use a neutral default, or skip the item. Changes that only crashed:\n")


def _crash_bound(report: mutation_audit.MutationReport) -> bool:
    """Whether this unit would have reached its threshold had its crash-only kills been contract kills."""
    viable = report.total - report.unviable - report.likely_equivalent
    return report.crash_only_kills > 0 and viable > 0 \
        and (report.contract_kills + report.crash_only_kills) / viable * report.spr >= report.required


def _refuted_bodies(witnesses: Witnesses) -> int:
    """How many different bodies the locked cases have refuted. One body failing many cases is still one."""
    return len({key[0] for key in witnesses})


def _named_cases(named: tuple[str, ...], observed: set[str]) -> tuple[str, ...]:
    """The architect's case ids with quoting and a leading "case" or "id=" taken off."""
    def plain(text: str) -> str:
        previous = None
        while text != previous and text not in observed:
            previous = text
            text = re.sub(r"^(?:(?:case[_ ]?id|id)\s*[=:]|case\s)\s*", "", text.strip().strip("\"'`"))
        return text
    return tuple(dict.fromkeys(plain(name) for name in named))


def _universal_case(witnesses: Witnesses) -> str | None:
    """The one case that refuted every different body, when there is exactly one."""
    bodies: dict[str, set[str]] = {}
    for body_hash, case_id, _ in witnesses:
        bodies.setdefault(case_id, set()).add(body_hash)
    found = [case_id for case_id, seen in bodies.items() if len(seen) == _refuted_bodies(witnesses)]
    return found[0] if len(found) == 1 else None


def _refutation_list(witnesses: Witnesses) -> str:
    lines: dict[str, int] = {}
    for w in witnesses.values():
        line = (f"- id=\"{w['case_id']}\": input {compact(w['input'])} expected {compact(w['expect'])} "
                f"observed {compact(w['observed'])}")
        lines[line] = lines.get(line, 0) + 1
    listed = "\n".join(line + (f" ({count} different bodies)" if count > 1 else "") for line, count in lines.items())
    return f"{_refuted_bodies(witnesses)} different bod(ies) refuted so far:\n{listed}" if listed else ""


class _Halt(Exception):
    def __init__(self, exit_code: PolyfaxExitCode, verdict: str, message: str = "",
                 certificate: Any = None, tag: int = 0):
        super().__init__(message)
        self.exit_code, self.verdict, self.message = exit_code, verdict, message
        self.certificate, self.tag = certificate, tag


class BuilderOrchestrator:
    def __init__(self, run_dir: Path, design: BuildSpec, locked: Locked, *, db: StateDB, run_id: str,
                 provider: Provider | None = None, config: RunConfig | None = None,
                 on_event: EventHook | None = None, repo: Path | None = None, request: str = "",
                 halt_requested: Callable[[], str | None] | None = None,
                 approved_resolutions: tuple[dict[str, str], ...] = ()):
        self.run_dir, self.design, self.locked, self.db, self.run_id = Path(run_dir), design, locked, db, run_id
        self.provider, self.config, self.hook = provider, config or RunConfig(), on_event
        self.repo, self.request = repo, request
        self.halt_requested = halt_requested
        self.approved_resolutions = approved_resolutions
        self.result = RunResult(run_id, PolyfaxExitCode.PREFLIGHT_OR_INTERNAL_ERROR, "INTERNAL_ERROR",
                                budget_cap_usd=self.config.budget_usd)
        self.ledger = RefutationLedger(db, run_id)
        self.progress = ProgressTracker()
        self.stall = StallDetector()
        self.belief = BeliefMeter()
        self.archive = MomeArchive()
        self.uids = {u.name: unit_uid(u.name, u.language, u.signature) for u in design.units}
        self.spec_digests = {u.name: seal_jcs(Tag.POLYFAX_SUBCOMPONENT_SPEC, u.model_dump(mode="json"))
                             for u in design.units}
        self.audit_outcome: AuditOutcome | None = None
        self.frozen_root = ""
        self.formal: dict[str, str] = {}
        self.completed_waves: list[int] = []
        # Which locked cases each committed body was proved against, and the bodies of a wave that passed them
        # all and was refused only because they were too weak to tell it from its mutants.
        self.suites: dict[str, str] = {}
        self.candidates: dict[str, dict[str, Any]] = {}
        # An extension build: the certified run it grows from, the bodies it takes from it, the units it need not
        # even show in full, and those whose Dual Critic evidence still holds.
        self.lineage = locked.blueprint.extension
        self.parent: ParentRun | None = None
        self.pinned: dict[str, UnitCode] = {}
        self.untouched: frozenset[str] = frozenset()
        self.carried: set[str] = set()

    # ---- shared plumbing --------------------------------------------------------------------------------

    def emit(self, kind: str, **data: Any) -> None:
        event = {"type": kind, **data}
        self.result.events.append(event)
        if self.hook:
            self.hook(event)

    def stage(self, text: str, **data: Any) -> None:
        """What is being checked now. The log and the "Still working" line read it."""
        self.emit("stage", text=text, **data)

    def _cancelled(self) -> bool:
        """Stop, not Pause: it ends the build, test or mutant run in flight."""
        cancel = self.provider.cancel_event if self.provider else None
        return (cancel is not None and cancel.is_set()) \
            or (self.halt_requested is not None and self.halt_requested() == "stop")

    def mode(self, mode: Mode, **data: Any) -> None:
        self.emit("mode", mode=mode.value, **data)

    def _check_halt(self) -> None:
        """An operator pause or stop, honoured only between units of work so nothing half-done is kept."""
        requested = self.halt_requested() if self.halt_requested else None
        if requested:
            verdict = "OPERATOR_STOPPED" if requested == "stop" else "OPERATOR_PAUSED"
            raise _Halt(PolyfaxExitCode.STALLED_OR_ESCALATION_HALT, verdict,
                        f"halted by the operator after {len(self.completed_waves)} committed wave(s)")

    def _write(self, name: str, value: Any) -> None:
        (self.run_dir / name).write_text(canonical_jcs(value), encoding="utf-8")

    def _checkpoint(self, status: str, wave_root: str = "") -> None:
        self.db.save_checkpoint(
            self.run_id, status=status, blueprint_digest=self.locked.blueprint_digest,
            completed_waves=self.completed_waves,
            verified_uids=sorted(self.uids[n] for n in self._committed_names()), wave_root=wave_root,
            budget_cap_usd=self.config.budget_usd,
            payload={"mode": self.design.mode, "suites": self.suites, "candidates": self.candidates})

    def _recall(self, sealed_before: dict[str, str]) -> None:
        """What an earlier segment of this run proved. `sealed_before` is the pack it left on disk, which is all
        a checkpoint written before suites were recorded has to go by."""
        found = self.db.load_checkpoint(self.run_id)
        payload = found["payload"] if found else {}
        self.suites = dict(payload.get("suites") or (sealed_before if found else {}))
        self.candidates = dict(payload.get("candidates") or {})

    def _previous_suites(self) -> dict[str, str]:
        path = self.run_dir / "oracle_pack.json"
        return dict(json.loads(path.read_text(encoding="utf-8"))["unit_suite_blake3s"]) if path.is_file() else {}

    def _suite(self, name: str) -> str:
        return self.locked.oracle_pack.unit_suite_blake3s.get(name, "")

    def _committed_names(self) -> list[str]:
        rows = self.db.query("SELECT uid FROM wave_states WHERE run_id=?", (self.run_id,))
        known = {uid: name for name, uid in self.uids.items()}
        return sorted(known[r["uid"]] for r in rows if r["uid"] in known)

    def _save_unit(self, wave_id: int, name: str, code: UnitCode | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO wave_states VALUES (?,?,?,?,?,?)",
                        (self.run_id, wave_id, self.uids[name], self.spec_digests[name],
                         code.body if code else "", json.dumps(list(code.imports) if code else [])))

    def _restorable(self) -> dict[str, UnitCode]:
        """Checkpointed bodies whose unit specification is unchanged."""
        rows = {r["uid"]: r for r in self.db.query("SELECT * FROM wave_states WHERE run_id=?", (self.run_id,))}
        kept: dict[str, UnitCode] = {}
        for name, uid in self.uids.items():
            row = rows.get(uid)
            if row and row["spec_digest"] == self.spec_digests[name]:
                kept[name] = UnitCode(row["body"], tuple(json.loads(row["imports"])))
        return kept

    def _witness_pool(self) -> tuple[Any, ...]:
        rows = self.db.query("SELECT payload FROM dual_witness_pool WHERE run_id=? ORDER BY digest", (self.run_id,))
        return tuple(dual_falsifier.DualFalsifierWitness(**json.loads(r["payload"])) for r in rows)

    def _pool(self, witnesses: tuple[Any, ...]) -> None:
        for witness in witnesses:
            payload = witness.model_dump(mode="json")
            digest = seal_jcs(Tag.POLYFAX_DUAL_FALSIFIER_WITNESS, payload)
            self.db.execute("INSERT OR IGNORE INTO dual_witness_pool VALUES (?,?,?,?)",
                            (self.run_id, digest, witness.unit_uid, json.dumps(payload)))

    def _progress(self, event: str, outcome: WaveOutcome | None = None, waves: int = 1,
                  mep_id: str | None = None) -> None:
        suites = sum(1 for n in self._committed_names())
        self.progress.observe(event, waves=(len(self.completed_waves), waves),
                              gates=(outcome.stages_passed if outcome else 0, 6),
                              suites=(suites, len(self.design.units)), mep_id=mep_id)
        latest = self.progress.history[-1]
        belief = {"p_impossible": round(self.belief.p_impossible, 3)} if self.belief.observed else {}
        self.emit("progress", cause=event, progress=round(latest.progress, 4), delta=round(latest.delta, 4), **belief)

    # ---- entry point ------------------------------------------------------------------------------------

    def run(self) -> RunResult:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        # A resumed run is unsealed until it is sealed again; the old manifest describes the previous segment.
        (self.run_dir / "run_manifest.json").unlink(missing_ok=True)
        sealed_before = self._previous_suites()
        self._write("design.json", self.design.model_dump(mode="json"))
        self._write("blueprint.json", self.locked.blueprint.model_dump(mode="json"))
        self._write("oracle_pack.json", self.locked.oracle_pack.model_dump(mode="json"))
        self._write("assumptions.json", self.locked.assumptions.model_dump(mode="json"))
        scratch = Path(tempfile.mkdtemp(prefix="polyfax_run_"))
        sandbox = Sandbox(scratch / "sandbox", cancelled=self._cancelled)
        try:
            self._recall(sealed_before)
            self._checkpoint("RUNNING")
            self._seed()
            runner = Runner(sandbox)
            if self.design.mode == "GREENFIELD":
                self._greenfield(runner, scratch)
            else:
                self._brownfield(runner, scratch)
        except _Halt as halt:
            self._finish(halt.exit_code, halt.verdict, halt.message, halt.certificate, halt.tag)
        except CallCancelled as exc:
            self._finish(exc.exit_code, "OPERATOR_STOPPED",
                         f"{exc}; {len(self.completed_waves)} committed wave(s) kept")
        except BudgetExhausted as exc:
            self._finish(exc.exit_code, "BUDGET_EXHAUSTED_CHECKPOINTED", str(exc))
        except ToolchainFault as exc:
            certificate = cert.ToolchainFaultCertificate(
                fault_subclass=exc.subclass, command_argv=tuple(exc.argv) or ("unknown",),
                stderr_excerpt=str(exc)[:1200], remediation_hint="install or repair the toolchain, then resume")
            self._finish(exc.exit_code, "FATAL_TOOLCHAIN_HALT", str(exc), certificate, 0x20)
        except SecurityError as exc:
            self._security(str(exc))
        except (ProviderError, PolyfaxError) as exc:
            self._finish(exc.exit_code, "HALTED", str(exc))
        finally:
            if not self.config.keep_work:
                shutil.rmtree(scratch, ignore_errors=True)
        return self.result

    def _security(self, message: str, violation: str = "SECRET_LEAK", path: str = "workspace") -> None:
        for name in ("SECRET_LEAK", "HOST_OR_UNC_PATH_LEAK", "FROZEN_CORE_DRIFT", "AST_PURITY_ESCAPE"):
            if name in message:
                violation = name
        certificate = cert.SecurityOrTamperCertificate(
            violation=violation, offending_path=path,
            evidence_digest=seal_jcs(Tag.CERT_SECURITY_OR_TAMPER, message))
        self._finish(PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT, "FATAL_INTEGRITY_OR_SECURITY_HALT",
                     message, certificate, 0x25)

    def _finish(self, exit_code: PolyfaxExitCode, verdict: str, message: str = "", certificate: Any = None,
                tag: int = 0) -> None:
        self.mode(Mode.TERMINATE, verdict=verdict)
        result = self.result
        result.exit_code, result.verdict, result.message = exit_code, verdict, message[:2000]
        if certificate is not None:
            items = certificate if isinstance(certificate, list) else [certificate]
            result.certificates = [c.model_dump(mode="json") for c in items]
            result.certificate_tag = tag
        names = {uid: name for name, uid in self.uids.items()}
        result.witnesses = [{**w.model_dump(mode="json"), "unit": names.get(w.unit_uid, w.unit_uid)}
                            for w in self._witness_pool()]
        result.p_impossible = round(self.belief.p_impossible, 3) if self.belief.observed else None
        result.progress = [p.model_dump(mode="json") for p in self.progress.history]
        result.waves_committed = len(self.completed_waves)
        if self.provider:
            result.spent_usd = round(self.provider.governor.spent(), 8)
            result.calls = [asdict(c) for c in self.provider.calls]
        record = {"certificate_tag": result.certificate_tag, "certificates": result.certificates,
                  "exit_code": int(exit_code), "run_id": self.run_id, "verdict": verdict}
        if result.certificate_tag == resume_guard.ORACLE_INADEQUACY_TAG:
            # A resume is refused until it brings other checks than these.
            record[resume_guard.JUDGED_KEY] = resume_guard.locked_checks_digest(
                self.locked.oracle_pack.model_dump(mode="json"))
        self._write("certificate.json", record)
        status = {0: "CERTIFIED", 3: "BUDGET_PAUSED", 4: "ESCALATED_OR_STALLED"}.get(int(exit_code), "CLOSED")
        self._checkpoint(status)
        self.emit("terminate", exit_code=int(exit_code), verdict=verdict)

    # ---- cycle zero -------------------------------------------------------------------------------------

    def _seed(self) -> None:
        self.mode(Mode.SEED_SKELETON)
        self.frozen_root = frozen.verify_lock()
        self.result.toolchain = inventory()
        self.audit_outcome = audit(self.design, self.request, coverage=False)
        receipt = self.audit_outcome.receipt.model_copy(
            update={"blueprint_digest_0x07": self.locked.blueprint_digest})
        self._write("audit_receipt.json", receipt.model_dump(mode="json"))
        self.emit("gate", gate="autospec", passed=self.audit_outcome.passed)
        if self.audit_outcome.infeasible:
            certificates = [cert.SpecContradictionMusCertificate(
                prover_backend=c.backend, mus_clause_ids=c.clause_ids, proof_or_derivation_jcs=c.derivation_jcs,
                blueprint_digest_0x07=self.locked.blueprint_digest) for c in self.audit_outcome.contradictions]
            raise _Halt(PolyfaxExitCode.SPEC_INFEASIBILITY_CERTIFIED, "SPEC_INFEASIBILITY_CERTIFIED",
                        "; ".join(f"{c.backend}: {', '.join(c.clause_ids)}"
                                  for c in self.audit_outcome.contradictions), certificates, 0x23)
        self._verify_locks()
        drift = self.audit_outcome.findings
        if drift and all(f.code == "POLYGLOT_TYPE_MISMATCH" for f in drift):
            contract = self.design.wire_contracts[0]
            raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED", drift[0].message,
                        cert.BoundaryArchMismatchCertificate(
                            contract_id=drift[0].message.split(":")[0], mismatch_class="SCHEMA_INCLUSION_FAIL",
                            producer_uid=contract.producer_lang, consumer_uid=contract.consumer_lang,
                            witness_payload_jcs=canonical_jcs([f.message for f in drift])), 0x22)
        if not self.audit_outcome.passed:
            raise PreflightError("Auto-Specification Audit failed: " + "; ".join(
                f"{f.code} {f.message}" for f in self.audit_outcome.findings)[:1500])
        require_languages(tuple(self.locked.blueprint.target_languages))
        if self.lineage:
            self._inherit()

    def _inherit(self) -> None:
        """Audit the parent again and take from it only what the locked lineage names, byte for byte."""
        lineage = self.lineage
        try:
            parent = load_parent(self.run_dir.parent / lineage.parent_run_id)
            if lineage_for(parent.build, self.design) != lineage:
                raise IntegrityError("the locked lineage does not describe this design and the certified parent")
            self.pinned = pinned_bodies(parent, self.design, lineage.pinned_unit_uids)
        except IntegrityError as exc:
            raise _Halt(PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT, "FATAL_INTEGRITY_OR_SECURITY_HALT",
                        f"LOCK_DIGEST_MISMATCH: the parent build failed its audit: {exc}",
                        cert.SecurityOrTamperCertificate(
                            violation="LOCK_DIGEST_MISMATCH", offending_path=lineage.parent_run_id,
                            evidence_digest=seal_jcs(Tag.CERT_SECURITY_OR_TAMPER, str(exc))), 0x25) from exc
        self.parent = parent
        self.untouched = frozenset(lineage.pinned_unit_uids) - set(lineage.recheck_units)
        # Dual Critic evidence is carried only where nothing it was about has moved: the source, the locked cases,
        # everything called (that is what "untouched" means) and the toolchain that ran it.
        same_toolchain = parent.certificate["toolchain_digest_0x18"] == self.result.toolchain["digest_0x18"]
        self.carried = {n for n in self.untouched if same_toolchain and parent.suites.get(n, "") == self._suite(n)
                        and parent.units.get(n, {}).get("dual_survived")}
        self.emit("lineage", parent=lineage.parent_run_id, revision=lineage.revision_number,
                  pinned=sorted(self.untouched), rechecked=list(lineage.recheck_units),
                  rebuilt=[*lineage.added_units, *(m.name for m in lineage.modified_units)])

    def _verify_locks(self) -> None:
        """The design, hidden suite and oracle pack that run must be exactly what was locked."""
        pack = self.locked.oracle_pack
        grouped: dict[str, list] = {}
        for case in oracle_cases(self.design):
            grouped.setdefault(case["unit"], []).append(case)
        found = {n: seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, c) for n, c in grouped.items()}
        found.update({t.path: seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, t.content) for t in self.design.test_files})
        pack_digest = seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, pack.model_dump(mode="json"))
        blueprint_digest = seal_jcs(Tag.POLYFAX_INIT_LOCK_BLUEPRINT, self.locked.blueprint.model_dump(mode="json"))
        hidden = seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK, list(self.config.hidden_cases))
        violation = None
        if set(pack.unit_suite_blake3s) - set(found):
            violation = "ORACLE_INCOMPLETE_SKIP"
        elif found != dict(pack.unit_suite_blake3s) or pack_digest != self.locked.oracle_digest \
                or pack_digest != self.locked.blueprint.locked_oracle_blake3 \
                or blueprint_digest != self.locked.blueprint_digest \
                or hidden != pack.host_only_hidden_suite_blake3:
            violation = "LOCK_DIGEST_MISMATCH"
        if violation:
            raise _Halt(PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT, "FATAL_INTEGRITY_OR_SECURITY_HALT",
                        f"{violation}: the oracle or blueprint differs from what was locked",
                        cert.SecurityOrTamperCertificate(
                            violation=violation, offending_path="oracle_pack",
                            evidence_digest=pack_digest), 0x25)

    # ---- greenfield -------------------------------------------------------------------------------------

    def _greenfield(self, runner: Runner, scratch: Path) -> None:
        ws = workspace_from_design(self.design)
        cases = oracle_cases(self.design)
        harness = Harness(ws, self.design, runner, scratch / "overlay", cases,
                          policy=self.locked.oracle_pack.mutation_policy, max_mutants=self.config.max_mutants,
                          notify=self.stage)
        kept = {**self.pinned, **self._restorable()}
        committed = [n for n in self._committed_names() if n in kept or ws.units[n].lane == "DETERMINISTIC_EMITTER"]
        waves = harness.waves()
        self.result.waves_total = len(waves)
        # A unit whose specification changed, and everything built on it, is compiled again.
        valid: list[str] = []
        for wave in waves:
            valid += [n for n in wave if n in committed and set(ws.units[n].callees) <= set(valid)]
        # A unit whose locked cases changed, and everything built on it, proves itself again before it is kept.
        changed = {n for n in valid if n in self.suites and self.suites[n] != self._suite(n)}
        for wave in waves:  # callers come in later waves than what they call
            changed |= {n for n in wave if n in valid and set(ws.units[n].callees) & changed}
        trusted = set(valid) - changed
        harness.restore(kept, valid)
        # Committed again wave by wave, so the changed cases of a later wave are not run against an earlier one.
        harness.committed = []
        self.evidence: dict[str, Any] = {}
        self.dual_checked: set[str] = set(self.carried)
        self.critic_inputs: list[Any] = []
        compiler = SoftwareEpochContextCompiler(self.design, self.uids, approved_resolutions=self.approved_resolutions,
                                                pinned=self.untouched)
        synthesizer = self._synthesizer(compiler, any(u.lane == "LLM_BLU_NARROW" for u in ws.units.values()))
        self.emit("plan", waves=[list(w) for w in waves],
                  units={n: {"lane": u.lane, "language": u.language} for n, u in ws.units.items()})
        for wave_id, names in enumerate(waves):
            self._check_halt()
            if all(n in trusted for n in names):
                self.completed_waves.append(wave_id)
                restored = harness.verify_wave(names, harness.code, self._witness_pool(),
                                               fuzz_seeds=self.config.fuzz_seeds)
                if not restored.ok:
                    raise _Halt(PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT, "CHECKPOINT_REVERIFY_FAILED",
                                restored.failure.slice)
                harness.commit(restored, harness.code)
                self.evidence.update(restored.evidence)
                self.suites.update({n: self._suite(n) for n in names})
                self.result.mutation.update({n: asdict(r) for n, r in restored.mutation.items()})
                self.emit("wave_restored", wave=wave_id, units=names)
                continue
            seed = self._bodies_to_recheck(names, kept, trusted, changed)
            seed.update({n: self.pinned[n] for n in names if n in self.pinned and n not in seed})
            reused = [n for n in names if self.lineage and n in self.lineage.pinned_unit_uids]
            if reused:
                self.emit("wave_pinned", wave=wave_id, units=reused, parent=self.lineage.parent_run_id)
            elif seed:
                self.emit("wave_recheck", wave=wave_id, units=sorted(seed))
            outcome = self._wave(harness, synthesizer, compiler, wave_id, list(names), len(waves), seed)
            self.completed_waves.append(wave_id)
            for name in names:
                self._save_unit(wave_id, name, harness.code.get(name))
                self.suites[name] = self._suite(name)
                self.candidates.pop(name, None)
            self._checkpoint("RUNNING", outcome.wave_root)
            self._progress("WAVE_COMMITTED", outcome, len(waves))
            self.emit("wave_commit", wave=wave_id, units=list(names), wave_root=outcome.wave_root)
        self._dual_audit(harness, synthesizer, compiler, len(waves))
        rewritten = self._sibling_audit(harness, synthesizer, compiler) & self.carried
        if rewritten:  # a sibling disagreed and a carried unit was written again: its old evidence is gone
            self.carried -= rewritten
            self.dual_checked -= rewritten
            self._dual_audit(harness, synthesizer, compiler, len(waves), only=rewritten)
        self._certify(harness, ws, cases)

    def _bodies_to_recheck(self, names: tuple[str, ...] | list[str], kept: dict[str, UnitCode],
                           trusted: set[str], changed: set[str]) -> dict[str, UnitCode]:
        """Bodies this wave already has, to be verified as they stand before any model is asked: committed ones,
        and, once the pack or a contract that refused it has changed, those of the refused wave whose own contract
        has not."""
        seed = {n: kept[n] for n in names if n in kept and (n in trusted or n in changed)}
        waiting = {n: c for n in names if n not in seed and (c := self.candidates.get(n))}
        if any(c["spec"] != self.spec_digests[n] or c["suite"] != self._suite(n) for n, c in waiting.items()):
            seed.update({n: UnitCode(c["body"], tuple(c["imports"])) for n, c in waiting.items()
                         if c["spec"] == self.spec_digests[n]})
        return seed

    def _synthesizer(self, compiler: SoftwareEpochContextCompiler, needed: bool) -> Synthesizer | None:
        if needed and self.provider is None:
            raise PreflightError("this build has model-compiled units but no model provider is configured")
        if not self.provider:
            return None
        synthesizer = Synthesizer(self.provider, compiler)
        synthesizer.notify = lambda label, reason: self.emit("retry", label=label, reason=reason)
        return synthesizer

    def _record_prefix(self, compiler: SoftwareEpochContextCompiler) -> None:
        key = str(compiler.epoch)
        self.result.prefix_digests.setdefault(key, [])
        if compiler.prefix_digest not in self.result.prefix_digests[key]:
            self.result.prefix_digests[key].append(compiler.prefix_digest)
        self.db.execute("INSERT OR REPLACE INTO epoch_state VALUES (?,?,?)",
                        (self.run_id, compiler.epoch, compiler.prefix_digest))

    def _escalate(self, escalation: Escalation, wave_id: int, harness: Harness) -> None:
        """Halt atomically at wave k-1: nothing from wave k is committed."""
        certificate = cert.EscalationWitnessCertificate(
            witness_kind=escalation.witness_kind, run_id=self.run_id,
            blueprint_digest_0x07=self.locked.blueprint_digest,
            ambiguous_contract_or_uid=f"{escalation.unit} ({escalation.uid}): {escalation.ambiguous}",
            origin_wave_id=wave_id, origin_unit_uids=(escalation.uid,),
            competing_behaviors_jcs=canonical_jcs(list(escalation.behaviors)),
            minimal_repro_trace=escalation.trace, preserved_wave_root_0x0e=tree_root(harness.current))
        self.emit("escalation", unit=escalation.unit, ambiguous=escalation.ambiguous,
                  witness_kind=escalation.witness_kind,
                  behaviors=list(escalation.behaviors), wave=wave_id)
        raise _Halt(PolyfaxExitCode.STALLED_OR_ESCALATION_HALT, "AIRGAP_ESCALATION",
                    escalation.ambiguous, certificate, 0x27)

    def _wave(self, harness: Harness, synthesizer: Synthesizer | None, compiler: SoftwareEpochContextCompiler,
              wave_id: int, names: list[str], total_waves: int,
              seed: dict[str, UnitCode] | None = None) -> WaveOutcome:
        ws = harness.ws
        self.mode(Mode.KAHN_WAVE_SYNTH, wave=wave_id, units=names)
        codes: dict[str, UnitCode] = dict(seed or {})
        attempts = {n: 0 for n in names}
        failures: dict[str, str] = {}
        guidance: dict[str, str] = {}
        refuted: dict[str, Failure] = {}
        pivots = wave_repairs = 0
        repeats: dict[str, int] = {}  # consecutive replies that were already refuted
        repeat_notes: dict[str, str] = {}
        sent: dict[str, tuple[str, str, str]] = {}  # the last prompt sent for each unit
        witnesses: dict[str, Witnesses] = {n: {} for n in names}
        consulted: dict[str, int] = {}  # how many refuted bodies the architect had seen when last asked
        reshaped: set[str] = set()  # units already written once more so that the cases can observe their checks

        def body_of(name: str) -> str:
            return codes[name].body if name in codes else ""

        def consult(name: str, pivot: bool = False) -> None:
            consulted[name] = _refuted_bodies(witnesses[name])
            guidance[name] = self._consult(synthesizer, ws.units[name], failures.get(name, ""), body_of(name),
                                           witnesses[name], wave_id, harness, pivot=pivot)

        def last_look(name: str) -> None:
            """Before repair is given up: does what has been refuted by now show a contradiction?"""
            if _refuted_bodies(witnesses[name]) >= 2 and consulted.get(name, 0) < _refuted_bodies(witnesses[name]):
                consult(name)

        def prompt(name: str) -> tuple[str, str, str]:
            return synthesizer.prompt_key(ws.units[name], failure=repeat_notes.get(name, "") + failures.get(name, ""),
                                          previous=body_of(name), guidance=guidance.get(name, ""))
        todo = [n for n in names if ws.units[n].lane == "LLM_BLU_NARROW" and n not in codes]
        while True:
            for name in list(todo):
                self._check_halt()
                unit = ws.units[name]
                attempts[name] += 1
                self._record_prefix(compiler)
                self.emit("unit", unit=name, wave=wave_id, attempt=attempts[name], lane=unit.lane)
                if attempts[name] >= self.config.max_unit_repairs and name in failures and not guidance.get(name):
                    consult(name)
                # At temperature 0 the same prompt buys the same reply, so it is never sent twice running.
                key = prompt(name)
                if key == sent.get(name):
                    if not guidance.get(name):
                        consult(name)
                        key = prompt(name)
                    if key == sent.get(name):
                        last_look(name)
                        self._exhausted(name, "nothing new to say since the last attempt, so the same prompt was "
                                        f"not sent again. {failures.get(name, '')}", refuted.get(name))
                sent[name] = key
                code, reply = synthesizer.compile(
                    unit, failure=repeat_notes.get(name, "") + failures.get(name, ""),
                    guidance=guidance.get(name, ""), previous=body_of(name))
                if reply and "escalation" in reply:
                    spec_text = " ".join([unit.spec, *[a.statement for a in self.design.assumptions]])
                    escalation = parse_escalation(reply, name, unit.uid, spec_text)
                    if escalation:
                        self._escalate(escalation, wave_id, harness)
                    failures[name] = "The specification decides this behaviour. Implement it; do not escalate."
                if code is None:
                    refusal = synthesizer.refusal
                    self._progress("EXTERNAL_CRATE" if refusal else "JSON_PARSE_ERROR", waves=total_waves)
                    if refusal:
                        self.emit("retry", label=name, reason=refusal)
                        failures[name] = refusal
                    else:
                        failures.setdefault(name, "The reply was not one JSON object with a non-empty body_code.")
                else:
                    digest = normalized_ast_hash(unit.language, code.body, code.imports)
                    if self.ledger.blocks(unit.uid, digest, self._dependencies(harness, name)):
                        repeats[name] = repeats.get(name, 0) + 1
                        self.emit("rung0_block", unit=name, repeat=repeats[name])
                        self._progress("RUNG0_DUPLICATE", waves=total_waves)
                        self.stall.assess(Mode.LOCAL_REPAIR.value, self.progress, rung0_blocked=True)
                        seen = list(witnesses[name].values())
                        repeat_notes[name] = _repeat_note(code.body, seen[-1] if seen else None) + "\n"
                        if repeats[name] >= MAX_REPEATS:
                            last_look(name)
                            detail = (f"{repeats[name]} refuted bodies were returned in a row, so repair stopped. "
                                      f"{failures.get(name, '')}")
                            last = refuted.get(name)
                            if last is not None and last.route.cert_tag == 0x22:
                                self._mismatch(name, last.slice)
                            self._exhausted(name, detail, last)
                        if not guidance.get(name):
                            consult(name)
                    else:
                        repeats.pop(name, None)
                        repeat_notes.pop(name, None)
                        codes[name] = code
                        todo.remove(name)
                        continue
                wave_repairs += 1
                if attempts[name] > self.config.max_unit_repairs or wave_repairs > self.config.max_wave_repairs:
                    last_look(name)
                    last = refuted.get(name)
                    if last is not None and last.route.cert_tag == 0x22:
                        self._mismatch(name, last.slice)
                    self._exhausted(name, failures[name], last)
            if todo:
                continue
            outcome = harness.verify_wave(names, codes, self._witness_pool(), fuzz_seeds=self.config.fuzz_seeds)
            self.emit("gates", wave=wave_id, stages_passed=outcome.stages_passed, ok=outcome.ok,
                      detail=failure_line(outcome))
            self.result.mutation.update({
                n: {**asdict(r), **({"separating_inputs": harness.separating[n]} if harness.separating.get(n) else {})}
                for n, r in outcome.mutation.items()})
            if outcome.ok:
                outcome.wave_root = harness.commit(outcome, codes)
                self.evidence.update(outcome.evidence)
                self._archive(harness, names, outcome)
                self.belief.observe(False)
                return outcome
            failure = outcome.failure
            refuted.update({n: failure for n in failure.unit_names})
            for item in outcome.refuted:
                if item["unit"] in witnesses and item["case_id"] and item["unit"] in codes:
                    refuted_hash = normalized_ast_hash(ws.units[item["unit"]].language, codes[item["unit"]].body)
                    witnesses[item["unit"]].setdefault(_witness(refuted_hash, item), item)
            self._pool(outcome.witnesses)
            if failure.route.fault_class == "ORACLE_INADEQUACY":
                self.candidates.update({n: {"spec": self.spec_digests[n], "suite": self._suite(n),
                                            "body": codes[n].body, "imports": list(codes[n].imports)}
                                        for n in names if n in codes})
                if synthesizer is not None and self._reshape(synthesizer, ws, outcome, codes, reshaped, wave_id):
                    continue
            self._route(failure, harness, outcome)
            name = next((n for n in failure.unit_names if n in codes and ws.units[n].lane == "LLM_BLU_NARROW"), None)
            structural_cert = failure.route.cert_tag == 0x22
            if name is None:
                name = next((n for n in names if n in codes), None)
            if name is None:
                raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED",
                            f"{failure.stage}: {failure.slice}", self._bug_certificate(failure, names), 0x21)
            unit = ws.units[name]
            compiler.expand([name])
            mep, fresh = self.ledger.record(
                unit.uid, normalized_ast_hash(unit.language, codes[name].body, codes[name].imports),
                self._dependencies(harness, name),
                f"Do not repeat: {failure.slice[:240]}")
            self._progress(f"REFUTATION_{failure.stage}", outcome, total_waves, mep.mep_id if fresh else None)
            tier = self.stall.assess(Mode.LOCAL_REPAIR.value, self.progress, fingerprint=failure.fingerprint)
            failures[name] = failure.counterexample or failure.slice
            wave_repairs += 1
            structural = failure.route.action == "ARCH_PIVOT"
            exhausted = attempts[name] >= self.config.max_unit_repairs or wave_repairs >= self.config.max_wave_repairs
            if structural or tier >= 1 or exhausted:
                pivots += 1
                if pivots > self.config.max_pivots:
                    last_look(name)
                    if structural_cert:
                        self._mismatch(name, failures[name])
                    self._exhausted(name, failures[name], failure, stalled=tier >= 1 and not exhausted)
                belief = self.belief.observe(True)
                self.mode(Mode.PRIMAL_ARCH_PIVOT, unit=name, pivot=pivots, p_impossible=round(belief, 3),
                          niche=self.archive.select(pivoting=True))
                compiler.new_epoch(self.ledger.directives(unit.uid, self._dependencies(harness, name)))
                self.result.epochs = compiler.epoch
                self.stall.new_epoch()
                consult(name, pivot=True)
                attempts[name] = 0
                wave_repairs = 0
            else:
                self.mode(Mode.LOCAL_REPAIR, unit=name, attempt=attempts[name] + 1)
            todo = [name]

    def _reshape(self, synthesizer: Synthesizer, ws, outcome: WaveOutcome, codes: dict[str, UnitCode],
                 done: set[str], wave_id: int) -> bool:
        """A body can fall short of EffMS only because a check, once removed, makes it crash further down instead of
        answering wrongly: no locked case can turn that into a contract kill. Such a unit is written once more. The
        new body faces the same gates, and what counts as a kill does not change. True when every unit that fell short
        was one of these and has a new body to verify."""
        weak = {name: report for name, report in outcome.mutation.items() if not report.adequate}
        if not weak or any(name in done or not _crash_bound(report) for name, report in weak.items()):
            return False
        rewritten: dict[str, UnitCode] = {}
        for name, report in weak.items():
            self._check_halt()
            done.add(name)
            crashed = [s.removesuffix(mutation_audit.CRASH_ONLY) for s in report.survivors
                       if s.endswith(mutation_audit.CRASH_ONLY)]
            self.emit("retry", label=name, reason=f"EffMS {report.eff_ms:.3f} is below {report.required} only because "
                      f"{len(crashed)} faulty copies crashed instead of answering wrongly; writing the body once more")
            self.emit("unit", unit=name, wave=wave_id, attempt=1, lane=ws.units[name].lane)
            failure = RESHAPE + "\n".join(f"- {s}" for s in crashed[:12])
            code, _ = synthesizer.compile(ws.units[name], failure=failure, previous=codes[name].body)
            if code is None:
                return False
            rewritten[name] = code
        codes.update(rewritten)
        return True

    def _consult(self, synthesizer: Synthesizer, unit, failure: str, previous: str,
                 witnesses: Witnesses, wave_id: int, harness: Harness, *, pivot: bool = False) -> str:
        """Ask the architect. A contradiction halts the build, but only when the host's own record bears it out:
        two different bodies refuted on this unit, and every case named among the refuted ones. Returns the guidance
        otherwise."""
        analysis = synthesizer.analyse(unit, failure, previous, _refutation_list(witnesses), pivot=pivot,
                                       weigh=_refuted_bodies(witnesses) >= 2)
        if not analysis.contradiction:
            return analysis.guidance
        observed = {w["case_id"] for w in witnesses.values()}
        case_ids = _named_cases(analysis.case_ids, observed)
        universal = _universal_case(witnesses)
        if not case_ids and analysis.clause and universal:  # a clause against the one case every body failed
            case_ids = (universal,)
        refused = ""
        if _refuted_bodies(witnesses) < 2:
            refused = f"the locked cases have refuted {_refuted_bodies(witnesses)} body, and two are needed"
        elif not case_ids or not set(case_ids) <= observed:
            refused = "it does not name cases that were observed to fail on this unit"
        elif len(case_ids) < 2 and not analysis.clause:
            refused = "it names one case and no clause of the contract that the case contradicts"
        if refused:
            self.emit("escalation_refused", unit=unit.name, reason=refused)
            if _refuted_bodies(witnesses) < 2:
                return f"{analysis.guidance}\n{SECOND_BODY}".strip()
            return analysis.guidance or (f"The claim of a contradiction was not accepted: {refused}. Implement the "
                                         "contract so that the refuted cases pass.")
        cited = [w for w in witnesses.values() if w["case_id"] in case_ids]
        first = {w["case_id"]: w for w in reversed(cited)}
        parties = [f"case{'s' if len(case_ids) > 1 else ''} {', '.join(case_ids)}"]
        if analysis.clause:
            parties.append(f"the contract clause \"{analysis.clause.rstrip('. ')}\"")
        statement = clip_sentences(f"{' and '.join(parties)} cannot all be satisfied. {analysis.why}", 1600)
        behaviors = tuple(f"case {c}: input {compact(first[c]['input'], 60)} expects "
                          f"{compact(first[c]['expect'], 60)}" for c in case_ids)[:4]
        trace = "; ".join(f"{c} input={compact(first[c]['input'], 90)} observed={compact(first[c]['observed'], 60)}"
                          for c in case_ids)[:600]
        self._escalate(Escalation(unit.name, unit.uid, "CONTRACT_CONFLICT", statement, behaviors, trace),
                       wave_id, harness)
        raise AssertionError("an escalation always halts")

    def _route(self, failure: Failure, harness: Harness, outcome: WaveOutcome) -> None:
        """Faults that must never enter the repair loop."""
        route = failure.route
        if route.fault_class == "SECURITY_OR_TAMPER_HALT":
            violation = "VERBATIM_KERNEL_TAMPER" if "hash" in failure.slice else "AST_PURITY_ESCAPE"
            if "secret_leak" in failure.slice.lower() or "path_leak" in failure.slice.lower():
                violation = "SECRET_LEAK" if "SECRET" in failure.slice else "HOST_OR_UNC_PATH_LEAK"
            certificate = cert.SecurityOrTamperCertificate(
                violation=violation, offending_path=",".join(failure.unit_names),
                evidence_digest=seal_jcs(Tag.CERT_SECURITY_OR_TAMPER, failure.slice))
            raise _Halt(PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT, "FATAL_INTEGRITY_OR_SECURITY_HALT",
                        failure.slice, certificate, 0x25)
        if route.fault_class == "ORACLE_INADEQUACY":
            name = failure.unit_names[0]
            report = outcome.mutation[name]
            certificate = cert.OracleInadequacyCertificate(
                reason="LOW_EFF_MUTATION_SCORE", measured_spr=report.spr, measured_eff_ms=report.eff_ms,
                required_eff_ms=report.required, surviving_mutant_ids=report.survivors)
            raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED", failure.slice,
                        certificate, 0x24)

    def _dependencies(self, harness: Harness, name: str) -> str:
        """What a refutation of this unit depended on: its callees, its specification and its locked cases. Once a
        revision changes any of them, a body refused before is judged again."""
        bodies = [[c, harness.code[c].body if c in harness.code else ""] for c in harness.ws.units[name].callees]
        return seal_jcs(Tag.CERT_CANONICAL_MEP, [bodies, self.spec_digests[name], self._suite(name)])

    def _bug_certificate(self, failure: Failure, names: list[str]) -> cert.LocalUnitImplBugCertificate:
        stage = failure.stage if failure.stage in ("STAGE_1", "STAGE_3", "STAGE_4", "STAGE_5") else "STAGE_5"
        return cert.LocalUnitImplBugCertificate(
            failing_stage=stage, attributed_uids=tuple(self.uids[n] for n in (failure.unit_names or names)),
            diagnostic_fingerprint_0x0d=failure.fingerprint, minimal_counterexample_jcs=failure.counterexample,
            compiler_or_test_slice=failure.slice[:1600])

    def _exhausted(self, name: str, detail: str, failure: Failure | None, *, stalled: bool = False) -> None:
        failure = failure or Failure("STAGE_1", None, (name,), detail)
        exit_code = PolyfaxExitCode.STALLED_OR_ESCALATION_HALT if stalled \
            else PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED
        raise _Halt(exit_code, "STALLED_CIRCUIT_BREAKER" if stalled else "INCONCLUSIVE_UNVERIFIED",
                    f"{name}: repair exhausted: {detail[:600]}", self._bug_certificate(failure, [name]), 0x21)

    def _mismatch(self, name: str, detail: str) -> None:
        unit = next(u for u in self.design.units if u.name == name)
        parity = "schema_violation" in detail
        certificate = cert.BoundaryArchMismatchCertificate(
            contract_id=f"{name}:wire", mismatch_class="WIRE_ROUNDTRIP_DIVERGENCE" if parity
            else "SENTINEL_REACHED_UNDECLARED_EDGE" if "sentinel" in detail else "CROSS_MODULE_CONFLICT",
            producer_uid=self.uids[name],
            consumer_uid=self.uids.get(unit.callees[0], self.uids[name]) if unit.callees else self.uids[name],
            witness_payload_jcs=canonical_jcs(detail[:1200]))
        raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED",
                    f"{name}: boundary mismatch: {detail[:600]}", certificate, 0x22)

    def _archive(self, harness: Harness, names: list[str], outcome: WaveOutcome) -> None:
        ws = harness.ws
        edges = sum(len(u.callees) for u in ws.units.values())
        emitted = sum(u.lane == "DETERMINISTIC_EMITTER" for u in ws.units.values())
        for name in names:
            unit = ws.units[name]
            body = harness.code[name].body if name in harness.code else ""
            branches = body.count("if ") + body.count("match ") + body.count("for ") + body.count("while ")
            bridged = any(ws.units[c].language != unit.language for c in unit.callees)
            descriptor = (min(1.0, edges / max(len(ws.units), 1) / 3), float(bridged), emitted / len(ws.units),
                          min(1.0, branches / 12))
            elite = Elite(f"{unit.uid}:{outcome.wave_root[:8]}", outcome.stages_passed / 6, len(unit.callees),
                          len(body.splitlines()))
            if self.archive.add(descriptor, elite):
                self.db.execute("INSERT OR REPLACE INTO mome_cvt_cells VALUES (?,?,?,?)",
                                (self.run_id, self.archive.niche(descriptor), elite.node_id,
                                 json.dumps(elite.objectives)))

    # ---- dual audit and certification -------------------------------------------------------------------

    def _dual_audit(self, harness: Harness, synthesizer: Synthesizer | None,
                    compiler: SoftwareEpochContextCompiler, total_waves: int, only: set[str] | None = None) -> None:
        self.mode(Mode.DUAL_AUDIT_AND_INFEASIBILITY)
        self.stall.dual_audit_done = True
        if synthesizer is None or not self.config.dual_critic:
            return
        ws = harness.ws
        for name, unit in sorted(ws.units.items()):
            if unit.lane != "LLM_BLU_NARROW" or (only is not None and name not in only):
                continue
            if name in self.carried:
                self.emit("dual_carried", unit=name, reused_from=self.parent.evidence_origin(name))
                continue
            self._check_halt()
            self._record_prefix(compiler)
            spec = harness.specs[name]
            inputs, skipped = None, "no usable critic inputs"
            try:
                inputs = synthesizer.falsify(unit)
            except BudgetExhausted:
                skipped = "budget"
            self.stage(f"Dual audit: probing {name} with very large integers...", stage=f"near_max:{name}")
            found = list(harness.near_max_violations(name))
            if found:
                self.emit("near_max_probe", unit=name, confirmed=len(found))
            if inputs is None or not dual_falsifier.admitted(ws, unit, inputs, spec.preconditions):
                self.emit("dual_skipped", unit=name, reason=skipped)
            else:
                self.critic_inputs += inputs
                confirmed = harness.falsify(name, inputs, "LLM_DUAL_CRITIC")
                self.dual_checked.add(name)
                self.emit("dual", unit=name, proposed=len(inputs), confirmed=len(confirmed))
                found = [*confirmed, *found]
            if found:
                self._pool(tuple(found[:4]))
                self._repair_after_dual(harness, synthesizer, compiler, name, total_waves)

    def _sibling_audit(self, harness: Harness, synthesizer: Synthesizer | None,
                       compiler: SoftwareEpochContextCompiler) -> set[str]:
        """Units that share one contract must answer alike. Which of two is wrong is unknown, so the units outside
        the majority, or else each side in turn, are written again; a disagreement that stays refuses the build."""
        ws = harness.ws
        rewritten: set[str] = set()
        for names in harness.sibling_groups():
            blamed = dict.fromkeys(names, 0)
            for attempt in range(self.config.max_unit_repairs + 1):
                self._check_halt()
                extra = [*self.critic_inputs, *(json.loads(w.input_jcs) for w in self._witness_pool())]
                split = harness.sibling_split(names, self.config.fuzz_seeds, extra)
                self.emit("sibling_parity", units=names, ok=split is None)
                if split is None:
                    break
                value, groups = split
                answers = "; ".join(f"{', '.join(f'{n} ({ws.units[n].language})' for n in members)} answered "
                                    f"{compact(reply, 200)}" for members, reply in groups)
                text = (f"SIBLING_DIVERGENCE: these units share one contract and disagree on input "
                        f"{compact(value, 400)}. {answers}.")
                agreed = groups[0][0] if len(groups[0][0]) > len(groups[1][0]) else []
                suspects = [n for n in names if n not in agreed and ws.units[n].lane == "LLM_BLU_NARROW"]
                if synthesizer is None or not suspects or attempt == self.config.max_unit_repairs:
                    self._mismatch(names[0], text)
                name = min(suspects, key=lambda n: blamed[n])
                blamed[name] += 1
                compiler.expand([name])
                self._record_prefix(compiler)
                self.mode(Mode.LOCAL_REPAIR, unit=name, attempt=attempt + 1)
                code, _ = synthesizer.compile(
                    ws.units[name], previous=harness.code[name].body,
                    failure=f"{text} You are writing {name}. Return the body the contract requires.")
                if code is None:
                    continue
                outcome = harness.verify_wave([name], {name: code}, self._witness_pool(),
                                              fuzz_seeds=self.config.fuzz_seeds)
                self.emit("gates", phase="sibling_parity", unit=name, stages_passed=outcome.stages_passed,
                          ok=outcome.ok, detail=failure_line(outcome))
                if outcome.ok:
                    harness.commit(outcome, {name: code})
                    self.evidence.update(outcome.evidence)
                    rows = self.db.query("SELECT wave_id FROM wave_states WHERE run_id=? AND uid=?",
                                         (self.run_id, ws.units[name].uid))
                    self._save_unit(rows[0]["wave_id"] if rows else 0, name, code)
                    rewritten.add(name)
        return rewritten

    @staticmethod
    def _classify_repair_failure(failure: Failure, *, has_declared_errors: bool) -> str:
        text = f"{failure.counterexample or ''} {failure.slice}".lower()
        if failure.stage == "STAGE_1":
            return "purity_error"
        if failure.stage == "STAGE_3":
            return "compile_error"
        if "schema_violation" in text or "violates=schema_violation" in text:
            return "contract_wire_conflict" if not has_declared_errors else "schema_violation"
        if "violates=postcondition" in text or "postcondition" in text:
            return "postcondition_violation"
        if failure.stage == "STAGE_4":
            return "oracle_mismatch"
        return "stage5_failure"

    def _repair_after_dual(self, harness: Harness, synthesizer: Synthesizer,
                           compiler: SoftwareEpochContextCompiler, name: str, total_waves: int) -> None:
        unit = harness.ws.units[name]
        compiler.expand([name])
        witness = next(w for w in self._witness_pool() if w.unit_uid == unit.uid)
        initial_failure = refutation(witness, harness.specs[name].postconditions, unit=unit)
        failure = initial_failure
        previous = harness.code[name]
        wave_rows = self.db.query("SELECT wave_id FROM wave_states WHERE run_id=? AND uid=?",
                                  (self.run_id, unit.uid))
        wave_id = wave_rows[0]["wave_id"] if wave_rows else 0
        spec_text = " ".join([unit.spec, *[a.statement for a in self.design.assumptions]])
        attempt_history: list[dict[str, Any]] = []
        last_failure: Failure | None = None
        refused = {normalized_ast_hash(unit.language, previous.body, previous.imports)}
        repeats, repeat_note = 0, ""
        sent: tuple[str, str, str] | None = None
        witnesses: Witnesses = {}

        for attempt in range(1, self.config.max_unit_repairs + 1):
            self.mode(Mode.LOCAL_REPAIR, unit=name, attempt=attempt)
            request = {"failure": repeat_note + failure, "previous": previous.body}
            # The architect is asked on the last attempt, after a repeat, and whenever nothing else has changed.
            escalated = attempt == self.config.max_unit_repairs or bool(repeats) \
                or synthesizer.prompt_key(unit, **request) == sent
            guidance = ""
            if escalated:
                history_note = "; ".join(
                    f"attempt {h['attempt']} ({h['role']}): {h['category']} [{h['stage']}]: {h['detail'][:160]}"
                    for h in attempt_history)
                analyse_failure = f"{failure}\nPRIOR ATTEMPTS: {history_note}" if history_note else failure
                guidance = self._consult(synthesizer, unit, analyse_failure, previous.body, witnesses, wave_id,
                                         harness)
            role = "role2_translator" if guidance else "role3_compiler"
            key = synthesizer.prompt_key(unit, **request, guidance=guidance)
            if key == sent:
                break
            sent = key
            code, reply = synthesizer.compile(unit, failure=repeat_note + failure, previous=previous.body,
                                              guidance=guidance)

            # Never silently discard an escalated role2_translator reply that returned no body_code.
            if code is None and reply and "escalation" in reply:
                escalation = parse_escalation(reply, name, unit.uid, spec_text)
                if escalation:
                    self._escalate(escalation, wave_id, harness)
            if code is None and escalated:
                retry_note = (f"{failure}\nYour previous reply did not include a non-empty body_code "
                              "(do not escalate unless the specification says undecided). "
                              "Reply with one JSON object containing body_code.")
                code, reply = synthesizer.compile(unit, failure=retry_note, previous=previous.body, guidance=guidance)
                if code is None and reply and "escalation" in reply:
                    escalation = parse_escalation(reply, name, unit.uid, spec_text)
                    if escalation:
                        self._escalate(escalation, wave_id, harness)

            if code is None:
                reason = ("returned rejected escalation instead of body_code"
                          if reply and "escalation" in reply else "reply lacked a usable body_code")
                entry = {"attempt": attempt, "role": role, "stage": "NO_CODE", "category": "no_body_code",
                         "detail": reason}
                attempt_history.append(entry)
                self.emit("repair_attempt", unit=name, phase="dual_audit", ok=False, **entry)
                failure = f"{initial_failure}\nPrevious repair attempt failed: {reason}."
                continue

            digest = normalized_ast_hash(unit.language, code.body, code.imports)
            if digest in refused:
                repeats += 1
                self.emit("rung0_block", unit=name, repeat=repeats)
                attempt_history.append({"attempt": attempt, "role": role, "stage": "RUNG0",
                                        "category": "repeated_body", "detail": "the body was already refuted"})
                if repeats >= MAX_REPEATS:
                    break
                repeat_note = _repeat_note(code.body, None) + "\n"
                continue
            refused.add(digest)
            repeats, repeat_note = 0, ""

            outcome = harness.verify_wave([name], {name: code}, self._witness_pool(),
                                          fuzz_seeds=self.config.fuzz_seeds)
            self.emit("gates", wave=wave_id, phase="dual_audit", unit=name, attempt=attempt,
                      stages_passed=outcome.stages_passed, ok=outcome.ok, detail=failure_line(outcome))
            if outcome.ok:
                self.emit("repair_attempt", unit=name, phase="dual_audit", attempt=attempt, role=role,
                          stage="OK", category="ok", ok=True, detail="verified")
                harness.commit(outcome, {name: code})
                self.evidence.update(outcome.evidence)
                self._save_unit(wave_id, name, code)
                return

            last_failure = outcome.failure
            category = self._classify_repair_failure(outcome.failure, has_declared_errors=bool(unit.errors))
            snippet = failure_line(outcome)
            for item in outcome.refuted:
                if item["case_id"]:
                    witnesses.setdefault(_witness(normalized_ast_hash(unit.language, code.body), item), item)
            previous = code
            entry = {"attempt": attempt, "role": role, "stage": outcome.failure.stage, "category": category,
                     "detail": snippet}
            attempt_history.append(entry)
            self.emit("repair_attempt", unit=name, phase="dual_audit", ok=False, **entry)
            self._route(outcome.failure, harness, outcome)
            failure = outcome.failure.counterexample or outcome.failure.slice

        summary = "; ".join(
            f"attempt {h['attempt']} ({h['role']}): {h['category']} [{h['stage']}]" for h in attempt_history)
        short_failure = failure.split(" WIRE INVARIANT:")[0][:260]
        detail = f"{short_failure} | Repair attempts: {summary}" if summary else short_failure
        wire_conflict = (
            witness.violated_id == "SCHEMA_VIOLATION"
            and (last_failure is None
                 or "schema_violation" in (last_failure.counterexample or last_failure.slice).lower()
                 or any(h["category"] in ("schema_violation", "contract_wire_conflict") for h in attempt_history))
        )
        if wire_conflict:
            conflict_note = (
                " (contract-vs-wire conflict: unit declares no error codes to reject out-of-range inputs)"
                if not unit.errors else " (repeated wire SCHEMA_VIOLATION across repair attempts)"
            )
            self._mismatch(name, f"schema_violation: {name}{conflict_note}: {detail}")
        failing_stage = last_failure.stage if last_failure is not None else "STAGE_5"
        raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED",
                    f"{name}: a confirmed counterexample could not be repaired: {detail[:500]}",
                    self._bug_certificate(Failure(failing_stage, None, (name,), detail, failure), [name]), 0x21)

    def _certify(self, harness: Harness, ws, cases: list[dict[str, Any]]) -> None:
        self.stage(f"Certifying: running all {len(cases)} locked cases on the final tree...", stage="certify")
        replies = harness.runner.run_cases(ws, harness.current, cases)
        passed = sum(case_passes(r, c["expect"]) for r, c in zip(replies, cases, strict=True))
        hidden = list(self.config.hidden_cases)
        hidden_replies = harness.runner.run_cases(ws, harness.current, hidden) if hidden else []
        hidden_passed = sum(case_passes(r, c["expect"]) for r, c in zip(hidden_replies, hidden, strict=True))
        leak_scanner.require_clean(scan_workspace(harness.current))
        final = harness.runner.build(ws, harness.current)
        everything = replies + hidden_replies
        parity = 0.0 if any("schema_violation" in r for r in everything) else 1.0
        edges = [callee for unit in ws.units.values() for callee in unit.callees]
        recall = sum(callee in harness.committed for callee in edges) / len(edges) if edges else 1.0
        repeated = any(
            self.ledger.blocks(unit.uid, normalized_ast_hash(unit.language, harness.code[name].body,
                                                             harness.code[name].imports),
                               self._dependencies(harness, name))
            for name, unit in ws.units.items() if name in harness.code)
        surviving = sum(
            len(harness.falsify(
                name, [json.loads(w.input_jcs) for w in self._witness_pool() if w.unit_uid == unit.uid]))
            for name, unit in ws.units.items())
        units = []
        for name, unit in ws.units.items():
            evidence = self.evidence[name]
            proof, nonvacuous = None, evidence.nonvacuous
            try:  # Stage 3 refuses such a design; a certificate must not depend on that alone.
                formal.require_satisfiable_preconditions(ws, unit, harness.specs[name].preconditions)
                proof = formal.prove_kernel(ws, unit, harness.specs[name].preconditions,
                                            harness.specs[name].postconditions)
            except formal.PreconditionUnsat as exc:
                nonvacuous = False
                self.emit("gate", gate="nonvac", passed=False, unit=name, reason=str(exc))
            body = harness.code[name].body if name in harness.code else ""
            units.append(gates.UnitEvidence(**{
                **asdict(evidence), "nonvacuous": nonvacuous,
                "formal_proof_digest": proof["proof_digest"] if proof else None,
                "sentinel_present": "polyfax_sentinel" in body,
                "dual_survived": unit.lane != "LLM_BLU_NARROW" or name in self.dual_checked,
                "artifact_digest": self._artifact(harness.current,
                                                  unit_source(ws, unit, harness.code.get(name))[0])}))
        self.result.hidden_total, self.result.hidden_passed = len(hidden), hidden_passed
        self.result.committed_wave_integration_errors = len(cases) - passed
        clone_tree(harness.current, self.run_dir / "workspace")
        self._write(UNIT_BODIES, {"schema_version": BODIES_SCHEMA, "units": {
            name: {"body": code.body, "imports": list(code.imports)}
            for name, code in harness.code.items() if name in ws.units}})
        self._seal_certificate(tuple(units), declared=len(cases), executed=len(replies),
                               extension=self._extension_record(harness, ws),
                               fidelity=passed / len(cases) if cases else 1.0, hidden_total=len(hidden),
                               hidden_passed=hidden_passed, wave_root=tree_root(harness.current),
                               measured={"build_passed": final.ok, "interface_parity": parity,
                                         "boundary_recall": recall, "mep_collision": repeated,
                                         "dual_counterexamples": surviving})

    def _extension_record(self, harness: Harness, ws) -> cert.ExtensionRecord | None:
        """Which of the pinned units still are what the parent certified, read back from the sealed tree."""
        if not self.lineage:
            return None
        reused, rebuilt = [], []
        for name, digest in sorted(self.lineage.pinned_unit_uids.items()):
            path = self.run_dir / "workspace" / unit_source(ws, ws.units[name], harness.code.get(name))[0]
            if path.is_file() and seal_file(Tag.POLYFAX_VERBATIM_OR_EMITTED_KERNEL, path) == digest:
                origin = self.parent.evidence_origin(name) if name in self.carried else self.run_id
                reused.append(cert.ReusedUnit(name=name, source_digest_0x03=digest, evidence_run_id=origin))
            else:
                rebuilt.append(name)
        return cert.ExtensionRecord(lineage=self.lineage, reused_units=tuple(reused),
                                    rebuilt_pinned_units=tuple(rebuilt))

    @staticmethod
    def _artifact(tree: Path, relative: str) -> str | None:
        path = tree / relative
        return seal_file(Tag.POLYFAX_RAW_FILE_BYTES, path) if path.is_file() else None

    def _seal_certificate(self, units: tuple[gates.UnitEvidence, ...], *, declared: int, executed: int,
                          fidelity: float, hidden_total: int, hidden_passed: int, wave_root: str,
                          untouched: float = 1.0, measured: dict[str, Any] | None = None,
                          extension: cert.ExtensionRecord | None = None) -> None:
        toolchain = self.result.toolchain
        evidence = gates.SystemEvidence(
            units=units,
            blueprint_digest_matches=seal_jcs(Tag.POLYFAX_INIT_LOCK_BLUEPRINT,
                                              self.locked.blueprint.model_dump(mode="json"))
            == self.locked.blueprint_digest,
            oracle_digest_matches=seal_jcs(Tag.POLYFAX_LOCKED_ORACLE_PACK,
                                           self.locked.oracle_pack.model_dump(mode="json"))
            == self.locked.oracle_digest,
            frozen_core_matches=frozen.verify_lock() == self.frozen_root,
            declared_cases=declared, executed_cases=executed, untouched_byte_identity=untouched,
            oracle_fidelity=fidelity, hidden_total=hidden_total, hidden_passed=hidden_passed, **(measured or {}))
        results = gates.evaluate(evidence)
        verdict, exit_code = gates.verdict(results)
        tier = gates.system_tier(evidence)
        scores = [u.eff_ms for u in units if u.eff_ms is not None]
        rates = [u.spr for u in units if u.spr is not None]
        certificate = cert.BuildCertificate(
            run_id=self.run_id, verdict=verdict, tcb_tier=tier, blueprint_digest_0x07=self.locked.blueprint_digest,
            oracle_digest_0x0b=self.locked.oracle_digest, frozen_core_root_0x19=self.frozen_root,
            toolchain_digest_0x18=toolchain["digest_0x18"],
            audit_receipt_digest_0x14=seal_jcs(
                Tag.POLYFAX_AUTO_SPEC_AUDIT_RECEIPT,
                json.loads((self.run_dir / "audit_receipt.json").read_text())),
            final_wave_root_0x0e=wave_root, sandbox_backend=toolchain["sandbox_backend"],
            network_isolation=toolchain["network_isolation"], kani_available=toolchain["kani_available"],
            mutation_backend=mutation_audit.BACKEND, eff_mutation_score=min(scores) if scores else None,
            spr=min(rates) if rates else None,
            dual_witness_digests_0x13=tuple(seal_jcs(Tag.POLYFAX_DUAL_FALSIFIER_WITNESS,
                                                     w.model_dump(mode="json")) for w in self._witness_pool()),
            gate_results_jcs=canonical_jcs(results),
            assumptions_ledger_digest_0x06=self.locked.blueprint.assumptions_ledger_blake3, extension=extension)
        self.result.gates, self.result.tcb_tier = results, tier
        self.result.units = [{**asdict(u), "tier": gates.unit_tier(u),
                              "name": next((n for n, i in self.uids.items() if i == u.uid), u.uid)}
                             for u in units]
        if extension:
            origins = {r.name: r.evidence_run_id for r in extension.reused_units}
            for entry in self.result.units:
                name = entry["name"]
                entry["source"] = "reused" if name in origins else "built"
                if origins.get(name, self.run_id) != self.run_id:
                    entry["reused_from"] = origins[name]
        failed = [g for g, ok in results.items() if not ok]
        self._finish(exit_code, verdict, f"failed gates: {', '.join(failed)}" if failed else "", certificate, 0x0C)

    # ---- brownfield -------------------------------------------------------------------------------------

    def _brownfield(self, runner: Runner, scratch: Path) -> None:
        if self.repo is None:
            raise PreflightError("a brownfield build needs the repository path")
        harness = BrownfieldHarness(self.repo, self.design, runner, scratch / "brownfield")
        harness.prepare()
        if not harness.legacy.ok:
            failing = ", ".join(sorted(harness.legacy.failed)[:5]) or "the test run did not complete"
            raise PreflightError("BASELINE_TESTS_FAILING: the repository's own tests fail before any change, so "
                                 f"nothing was sent to a model. Failing: {failing}\n{harness.legacy.log[-900:]}")
        base_snapshot = seal_jcs(Tag.POLYFAX_WAVE_SNAPSHOT_ROOT, harness.baseline_digests)
        upstream = "unavailable"
        if CbirBridge.available():
            bridge = CbirBridge(runner.sandbox)
            _, base = bridge.baseline(harness.baseline_dir)
            upstream = base.name
        self.emit("baseline", digest=base_snapshot, legacy_tests=len(harness.legacy.passed),
                  context_builder=upstream)
        if harness.acceptance_is_vacuous():
            raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED",
                        "the acceptance tests already pass before any change",
                        cert.OracleInadequacyCertificate(
                            reason="TAUTOLOGICAL_POSTCONDITION", measured_spr=1.0, measured_eff_ms=0.0,
                            required_eff_ms=0.0, surviving_mutant_ids=("unchanged-baseline",)), 0x24)
        grouped = harness.units_by_path()
        self.result.waves_total = 1
        compiler = SoftwareEpochContextCompiler(self.design, self.uids)
        synthesizer = self._synthesizer(compiler, True)
        pristine = {p: (harness.current / p).read_bytes() if (harness.current / p).is_file() else None
                    for p in grouped}
        replies: dict[str, dict] = {}
        failure = ""
        guidance = ""
        sent: tuple[str, str] | None = None
        self.emit("plan", waves=[[u.name for u in self.design.units]],
                  units={u.name: {"lane": "LLM_BLU_NARROW", "language": u.language} for u in self.design.units})
        for attempt in range(1, self.config.max_unit_repairs + 2):
            self._check_halt()
            self.mode(Mode.KAHN_WAVE_SYNTH if attempt == 1 else Mode.LOCAL_REPAIR, attempt=attempt)
            if attempt > 1 and (failure, guidance) == sent:
                if not guidance:  # ask the architect for something new to say before giving up
                    first = next(iter(grouped.values()))[0]
                    guidance = synthesizer.analyse(
                        _PathUnit(self.uids[first.name], first.name, first.language), failure[-900:], "").guidance
                if (failure, guidance) == sent:
                    raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED",
                                "the repair prompt would repeat the last one, so it was not sent again: "
                                f"{failure[-500:]}",
                                self._bug_certificate(Failure("STAGE_4", None, tuple(self.uids), failure[-1500:]),
                                                      list(self.uids)), 0x21)
            sent = (failure, guidance)
            for path, units in grouped.items():
                if path in replies and failure and not any(u.name in failure or path in failure for u in units):
                    continue
                self._record_prefix(compiler)
                source = pristine[path].decode() if pristine[path] is not None else ""
                reply = synthesizer.patch(self.uids[units[0].name], path, [u.name for u in units], source,
                                          failure=failure, guidance=guidance)
                if reply and "escalation" in reply:
                    spec_text = " ".join(u.spec for u in units)
                    escalation = parse_escalation(reply, units[0].name, self.uids[units[0].name], spec_text)
                    if escalation:
                        self._escalate_brownfield(escalation, harness)
                replies[path] = reply or {}
            for path, content in pristine.items():
                target = harness.current / path
                if content is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(content)
            items = {str(i.get("symbol")): str(i.get("code", "")) for r in replies.values()
                     for i in r.get("items", []) if isinstance(i, dict)}
            imports = {p: tuple(str(i) for i in r.get("imports", []) or []) for p, r in replies.items()}
            problems = harness.apply(harness.current, items, imports)
            if not problems:
                outcome = harness.run_tests(harness.current)
                lost = harness.legacy.passed - outcome.passed
                if outcome.ok and not lost:
                    break
                failure = (f"legacy tests now failing: {sorted(lost)}\n" if lost else "") + outcome.log[-1500:]
            else:
                failure = "; ".join(problems)
                if any("escape:" in p for p in problems):
                    raise SecurityError("AST_PURITY_ESCAPE: " + failure)
            self.emit("gates", wave=0, ok=False, detail=failure[-300:])
            if attempt > self.config.max_unit_repairs:
                raise _Halt(PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, "INCONCLUSIVE_UNVERIFIED",
                            f"repair exhausted: {failure[-600:]}",
                            self._bug_certificate(Failure("STAGE_4", None, tuple(self.uids), failure[-1500:]),
                                                  list(self.uids)), 0x21)
            if attempt == self.config.max_unit_repairs:
                first = next(iter(grouped.values()))[0]
                guidance = synthesizer.analyse(
                    _PathUnit(self.uids[first.name], first.name, first.language), failure[-900:], "").guidance
        identity = harness.untouched_identity()
        leak_scanner.require_clean([f for p in harness.target_files() if (harness.current / p).is_file()
                                    for f in leak_scanner.scan_text((harness.current / p).read_text(), p)
                                    if p not in {t.path for t in self.design.test_files}])
        self.completed_waves = [0]
        for unit in self.design.units:
            patched = next((str(i.get("code", "")) for i in replies.get(unit.path, {}).get("items", [])
                            if i.get("symbol") == unit.name), "")
            self._save_unit(0, unit.name, UnitCode(patched))
        for unit in self.design.units:
            report = harness.mutation(unit)
            self.result.mutation[unit.name] = {**asdict(report), "advisory": True}
        final = harness.run_tests(harness.current)
        self.result.untouched_byte_identity = identity
        now = tree_digests(harness.current)
        self.result.changed_files = sorted(p for p in set(now) | set(harness.baseline_digests)
                                           if now.get(p) != harness.baseline_digests.get(p))
        self.result.committed_wave_integration_errors = len(final.failed)
        for generated in ("Cargo.lock",):
            if generated not in harness.baseline_digests:
                (harness.current / generated).unlink(missing_ok=True)
                if generated in self.result.changed_files:
                    self.result.changed_files.remove(generated)
        for name, source in (("workspace", harness.current), ("baseline", harness.baseline_dir)):
            clone_tree(source, self.run_dir / name)
        declared = len(harness.legacy.passed | final.passed)
        units = tuple(gates.UnitEvidence(uid=self.uids[u.name], lane="LLM_BLU_NARROW", exercised=True,
                                         artifact_digest=self._artifact(harness.current, u.path))
                      for u in self.design.units)
        self._seal_certificate(units, declared=declared, executed=len(final.passed),
                               fidelity=1.0 if final.ok else 0.0, hidden_total=0, hidden_passed=0,
                               wave_root=tree_root(harness.current), untouched=identity,
                               measured={"build_passed": final.ok})

    def _escalate_brownfield(self, escalation: Escalation, harness: BrownfieldHarness) -> None:
        certificate = cert.EscalationWitnessCertificate(
            witness_kind=escalation.witness_kind, run_id=self.run_id,
            blueprint_digest_0x07=self.locked.blueprint_digest,
            ambiguous_contract_or_uid=f"{escalation.unit}: {escalation.ambiguous}", origin_wave_id=0,
            origin_unit_uids=(escalation.uid,), competing_behaviors_jcs=canonical_jcs(list(escalation.behaviors)),
            minimal_repro_trace=escalation.trace, preserved_wave_root_0x0e=tree_root(harness.baseline_dir))
        raise _Halt(PolyfaxExitCode.STALLED_OR_ESCALATION_HALT, "AIRGAP_ESCALATION", escalation.ambiguous,
                    certificate, 0x27)


class _PathUnit:
    def __init__(self, uid: str, name: str, language: str):
        self.uid, self.name, self.language = uid, name, language
