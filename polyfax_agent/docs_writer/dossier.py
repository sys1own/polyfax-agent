"""Two-Document Trust Wall.

Sealed: BUILD_DOSSIER.md (0x16), the locked contracts, the certificate and the verified code, all listed in
run_manifest.json (0x15). Unsealed and freely editable: ARCHITECTURE_SPEC.md and PROGRESS_LOG.md.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from polyfax_agent.control.inner_wave_loop import clip_sentences
from polyfax_agent.control.run_model import RunResult
from polyfax_agent.docs_writer.audit import BILLING_SLICE
from polyfax_agent.emitters import ffi
from polyfax_agent.governance.budget import ledger_rows, verify_chain
from polyfax_agent.governance.lineage import UNIT_BODIES
from polyfax_agent.storage.manifest import verify_manifest, write_manifest
from polyfax_agent.storage.sealing import Tag, canonical_jcs_text, seal_file
from polyfax_agent.storage.state_db import StateDB

DOSSIER = "BUILD_DOSSIER.md"
SUMMARY = "run_summary.json"
SPEC = "ARCHITECTURE_SPEC.md"
LOG = "PROGRESS_LOG.md"
CHANGES = "changes.diff"  # an extension build only: parent workspace to this one
CONTRACT_FILES = ("design.json", "blueprint.json", "oracle_pack.json", "assumptions.json", "audit_receipt.json",
                  "certificate.json", UNIT_BODIES)

_TIER_TEXT = {
    "TIER_1_FORMAL_CHECKED": "every certified unit carries a Z3 proof with non-vacuity checks",
    "TIER_2_EMPIRICAL_HARDENED": "locked oracles, mutation adequacy and host falsification passed; this is "
                                 "testing evidence, not proof over all inputs",
    "TIER_3_INTEGRATION_BASIC": "integration gates passed only",
}


def _table(header: list[str], rows: list[list[Any]]) -> list[str]:
    if not rows:
        return ["(none)"]
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return out + ["| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in row) + " |"
                  for row in rows]


def _counterexample_rows(run_dir: Path, witnesses: list[dict[str, Any]]) -> list[list[Any]]:
    """One row for each unit, source and broken obligation, however many inputs broke it: how many different ones,
    and the shortest of them."""
    grouped: dict[tuple[str, str, str], set[str]] = {}
    for witness in witnesses:
        unit = str(witness.get("unit") or witness["unit_uid"])
        grouped.setdefault((unit, witness["source"], witness["violated_id"]), set()).add(witness.get("input_jcs", ""))
    path = run_dir / "design.json"
    design = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    posts = {u["name"]: u.get("postconditions", []) for u in design.get("units", [])}
    rows = []
    for (unit, source, violated), inputs in sorted(grouped.items()):
        kind, _, index = violated.partition(":")
        if kind == "POSTCONDITION" and index.isdigit() and int(index) < len(posts.get(unit, [])):
            violated = f"{violated} ({_short(posts[unit][int(index)], 120)})"
        rows.append([unit, source, violated, len(inputs), _short(min(inputs, key=lambda t: (len(t), t)), 160)])
    return rows


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def render_dossier(run_dir: Path, result: RunResult, db: StateDB, session_id: str | None = None) -> str:
    blueprint = json.loads((run_dir / "blueprint.json").read_text(encoding="utf-8"))
    certified = int(result.exit_code) == 0
    badge = result.tcb_tier if certified else "NOT CERTIFIED"
    lines = [
        "# Polyfax Build Dossier", "",
        f"- Run: `{result.run_id}`",
        f"- Verdict: **{result.verdict}** (exit {int(result.exit_code)})",
        f"- TCB tier: **{badge}**" + (f": {_TIER_TEXT[result.tcb_tier]}" if certified else ""),
    ]
    if result.message:
        lines.append(f"- Detail: {clip_sentences(result.message, 2000)}")
    certificate = result.certificates[0] if result.certificate_tag == 0x0C else {}
    if blueprint.get("extension"):
        lines += _lineage_section(blueprint["extension"], certificate.get("extension"), result.run_id)
    lines += ["", "## Locked digests", ""]
    digests = [["Blueprint INIT_LOCK (0x07)",
                seal_file(Tag.POLYFAX_INIT_LOCK_BLUEPRINT, run_dir / "blueprint.json")],
               ["Locked oracle pack (0x0B)", blueprint["locked_oracle_blake3"]],
               ["Design IR (0x10)", blueprint["cbir_v2_ir_blake3"]]]
    digests += [[label, certificate[key]] for label, key in (
        ("Frozen verification core (0x19)", "frozen_core_root_0x19"),
        ("Toolchain inventory (0x18)", "toolchain_digest_0x18"),
        ("Spec audit receipt (0x14)", "audit_receipt_digest_0x14"),
        ("Final wave root (0x0E)", "final_wave_root_0x0e")) if key in certificate]
    lines += _table(["Commitment", "BLAKE3"], digests)
    if result.gates:
        lines += ["", "## Gates", ""]
        lines += _table(["Gate", "Result"], [[g, "pass" if ok else "FAIL"] for g, ok in result.gates.items()])
    if result.units:
        lines += ["", "## Units", ""]
        lines += _table(["Unit", "Lane", "Tier", "EffMS"],
                        [[u["name"], u["lane"], u["tier"],
                          "n/a" if u["eff_ms"] is None else f"{u['eff_ms']:.3f}"] for u in result.units])
    if result.mutation:
        lines += ["", "## Mutation evidence", ""]
        lines += _table(
            ["Unit", "Backend", "Mutants", "Contract kills", "Crash-only", "Unviable", "Likely equivalent", "EffMS",
             "Gating"],
            [[n, m["backend"], m["total"], m["contract_kills"], m["crash_only_kills"], m["unviable"],
              m.get("likely_equivalent", 0), "unmeasured" if m["eff_ms"] is None else f"{m['eff_ms']:.3f}",
              "advisory" if m.get("advisory") else ("no evidence" if m["eff_ms"] is None else "yes")]
             for n, m in sorted(result.mutation.items())])
    lines += ["", "## Dual falsification", "",
              f"Confirmed counterexamples recorded during the run: {len(result.witnesses)}. Each was replayed by "
              "the host before it was accepted."]
    lines += _table(["Unit", "Source", "Violated", "Inputs", "Shortest input"],
                    _counterexample_rows(run_dir, result.witnesses)) if result.witnesses else []
    repairs = [e for e in result.events if e.get("type") == "repair_attempt"]
    if repairs:
        lines += ["", "## Stage-5 repair attempts", ""]
        lines += _table(
            ["Unit", "Attempt", "Role", "Stage", "Outcome", "Detail"],
            [[e.get("unit", ""), e.get("attempt", ""), e.get("role", ""), e.get("stage", ""),
              e.get("category", ""), str(e.get("detail", ""))[:180]] for e in repairs])
    if result.certificate_tag and result.certificate_tag != 0x0C:
        lines += ["", f"## Certificate (tag 0x{result.certificate_tag:02x})", "", "```json",
                  json.dumps(result.certificates, indent=2)[:6000], "```"]
    lines += ["", "## Execution", ""]
    toolchain = result.toolchain
    lines += [f"- Sandbox backend: `{toolchain.get('sandbox_backend', 'n/a')}`, network isolation: "
              f"`{toolchain.get('network_isolation', 'n/a')}`",
              f"- Kani available: {str(toolchain.get('kani_available', False)).lower()}",
              f"- Waves committed: {result.waves_committed} of {result.waves_total}; committed-wave integration "
              f"errors: {result.committed_wave_integration_errors}",
              f"- Hidden host checks: {result.hidden_passed} of {result.hidden_total}"]
    if result.untouched_byte_identity is not None:
        lines.append(f"- Untouched byte identity: {result.untouched_byte_identity:.3f}; changed files: "
                     + (", ".join(f"`{p}`" for p in result.changed_files) or "none"))
    verify_chain(db)
    rows = ledger_rows(db, result.run_id) + (ledger_rows(db, session_id) if session_id else [])
    rows.sort(key=lambda r: r["seq"])  # the order the calls were made in: the planner's came before the builder's
    lines += ["", "## Reconciled cost ledger (builder calls and the planner calls of this request)", ""]
    lines += _table(["Seq", "Role", "Model", "Prompt", "Cached", "Completion", "USD"],
                    [[r["seq"], r["role"], r["model"], r["prompt_tokens"], r["cached_tokens"],
                      r["completion_tokens"], f"{r['usd']:.6f}"] for r in rows])
    lines += ["", f"Settled total: {sum(r['usd'] for r in rows):.6f} USD (priced at peak rates).",
              "", "## Residual uncertainty", "",
              "- Testing evidence covers the locked cases and generated probes, not every input or interleaving.",
              "- Timing and side channels, hardware faults, toolchain defects and differences between this "
              "sandbox and production are outside the certificate.",
              "- The sandbox is only as strong as the backend named above."]
    return "\n".join(lines) + "\n"


def _lineage_section(lineage: dict[str, Any], record: dict[str, Any] | None, run_id: str) -> list[str]:
    """What this build took from its parent and what it wrote itself. The record is only there once certified."""
    lines = ["", "## Extension lineage", "",
             f"- Revision v{lineage['revision_number']}, extending run `{lineage['parent_run_id']}`",
             f"- Parent certificate (0x0C): `{lineage['parent_certificate_digest_0x0c']}`",
             f"- Parent wave root (0x0E): `{lineage['parent_wave_root_0x0e']}`",
             f"- Parent manifest (0x15): `{lineage['parent_manifest_digest_0x15']}`", ""]
    reused = {r["name"]: r for r in (record or {}).get("reused_units", ())}
    rebuilt = set((record or {}).get("rebuilt_pinned_units", ()))
    rows = []
    for name, digest in lineage["pinned_unit_uids"].items():
        change = "re-verified against what changed" if name in lineage["recheck_units"] else "unchanged"
        if name in reused:
            origin = reused[name]["evidence_run_id"]
            source = "parent source, byte for byte"
            evidence = "this run" if origin == run_id else f"reused_from: {origin}"
        else:
            source = "written again to pass" if name in rebuilt else "pinned"
            evidence = "this run" if name in rebuilt else "not certified"
        rows.append([name, change, source, digest[:16], evidence])
    rows += [[m["name"], "modified: " + ", ".join(m["change_reasons"]), "written again", "", "this run"]
             for m in lineage["modified_units"]]
    rows += [[name, "added", "written", "", "this run"] for name in lineage["added_units"]]
    rows += [[name, "removed", "not in this build", "", ""] for name in lineage["removed_units"]]
    return lines + _table(["Unit", "Change", "Source", "Parent digest (0x03)", "Dual Critic evidence"], rows)


def render_changes(parent_workspace_files: dict[str, bytes], workspace_files: dict[str, bytes]) -> str:
    """A unified diff from the parent's tree to this one, in name order; binary files are left out."""
    chunks: list[str] = []
    for name in sorted(set(parent_workspace_files) | set(workspace_files)):
        before, after = parent_workspace_files.get(name), workspace_files.get(name)
        if before == after or b"\x00" in (before or b"")[:4096] + (after or b"")[:4096]:
            continue
        old, new = ((data or b"").decode("utf-8", "replace").splitlines(keepends=True) for data in (before, after))
        lines = list(difflib.unified_diff(old, new, "/dev/null" if before is None else f"a/{name}",
                                          "/dev/null" if after is None else f"b/{name}"))
        chunks.append(f"diff --git a/{name} b/{name}\n")
        chunks += [line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines]
    return "".join(chunks)


def _sealed_workspace(run_dir: Path, names: list[str]) -> dict[str, bytes]:
    return {name.removeprefix("workspace/"): (run_dir / name).read_bytes()
            for name in names if name.startswith("workspace/")}


def render_architecture(run_dir: Path, result: RunResult) -> str:
    design = json.loads((run_dir / "design.json").read_text(encoding="utf-8"))
    lines = [f"# {design['title']}", "",
             "This file is a working description. It is not sealed and may be edited freely.", "",
             design.get("summary", ""), "", "## Units", ""]
    lines += _table(["Unit", "Language", "Signature", "Calls"],
                    [[u["name"], u["language"], f"`{u['signature']}`", ", ".join(u["callees"])]
                     for u in design["units"]])
    for unit in design["units"]:
        lines += ["", f"### {unit['name']}", "", unit.get("spec", "")]
    lines += ["", "## Assumptions", ""]
    lines += [f"- {a['category']}: {a['statement']} ({a['provenance']})" for a in design["assumptions"]] or ["- none"]
    if design["open_questions"]:
        lines += ["", "## Open questions", ""] + [f"- {q}" for q in design["open_questions"]]
    return "\n".join(lines) + "\n"


def progress_lines(result: RunResult) -> list[str]:
    out = []
    for event in result.events:
        detail = ", ".join(f"{k}={v}" for k, v in event.items() if k not in ("type", "wave_root"))
        out.append(f"- {event['type']}: {detail[:200]}")
    return out


def write_summary(run_dir: Path, result: RunResult) -> None:
    """What the inspector shows about units and waves. Sealed with the run, so it cannot be restated later."""
    value = asdict(result)
    value["exit_code"] = int(result.exit_code)
    value["waves"] = next((e["waves"] for e in reversed(result.events) if e["type"] == "plan"), [])
    value.pop("events", None)
    value.pop("certificates", None)
    (run_dir / SUMMARY).write_text(json.dumps(value, default=str), encoding="utf-8")


def finalize(run_dir: Path, result: RunResult, db: StateDB, session_id: str | None = None) -> str:
    """Write both documents and seal the run. Returns the manifest digest."""
    run_dir = Path(run_dir)
    lineage = json.loads((run_dir / "blueprint.json").read_text(encoding="utf-8")).get("extension")
    (run_dir / CHANGES).unlink(missing_ok=True)  # of an earlier segment of a resumed run
    (run_dir / DOSSIER).write_text(render_dossier(run_dir, result, db, session_id), encoding="utf-8")
    (run_dir / SPEC).write_text(render_architecture(run_dir, result), encoding="utf-8")
    with (run_dir / LOG).open("a", encoding="utf-8") as handle:
        handle.write(f"\n## {result.verdict} (exit {int(result.exit_code)})\n\n"
                     + "\n".join(progress_lines(result)) + "\n")
    write_summary(run_dir, result)
    rows = db.query("SELECT * FROM billing_hash_chain WHERE run_id=? OR run_id=? ORDER BY seq",
                    (result.run_id, session_id or result.run_id))
    (run_dir / BILLING_SLICE).write_text(
        canonical_jcs_text(json.dumps({"schema_version": "polyfax.billing_slice.v1", "entries": rows})),
        encoding="utf-8")
    checkpoint = db.load_checkpoint(result.run_id)
    sealed = [DOSSIER, SUMMARY, BILLING_SLICE, *[n for n in CONTRACT_FILES if (run_dir / n).is_file()]]
    for tree in ("workspace", "baseline"):
        sealed += [p.relative_to(run_dir).as_posix() for p in sorted((run_dir / tree).rglob("*")) if p.is_file()]
    if lineage and any(name.startswith("workspace/") for name in sealed):
        parent = run_dir.parent / lineage["parent_run_id"]
        diff = render_changes(_sealed_workspace(parent, list(verify_manifest(parent)["sealed_files"])),
                              _sealed_workspace(run_dir, sealed))
        (run_dir / CHANGES).write_bytes(diff.encode("utf-8"))
        sealed.append(CHANGES)
    build = {}
    if "workspace/rust/src/ffi_lib.rs" in sealed and "workspace/BUILD.md" in sealed:
        # An export carries no binaries, so the manifest names the step that builds the library.
        build = {"workspace_build": {"cwd": "workspace", "command": ffi.SHELL_BUILD}}
    return write_manifest(run_dir, result.run_id, result.verdict, sealed,
                          {"exit_code": int(result.exit_code), **build,
                           **({"extension": {key: lineage[key] for key in (
                               "parent_run_id", "parent_certificate_digest_0x0c", "revision_number")}}
                              if lineage else {}),
                           **({"checkpoint_digest": checkpoint["checkpoint_digest"]} if checkpoint else {}),
                           "dossier_digest_0x16": seal_file(Tag.POLYFAX_SEALED_BUILD_DOSSIER, run_dir / DOSSIER)})
