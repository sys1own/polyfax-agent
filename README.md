<h1 align="left">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/polyfax-emblem-light.svg">
    <img src="polyfax_agent/static/polyfax-emblem.svg" width="79" height="42" alt="Polyfax-Agent Emblem">
  </picture>&nbsp;<sup>Polyfax-Agent</sup>
</h1>

Polyfax-Agent is a local web workspace and command-line tool that turns a locked specification into working code in Rust, Python, TypeScript, JavaScript, C++20 and Go, and records exactly how much that code was checked. A language model may draft plans and write function bodies. It never decides whether the result is correct: that is done by compilers, locked test cases, a mutation audit, a fuzzer, an SMT solver and digests computed on your machine.

Start the workspace with `polyfax serve` (section 7), or drive the same engine from the command line (section 8).

---

## Quick Start

You need Linux or another POSIX system, Python 3.11 or newer and a Rust toolchain (`cargo`). Section 5 lists the rest.

### On your own computer

```bash
git clone https://github.com/sys1own/polyfax-agent.git
cd polyfax-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Then let Polyfax find or install the build tools:

```bash
polyfax setup-tools
```

It prints what is present, what it installed and what is still missing. `context-bundler` and `context-builder` are compiled from source the first time, which takes several minutes. On Linux it may also install `git`, `g++`, `node` or `go` with `apt-get` when it can do so without asking for a password; add `--no-system` to forbid that, or `--check-only` to install nothing at all.

Give it a DeepSeek key, either in the shell:

```bash
export DEEPSEEK_API_KEY=your-key
```

or as the line `DEEPSEEK_API_KEY=your-key` in a file named `.env` in the directory you start it from (git ignores that file here). Then:

```bash
polyfax serve
```

Open the exact `http://127.0.0.1:8000/?token=...` link it prints.

### Running in Google Cloud Shell

Start from your home directory, so that a re-clone never happens inside the old checkout:

```bash
cd "$HOME"
```

If `~/polyfax-agent` is left from an earlier attempt, remove it. This deletes anything you changed in it, including a `.env` kept there.

```bash
rm -rf "$HOME/polyfax-agent"
```

If `cargo --version` fails, install Rust:

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
source "$HOME/.cargo/env"
```

Clone and install:

```bash
git clone https://github.com/sys1own/polyfax-agent.git
cd polyfax-agent
python3 -m venv "$HOME/polyfax-venv"
source "$HOME/polyfax-venv/bin/activate"
pip install -e .
```

Set the key and start the server:

```bash
export DEEPSEEK_API_KEY=your-key
polyfax serve --projects-dir "$HOME/polyfax-projects" --host 0.0.0.0 --port 8000 --allow-cloud-preview --auto-setup
```

`--auto-setup` runs `polyfax setup-tools` before the server starts listening. The first start in a fresh environment waits for the tools to compile; later starts find them and go straight on. It may install operating system packages with `apt-get` through passwordless `sudo`. To rule that out, leave the flag off and run `polyfax setup-tools --no-system` yourself.

A warning about binding to `0.0.0.0` is expected: Cloud Shell's preview ports are reached through Google's proxy, signed in as you.

Open **Web Preview** on port `8000`. The preview tab does not carry the access token by itself, so open the `Cloud Shell preview:` link that the server printed, or change the end of the preview tab's address to `/?token=...` with the token from the printed `http://127.0.0.1:8000/?token=...` link. Without it the page loads and then asks you to open the printed link.

### Verifying your API key

1. `polyfax serve` prints one of these as it starts, never any part of the key:

   ```text
   DeepSeek API key: configured (source: env)
   DeepSeek API key: configured (source: .env)
   DeepSeek API key: NOT SET (deterministic --design runs work; set DEEPSEEK_API_KEY or configure in UI for prose planning)
   ```

   The top bar of the page shows `Key: Ready` or `Key: Missing`. Click it to enter a key without restarting: **Save for Session** keeps it in the server's memory only, never on disk, and **Clear Key** forgets it. A key entered there is used ahead of the shell's and the `.env` one until it is cleared or the server stops. `Ready` means a key is present; a wrong one shows up at the first model call as `the API key was refused`.

2. The built-in terminal (`/terminal`) removes `DEEPSEEK_API_KEY` and `POLYFAX_WEB_TOKEN` from its shell on purpose. `echo $DEEPSEEK_API_KEY` there always prints an empty line, even when the server has the key. Use the startup line or the pill instead.

---

## 1. What it is, in plain English

You describe what you want, or hand over a structured design. Polyfax turns it into a card that lists the functions, their signatures, the example cases that will judge them and the assumptions it had to make. You approve the card by its digest. The build then works from that approved card alone and ends in one of a small set of honest verdicts.

The problems it is built to reduce:

| Common problem with model-written code | What Polyfax does about it |
|---|---|
| The model writes both the code and the test that praises it. | Cases are locked before any code is written, and a mutation audit checks that they can tell right from wrong. |
| Modules pass alone and break when joined. | Units are built bottom-up in dependency order, and each wave is compiled and run together with everything already verified. |
| A body hard-codes the example answers. | A syntax-tree check rejects branches on the locked input values, and a fuzzer probes other inputs. |
| Cost grows without limit during repair loops. | Every model call reserves its worst-case cost against a cap before it is sent. |
| A contradictory request produces plausible code anyway. | A solver reports the conflicting clauses and the run ends with no build. |
| Nobody can tell afterwards what was checked. | A sealed dossier states the tier, the gates, the digests and the cost. |

---

## 2. Architecture: two planes separated by an air gap

```
 Plane 1: planning                              Plane 2: clean-room build
 ------------------                             --------------------------
 your request, files, repository                approved card only
        |                                              |
 Planner drafts a design                        cycle 0: skeleton with trap stubs
        |                                              |
 five-stage audit (no model)        ==>         dependency waves, bottom-up
        |                          digest       each unit: compile, run, mutate, fuzz
 Action Card  --  you approve      lock                |
                                                blind critic, final gates, seal
```

**Plane 1** reads your prose and files. Its output is an Action Card. Editing a card voids its digests, and there is no option that approves and runs in one step for a prose request.

**Plane 2** receives only the approved design, the locked cases and the assumption list. Nothing from the planning chat reaches a build prompt. If the builder finds that the specification does not decide a behaviour, it stops with a checkpoint (exit 4). Your answer goes back through Plane 1 as a revised card, and `polyfax resume` continues without paying again for verified waves. It stops the same way when the locked requirements cannot all be met: the architect may claim a contradiction, and the claim is accepted only when the locked cases have refuted at least two different bodies of that unit and every case it names is one that failed.

Repair does not grind. A model call is never repeated with the same prompt, and two refuted bodies returned in a row end the repair of that unit, with the same exit code as when its repairs are used up (1).

The two planes use different model tiers:

| Plane | Work | Default model |
|---|---|---|
| Plane 1, the planner (contracts) | Contracts, clarification, contradiction checks, revision cards and second-reading review | `deepseek-v4-pro`, with bounded reasoning (`low` by default) |
| Plane 1, the planner (cases) | Locked acceptance cases (`plan:cases`) and oracle enrichment (`enrich-oracles`) | `deepseek-flash` |
| Plane 2, the builder | One function body at a time (`role3_compiler`) and its repairs | `deepseek-flash` |

Contracts and architectural review decide what a build can certify, so they use the reasoning model (`--planner-model` / `POLYFAX_PLANNER_MODEL`, default `deepseek-v4-pro`); structured locked-case drafting and oracle enrichment use the fast model (`--cases-model` / `POLYFAX_CASES_MODEL`, default `deepseek-flash`, non-reasoning JSON mode) to stay compact and avoid reasoning truncation. Both flags work on `serve`, `plan`, `run` and `resume`, and any chosen model must have a price in `pricing.json`. The workspace shows the active planner model in its top bar, and `GET /api/v1/capabilities` reports `planner_model` and `cases_model`. The exploratory architecture note is always written by `deepseek-flash`.

Each unit is produced by one of two routes:

1. **Generated by a deterministic emitter** with no model call: data codecs, command-line parsers, state-machine tables, numeric kernels and a C-ABI bridge from Python to Rust.
2. **Written by a model**, one function body at a time, with a narrow prompt.

A repository patch regenerates only the units it names. Files outside the patch are kept byte-identical.

A generated integer kernel has no error branch, so the audit refuses one whose preconditions allow a result outside the safe integer range of -(2^53 - 1) to 2^53 - 1.

The command-line parser emitter takes `bool`, `int` and `string` flags. A `bool` field is a switch: `--verbose` alone sets it, omitting it leaves it `false` (or its stated default), and it never takes the next argument. A flag with `"required": false` and a `"default"` of its type fills a plain output field; without a default, its output type ends in `?`.

---

## 3. How a result is judged

### Oracles the code cannot grade for itself

- **Locked cases.** In a new build, every model-written unit needs at least two accepting and two rejecting cases, fixed before code is written. Cases you supply are marked as yours. A unit is a pure function, so two cases that give one input different answers block the audit, and a repeated case is not counted twice.
- **Edge coverage.** Before a card can be approved, the audit also reads each model-written unit's contract and asks, without a model call, whether the locked cases reach its edges: both sides of, and equality on, every comparison written in a predicate or as symbols in the specification (`used + amount <= limit`); zero and at least three values for every numeric input; every boolean, enum value and declared error code; and more than one value for every numeric, boolean or enum output, unless the specification says it is always the same. A side that the preconditions rule out is not asked for. Gaps go back to the planner, which adds cases; a case that breaks a postcondition is recomputed once on its own, and if it still does not fit, or the reply is cut off, the failing postcondition goes back to the contract drafter with an example. This happens even when the case first fails in the last drafting round, which adds at most two rounds. Where the only gap left is an output that no case could vary, such as a `valid` flag on a unit that refuses every invalid input with an error, the planner is asked whether it can have only one value; if it can, the spec says so and the card lists it among the assumptions. This is asked after the cases are topped up as well as before, and a case drafter can report such a field (`constant_outputs`) instead of being asked again. A card that still has a gap is held at `NEEDS_CLARIFICATION` and names it (`BOUNDARY_GAP`); for a one-valued output it offers **Confirm "<field>" is always <value>**, which writes the sentence, runs the audit again and has the cases read a second time. This applies to designs you write yourself too. A limit stated only in words is invisible to this check, so the mutation audit remains the real test. Units built by a deterministic emitter are not checked.
- **Hidden checks.** Cases passed with `--hidden-cases` stay on the host and are never placed in a prompt.
- **Mutation audit.** Small faults are planted in each body; the locked cases must catch them. The score is the share of viable mutants caught by the contract, not by a crash. The threshold is 0.75, or 0.85 for security boundaries. A body can also fall short only because a removed check makes it crash instead of answer wrongly, which no locked case can turn into a catch. The builder then has that unit written once more, and the new body passes the same gates or not at all.
- **Bounded runs.** A batch of inputs through a built unit has 3 seconds (2.5 against a mutant), apart from the much longer limit for compiling it. A mutant that loops or floods its output is killed with everything it started and counts as a crash, never as a catch. A unit that does not answer an admitted input in time has failed, and that input is its counterexample, so a unit must not step once per unit of time or up to a number taken from its input. The mutation audit has 120 seconds for each unit and the fuzzer 45; an audit that runs out may pass a unit on what it measured, never fail its code. After the waves, each model-written unit is also probed with very large integers, including ones inside lists and records set to 10⁹, so a unit that steps through time one unit at a time is sent back for repair.
- **Host fuzzer.** Seeded random inputs are checked against the types and postconditions.
- **Blind critic.** A second model call proposes hostile inputs without seeing any implementation. A proposed counterexample counts only after the host reproduces it.
- **Sibling units.** Model-written units that state the same contract word for word, such as one codec in three languages, are given the same inputs and must answer alike.

### The eight gates

All eight must hold for `BUILD_CERTIFIED`.

| Gate | It holds when |
|---|---|
| `lock` | The blueprint, oracle pack and verification core match their digests, every declared case ran, and untouched files are byte-identical. |
| `nonvac` | Every measured mutation score meets its threshold. |
| `pure` | No disallowed operation is found in a body, and no secret or host path is found in the output. |
| `fid` | The final tree builds, replies match the wire types, every declared call edge is present and the locked cases pass. |
| `active` | No trap stub remains, each model-written unit has locked cases, and no lookup-table shortcut is detected. |
| `epistemic` | The evidence for each unit is bound to the digest of its certified source. |
| `novel` | No certified body repeats one that was already refuted. |
| `nontrivial` | All hidden checks pass and no recorded counterexample still reproduces. |

### Trust tiers

The tier of a build is the weakest tier among its units.

| Tier | What earns it |
|---|---|
| `TIER_1_FORMAL_CHECKED` | Z3 proves the postconditions over linear integer arithmetic, with a satisfiable precondition. Only integer numeric kernels from the deterministic emitter qualify; a product of two inputs is outside the fragment and is not proved. |
| `TIER_2_EMPIRICAL_HARDENED` | The fuzzer probed the unit, the blind critic probed it (model-written units), and its mutation score was measured and met the threshold. This is testing evidence, not proof. |
| `TIER_3_INTEGRATION_BASIC` | The build and the locked checks passed, and nothing stronger is available. Every repository patch is in this tier. |

### Verdicts and exit codes

| Exit | Verdict | Meaning |
|---|---|---|
| 0 | `BUILD_CERTIFIED` | All gates held at the stated tier. |
| 1 | `INCONCLUSIVE_UNVERIFIED` | No certificate. |
| 2 | `SPEC_INFEASIBILITY_CERTIFIED` | The stated requirements contradict each other. |
| 3 | `BUDGET_EXHAUSTED_CHECKPOINTED` | The cap was reached; resume with a higher `--budget`. |
| 4 | `STALLED_OR_ESCALATION_HALT` | Waiting for your approval or decision, or repair stopped making progress. |
| 5 | `PREFLIGHT_OR_INTERNAL_ERROR` | Bad input, usage error or internal failure. |
| 6 | `FATAL_INTEGRITY_OR_SECURITY_HALT` | A sealed artifact changed, a secret or host path was found, or a body tried to escape its limits. |
| 7 | `FATAL_TOOLCHAIN_HALT` | A required tool is missing or broken. |

Exit 2 is a positive result, not a failure to build. It names each independent minimal set of clauses that cannot hold together (for example, a frame that must be at least 80 bytes and at most 64), found by Z3, JSON Schema inclusion or version-constraint checks, before any build money is spent.

---

## 4. Two documents, one trust wall

| File | Status |
|---|---|
| `BUILD_DOSSIER.md` | Sealed with BLAKE3. States the verdict, tier, digests, gates, mutation evidence, sandbox backend and reconciled cost. |
| `ARCHITECTURE_SPEC.md` | Unsealed. A readable description you may edit. It is never evidence. |
| `PROGRESS_LOG.md` | Unsealed. An append-only record of what the run did. |

`polyfax audit` re-checks a run directory without a model. Changing one byte of a sealed file, or of the run's checkpoint or billing entries in the project database, gives exit 6; editing the unsealed files does not. An exported archive carries the whole sealed set, including its slice of the billing chain, so it audits after unzipping anywhere. It carries no binaries: a build with a C-ABI bridge includes `workspace/BUILD.md` and a `Makefile`, and the manifest names the one `rustc` command that builds `bin/libpfx.so` from the `workspace` directory. The seals detect modification. They are not signatures and do not identify who produced a run.

---

## 5. Installation

Requirements: Linux or another POSIX system, Python 3.11 or newer, and a Rust toolchain (the canonical serialization engine in `crates/polyfax-ir` is compiled during installation).

```bash
git clone https://github.com/sys1own/polyfax-agent.git
```

```bash
cd polyfax-agent && pip install .
```

Install the toolchains for the languages you build:

| Language | Needs |
|---|---|
| Rust | `cargo`, `rustc` |
| Python | `python3` |
| TypeScript, JavaScript | `node` 22.6 or newer (`tsc` is used to type-check TypeScript when present) |
| C++20 | `g++` |
| Go | `go` |

Programs are looked for on `PATH` first, then in `~/.cargo/bin`, `~/.local/bin`, `/usr/local/go/bin`, `$CARGO_HOME/bin` and `$CARGO_TARGET_DIR/release`, so a shell that never loaded `~/.cargo/env` still finds them. Builds, the sandbox and the built-in terminal use the same list.

### Setting up tools

```bash
polyfax setup-tools
```

| Tool | Needed | When missing, `setup-tools` |
|---|---|---|
| `git`, `python3`, `cargo`, `rustc`, `polyfax-ir` | Required | Installs `git` with `apt-get` and builds `polyfax-ir` from a source checkout. It never installs Rust itself; it prints the `rustup` command. |
| `context-bundler`, `context-builder` | Optional | Runs `cargo install` from the pinned revision below. |
| `g++`, `node`, `go` | Optional | Installs them with `apt-get`. |

`apt-get` runs only as root or through `sudo -n`, and never with `--no-system`; otherwise the command to run is printed. `--check-only` installs nothing. The exit code is 0 when every required tool is ready and 7 otherwise. Running it again changes nothing that is already there. `polyfax serve --auto-setup` runs the same step before it starts. A packaged `node` older than 22.6 is installed but cannot run TypeScript.

Because a `node` on `PATH` does not show that it can run TypeScript, Polyfax runs one typed statement through `node --experimental-strip-types`. If that fails, `polyfax capabilities` and the workspace list TypeScript as unavailable, the planner is told so, and a TypeScript build stops at cycle 0 with exit 7.

### Model access

Prose planning and model-written units use the DeepSeek API. Set `DEEPSEEK_API_KEY` (or `DEEPSEEK_API`). Structured designs whose units are all deterministic need no key.

```bash
export DEEPSEEK_API_KEY=your-key
```

When neither variable is exported, `polyfax` reads them from a `.env` file in the current directory; `polyfax serve` also looks in the parent of `--projects-dir`. An exported variable is never overridden, and a `.env` key is not put into the environment of child processes. The workspace can also take a key for the running session (see Verifying your API key).

Every request is streamed. It gives up on a connection after 15 seconds, on a silent reply after 120 seconds and on one attempt after 15 minutes, and tries three times before the build ends with a provider error. An attempt that fails after the model started writing may still be billed by the provider, and is not in Polyfax's ledger.

A planner call on `deepseek-v4-pro` reasons before it answers, which can take minutes. The reasoning is not shown, stored or parsed; only the answer is. The planner asks for `low` reasoning effort: at the provider's default, `high`, one call on a large request can spend its whole output ceiling thinking. `POLYFAX_PLANNER_REASONING_EFFORT` accepts `low`, `high` or `max`. Its output ceiling is 16,384 tokens including the reasoning, raised once to 24,576 if the reply is cut off, and lowered (to no less than 6,144) when the daily allowance left cannot reserve that much. Every 10 seconds of a running call the log and the command line say so.

Each planner request opens with the attached files and active repository maps, byte for byte the same in every call of a session, so the provider's prompt cache can bill the repeated part at the cached rate.

Prices live in `polyfax_agent/pricing.json` and can be replaced with `--pricing FILE`.

### Optional: context-bundler and context-builder

With these two tools installed, repository work gains a code graph for planning and a recorded baseline. Without them Polyfax uses its own slicing and baseline code. `polyfax setup-tools` installs them; by hand the command is:

```bash
cargo install --git https://github.com/sys1own/context-bundler --rev e9d49f0e7f315c25344b6f56d8b9f44454d70b2b context-bundler context-builder
```

Bundling a GitHub repository into the workspace's Context Vault needs `context-bundler` and `git`.

They are found on `PATH` or in the directories above, or through `POLYFAX_CONTEXT_BUNDLER_BIN` and `POLYFAX_CONTEXT_BUILDER_BIN`.

---

## 6. Quick start without a model

Save this as `design.json`:

```json
{
  "title": "saturating add",
  "types": {
    "In": {"used": "int", "amount": "int", "limit": "int"},
    "Out": {"total": "int"}
  },
  "units": [{
    "name": "saturate",
    "language": "python",
    "signature": "saturate(In) -> Out",
    "emitter_kind": "NUMERICAL_MATH_KERNEL",
    "emitter_spec_jcs": "{\"numeric\":\"int\",\"outputs\":{\"total\":{\"op\":\"min\",\"args\":[{\"op\":\"add\",\"args\":[{\"var\":\"used\"},{\"var\":\"amount\"}]},{\"var\":\"limit\"}]}}}",
    "preconditions": ["input.used >= 0", "input.amount >= 0", "input.limit >= 0", "input.used <= 1000000", "input.amount <= 1000000"],
    "postconditions": ["output.total <= input.limit", "output.total >= 0"]
  }],
  "cases": [{
    "case_id": "c1", "unit": "saturate", "kind": "ok",
    "input_jcs": "{\"amount\":2,\"limit\":9,\"used\":1}",
    "expect_jcs": "{\"ok\":{\"total\":3}}"
  }]
}
```

```bash
polyfax run --design design.json
```

The run is certified at `TIER_1_FORMAL_CHECKED` and prints its run id and dossier path. Then, with that id:

```bash
polyfax audit RUN_ID
```

```bash
polyfax verify RUN_ID
```

---

## 7. Local web workspace

```bash
polyfax serve --projects-dir polyfax-projects
```

The command prints a link of the form `http://127.0.0.1:8000/?token=...`, followed by the projects directory and whether a DeepSeek key is configured. Open that exact link; `--open` does it for you, and `--port`, `--pricing` and `--host` are available. The page is served entirely from the installed package: no build step, no external scripts or fonts, and no network request leaves your machine from the browser.

### Planning chat first

The centre of the window is the planning chat. The composer has three modes.

| Mode | What happens |
|---|---|
| Planner | A conversation that drafts an Action Card. It never builds. A short or broad request (`Build a token-bucket rate limiter.`) gets a complete draft: the planner decides what was left open and lists each choice in the assumptions ledger, including the language when none was named, with up to three optional chips for other choices. It asks a question instead only when the request names nothing to build. Nothing runs until you approve the card. |
| Direct Builder | One planning pass. When defaults had to be inferred it stops at an amber assumptions card, before any build money is spent. |
| /Command | Zero-token commands, listed below. |

**Checks on the card.** The audit decides whether a design can be locked. It cannot tell that a locked expected value is wrong, so a card also carries checks that wait for you:

- **Rehearsal.** After the second reading below, and before a new draft is shown, the fast model writes a throwaway body for each unit from the contract alone, and it passes the same purity and leak checks as a build before it runs in the sandbox. It must agree with every case that reading confirmed, mended once if it does not. If it still does not, the contract may be unclear there, so the planner is asked once to reword that unit's spec. The new wording is kept only if the audit passes, a fresh second reading disputes no more of its cases than before, and a body written from it gives every confirmed answer; the card says which spec changed. Otherwise the contract stays as it was, the card warns you which cases, and that unit is left as drafted. Where the last body gave an answer a case could hold, the case also goes on the card as a check, with that answer offered as the second one: the case or the code may be wrong, and you decide. The body is also run on inputs the preconditions allow, looking for a postcondition it breaks, or for a state passed in that already breaks what every returned state must keep while no locked case says what becomes of it. The card's log shows such an input, and the planner is asked once to settle it: by a precondition that excludes it, or by an error code that refuses it, with new cases that are read a second time. The change is kept only if it excludes the input or names the code, every locked case still holds, the audit passes and a body written from it gives the confirmed answers; the card says what was added, or that the input is still unsettled. The host plants in it the faults the mutation audit will plant, and searches near the drafted cases for inputs that tell a faulty copy from the original. Such an input becomes a locked case only if the second reading, which sees neither the code nor its answer, gives the same one; otherwise it is dropped and nothing is asked of you. A drafted case that no reading confirmed, and that the body answers differently, is read again. Where the body as first written and the second reading agree against a drafted value, the value is corrected and the card says so. The body is then discarded: it is never saved or shown to the builder. It costs one or two cheap calls for each unit, more cases for the second reading, and local build time. Planting faults takes at most 15 seconds for each unit and 60 in all. It needs the second reading and the unit's toolchain, and it is not run for extensions, repository patches or imported designs. `POLYFAX_PLANNER_REHEARSAL=off` skips it.
- **Disputed cases.** After a draft passes the audit, a second model call answers every input the planner wrote a case for, without being shown the expected values. Where its answer differs, or it finds the specification does not decide, the planner gets one round at the disputed cases alone (`plan:reconcile`, the fast model with thinking on) to recompute a miscalculated checksum, sum or boundary value, or to change the input of a case that does not test what it was written to test. A corrected case replaces the drafted one only if another reading that is not shown its expected value agrees with it and the whole audit still passes; it keeps its ok or error-code outcome, and the card names it. Every dispute left over shows both answers, and the card reads `NEEDS DECISIONS` until you have answered it. An answer with an error code the unit does not declare is no reading of the case: it is asked for once more, still blind, and if it comes back the same way the dispute offers no second answer to use.
- **Predicates the types rule out.** Before any case is written, every precondition, postcondition and invariant is checked against the records its unit declares: a length read as `.length` or `.size`, a field the record does not have, a method, a slice or a function outside the predicate language is reported as `INVALID_PREDICATE_SYNTAX` with the form to use, and the design goes back to the contract drafter. A predicate that raises on a locked case, such as `xs[-1]` on an empty list with no guard, is reported as `PREDICATE_EVAL_ERROR`, a fault of the contract, and is never read as a wrong expected value. A drafted predicate that is code the evaluator cannot run, such as one calling `ord()` or `range`, goes back to the drafter once, without using up a drafting round; what still cannot be written, and any text that is not code at all, is listed on the card as not enforced.
- **Impossible postconditions.** A solver looks for an input the preconditions allow for which no output satisfies the postconditions. The planner is asked to fix this before it writes cases. If the unit declares no error to refuse such an input with, the card cannot be approved. Predicates the solver cannot express are reported as only partly checked.
- **Missing parts.** A language, command line or C ABI boundary that your request names and no unit provides. The planner is asked to add it first. This reads words, so it can be wrong in both directions.
- **Nothing to refuse.** The audit asks every model-written unit for at least two rejection cases. When a unit declares no error and none could be written, the planner is asked to give it a real rejection, such as a negative amount, and the card lists that as an assumption for you to approve.
- **An output with one value.** The audit wants an output field to differ between cases unless the spec says it never does. When new cases could not vary it and nothing else is open, the planner is asked once whether it has only one value. If so, that one sentence is added to the spec and listed as an assumption.

Correct or remove a disputed case on the card (**Correct**, **Use the second answer**, **Remove**), or accept a check as it is. A correction needs no model call, runs the whole audit again and gives the card new digests. Nothing is approved while a check is open, and a dispatched card lists what you decided for each one. Where removing a disputed case would leave its unit with too few cases for the audit, the button reads **Remove & replace**: one fast call drafts only what is missing, and a new case is taken as it stands only when the audit accepts it and a reading that does not see its expected value agrees. A card left short by any other edit offers **Draft replacement case**. These calls are told which values each short field already uses and how many new cases are needed at least, and think before answering. A drafted case whose blind reading differs but passes the audit is reconciled: where the reconciliation agrees with the reading, the reading's answer is taken, and otherwise the case goes on the card as disputed. Every case left out is named in the log with its reason. On the command line: `polyfax plan --session ID --correct CASE_ID='{"ok": {...}}'` or `--drop-case CASE_ID`, then `--accept-flag CHECK_ID` when you approve; `--approve-all` does not accept checks. The second call costs money and time; `POLYFAX_PLANNER_REVIEW=off` skips it, and the card says so. Independent calls to the planner run side by side, up to four, when the day's allowance covers their worst cases together. Where several calls share a long new prefix, the first goes alone so the others can reuse the provider's cache. Every call that works on a drawn contract opens with the same request and contract, and the blind re-read of a repaired case repeats the first reading and appends the new input. DeepSeek keeps a separate cache for each model and thinking setting, so the reconcile call, which thinks, does not reuse what the case drafter wrote. A draft design the audit cannot read at all is sent back before any case is written for it, up to twice per draft, without using up one of the three drafting rounds; everything wrong with it, including reserved names and missing parts, goes back together. A reply whose JSON or schema is the only fault is mended by the fast model, and every repeated call is shown in the log with its reason. A case reply that starts looping (runs of whitespace, the same text over and over, a list or a set of cases without end) is closed mid-stream. Its complete cases are kept when they are enough; otherwise it is asked for again at a little temperature, and then, for one unit alone, with reasoning. A case drafter that finds a declared error no input can cause says so, and the contract drafter is asked to remove it or widen the input. A declared error that two drafts of the cases never produce goes back to the contract drafter, who removes it or widens the input; a removal is listed among the assumptions you approve.

The **Action Card** sits inside the chat. It shows five audit badges (structure, bounds, solver, test cases, assumption list), the mode, languages and waves, the boundary contracts, the locked accepting and rejecting cases, an editable assumption list, a cost projection and a budget cap. Editing anything voids the card's digests and marks it `STALE_EDITED` until you press **Re-Audit Blueprint**. A build starts only when you press **Approve & Launch Builder**. A contradictory request shows a violet proof card with each conflicting set of clauses and no build. When the contradiction was read out of prose, one further model call first checks that the clauses are meant to hold together, so that ranges such as "cold up to 0, hot above 25" are not mistaken for one. When the planner drafts two sides of a language boundary that no value can satisfy, the difference goes back to it within the same bounded drafting rounds; the contradiction is dropped only if it answers that your request never stated those schemas and every name or value you did state is still there.

If a run ends because the code passed every locked case and still did so after deliberate changes (`ORACLE_INADEQUACY`, `LOW_EFF_MUTATION_SCORE`), the cases are too weak, not the code. The run card then offers **Enrich Oracles**. The planner is told which units were weak and which kinds of change survived (for example `'<' -> '<='`), never the code, and drafts further cases. It is also given the inputs on which the run's host refuted an earlier body, with the obligation each broke, so that guards added for them can be covered where the contract says what such an input gives. Where such an input shows that the contract never says what becomes of a state passed in, the planner is also asked once to settle it, by a precondition that excludes it or an error code that refuses it, on the same terms as in the rehearsal; the new card says what was added, and the unit is then written again. Nothing else of the contract changes. Locked cases are only added to: none is altered or removed. The enriched pack goes through the full audit on a new card with a new digest, and nothing is built until you press **Approve & Re-Verify**. Code already built is then checked against the new pack first, and a model is called again only for a unit that fails. Waves whose cases did not change are kept. The same step is `POST /api/v1/projects/{project_id}/enrich-oracles` (token required; optional body `{"run_id": "..."}`); the command line has no equivalent. Without different locked cases or a changed signature or precondition such a run is not resumable: the workspace offers no Resume or Retry button, and `polyfax resume` (exit 5) and the resume API (409) refuse before anything is reserved, naming the measured score, the threshold and the kinds of change that survived.

The resume button reads **Resume (0 Re-Buy)** only when at least one wave was committed, and **Retry Build** otherwise.

If the builder stops on a behaviour the specification does not decide, an **EscalationWitness** card shows the wave, a minimal reproduction and the digest of the waves already verified. Write your decision, approve the revision card it produces, and the run resumes without buying verified waves again. A revision that fails the audit goes back to the planner up to three times; if it still fails, the card says why and you can answer again.

### Growing a certified build

Once a project holds a certified build, the composer shows **Extend Build (vN → vN+1)**, selected by default, beside **New Project**. A follow-up sent in Extend Build stays in the same chat and changes the last certified build instead of starting over. The toggle is not offered while a build is running or paused on a question. Only builds made from scratch can be extended, not repository patches.

The planner is shown the certified design and writes only the change: units and types to add, modify or remove. The host merges that into the parent's design and audits the whole result. New cases are drafted and read a second time only for units whose contract is new or different. The card carries an **Extension Contract**:

| Group | Meaning |
|---|---|
| Pinned & reused | The parent's source is used byte for byte, with no model call to write it. `re-verify` marks a unit whose callee changed. |
| Modified (`~`) | Written again, with the reason: specification, signature, types, a new error code or callee, or a change downstream. |
| Added (`+`) / Removed (`-`) | New units with their language, lane and callees; dropped units. A unit that is still called cannot be removed. |

**What is reused, and what runs again.** Before planning, and again before building, the parent is audited from its own seals: one altered byte refuses with exit 6 (HTTP 422), and a run that did not certify refuses with exit 5 (HTTP 400), both before any model call. Each reused body must reproduce the certified source file exactly. Reused units are compiled into the new system and pass the same locked cases, mutation audit and fuzzer as new ones. Only the Dual Critic's evidence is carried over, and only when the source, the locked cases, everything the unit calls and the toolchain are unchanged; the dossier names the run it came from. A reused unit that no longer passes is repaired like any other, and the certificate lists it as rebuilt. The builder sees reused units as signatures with a one-line summary, and never sees the chat.

Every revision is its own sealed run with the digests of its parent. Earlier runs are not touched. An extension carries `changes.diff` against its parent, shown in the inspector and by `polyfax diff`, and its exported archive holds the complete system, so it audits and verifies without the parent. The `v1 | v2 | v3` switcher in the project bar chooses which revision the inspector shows; the chat stays on the latest.

From the command line, `polyfax plan --extend RUN_ID "add ..."` drafts the card, and `polyfax run --extend RUN_ID "add ..."` drafts it and pauses with exit 4; approve it with `polyfax run --session` as usual. The web API takes `extend_run_id` on `POST /api/v1/plan/chat` and `/api/v1/plan/direct`.

### Around the chat

- **Active project bar & auto-new projects.** Submitting a prompt when no project is open, or on a project whose run ended without a certified build to grow, creates and switches to a fresh project (keeping prior sealed runs untouched and linking follow-up provenance). A certified project is extended in place unless you choose New Project. The active project bar above the telemetry deck always shows the open project's name, ID, status, inline rename, and follow-up parent chip. Each project's Context Vault is isolated under its own `.polyfax/` directory: unrelated projects in `--projects-dir` contribute zero tokens to the planner unless explicitly attached.
- **Left rail** (`Ctrl+B`). Projects with search and a verdict filter, Trash with Undo, and a link mode for `@project:ID` references: Auto opens the project, Resume continues its checkpoint, Iterate starts a child project from its first request (and explicitly attaches a certified parent into the child's Context Vault so you can preview, mute, or remove it), Ask prints its state from disk. The ID may be shortened to its first six or more characters, as the list shows it; a prefix that two projects share is refused. A message that starts with such a tag is looked up on disk first, and the tag itself is never sent to the planner. Text after it is sent only in Iterate mode, to the child project. Below it, the collapsible Project Context Vault panel, described next.
- **Telemetry deck.** The controller stage strip, phase badge and phase-separated clock (`Plan MM:SS` vs `Build MM:SS`), waves, gate pips, progress, KV-cache hit rate, spend, and Pause, Stop and Resume. Pause takes effect at the next unit boundary; Stop also abandons a model call in flight (the provider may still bill the tokens it had produced) and kills any compile, test, mutant or fuzzer run in flight. While a wave is verified, the log names the stage it is in (compiling, locked cases, mutation audit with a mutant count, fuzzer). The log below it records the start of a run immediately, and a reload replays the history without duplicate rows. A planner request is run beside the HTTP request that asked for it and collected with short requests, so a reverse proxy does not have to hold one open for the minutes it can take (`Prefer: respond-async` on the `/api/v1/plan/*` and enrichment endpoints; without it they answer in the same request). During a long model call or compile, one log row says how long it has been waiting. If the live stream stalls without closing, the page notices that the server has newer rows and fetches them with an ordinary request.
- **A run that ends is shown as ended.** If a proxy drops the event stream, the page reconnects on its own, and while a build is running it also asks for the run's status every 8 seconds. Pause or Stop on a run that has already finished reloads it and says how it ended. A build that dies on an unexpected error is logged with its traceback in the server's terminal, recorded as `RUN_FAILED` and can be resumed if the builder had got as far as storing its design.

### Per-project Context Vault and explicit project attachment

The lower part of the left rail is a collapsible, **project-scoped** Context Vault stored strictly inside the active project's `.polyfax/planner_store/` directory. Switching or creating projects immediately switches the vault view so unrelated projects never leak into one another. Its header shows the active project's loaded sources and active token budget, for example `1 file · 1 project · 1 repo · 4.1k / 24k tok` or `Empty`, and it remembers whether you left it open. The `+ File`, `+ Repo`, and `+ Project` buttons in the composer open it at the matching tab. It has four sources:

| Tab | What it adds |
|---|---|
| GitHub | A compacted map of a public repository, sealed with BLAKE3 in this project's Context Vault. |
| Files | Markdown, PDF, OpenAPI or JSON Schema, CSV or code files (2 MiB each; a file containing a secret is refused). |
| Local | A repository on this computer to patch (brownfield mode). |
| Projects | Explicitly attach any other verified, non-trashed, non-tampered Polyfax project from `--projects-dir` into this project's Context Vault. |

**Attaching verified projects (UI, REST API, and CLI).** In the **Projects** tab, pick any other certified project and click **Attach** (or pass repeatable `--attach-project PROJECT_DIR_OR_ID` on `polyfax plan` / `polyfax run`). Polyfax verifies the source run with `audit_run`, builds a compact, secret-scrubbed contract summary (title, run ID, verdict/tier, languages, key types, and unit signatures/specs; bounded to 1,500 tokens per project, zero raw chat history, strictly non-transitive), seals it with BLAKE3, and stores it in the current project's vault. Each attached project card supports **In Planner** (mute/restore), **Preview** (exact summary and BLAKE3 digest), and **Remove** (detaches without touching the source project). If a source project is later trashed or tampered with, it is flagged in the vault and automatically excluded from planner prompts.

**Bundling a public repository.** Paste `https://github.com/owner/repo`, optionally ending in `/tree/branch-or-tag`, choose a profile and press **Bundle**. The server clones it shallowly into a temporary directory, measures it, runs `context-bundler bundle --no-llm` with a budget scaled to its size, stores the map and deletes the clone. No model is called and nothing from the repository is executed.

The size estimate is the bytes of readable source and documentation divided by four. Binaries, lockfiles, vendored and build directories, minified files and files over 512 KiB are left out.

| Raw tokens | Tier | Budget (Auto) |
|---|---|---|
| under 12,000 | tiny | 45% of the raw size, held between 1,500 and 4,000; never above the raw size, never below 1,200 |
| 12,000 to 50,000 | small | 4,000 to 8,000 |
| 50,000 to 200,000 | medium | 8,000 to 16,000 |
| 200,000 to 800,000 | large | 16,000 to 24,000 |
| over 800,000 | very large | 24,000 to 32,000 (reached at 3.2 million) |

Budgets rise in a straight line inside each tier, so a bigger repository never gets a smaller one. **Compact** multiplies the budget by 0.65 (never below 1,200) and **Detailed** by 1.35 (never above 40,000).

Each vault card shows the repository, commit, tier, compacted tokens against budget and compression ratio. **In Planner** mutes or restores it, **Preview** shows the stored map with its BLAKE3 digest, and **Remove** deletes it. The record beside each map is sealed too: an altered entry is shown as tampered, is not given to the planner, and can only be removed. An entry stored by a version that did not seal records is treated the same way but labelled as such; bundle the repository again. Bundling the same repository and branch again replaces its map. A vault holds up to 12 repositories and up to 12 attached projects.

**What the planner sees.** Active attached project summaries and active repository maps open the planner's static prompt prefix in deterministic ID order, sharing a bounded pool of 24,000 tokens (up to 6,000 tokens for attached projects, remainder for repository maps) so provider KV-cache reuse stays high and planner input caps are never blown. The Plane 2 builder never reads the vault or attached projects: only the design on a card you approve crosses to it.

**What is accepted.** Only public `https://github.com` addresses. Other hosts and schemes, embedded credentials, query strings and option-like names are refused. git runs without a shell, without your git configuration or credentials and without prompts, is stopped after 60 seconds, and a repository over 250 MB is refused. The map is screened before it is stored: temporary paths are removed, and strings shaped like secrets or home directory paths are masked. The clone needs network access from the computer running `polyfax serve`; the browser itself still talks only to that server.

### Engineering inspector (`Ctrl+I`)

| Tab | Contents |
|---|---|
| Waves & Code | Each dependency wave and unit with how it was produced and its gates, a read-only file viewer and the unified `changes.diff`. |
| Dossier (0x16) | The sealed dossier with its tier and certificate digest. |
| Arch Spec | The unsealed description, framed in amber so it is not mistaken for evidence. Refreshing it is a metered model call. |
| Primal–Dual | Gates, mutation scores, the locked oracle pack, counterexamples, proof clauses, progress log and billing chain. |
| Audit & Export | A live `polyfax audit`, a rebuild and re-check, the detected toolchain, and leak-scanned exports: verified archive, `changes.diff`, or staged merge-back. |

A sealed file that has been altered by one byte makes audit, evidence, diff, verify and export refuse with HTTP 422. The project is then listed under a security halt, and neither the run view nor an `@project:ID` question in Ask mode reports anything read from that run.

### Terminal (``Ctrl+` ``)

A real shell in a drawer at the bottom, opened in the current project directory, with shortcuts for `polyfax audit`, `git status` and changing directory when you switch projects. Variables whose names look like credentials, including the DeepSeek key and the access token, are removed from its environment. That does not hide files: the shell can read a `.env` like any other file of yours.

### Slash commands

These read local state only and cost nothing.

| Command | Effect |
|---|---|
| `/status` | Print the run state from disk. |
| `/audit` | Re-check every seal. |
| `/verify` | Rebuild the sealed code and rerun its locked checks. |
| `/dossier`, `/spec`, `/waves`, `/diff`, `/export` | Open the matching inspector view. |
| `/terminal` | Open or close the terminal. |

### Who can reach it

The workspace includes a shell, so treat the printed link like a password. Every API call and the terminal socket require the per-launch token, the server answers only to a localhost `Host` header, and any request carrying a foreign `Origin` is refused, reads included. Set `POLYFAX_WEB_TOKEN` to choose the token yourself. The terminal runs as the same user as the server: removing credential variables is hygiene, not isolation, and that shell can read any file the user can. Do not expose the port to a network.

Two options, both off by default, widen the address check for hosted environments. The token stays required.

| Option | Also answers to |
|---|---|
| `--allow-cloud-preview` | Subdomains of `cloudshell.dev`, `colab.googleusercontent.com` and `colab.dev`. |
| `--allow-origin URL` | One reverse proxy origin, `http(s)://host[:port]`. Repeat it for more. |

With either one, the server also refuses API calls that the browser marks as coming from another site, asks the terminal socket for a ticket that only its own page can read, and lets the page open `wss:` connections to those addresses only. Use them only behind a proxy that authenticates you.

Spending limits: the planner has its own daily allowance of 1.50 USD, each run has the cap you approve (kept across reloads and resumes), and `POLYFAX_WEB_MAX_RUN_USD` sets the largest cap the server accepts (2.00 USD by default).

---

## 8. Command reference

Global options come before the command: `--project DIR` (where `.polyfax/` lives), `--pricing FILE`, `--version`.

| Command | What it does |
|---|---|
| `polyfax plan [REQUEST]` | Draft or revise an Action Card. Never builds. Options: `--extend RUN_ID`, `--session`, `--answer`, `--edit`, `--design`, `--file`, `--repo`, `--examples`, `--acceptance-test DEST=FILE`, `--correct CASE_ID=JSON`, `--drop-case`, `--planner-model`, `--cases-model`, `--planner-daily-cap`, `--json`. |
| `polyfax run [REQUEST]` | Build an approved card. A prose request, or a design with assumptions, pauses first with exit 4. Options: `--extend RUN_ID`, `--session`, `--design`, `--file`, `--repo`, `--examples`, `--acceptance-test`, `--approve-blueprint`, `--approve-assumptions`, `--assumption`, `--approve-all`, `--accept-flag`, `--budget` (default 0.5 USD), `--hidden-cases`, `--planner-model`, `--cases-model`, `--planner-daily-cap`, `--json`. |
| `polyfax resume RUN_ID` | Continue a checkpointed run. Options: `--answer`, `--approve-blueprint`, `--approve-assumptions`, `--assumption`, `--approve-all`, `--accept-flag`, `--budget` (keeps or raises the cap; a lower value is refused), `--planner-model`, `--cases-model`, `--planner-daily-cap`, `--json`. |
| `polyfax audit TARGET` | Check every seal of a run (id or directory). Exit 0 or 6. |
| `polyfax verify TARGET` | Audit, then rebuild the sealed code and rerun its locked checks. |
| `polyfax diff TARGET` | Print the patch of a repository run or of an extension against its parent, or the file list of a new build. |
| `polyfax export TARGET --mode archive\|patch\|merge` | Deliver a certified run. `--out` names the archive or patch directory; `--target` names the repository to merge into. |
| `polyfax serve` | Run the local web workspace. Options: `--projects-dir`, `--provider`, `--pricing`, `--host`, `--port`, `--open`, `--allow-cloud-preview`, `--allow-origin URL`, `--auto-setup`, `--planner-model`, `--cases-model`, `--planner-daily-cap`. |
| `polyfax setup-tools` | Find the build tools and install the missing ones. Options: `--check-only`, `--no-system`. Exit 0 or 7. |
| `polyfax capabilities` | Report languages, emitters, detected tools, sandbox backend and exit codes as JSON. |

A prose request goes through approval:

```bash
polyfax plan "A token-bucket limiter in Rust: refuse when fewer tokens remain than requested."
```

The card prints a session id and two digests. After reading it:

```bash
polyfax run --session SESSION --approve-blueprint DIGEST --approve-assumptions DIGEST --approve-all --budget 0.25
```

`--examples` and `--hidden-cases` each take a JSON list. An example entry has `unit`, `kind` (`ok` or `nok`), `input` and `expect`; a hidden entry has `unit`, `input` and `expect`, where `expect` is `{"ok": ...}` or `{"err": "CODE"}`.

With `--design`, `--examples` adds cases to a new build and `--acceptance-test` adds test files to a repository patch. A duplicate case id or test path, a destination outside the repository, or a flag the build would not check (`--examples` on a repository patch, `--acceptance-test` on a new build) is refused with exit 5.

A unit whose preconditions no input can satisfy is a contradiction in the specification: it is certified as infeasible (exit 2) before anything is built. A prose request that names a target language this host cannot build is refused before any model call (exit 7, HTTP 422).

### Repository patches

`--repo DIR` plans a patch to existing Rust or Python code. The repository's own tests must pass before anything changes, or the run stops with `BASELINE_TESTS_FAILING` (exit 5) before any model call. Existing tests must keep passing, files outside the patch must stay byte-identical, and the result is delivered as `changes.diff` (checked with `git apply --check`) or merged in an all-or-nothing step that refuses if the target changed meanwhile.

### Cost control

The build cap is stored with the run and survives resume. A closing reserve (the larger of 0.04 USD and 10%) is held back for the final checks. Planning has its own allowance, 1.50 USD per UTC day and project by default (`--planner-daily-cap` or `POLYFAX_PLANNER_DAILY_CAP_USD`). Before each call the worst case (no cache reuse, full output ceiling) is reserved; afterwards it is settled to real usage, with cached input at the cached rate. A call that would cross the allowance is refused before anything is sent.

---

## 9. Sandbox and fallbacks

Build and test commands run with an allowlisted program set, argument vectors with no shell, and resource limits. Secret-named environment variables are dropped. Neither `.git`, `.env` nor any `.env.*` file is copied into the work tree; the templates `.env.example`, `.env.sample` and `.env.template` are. A secret found in any copied file halts a repository patch (exit 6) before the repository's code runs.

| Backend | When used | What it isolates |
|---|---|---|
| `BWRAP` | `bwrap` 0.12.0 or newer is installed | Read-only root, private `/tmp`, no network. |
| `HOST_SCRUBBED_RLIMIT` | Otherwise | Scrubbed environment and resource limits, and no network where `unshare` is permitted. **It is not a filesystem boundary.** |

Use `bwrap`, a container or a virtual machine when the request or the repository is not one you trust. `polyfax capabilities` shows which backend is active, and every dossier records it.

---

## 10. Limits

- A certificate is about the approved card. It cannot show that the card is what you meant. Read it before approving.
- An extension reuses source, not judgement: what counts as a change is decided by the merged design, and a change to a shared type rewrites every unit that uses it.
- Tier 2 is testing evidence. Inputs that no case, mutant, fuzzer or critic tried are not covered.
- Formal proof is limited to integer numeric kernels. Kani and other verifiers are detected but not used.
- Mutation testing uses the built-in syntax-tree mutator. `mutmut`, `cargo-mutants`, Stryker, Mull and Gremlins are not wired in. A unit with nothing to mutate gets no score and cannot exceed Tier 3.
- A surviving mutant that behaves identically on all probe inputs is treated as equivalent and left out of the score.
- The `active` gate checks that cases exist for a unit; it does not measure branch coverage. Perturbation testing for lookup tables is limited to the syntax-tree check and the fuzzer.
- Repository patches support Rust and Python only, certify at Tier 3, and report mutation scores as advisory. Wire-type and call-edge measurements apply to new builds only.
- The Python to Rust bridge uses a plain C ABI with `ctypes`, not PyO3, and requires identical input and output types.
- The mutation audit counts only faults caught by a test expectation, not by a crash. Where a `+` is visibly a string concatenation (a literal or a string conversion on either side), the planted faults reorder or drop a part, so they give wrong strings that the locked cases must notice. A concatenation of two plain variables looks like addition in the syntax tree, still gets the minus-sign fault, and can fail this gate with correct code (exit 1).
- Seals are digests without a secret key. They expose any edit that does not also recompute them, but someone who can write to the whole project directory can reseal it consistently.
- A leak scan cannot know every secret. It looks for key and token shapes, secret-named assignments (quoted, or bare in `.env` style) and host paths.
- The terminal removes credential variables but is not a sandbox.
- A vaulted repository map is text written by strangers that enters the planner's prompt. The prompt tells the planner not to follow instructions in it, which cannot be guaranteed: read the card before approving it. The maps are context, not verified facts about the repository.
- There is no gVisor or container launcher and no Windows support.
- Running under `HOST_SCRUBBED_RLIMIT` does not lower the tier. Check the backend recorded in the dossier.

---

## 11. Repository layout

| Path | Contents |
|---|---|
| `crates/polyfax-ir/` | Rust engine for RFC 8785 canonical JSON and domain-separated BLAKE3 seals. |
| `polyfax_agent/schemas/`, `storage/` | Data contracts, seals, SQLite state. |
| `polyfax_agent/sandbox/`, `toolchain/` | Command sandbox, Z3 worker, tool detection. |
| `polyfax_agent/verify_core/` | Gates, mutation audit, fuzzer, prover, leak scanner; byte-locked by `FROZEN_CORE.lock`. |
| `polyfax_agent/overlay/`, `emitters/`, `contracts/`, `consistency/` | Wave harness, language backends, upstream tool bridge, specification audit. |
| `polyfax_agent/governance/` | Budget, refutation ledger, progress and search, run audit and the parent checks of an extension. |
| `polyfax_agent/control/`, `planner/` | Builder and planner, including GitHub ingestion and the Context Vault. |
| `polyfax_agent/docs_writer/`, `export/`, `cli.py` | Dossier and audit, delivery, command line. |
| `polyfax_agent/service/` | Headless projects, planning, the Context Vault, runs, event stream and terminal sessions. |
| `polyfax_agent/web/` | HTTP, server-sent events and WebSocket layer over `service/`. |
| `polyfax_agent/static/` | The workspace page, styles, scripts, emblem and vendored `marked` and KaTeX. |
| `tests/` | Offline and live suites. |
| `docs/` | Specifications, blueprints, the live verification report and brand assets. |

Run state lives in `.polyfax/` in your project directory: `state.sqlite`, `planner.sqlite`, `planner_store/` and `runs/RUN_ID/`. Each workspace project keeps its own `.polyfax/` under the `--projects-dir`.

After any change to `verify_core/`, the lock must be rewritten, and runs certified by the earlier core will no longer audit. The workspace lists such an intact run under "Earlier core", not as tampered; build it again to certify it. A run paused by a version that did not yet seal checkpoints can be opened but not resumed.

Rewrite the lock with:

```bash
python -m polyfax_agent.verify_core.frozen --write
```

---

## 12. Tests

```bash
pip install -e ".[dev]"
```

Offline, with no model call and no cost:

```bash
cargo test --release --manifest-path crates/polyfax-ir/Cargo.toml
```

```bash
pytest -m "not live"
```

```bash
ruff check polyfax_agent tests
```

```bash
ls polyfax_agent/static/*.js | xargs -n1 node --check
```

Live, against the real DeepSeek API, under a ceiling of 2 USD:

```bash
pytest tests/test_live_polyfax_deepseek.py -m live -v
```

Recorded results are in [docs/audit/LIVE_BASE_VERIFICATION_REPORT.md](docs/audit/LIVE_BASE_VERIFICATION_REPORT.md).

---

## License

MIT. See [LICENSE](LICENSE).
