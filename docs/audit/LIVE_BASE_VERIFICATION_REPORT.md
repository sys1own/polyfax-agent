# Live base verification report

Date: 2026-12-28. Test: `tests/test_live_polyfax_deepseek.py -m live`. All six scenarios passed in one session
on the verification core `691e7b0042fb67bd4aea094279c0a7c531af171a37abba7839eadc199e2290af`. No model reply was
mocked. The API key was injected by the environment's egress proxy.

## Environment

- Linux, Python 3.13, rustc and cargo 1.100.1, g++ 13.3, clang++ 18, Go 1.27.5, Node 22.24.0, tsc 6.0.3
- context-builder and context-bundler 0.2.0, built from the audited commit
- Sandbox backend `HOST_SCRUBBED_RLIMIT` with a network namespace; bwrap, Kani and native mutation tools absent
- Models: `deepseek-flash` (planner, compiler, translator, critic); `deepseek-v4-pro` (architect escalation)

## Offline gates (no spend)

| Gate | Result |
|---|---|
| `cargo test --release` in `crates/polyfax-ir` | 8 passed, no warnings |
| `pytest -m "not live"` (includes the twelve core scenarios, five-language parity, wheel install) | 269 passed |
| `ruff check polyfax_agent tests` | clean |

## Live scenarios (final session)

USD is priced at the peak rates in `polyfax_agent/pricing.json`, so it is an upper bound on the invoice.
Token columns cover builder calls only.

| Scenario | Verdict | Exit | TCB tier | Waves | Lowest EffMS | Cached | Uncached | Cache hit | USD |
|---|---|---|---|---|---|---|---|---|---|
| L0 cards, escalation, resume | BUILD_CERTIFIED after a paused exit 4 | 0 | TIER_2_EMPIRICAL_HARDENED | 2/2 | 0.750 | 7936 | 2411 | 76.7% | 0.001645 |
| L1 greenfield Rust + Python | BUILD_CERTIFIED | 0 | TIER_2_EMPIRICAL_HARDENED | 3/3 | 0.750 | 29568 | 4226 | 87.5% | 0.003789 |
| L2 brownfield patch | BUILD_CERTIFIED | 0 | TIER_3_INTEGRATION_BASIC | 1/1 | not measured (advisory only) | 4992 | 1112 | 81.8% | 0.000689 |
| L3 lease lock | BUILD_CERTIFIED | 0 | TIER_2_EMPIRICAL_HARDENED | 2/2 | 1.000 | 7168 | 1396 | 83.7% | 0.002285 |
| L4 contradictory specification | SPEC_INFEASIBILITY_CERTIFIED | 2 | not applicable | 0 | not applicable | - | - | - | builder 0.000000, planner 0.001736 |

Observed per scenario:

- **L0**: a card edit voided both digests (HTTP-style 409 twice), the fresh digest was accepted, a prose run paused
  with no builder spend, the compiler escalated in wave 1, and resume made 0 further wave-0 calls
  (was 1 before the pause). A marker placed in the user's chat text appeared 0 times in builder prompts.
- **L1**: 8/8 hidden checks, re-run independently outside the builder; 0 committed-wave integration errors. The
  lowest score, 0.750, is exactly the core threshold (`account_report`, 3 of 4 viable mutants killed).
- **L2**: `untouched_byte_identity` 1.0 over 5 untouched files, 0 legacy regressions, hidden cargo and
  pytest checks pass, `changes.diff` passes `git apply --check`. Brownfield mutation is advisory, hence Tier 3.
- **L3**: 16/16 hidden contract edges; the blind critic made 2 calls whose prompts contained no line of any
  generated body.
- **L4**: two independent minimal unsatisfiable cores, `C_DECODER_PROTO_VER, C_ENCODER_PROTO_VER` and `C_FRAME_MAX, C_FRAME_MIN`.
- **L5**: over L1 to L3, 19 builder calls, 86.1% of prompt tokens served from cache, one unchanging
  prefix digest per epoch. One changed byte in `BUILD_DOSSIER.md`, `run_manifest.json` or `oracle_pack.json` gave
  exit 6; editing `ARCHITECTURE_SPEC.md` gave exit 0.

## Cache figure: what it does and does not show

The final session followed a change to the critic protocol, which is part of the cached prefix, so it started
partly cold: 86.1% across L1 to L3, against 91.2% in an earlier session with a warm cache. The very first
attempts of L1, L2 and L3 together served 80.3% (L1 alone: 78.5%, on a run that failed). All
aggregates are above the 80% target. A single small build can be lower: L0's build served 76.7%.

## Spend

Total settled spend across every attempt, including the failed ones: **0.144910 USD** over 205 settled calls
(planner 0.063252 USD), against a ceiling of 2.00 USD. One earlier connectivity probe is not in this ledger.

## Failures found on the way, and the fixes

The matrix did not pass first time. Each item below was a real defect and has a fix in the history.

| Seen in | Problem | Fix |
|---|---|---|
| L0 | Planner wrote a bare scalar signature | Protocol states that signatures take record types |
| L0 | Planner wrote prose as a predicate; redrafting never saw it | Unevaluable predicates are dropped and listed on the card; predicate problems go back to contract drafting |
| L0 | A malformed constraint ended planning with exit 5 | Reported as an audit finding and redrafted |
| L0 | Schema inclusion recursed until the depth limit on open schemas | The prover stops when the consumer accepts anything |
| L1 | The task file marked refusal cases as `ok`, so the audit rejected the design | Task file corrected |
| L1 | The blind critic found an integer overflow past the 53-bit wire range and the build was not certified | The task specification was underspecified; input bounds were added |
| L4 | One wire field became two solver variables, so only one core was found | Protocol states that a shared field is one quantity |
| Review of L1 dossier | A unit with no mutants reported EffMS 1.000 | No score is recorded; record wiring and conditionals are now mutated |
| Review of the gates | Four gate inputs sat at passing defaults in certification, relying on earlier wave checks | Certification rebuilds the final tree and measures them |
| Review of the gates | Tier 2 was granted when the adversarial critic was skipped or probed nothing | Tier 2 now requires at least one admissible probe from both fuzzer and critic |
| L1 after that fix | Critic replies for two list-taking units were cut off at the token limit, so L1 certified only at Tier 3 | The protocol bounds list and string sizes |

L4 depends on the planner naming the two sides of a field consistently. It passed in every session after that protocol change, but a
model can still split a quantity, and the solver only reports contradictions between clauses that share a variable.

## Limits of this verification

- The tier is testing evidence unless stated as `TIER_1_FORMAL_CHECKED`; no live scenario reached Tier 1.
- Isolation was `HOST_SCRUBBED_RLIMIT`, which is not a filesystem boundary. The bwrap path has not been run.
- No gVisor launcher or Windows backend exists. Native mutation tools, Kani and PyO3 are not used.
- The `active` gate checks that locked cases exist for a unit; it does not measure branch coverage.
