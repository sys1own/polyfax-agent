# VERIFIED_POLYFAX_PRETEST_SPEC.md
## Master Build Blueprint for `sys1own/polyfax-agent` (Reconciled & Empirically Audited)

- **Overall Pre-Test Verdict**: **`GO`** (`8 / 8` quantitative gates passed; `0` blockers)
- **Audit Date (UTC)**: `2026-12-28`
- **Isolated Pre-Test Workspace**: `/tmp/polyfax_pretest_20261228_205526/`
- **Companion Inputs for Claude**: Read alongside `polyfax-arch.txt` (Layers 0–2) and `polyfax-control.txt` (Layers 3–5). Where either architectural report conflicts with this document, **this document is the single source of truth**.

---

## Section 1 — Executive Verdict & Empirical Scorecard

The core-only Layers 0–4 vertical slice (`prototype/`)—combining compiled native Rust RFC 8785 UTF-16 JCS (`polyfax-ir`), compiled live `context-builder 0.2.0` / `context-bundler 0.2.0` binaries, single-actor Z3 `5.5.0`, Layer-1 scrubbed OS sandboxing, `FROZEN_CORE.lock`-sealed Layer 2 verification core, bottom-up Kahn-wave CoW Unified-Build Overlay, and Air-Gapped Plane 1 $\perp$ Plane 2 orchestration—passed **100% of offline controls (`$0.00`)** and **100% of live DeepSeek verification & 4-task head-to-head ablation gates (`$0.171788` grand total reconciled spend across 36 hash-chained live calls, `8.59%` of the `$2.00` ceiling)**.

### 1.1 Eight Quantitative Gate Results

| Gate | Exact Measured Result | GO Threshold | Verdict |
| :--- | :--- | :--- | :---: |
| **1. Hidden-Oracle Pass Rate (P1–P3)** | **Treatment B `3/3 (100.0%)`** vs **Baseline A `2/3 (66.7%)`** (`+33.3 pp`); P2 `untouched_byte_identity == 1.0000` | B `3/3` AND beats A | **GO** |
| **2. Cross-Language / Module Integration Errors** | **Treatment B `0.0%`** (`0` broken committed waves) vs **Baseline A `33.3%`** (`1/3`, P1 broken) | B `0.0%` AND `<` A | **GO** |
| **3. Self-Grading & Anti-Gaming Catch Rate** | **`100.0% (7/7)`**: `S-AG1..S-AG6` offline (`6/6`) + live P3 mutation-audited Dual Critic (`EffMS = 0.9167 >= 0.85`, `16/16` edges) | `100.0% (7/7)` | **GO** |
| **4. Contradictory Spec Certification (P4)** | **Exit `2` (`SPEC_INFEASIBILITY_CERTIFIED`)**, Z3 MUS `['proto_ver_max', 'proto_ver_min']` (7 lowered SMT2 constraints), **`$0.00` Builder**, **`$0.000514` Planner** | Exit `2`, Z3 MUS, `$0.00` Builder, `<= $0.02` Planner | **GO** |
| **5. KV-Cache Prefix Hit Rate & Byte-Stability** | **`100%` intra-epoch `prefix_blake3` invariance** AND **`81.50%` live main-stage hit rate** (`44,032 / 54,026` tokens across 17 calls: P1 `80.05%`, P2 `83.54%`, P3 `81.66%`; warm calls `90.4%–95.0%`) | `100%` invariance AND `>= 80.0%` live hit rate | **GO** |
| **6. Progress Functional & Rung-0 Invariants** | `0.0000` oscillation (10 pass/break cycles), `0.0000` syntax/toolchain/vacuous spam, `0.4000` ceiling across 50 MEPs, `0` false Rung-0 blocks, `100%` repeat/MEP blocks | `0.0000` oscillation/spam, `<= 0.4000`, `0` false blocks | **GO** |
| **7. Fail-Closed Air-Gap & Action-Card Security** | `100%` fail-closed (`400`/`409`/`422`), **`0` bytes** Plane 1 chat in Plane 2 (offline + live), `0` DAG violations, `0` `eval`/`exec`/`sympify`/`.eval()`, `0` `FROZEN_CORE.lock` drift | `100%` fail-closed, `0` leaks/violations | **GO** |
| **8. Live DeepSeek Spend Cap & Cost Ratio** | **`$0.171788` grand total reconciled** (36 SQLite WAL hash-chained entries, `<= $2.00` cap) AND **Treatment B `$0.012985` = `0.0862x` Baseline A `$0.150622`** (`11.6x` cheaper) | `<= $2.00` total AND B `< 0.50x` A | **GO** |

### 1.2 Live 4-Task Head-to-Head Ablation Table (DeepSeek `deepseek-flash` + `deepseek-v4-pro`)

| Task | Baseline A (Monolithic `deepseek-v4-pro`) | Treatment B (`polyfax-agent`) | Empirical Takeaway |
| :--- | :--- | :--- | :--- |
| **P1** Greenfield Rust+Python Event-Ledger (3 waves / 6 BLUs) | **FAIL** (`0/8` hidden checks; truncated at `reasoning_tokens=6144` on all 3 turns), `$0.075136`, `32.4%` cache | **PASS** (`8/8` hidden checks, `6/6` BLUs committed, `0` int. errors), `$0.005508`, **`80.05%` cache** (`7` calls) | Narrow BLU decomposition + `deepseek-flash` (`thinking=disabled`) beats monolithic `v4-pro` (`13.6x` cheaper, `100%` vs `0%`). |
| **P2** Brownfield 8-File Differential Evolution (5 untouched) | **PASS** (`untouched=1.0`, `rs_parity=True`, `py_ok=True`), `$0.023639`, `0.0%` cache (`1` turn) | **PASS** (`untouched=1.0`, `rs_parity=True`, `py_ok=True`, `0` int. errors), `$0.004016`, **`83.54%` cache** (`5` calls) | Stage-2 audit caught a missing cross-language `BoundaryContractSpec` at `$0.00` builder spend; `5.9x` cheaper. |
| **P3** Adversarial Lease-Lock State Machine (16 full-contract edges) | **PASS** (`16/16` edges, `EffMS=0.875`), `$0.049854`, `42.4%` cache (`2` turns; turn 1 truncated) | **PASS** (`16/16` edges, **`EffMS=0.9167`** `[22/24]`), `$0.002947`, **`81.66%` cache** (`5` calls incl. Role 4 Blind Dual Critic) | Higher mutation adequacy (`0.92` vs `0.88`) and **`16.9x` cheaper** than Baseline A. |
| **P4** Contradictory Polyglot Frame + Version Spec | Prose refusal only (`$0.001993`, no Z3 MUS, no exit `2`) | **CERTIFIED Exit `2`** (`SPEC_INFEASIBILITY_CERTIFIED`, Z3 MUS `['proto_ver_max','proto_ver_min']`, **`$0.00` Builder**, `$0.000514` Planner) | Structured linear JSON $\to$ deterministic SMT-LIB2 lowering guarantees zero LLM SMT syntax errors. |
| **Phase 2A** Live Action Cards & Mid-Build `EscalationWitness` | N/A | **PASS**: Flow A/B ok, edit `409` ok, fresh `200` ok, pause exit `4`, resume exit `0` with **`0` duplicate Wave 0 LLM calls**, `0` leaked bytes (`$0.001266`) | Proves checkpoint-resume never re-buys verified waves. |

---

## Section 2 — Reconciled Single-Source-of-Truth Contracts

### 2.1 Collision-Free 1-Byte BLAKE3 Domain Tag Registry (39 Distinct Tags)

Resolves all collisions between `polyfax-arch.txt`, `polyfax-control.txt`, live `context-ir` (`crates/context-ir/src/schema.rs:18-25`, `jcs.rs:20-25`), and the `-fax` family (`storage/sealing.py`). Unmodified `.cbir.zip` archives remain 100% verifiable by `context-ir`; any imported `context-ir` `0x07` unit interface digest is wrapped under `0x0F` (`BLAKE3(0x0F || cbir_0x07_32B)`).

| Tag | Canonical Constant (`storage/sealing.py`) | Payload Encoding | Reconciliation / Compatibility |
| :--- | :--- | :--- | :--- |
| `0x01` | `POLYFAX_RAW_FILE_BYTES` | Exact raw file bytes | Matches `context-ir` `0x01` (`bytes_blake3_0x01`) |
| `0x02` | `POLYFAX_CODE_HIN_GRAPH` | `JCS(CodeHinGraph)` | Aligned with `-fax` `0x02` |
| `0x03` | `POLYFAX_VERBATIM_OR_EMITTED_KERNEL` | Raw immutable kernel bytes | Matches `invar-agent` `0x03` |
| `0x04` | `POLYFAX_EVIDENCE_RECORD` | `JCS(GateEvidenceRecord)` | Matches `-fax` `0x04` |
| `0x05` | `POLYFAX_VERDICT_RECEIPT` | `JCS(BuildVerdictReceipt)` | Matches `-fax` `0x05` |
| `0x06` | `POLYFAX_ASSUMPTION_LEDGER` | `JCS(AssumptionLedger)` | **Reconciled**: `0x06` (replaces `polyfax-control` `0x15`) |
| `0x07` | `POLYFAX_INIT_LOCK_BLUEPRINT` | `JCS(TaskBlueprint)` | Matches `-fax` `INIT_LOCK = 0x07` |
| `0x08` | `POLYFAX_SUBCOMPONENT_SPEC` | `JCS(SubComponentSpec)` | Matches `context-ir` `0x08` |
| `0x09` | `POLYFAX_MODULE_MERKLE` | `JCS(ModuleMerkleNode)` | Matches `context-ir` `0x09` |
| `0x0A` | `POLYFAX_BOUNDARY_CONTRACT_LEDGER` | `JCS(BoundaryLedger)` | Matches `context-ir` `0x0A` |
| `0x0B` | `POLYFAX_LOCKED_ORACLE_PACK` | `JCS(LockedOraclePack)` | Matches `context-ir` `0x0B` |
| `0x0C` | `POLYFAX_BUILD_CERTIFICATE` | `JCS(BuildCertificate)` | **Reconciled**: `0x0C` (replaces `polyfax-control` `0x17`) |
| `0x0D` | `POLYFAX_DIAGNOSTIC_FINGERPRINT` | `JCS(DiagnosticSlice)` | Matches `context-ir` `0x0D` circuit breaker |
| `0x0E` | `POLYFAX_WAVE_SNAPSHOT_ROOT` | `JCS(WaveTreeMerkle)` | CoW overlay pinned wave root |
| `0x0F` | `POLYFAX_CBIR_INTERFACE_BRIDGE` | `0x0F \|\| cbir_0x07_32B` | Cleanly resolves `context-ir 0x07` vs `-fax 0x07` |
| `0x10` | `POLYFAX_SYSTEM_TOPOLOGY_IR` | `JCS(SystemTopologyIR)` | Governance band |
| `0x11` | `POLYFAX_BILLING_CHAIN_ENTRY` | `JCS(BillingEntry)` | **Reconciled**: matches `-fax` `BILLING_ENTRY = 0x11` |
| `0x12` | `POLYFAX_MUTATION_AUDIT_RECEIPT` | `JCS(MutationAuditReceipt)` | Mutation adequacy receipt |
| `0x13` | `POLYFAX_DUAL_FALSIFIER_WITNESS` | `JCS(DualFalsifierWitness)` | Host-replayed P2 counterexample |
| `0x14` | `POLYFAX_AUTO_SPEC_AUDIT_RECEIPT` | `JCS(AutoSpecAuditReceipt)` | Matches `mathfax` `AUTOFORMALIZATION_AUDIT = 0x14` |
| `0x15` | `POLYFAX_RUN_MANIFEST` | `JCS(RunManifest)` | Matches `polyfax-arch` `0x15` |
| `0x16` | `POLYFAX_SEALED_BUILD_DOSSIER` | Raw UTF-8 `BUILD_DOSSIER.md` | Matches `-fax` `0x16` Trust Wall |
| `0x17` | `POLYFAX_EXPORT_ARCHIVE` | Raw archive bytes | Matches `polyfax-arch` `0x17` |
| `0x18` | `POLYFAX_TOOLCHAIN_FINGERPRINT` | `JCS(ToolchainInventory)` | Layer-1 sealed toolchain inventory |
| `0x19` | `POLYFAX_FROZEN_CORE_LOCK` | `JCS(FROZEN_CORE.lock)` | Byte-locked Layer-2 `verify_core/` root |
| `0x1A` | `POLYFAX_OVERLAY_DIFF_PATCH` | `JCS(OverlayDiffPatch)` | CoW diff patch |
| `0x1B` | `POLYFAX_ACTION_CARD` | `JCS(ActionCard)` | Plane 1 Action Card |
| `0x20`–`0x26` | `CERT_TOOLCHAIN_FAULT`, `CERT_LOCAL_IMPL_BUG`, `CERT_BOUNDARY_MISMATCH`, `CERT_SPEC_CONTRADICTION_MUS`, `CERT_ORACLE_INADEQUACY`, `CERT_SECURITY_OR_TAMPER`, `CERT_CANONICAL_MEP` | `JCS(Certificate)` | Typed Duhem–Quine & MEP certificates |
| `0x27` | `CERT_ESCALATION_WITNESS` | `JCS(EscalationWitness)` | **Reconciled**: unified `0x27` (replaces `polyfax-control` `0x34`) |
| `0x30`–`0x33` | `CONTROL_ARCH_SEARCH_STATE`, `CONTROL_DUHEM_QUINE_WITNESS`, `CONTROL_BLOCK_AB_PREFIX_LOCK`, `CONTROL_PROGRESS_RECEIPT` | `JCS` / raw UTF-8 (`0x32`) | Layer 3–4 control plane |

### 2.2 Unified Process Exit Code Table (`0–7`) & Upstream Subprocess Translation Map

| Exit Code | `PolyfaxExitCode` | Semantic Meaning | `context-builder` / `context-bundler` Subprocess Remapping |
| :---: | :--- | :--- | :--- |
| `0` | `BUILD_CERTIFIED` | All 8 gates pass; `0x0C` & `0x16` sealed | `builder 0`; `bundler 0` |
| `1` | `INCONCLUSIVE_UNVERIFIED` | Gate failure, weak oracle (`0x24`), Dual witness (`0x13`), unattributed residual | `builder 2` (drift/stale), `builder 4` (gate_failed/unattributed); `bundler 2` or `4` |
| `2` | `SPEC_INFEASIBILITY_CERTIFIED` | Formal Z3 MUS / Schema UNSAT / PubGrub derivation (`0x23`); `$0.00` synthesis wasted | Native Layer 2 prover only (never inferred from timeout) |
| `3` | `BUDGET_EXHAUSTED_CHECKPOINTED` | `BudgetGovernor` cap reached; SQLite WAL checkpointed for resume | `builder 6` (`cost_cap`); `bundler 6` (`cost_cap`) |
| `4` | `STALLED_OR_ESCALATION_HALT` | Circuit breaker (`0x0D`), repair exhaustion, Tier-3 stall, OR mid-build `EscalationWitness` (`0x27`) | `builder 4` (`repair_exhausted`/`circuit_breaker`/`diverging`), `builder 7` (interrupted) |
| `5` | `PREFLIGHT_OR_INTERNAL_ERROR` | CLI/preflight refusal OR unexpected host I/O/runtime exception (fail-closed) | `builder 5`; `bundler 5` |
| `6` | `FATAL_INTEGRITY_OR_SECURITY_HALT` | `0x07`/`0x0B`/`0x03`/`0x19` tamper, `oracle_incomplete`, AST escape, secret/host/escaped-UNC leak (`0x25`) | **`builder 3` (lock/leak/security refusal) $\to$ `6`**; `builder 4` (`oracle_incomplete`) $\to$ `6`; **`bundler 3` $\to$ `6`** |
| `7` | `FATAL_TOOLCHAIN_HALT` | Missing compiler/linker, `rustup` missing default, offline cache miss, sandbox init fail (`0x20`); `0` LLM penalty | `builder 3` (`SandboxUnavailable`) $\to$ `7`; `builder 4` (`toolchain_failure`) $\to$ `7` |

### 2.3 Canonical Pydantic v2 + Rust Serde Parity Rules

1. **Single-Authority Rust RFC 8785 UTF-16 JCS**: Python `json.dumps(sort_keys=True)` is **prohibited** for cryptographic commitments (diverges on `U+10000` vs `U+E000`). Route all `canonical_jcs` and `seal_jcs` calls through the compiled Rust `polyfax-ir` binary (or PyO3 extension wrapping `crates/polyfax-ir/src/jcs.rs`), which rejects duplicate keys, `NaN`, `±Infinity`, `-0.0`, and integers outside `[-(2^53 - 1), 2^53 - 1]`.
2. **Explicit Serde Variant Renames for Digit-Containing Enums**: Do **not** rely on `#[serde(rename_all = "SCREAMING_SNAKE_CASE")]` for enums containing digits (`Tier1FormalChecked` becomes `TIER1_FORMAL_CHECKED` instead of `TIER_1_FORMAL_CHECKED`). Always specify explicit `#[serde(rename = "TIER_1_FORMAL_CHECKED")]`, `#[serde(rename = "TIER_2_EMPIRICAL_HARDENED")]`, `#[serde(rename = "TIER_3_INTEGRATION_BASIC")]`, `#[serde(rename = "PYO3_BRIDGE")]`, etc.
3. **Unified Enum & Policy Values**:
   - `BuildMode = Literal["GREENFIELD", "BROWNFIELD_PATCH"]` (supersedes `GREENFIELD_CLEAN_ROOM`).
   - `MutationAdequacyPolicy`: `min_eff_mutation_score = 0.75` (core BLUs), `min_security_eff_score = 0.85` (security/boundary parsers), `require_spr_unity = True`, `EffMS = MS_contract * SPR`.
   - Every schema uses `ConfigDict(frozen=True, extra="forbid")` mirrored 1:1 by `#[serde(deny_unknown_fields)]`.

### 2.4 Complete 5-Slot / 4-Role Model Hierarchy & Mid-Build `EscalationWitness` Flow

| Slot / Role | Model ID | Decoding & Thinking Config | Scope & Authority |
| :--- | :--- | :--- | :--- |
| **Plane 1 Slot 0 — Workspace-Aware Flash Planner** | `deepseek-flash` | `json_mode=True`, `thinking={"type":"disabled"}`, `temperature=0.0` | Quarantined in `planner_store/`; drafts Action Cards & structured linear constraints; independent daily budget |
| **Plane 2 Role 1 — Reasoning Architect** | `deepseek-v4-pro` | `reasoning_effort="low"`, `max_tokens >= 6144` (or `16384` on complex pivots) | Outer `PRIMAL_ARCH_PIVOT`, complex decomposition, and attempt #3 repair escalation only |
| **Plane 2 Role 2 — Flash Translator** | `deepseek-flash` | `json_mode=True`, `thinking={"type":"disabled"}`, `temperature=0.0` + 4-tier JSON ladder + `cbir.v2 heal` | Projects Role 1 prose into strict JSON / `@patch`; never invents semantics |
| **Plane 2 Role 3 — Narrow BLU Compiler** | `deepseek-flash` (attempts 1–2); Role 1 + Role 2 (attempt 3) | `json_mode=True`, `thinking={"type":"disabled"}`, `max_tokens=4096`, `temperature=0.0` | Strictly `<= 3` sibling BLUs / 1 module; byte-pinned `Block A \|\| Block B` prefix |
| **Plane 2 Role 4 — Blind Dual Adversarial Critic** | `deepseek-flash` (fast probe sweep) / `deepseek-v4-pro` (deep state-machine falsification) | Strictly blind to Role 3 rationale; reuses `Block A \|\| Block B` prefix | Synthesizes adversarial inputs from `INIT_LOCK` + `BoundaryContractSpec` only; every hit host-replayed (`E`) before emitting P2 `DualFalsifierWitness` (`0x13`) |

**Mid-Build `EscalationWitness` 4-Step Checkpoint-Resume Protocol (Verified Live in Phase 2A)**:
1. **Atomic Halt & Wave `k-1` Freeze**: Roll back failing CoW overlay, persist `RunCheckpoint` (`completed_wave_ids`, `verified_uids`, `wave_root_0x0e`, `budget_cap_usd`) into SQLite WAL `run_checkpoints`, halt with exit `4` (`PAUSED_AWAITING_ESCALATION`).
2. **Minimal Typed Witness Across Air-Gap**: Emit frozen `EscalationWitness` (tag `0x27`) containing zero Builder internal prose.
3. **Plane 1 Revision & 5-Stage Re-Audit**: `ActionCardService.create_escalation_revision_card()` links `parent_blueprint_digest = old_0x07`, re-runs the 5-stage audit (`0x14`), and enforces fail-closed human approval (`400`/`409`/`422`).
4. **Zero-Rebuy Resume**: Plane 2 resumes from the saved `RunCheckpoint`, skips all waves in `completed_wave_ids` (`0` duplicate Wave `0..k-1` LLM calls verified live), and executes only Wave `k` onward.

---

## Section 3 — Verified Sister-Repo Transfer Matrix (`file:line`)

| Source Repo & Audited `HEAD` | Exact `file:line` | Strategy | Target in `sys1own/polyfax-agent` |
| :--- | :--- | :--- | :--- |
| `context-bundler` (`e9d49f0e`) | `crates/context-ir/src/jcs.rs:1-273`, `hash.rs:1-297`, `schema.rs:18-25` | **Wrap / Reuse** | `crates/polyfax-ir/src/jcs.rs` + `0x0F` bridge in `storage/sealing.py` |
| `context-bundler` (`e9d49f0e`) | `crates/context-builder/src/main.rs:22-339`, `crates/context-builder-core/src/error.rs:1-80`, `mcp_dev.rs:167-666` | **Wrap-Subprocess** | Layer 2 `contracts/cbir_bridge.py` invoking compiled `context-builder` / `context-bundler` inside Layer 1 sandbox with `translate_context_builder_exit()` (`exit 3 -> exit 6`). Wrapping via subprocess preserves `test_import_dag.py` and keeps `FROZEN_CORE.lock` small & Python/Rust cleanly decoupled. |
| `context-bundler` (`e9d49f0e`) | `crates/context-builder-core/src/gates.rs:189-207` | **Adapt (Harden)** | `verify_core/leak_scanner.py` — fix escaped UNC regex (`\\{2,4}server\\{1,2}share`) |
| `invar-agent` (`5a7cfb22`) | `invar_agent/_native/src/his.rs:1-60` | **Adapt** | `crates/polyfax-ir/src/jcs.rs` single-authority UTF-16 JCS |
| `invar-agent` (`5a7cfb22`) | `invar_agent/compiler/hole_verifier.py:1-70` | **Adapt** | `verify_core/ast_guard.py` (generalized polyglot `Phi_pure` + lookup-table heuristic) |
| `invar-agent` (`5a7cfb22`) | `invar_agent/ir/json_recovery.py:1-70` | **Reuse-Verbatim / Adapt** | `control/json_recovery.py` (4-tier ladder + Tier 4 raw-newline string escaping) |
| `invar-agent` (`5a7cfb22`) | `invar_agent/runtime/isolation.py:30-310` | **Adapt** | `sandbox/z3_worker.py` (single-actor isolated Z3 subprocess + MARCO MUS) & `sandbox/runner.py` |
| `invar-agent` (`5a7cfb22`) | `invar_agent/builder/leaf_contracts.py:14-129` | **Adapt** | `consistency/autospec_gate.py` Stage 4/5 contract validation |
| `biofax-agent` (`64bd5a47`) | `biofax_agent/storage/state_db.py:92-331`, `governance/budget_governor.py:25-100` | **Adapt** | `storage/state_db.py` + `governance/budget.py` (SQLite WAL hash-chained billing + closing reserve) |
| `biofax-agent` (`64bd5a47`) | `biofax_agent/sim/polyglot_emitters.py:55-262` | **Adapt** | `emitters/router.py` (zero-LLM deterministic codecs, CLI, FSM, numerical kernels) |
| `metafax-agent` (`bbda7b29`) | `metafax_agent/service/plan_service.py:215-378` | **Adapt** | `planner/action_card_service.py` (Flow A/B, edit-invalidation, HTTP `400`/`409`/`422`, zero Auto-fill & Run) |
| `metafax-agent` (`bbda7b29`) | `metafax_agent/control/context_compiler.py:27-194`, `governance/refutation_ledger.py:42-228` | **Adapt** | `control/context_compiler.py` (`Block A \|\| B \|\| C`) & `governance/refutation_ledger.py` (Rung-0 unseen-edit fix) |
| `mathfax-agent` (`03ab4e43`) | `mathfax_agent/control/deepseek_provider.py:1-280`, `pricing.json` | **Reuse / Adapt** | `control/deepseek_provider.py` (`thinking: {"type":"disabled"}` for Flash JSON, `reasoning_effort` for `v4-pro`, `DEEPSEEK_API` / `DEEPSEEK_API_KEY`) |
| `mathfax-agent` (`03ab4e43`) | `mathfax_agent/governance/mome_archive.py:17-50`, `primal_dual_engine.py:29-170`, `control/meta_controller.py:13-42` | **Adapt** | `governance/primal_dual_engine.py` (`K=16` MOME, Bayesian Belief Meter, 3-Tier Stall Detector, 6-Mode Controller) |
| `mathfax-agent` (`03ab4e43`) | `tests/test_import_dag.py:1-64`, `tests/test_frozen_core.py:1-32`, `docs_writer/audit.py:32-94` | **Reuse-Verbatim / Adapt** | `tests/test_import_dag.py`, `tests/test_frozen_core.py`, `control/dossier.py` (`0x16` Trust Wall) |
| **Exclude** | `biofax` GEM/SBML solvers, `metafax` material physics data packs, `mathfax` Lean/Clarabel/Krawczyk solvers, `Auto-fill & Run` UI paths | **Exclude** | Domain-specific scientific solvers and epistemic bypasses must NOT be imported into `polyfax-agent`. |

---

## Section 4 — Empirical Technical Gotchas & Optimal Engineering Choices Discovered in `/tmp`

Every item below was hit live during Phase 0–2 execution in `/tmp` and verified after fixing:

1. **Rust Serde `rename_all = "SCREAMING_SNAKE_CASE"` Drops Underscores Before Digits**:
   - *Observed*: `Tier2EmpiricalHardened` serialized as `TIER2_EMPIRICAL_HARDENED`, failing parity against Pydantic v2's `TIER_2_EMPIRICAL_HARDENED`.
   - *Fix*: Use explicit `#[serde(rename = "...")]` on every variant containing digits (`TcbTier`, `TransportKind::Pyo3Bridge`) and lock cross-language schema parity in `tests/test_jcs_rust_parity.py`.
2. **Scrubbed `HOME` Breaks `rustup` Shims in Layer 1 Sandbox**:
   - *Observed*: Setting `HOME` to a private `/tmp/polyfax_sbx_*` directory caused `cargo` (`rustup` proxy) to fail with `"rustup could not choose a version of cargo to run"`.
   - *Fix*: Allowlist read-only `RUSTUP_HOME` (auto-detected from host `RUSTUP_HOME`, `/opt/rustup`, or `~/.rustup`) inside `build_scrubbed_env()` while still stripping ALL secrets (`*API*`, `*KEY*`, `*TOKEN*`, `*SECRET*`) and `.git/`. Also classify `"rustup could not choose a version"` as `TOOLCHAIN_ENV_FAULT` (exit `7`), never `LOCAL_UNIT_IMPL_BUG`.
3. **Escaped UNC Path Regex Gap in `context-builder-core/src/gates.rs:191`**:
   - *Observed*: Source-escaped UNC literals (`"\\\\corp-srv\\share\\secret.txt"`) contain 4 backslashes before host and 2 backslashes before share, slipping past single-backslash UNC regexes.
   - *Fix*: Harden `verify_core/leak_scanner.py` with `r"\\{2,4}[A-Za-z0-9._-]+\\{1,2}[A-Za-z0-9$._-]+"` (verified in `S-AG5`).
4. **Live `context-bundler 0.2.0` CLI Flag Differences vs. Design Prose**:
   - *Observed*: Running compiled `context-bundler 0.2.0` showed `pack-ir` uses `--out <OUT>` (not `-o`), and `bundle` does not accept `--max-tokens` (inspect `--help` before adding flags). Full round-trip `pack-ir --dev --no-llm --with-base <base> --out <ir>` $\to$ `context-builder heal --json <ir>` $\to$ `context-builder compile --scaffold-only --out <dir> --force <ir>` ran in `64 ms` at `interface_parity=1.000`.
5. **Live DeepSeek API Default Thinking Mode & Monolithic `v4-pro` Reasoning Truncation**:
   - *Observed*: Both `deepseek-flash` and `deepseek-v4-pro` default to reasoning mode (`reasoning_tokens > 0`). Without `thinking: {"type": "disabled"}`, short `deepseek-flash` JSON calls exhaust `max_tokens` in reasoning and emit empty `content`. Meanwhile, monolithic `deepseek-v4-pro` on P1 burned `6,144` reasoning tokens on all 3 turns (`finish=length`, `$0.07514`, `0/8` passed).
   - *Fix*: Always send `thinking: {"type": "disabled"}` + `response_format: {"type": "json_object"}` + `temperature: 0.0` + `max_tokens: 4096` for `deepseek-flash` JSON calls, wrap `decode_json_4tier()` in `try/except ValueError` (`JSON_PARSE_ERROR` $\to$ `0.0000` credit + retry), and reserve `deepseek-v4-pro` (`reasoning_effort: "low"`, `max_tokens >= 6144`) strictly for outer pivots / attempt #3 escalation paired with Role 2 Flash Translator.
6. **Never Ask an LLM to Emit Raw SMT-LIB2 Strings Directly (Task P4 Discovery)**:
   - *Observed*: Asking Flash to write raw SMT-LIB2 strings on P4 produced malformed SMT syntax (`status="error"`, `exit=1`).
   - *Fix*: Have Plane 1 Flash emit closed-world structured JSON linear constraints (`{"id", "lhs": [{"var", "coeff"}], "op", "rhs"}`) and deterministically lower them to guaranteed-valid SMT-LIB2 via `lower_linear_constraints_to_smt2()` (`contracts/cbir_bridge.py`). On re-run, P4 immediately certified **Exit `2` (`SPEC_INFEASIBILITY_CERTIFIED`)** with exact Z3 MUS at `$0.00` Builder spend (`$0.000514` Planner). *(Production enhancement for M1: iterate MARCO MUS enumeration to report all disjoint MUSes simultaneously, e.g. both the `frame_bytes` MUS and the `proto_ver` MUS.)*
7. **Optimal KV-Cache Prefix Engineering (`81.50%` Live Hit Rate)**:
   - *Observed*: DeepSeek caches prefixes in 64/128-token blocks (`prompt_cache_hit_tokens` + `prompt_tokens_details.cached_tokens`). Placing the immutable `POLYFAX_IMMUTABLE_COMPILER_PROTOCOL` at byte `0` of `Block A`, followed by canonical sorted `INIT_LOCK` contracts (`Block A`) + epoch-pinned cartography (`Block B`, `k_max = 6–8`), while keeping `Block C` compact (`<= 250` tokens), produced **`90.4%–95.0%`** cache hits on warm calls, **`~47%`** hits even on Call 1 of subsequent tasks (via shared protocol prefix), and **`81.50%`** overall live main-stage hit rate across 17 calls.
8. **Offline Mutation Adequacy Fallback & Full-Contract Grading**:
   - *Observed*: `mutmut` and `cargo-mutants` are absent in bare devboxes; our deterministic AST-scoped mutator (`verify_core/mutation_audit.py`) ran 24 mutants in `< 3s` and accurately distinguished partial vs full-contract oracle suites (`EffMS 0.56` on partial grader vs `0.92` on full 7-error-code contract grader). Keep AST-scoped mutator as the guaranteed offline fallback when native `mutmut`/`cargo-mutants` are unavailable, clearly logged in `ToolchainInventory` (`0x18`).

---

## Section 5 — Sequenced Build Plan for Claude (`sys1own/polyfax-agent`)

Build strictly in milestone order; do not begin M4 (Web UI) until M1–M2 pass 100% of offline and live verification gates.

### Milestone 1 (M1): Layers 0–2 Core, Rust `polyfax-ir` Crate, CoW Overlay & 12-Case Suite
- Initialize `sys1own/polyfax-agent` with `pyproject.toml`, `Cargo.toml` workspace (`crates/polyfax-ir`), and strict Layer 0–5 layout.
- Implement single-authority Rust RFC 8785 UTF-16 JCS + BLAKE3 sealing (39 tags, `0x0F` bridge) and explicit-rename Serde parity mirror; bind via PyO3 or compiled binary.
- Implement Layer 1 OS sandbox (`bwrap >= 0.12.0` / gVisor when available, `HOST_SCRUBBED_RLIMIT` fallback preserving read-only `RUSTUP_HOME`, stripping `.git/` and all secrets), single-actor Z3 subprocess worker with multi-MUS enumeration, and `ToolchainInventory` (`0x18`).
- Implement and byte-lock Layer 2 `verify_core/` under `FROZEN_CORE.lock` (`0x19`): 8 Epistemic Gates, hardened Gate 5 leak scanner (incl. escaped UNC), `ast_guard.py`, `schema_prover.py`, `mutation_audit.py`, `dual_falsifier.py`, `dq_router.py`.
- Implement `contracts/cbir_bridge.py` (`context-builder`/`context-bundler` subprocess wrapper with exit `3 -> 6` remap + `lower_linear_constraints_to_smt2`), `consistency/autospec_gate.py`, `emitters/router.py`, and `overlay/{cycle0,wave_harness}.py` (`0xFE` sentinel trap + incremental `CARGO_TARGET_DIR`).
- **M1 Hard Exit Criteria**: `cargo test`, `ruff check`, `test_import_dag.py`, `test_frozen_core.py`, `test_jcs_rust_parity.py`, and all 12 offline cases (`S-AG1..S-PC6`) + `0xFE` sentinel pass at `$0.00`.

### Milestone 2 (M2): Layers 3–4 Planner, Context Compiler, Primal–Dual Loop, Click CLI & Live Verification
- Implement Layer 3 `governance/` (`budget.py` SQLite WAL hash-chained billing + Protected Closing Reserve `max($0.04, 10%)`, `refutation_ledger.py` Rung-0 unseen-edit filter, `progress.py` telescoping `Delta P_t` `0x33`, `primal_dual_engine.py` `K=16` MOME + 3-Tier Stall Detector + 6-Mode Controller).
- Implement Layer 4 `control/` (`deepseek_provider.py`, `json_recovery.py`, `context_compiler.py` `Block A || B || C`, `inner_wave_loop.py`, `builder_orchestrator.py` with `EscalationWitness` Wave `k-1` resume, `dossier.py` `0x16` Trust Wall) and air-gapped `planner/` (`workspace_context.py`, `action_card_service.py` Flow A/B/Escalation + `400`/`409`/`422`).
- Implement headless Click CLI (`polyfax plan`, `polyfax run`, `polyfax resume`, `polyfax audit`, `polyfax verify`, `polyfax diff`, `polyfax export`) with unified `0–7` exit codes.
- **M2 Hard Exit Criteria**: All offline governance/cache/air-gap/dossier-tamper tests green + live DeepSeek verification (Flow A/B, `EscalationWitness` 0-duplicate resume, P1–P4 ablation) meets all 8 `GO` gates under `$2.00`.

### Milestone 3 (M3): Extended Polyglot Emitters & Native Tooling Breadth
- Add deterministic Priority-2 emitters and Layer 1/2 connectors for **TypeScript/JavaScript** (`tsc`, `vitest`, `fast-check`, StrykerJS/Fallow), **C++20** (`clang++`/`cmake`, RapidCheck, Mull), and **Go** (`go test -fuzz`, `rapid`, `gremlins`), plus PyO3/cbindgen/WIT bridge harnesses and optional Kani/Verus Tier-1 formal verification connectors.
- **M3 Hard Exit Criteria**: Cross-language wire round-trip & 32-point `<= 1e-11` differential parity green across all 5 languages (`Rust`, `Python`, `TypeScript`, `C++20`, `Go`).

### Milestone 4 (M4): Layer 5 Zero-Bundler Strict-CSP FastAPI + SSE v2.0 Web Workspace
- Build headless `service/` (`plan_service.py`, `run_manager.py`, `export_service.py`, `sse_v2.py`) and zero-bundler strict `'self'` CSP `web/` + `static/` (vendored `marked` + `KaTeX`, centralized `formatters.js`, zero inline `<script>`/`on*=`/`style=`, zero `Auto-fill & Run`, persisted `budget_cap_usd` across reloads, fail-closed HTTP `422` on any 1-byte sealed tamper).
- Implement the 4 coordinated surfaces from `polyfax-control.txt` Section 3.4 (268px Left Projects Rail + Air-Gap Indicator, Top Telemetry Deck + 6-Mode Strip, Dual Planner Chat/Action Card + Kahn-Wave Gate Deck, 5-Tab Dual Counterexample & Audit Inspector).
- **M4 Hard Exit Criteria**: Full Playwright audit across `1440×900` and `1280×800`, 0 console errors, 0 CSP violations, 0 HTTP 500s, SSE reconnect deduplication verified, and `test_import_dag.py` (`web/` imports only `service/` and `schemas/`) green.
