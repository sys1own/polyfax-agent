"use strict";
/* The five inspector tabs. Everything from the server is inserted as text nodes; the one HTML sink is the
   Markdown renderer, which escapes raw HTML, images and links. */
(function (root) {
  const F = root.PolyfaxFormat;
  const $ = (id) => document.getElementById(id);

  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  }

  const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  let renderer = null;
  function markdownRenderer() {
    if (renderer) return renderer;
    renderer = new window.marked.Renderer();
    // marked 12 passes strings; later versions pass tokens. Both are reduced to escaped text.
    const textOf = (value, fallback) => (typeof value === "object" && value !== null ? value.text || value.href || "" : fallback || value || "");
    renderer.html = (html) => escapeHtml(textOf(html));
    renderer.image = (href, _title, text) => escapeHtml(textOf(href, text));
    renderer.link = (href, _title, text) => escapeHtml(textOf(href, text));
    return renderer;
  }

  // \( \), \[ \] and $$ $$ outside code. A single $ stays a dollar sign because reports quote USD.
  function markdown(target, source) {
    const tag = `pfm${Math.random().toString(36).slice(2, 10)}`;
    const math = [];
    const protectedText = String(source || "").split(/(```[\s\S]*?```|`[^`\n]*`)/).map((part, index) => (index % 2 ? part
      : part.replace(/\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)/g, (_m, a, b, c) => {
        math.push({ source: a || b || c, display: c === undefined });
        return `${tag}${math.length - 1}x`;
      }))).join("");
    target.innerHTML = window.marked.parse(protectedText, { renderer: markdownRenderer(), mangle: false, headerIds: false });
    for (const table of target.querySelectorAll("table")) {
      const wrap = el("div", "table-wrap");
      table.replaceWith(wrap);
      wrap.append(table);
    }
    // Digests may break anywhere; words and names may not.
    for (const cell of target.querySelectorAll("td")) if (/\S{32,}/.test(cell.textContent)) cell.classList.add("long");
    if (!math.length) return;
    const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) if (walker.currentNode.textContent.includes(tag)) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const parts = node.textContent.split(new RegExp(`${tag}(\\d+)x`));
      node.replaceWith(...parts.map((part, index) => {
        if (!(index % 2)) return document.createTextNode(part);
        const span = el("span");
        const item = math[Number(part)];
        window.katex.render(item.source, span, { displayMode: item.display, throwOnError: false, strict: "ignore", trust: false });
        return span;
      }));
    }
  }

  function table(headers, rows) {
    if (!rows.length) return el("p", "muted", "None recorded.");
    const head = el("tr", "", ...headers.map((h) => el("th", "", h)));
    const body = rows.map((row) => el("tr", "", ...row.map((cell) => el("td", typeof cell === "number" ? "num" : "", cell instanceof Node ? cell : String(cell)))));
    return el("div", "table-wrap", el("table", "", el("thead", "", head), el("tbody", "", ...body)));
  }
  const isUnitFile = (path) => /(^|\/)units\//.test(path);
  const section = (title, ...children) => el("div", "section", el("h3", "micro-label", title), ...children);

  const state = { ctx: null, run: null, tab: "waves", view: "file", file: null, live: { stages: {} }, token: 0 };

  // ---- waves and code ------------------------------------------------------------------------------------

  function wavesOf(run, design) {
    if (run && run.waves && run.waves.length) return run.waves;
    const units = (design && design.units) || [];
    const names = new Set(units.map((u) => u.name));
    const placed = new Set();
    const waves = [];
    while (placed.size < units.length) {
      let wave = units.filter((u) => !placed.has(u.name) && (u.callees || []).every((c) => placed.has(c) || !names.has(c))).map((u) => u.name);
      if (!wave.length) wave = units.filter((u) => !placed.has(u.name)).map((u) => u.name);
      waves.push(wave);
      wave.forEach((n) => placed.add(n));
    }
    return waves;
  }

  function laneBadge(unit, run) {
    const evidence = ((run && run.units) || []).find((u) => u.name === unit.name);
    if (evidence && evidence.source === "reused") return el("span", "badge ok", "Reused");
    if (evidence && evidence.lane === "VERBATIM_PINNED") return el("span", "badge", "Verbatim");
    if (unit.emitter_kind) return el("span", "badge ok", "Emitter");
    const calls = (run && run.calls) || state.live.calls || [];
    const pro = calls.some((c) => c.model && c.model.includes("pro") && String(c.label || "").includes(unit.name));
    return el("span", pro ? "badge proof" : "badge live", pro ? "Pro" : "Flash");
  }

  function gateDots(wave) {
    const committed = state.live.committed && state.live.committed.has(wave);
    const stages = committed ? 6 : state.live.stages[wave];
    const failed = !committed && state.live.failed && state.live.failed.has(wave);
    const dots = el("span", "gate-dots");
    for (const gate of state.ctx.gates()) {
      const dot = el("i", "");
      if (stages >= gate.stage) dot.className = "pass";
      else if (failed && stages !== undefined && gate.stage === nextStage(stages)) dot.className = "fail";
      dot.title = `${gate.id} ${gate.label}`;
      dots.append(dot);
    }
    return dots;
  }
  const nextStage = (passed) => (state.ctx.gates().find((g) => g.stage > passed) || {}).stage;

  function renderWaves() {
    const design = state.ctx.design();
    const run = state.run;
    const grid = $("wave-grid");
    grid.textContent = "";
    const units = new Map(((design && design.units) || []).map((u) => [u.name, u]));
    const waves = wavesOf(run, design);
    if (!units.size) {
      grid.append(el("p", "muted", "Kahn waves appear here once a card is drafted."));
      return;
    }
    waves.forEach((names, index) => {
      const committed = (state.live.committed && state.live.committed.has(index)) || (run && (run.completed_waves || []).includes(index));
      if (committed) { state.live.committed = state.live.committed || new Set(); state.live.committed.add(index); }
      const card = el("div", committed ? "wave committed" : "wave",
        el("div", "wave-head", el("span", "micro-label", `Wave ${index}`), el("span", `badge ${committed ? "ok" : ""}`, committed ? "committed" : "pending")));
      for (const name of names) {
        const unit = units.get(name) || { name, language: "" };
        card.append(el("div", "blu", el("span", "name", name), el("span", "muted", unit.language || ""), laneBadge(unit, run), gateDots(index)));
      }
      grid.append(card);
    });
  }

  function codeLines(text, diff) {
    const view = $("code-view");
    view.textContent = "";
    const lines = String(text).replace(/\n$/, "").split("\n");
    let number = 0;
    for (const line of lines) {
      let kind = "";
      let label = "";
      if (diff) {
        const hunk = /^@@ -\d+(?:,\d+)? \+(\d+)/.exec(line);
        if (hunk) { kind = "hunk"; number = Number(hunk[1]) - 1; }
        else if (/^(diff |index |\+\+\+|---|new file|deleted file)/.test(line)) kind = "meta";
        else if (line.startsWith("+")) { kind = "add"; number += 1; label = number; }
        else if (line.startsWith("-")) kind = "del";
        else { number += 1; label = number; }
      } else { number += 1; label = number; }
      view.append(el("div", `line ${kind}`, el("span", "ln", String(label)), el("span", "", line || " ")));
    }
  }
  const placeholder = (text) => { const view = $("code-view"); view.textContent = ""; view.append(el("div", "placeholder", text)); };

  async function openFile(path) {
    state.file = path;
    for (const button of $("file-tree").querySelectorAll("button")) button.classList.toggle("active", button.dataset.path === path);
    try {
      const file = await state.ctx.api(`${state.ctx.runUrl()}/file?path=${encodeURIComponent(path)}`);
      if (file.binary) placeholder("Binary file.");
      else codeLines(file.text, false);
    } catch (error) { placeholder(error.message); }
  }

  async function renderCode(token) {
    const tree = $("file-tree");
    const badge = $("identity-badge");
    badge.hidden = true;
    if (!state.run || !state.run.sealed) {
      tree.textContent = "";
      placeholder(state.run && state.run.active ? "The verified workspace appears when the run is sealed." : "No verified code yet.");
      return;
    }
    try {
      const listing = await state.ctx.api(`${state.ctx.runUrl()}/files`);
      if (token !== state.token) return;
      tree.textContent = "";
      let folder = null;
      // Synthesized units first, generated scaffolding after them.
      const ordered = [...listing.files].sort((a, b) => Number(isUnitFile(b.path)) - Number(isUnitFile(a.path)));
      for (const file of ordered) {
        const slash = file.path.lastIndexOf("/");
        const dir = slash >= 0 ? file.path.slice(0, slash) : "";
        if (dir !== folder) { folder = dir; if (dir) tree.append(el("li", "dir", `${dir}/`)); }
        const button = el("button", dir ? "nested" : "", el("span", "", file.path.slice(slash + 1)),
          el("span", `badge ${file.status === "unchanged" ? "" : "ok"}`, file.status));
        button.type = "button";
        button.dataset.path = file.path;
        button.addEventListener("click", () => { setView("file"); openFile(file.path); });
        tree.append(el("li", "", button));
      }
      if (listing.extension && state.run.extension) {
        const version = state.run.extension.lineage.revision_number;
        const touched = listing.files.filter((f) => f.status !== "unchanged").length;
        badge.hidden = false;
        badge.textContent = `v${version - 1} \u2192 v${version}: ${touched} file(s) changed`;
        badge.className = "badge proof";
      }
      if (listing.brownfield) {
        badge.hidden = false;
        badge.textContent = `untouched_byte_identity ${Number(listing.untouched_byte_identity).toFixed(3)}`;
        badge.className = `badge ${listing.untouched_byte_identity === 1 ? "ok" : "bad"}`;
      }
      if (!listing.files.length) { placeholder("This run produced no code."); return; }
      if (state.view === "diff") {
        const diff = await state.ctx.api(`${state.ctx.runUrl()}/diff`);
        if (token !== state.token) return;
        const chunks = diff.diff.split(diff.extension ? /^(?=diff --git )/m : /^(?=--- )/m);
        chunks.sort((a, b) => Number(/^\+\+\+ b\/.*units\//m.test(b)) - Number(/^\+\+\+ b\/.*units\//m.test(a)));
        codeLines(chunks.join(""), true);
      } else {
        const paths = ordered.map((f) => f.path);
        const preferred = paths.includes(state.file) ? state.file : paths.find((p) => !/__init__|mod\.rs/.test(p)) || paths[0];
        await openFile(preferred);
      }
    } catch (error) {
      tree.textContent = "";
      placeholder(error.status === 422 && !F.staleCore(error) ? `TAMPERED: ${error.message}` : error.message);
    }
  }

  function setView(view) {
    state.view = view;
    for (const button of $("code-mode").querySelectorAll("button")) {
      button.classList.toggle("active", button.dataset.view === view);
      button.setAttribute("aria-checked", String(button.dataset.view === view));
    }
  }

  // ---- documents -----------------------------------------------------------------------------------------

  async function renderDossier(token) {
    const banner = $("seal-banner");
    const doc = $("dossier-doc");
    doc.textContent = "";
    banner.className = "seal-banner";
    banner.textContent = "";
    if (!state.run || !state.run.sealed) { banner.textContent = "No sealed dossier yet."; return; }
    try {
      const data = await state.ctx.api(`${state.ctx.runUrl()}/documents/dossier`);
      if (token !== state.token) return;
      const run = state.run;
      banner.classList.add(run.exit_code === 0 ? "ok" : run.exit_code === 2 ? "proof" : "warn");
      banner.append(el("strong", "", "[SEALED \u00B7 BLAKE3 0x16]"));
      banner.append(el("span", `badge ${run.exit_code === 0 ? "ok" : run.exit_code === 2 ? "proof" : "warn"}`,
        run.exit_code === 0 ? run.tcb_tier || "CERTIFIED" : run.exit_code === 2 ? "SPEC_INFEASIBILITY_CERTIFIED" : "NOT CERTIFIED"));
      if (run.certificate_digest_0x0c) banner.append(el("span", "mono", `BuildCertificate 0x0C ${F.digest(run.certificate_digest_0x0c)}`));
      banner.append(el("span", "mono", `manifest 0x15 ${F.digest(data.manifest_digest_0x15)}`));
      markdown(doc, data.text);
    } catch (error) {
      banner.classList.add("bad");
      banner.textContent = error.status === 422 && !F.staleCore(error) ? `TAMPERED: ${error.message}` : error.message;
    }
  }

  async function renderSpec(token) {
    const doc = $("spec-doc");
    $("spec-refresh").disabled = !state.run || !state.run.sealed;
    doc.textContent = "";
    if (!state.run || !state.run.sealed) { doc.append(el("p", "muted", "The note is written when a run is sealed.")); return; }
    try {
      const data = await state.ctx.api(`${state.ctx.runUrl()}/documents/spec`);
      if (token === state.token) markdown(doc, data.text);
    } catch (error) { doc.append(el("p", "notice warn", error.message)); }
  }

  // ---- primal-dual ---------------------------------------------------------------------------------------

  async function renderPrimal(token) {
    const body = $("primal-body");
    body.textContent = "";
    const run = state.run;
    if (!run) { body.append(el("p", "muted", "Oracles, counterexamples and the ledger appear with a run.")); return; }
    let evidence;
    try { evidence = await state.ctx.api(`${state.ctx.runUrl()}/evidence`); } catch (error) { body.append(el("p", "notice warn", error.message)); return; }
    if (token !== state.token) return;
    const proofs = (run.certificates || []).filter((c) => c.mus_clause_ids);
    if (proofs.length) {
      body.append(section("Proof of infeasibility", ...proofs.map((proof) => el("div", "card proof",
        el("div", "card-head", el("strong", "", proof.prover_backend), el("span", "badge proof", "UNSAT CORE")),
        el("ul", "clauses", ...proof.mus_clause_ids.map((id) => el("li", "", F.clause(run.design && run.design.constraints, id))))))));
    }
    const gates = Object.entries(run.gate_results || {});
    if (gates.length) body.append(section("Certification gates", table(["Gate", "Result"], gates.map(([g, ok]) => [g, el("span", `badge ${ok ? "ok" : "bad"}`, ok ? "pass" : "fail")]))));
    const mutation = Object.entries(run.mutation || {});
    body.append(section("Mutation adequacy", table(["Unit", "Mutants", "Kills", "EffMS", "SPR"], mutation.map(([name, m]) => [
      name, m.total, m.contract_kills, m.eff_ms === null ? "unmeasured" : Number(m.eff_ms).toFixed(3),
      m.spr === null || m.spr === undefined ? F.DASH : Number(m.spr).toFixed(3)]))));
    const pack = evidence.oracle_pack || {};
    const inventory = Object.entries(pack.declared_test_inventory || {}).map(([unit, total]) => `${unit} ${total}`);
    if (inventory.length) body.append(section("LockedOraclePack (0x0B)",
      el("p", "muted", `Sealed before any code was written. Authority ${pack.source_of_authority || F.DASH}. Declared cases: ${inventory.join(", ")}.`),
      el("div", "doc", el("pre", "", el("code", "", JSON.stringify(pack, null, 1).slice(0, 6000))))));
    body.append(section("Blind Dual Critic and fuzzer counterexamples (0x13)", table(["Source", "Input", "Violates"],
      evidence.witnesses.map((w) => [w.source, el("span", "mono", w.input_jcs.slice(0, 80)), w.violated_id]))));
    body.append(section("Rung-0 exclusion ledger (0x26)", table(["MEP", "Directive"],
      evidence.refutations.map((r) => [el("span", "mono", F.digest(r.mep_id)), r.directive.slice(0, 160)]))));
    body.append(section("MOME niches", table(["Cell", "Node", "Objectives"],
      evidence.niches.map((n) => [n.cell, el("span", "mono", String(n.node_id).slice(0, 16)), el("span", "mono", String(n.objectives).slice(0, 60))]))));
    const log = el("div", "doc");
    body.append(section("PROGRESS_LOG.md", log));
    body.append(section("billing_hash_chain", el("p", "muted", "Hash chain recomputed on load."), table(
      ["#", "Role", "Model", "Prompt", "Cached", "Out", "USD", "Hash"],
      evidence.ledger.map((r) => [r.seq, r.role.replace("role", "R"), r.model.replace("deepseek-", ""), r.prompt_tokens, r.cached_tokens,
        r.completion_tokens, F.usd(r.usd), el("span", "mono", F.digest(r.entry_hash))]))));
    try {
      const progress = await state.ctx.api(`${state.ctx.runUrl()}/documents/progress`);
      if (token === state.token) markdown(log, progress.text || "Nothing logged yet.");
    } catch (error) { log.textContent = error.message; }
  }

  // ---- audit and export ----------------------------------------------------------------------------------

  function renderToolchain() {
    const host = $("toolchain-table");
    host.textContent = "";
    const caps = state.ctx.capabilities();
    if (!caps) return;
    const chain = caps.toolchain;
    for (const item of caps.toolchain_notes || []) host.append(el("p", item.required ? "notice warn" : "muted", item.message));
    host.append(table(["Language", "Status", "Needs"], Object.entries(caps.languages).map(([name, info]) => [
      name,
      el("span", `badge ${info.available ? "ok" : "bad"}`, info.available ? "available" : "unavailable"),
      info.reason || info.requirement || info.requires.join(", ")])));
    host.append(table(["Tool", "Version"], Object.entries(chain.tools).map(([name, version]) => [name, el("span", "mono", version)])));
    host.append(el("p", "muted", `Python modules: ${chain.python_modules.join(", ")}. Sandbox ${chain.sandbox_backend}, network ${chain.network_isolation}. Kani ${chain.kani_available ? "available" : "not available"}. Inventory digest ${F.digest(chain.digest_0x18)}.`));
    host.append(el("p", "mono muted", `FROZEN_CORE.lock 0x19 ${caps.frozen_core_root_0x19}`));
  }

  async function renderAudit(token, announce) {
    const banner = $("audit-banner");
    const ready = Boolean(state.run && state.run.sealed);
    for (const id of ["audit-run", "verify-run", "export-archive", "export-patch", "export-merge"]) $(id).disabled = !ready;
    renderToolchain();
    banner.className = "audit-banner";
    if (!ready) { banner.textContent = "No sealed run to audit."; return; }
    banner.textContent = "Checking seals...";
    try {
      const result = await state.ctx.api(`${state.ctx.runUrl()}/audit`);
      if (token !== state.token) return;
      const core = (state.ctx.capabilities() || {}).frozen_core_root_0x19;
      banner.textContent = "";
      banner.classList.add(result.build_exit_code === 2 ? "proof" : "ok");
      banner.append(el("strong", "", "polyfax audit: clean (exit 0)"),
        el("span", "", `${result.sealed_files} sealed files (0x07, 0x0B, 0x0C, 0x16), ${result.billing_entries_verified} billing entries, verdict ${result.verdict}`),
        el("span", "mono", `0x19 ${F.digest(core)} \u00B7 0x15 ${F.digest(result.manifest_digest_0x15)}`));
      state.ctx.auditResult(true, result);
    } catch (error) {
      banner.textContent = "";
      banner.classList.add("bad");
      banner.append(el("strong", "", error.status === 422 && !F.staleCore(error) ? "polyfax audit: TAMPERED (exit 6)" : "audit failed"), el("span", "", error.message));
      state.ctx.auditResult(false);
    }
    if (announce) state.ctx.note(Array.from(banner.children, (part) => part.textContent).join("\n"));
  }

  async function exportRun(mode) {
    const box = $("export-result");
    box.textContent = "Preparing...";
    try {
      const result = await state.ctx.api(`${state.ctx.runUrl()}/export`, { method: "POST", body: { mode } });
      box.textContent = "";
      if (result.download) {
        const link = el("a", "", `Download ${result.download}`);
        link.href = `${state.ctx.runUrl()}/export/${encodeURIComponent(result.download)}`;
        link.id = "export-link";
        link.setAttribute("download", result.download);
        box.append(link, ` \u00B7 leak scan passed${result.digest_0x17 ? ` \u00B7 0x17 ${F.digest(result.digest_0x17)}` : ""}${result.git_apply_check ? " \u00B7 git apply --check passed" : ""}`);
      } else box.textContent = `Merged ${result.merged.length} file(s) into ${result.target}: ${result.merged.join(", ")}`;
    } catch (error) { box.textContent = `Refused: ${error.message}`; }
  }

  // ---- shell ---------------------------------------------------------------------------------------------

  function render() {
    const token = ++state.token;
    if (state.tab === "waves") { renderWaves(); renderCode(token); }
    else if (state.tab === "dossier") renderDossier(token);
    else if (state.tab === "spec") renderSpec(token);
    else if (state.tab === "primal") renderPrimal(token);
    else renderAudit(token, false);
  }

  function show(tab) {
    state.tab = tab;
    for (const button of $("tabs").querySelectorAll('[role="tab"]')) {
      button.classList.toggle("active", button.dataset.tab === tab);
      button.setAttribute("aria-selected", String(button.dataset.tab === tab));
    }
    for (const name of ["waves", "dossier", "spec", "primal", "audit"]) $(`tab-${name}`).hidden = name !== tab;
    render();
  }

  function init(ctx) {
    state.ctx = ctx;
    for (const button of $("tabs").querySelectorAll('[role="tab"]')) {
      button.addEventListener("click", () => { ctx.openInspector(); show(button.dataset.tab); });
    }
    for (const button of $("code-mode").querySelectorAll("button")) {
      button.addEventListener("click", () => { setView(button.dataset.view); render(); });
    }
    $("audit-run").addEventListener("click", () => renderAudit(++state.token, true));
    $("verify-run").addEventListener("click", async () => {
      const banner = $("audit-banner");
      banner.className = "audit-banner";
      banner.textContent = "Rebuilding the sealed code in a fresh sandbox...";
      try {
        const result = await ctx.api(`${ctx.runUrl()}/verify`, { method: "POST" });
        banner.classList.add(result.replay.ok ? "ok" : "bad");
        banner.textContent = result.replay.ok ? `Rebuild and locked checks passed. ${result.replay.reason || ""}` : `Replay failed: ${JSON.stringify(result.replay)}`;
      } catch (error) { banner.classList.add("bad"); banner.textContent = error.message; }
    });
    $("export-archive").addEventListener("click", () => exportRun("archive"));
    $("export-patch").addEventListener("click", () => exportRun("patch"));
    $("export-merge").addEventListener("click", () => {
      if (window.confirm("Write the verified changes into the attached repository?")) exportRun("staged_merge");
    });
    $("spec-refresh").addEventListener("click", async () => {
      $("spec-refresh").disabled = true;
      ctx.note("Requesting an architecture note from the fast model (metered against the planner allowance).");
      try { await ctx.api(`${ctx.runUrl()}/spec`, { method: "POST" }); } catch (error) { ctx.note(error.message); }
      // A full refresh either way: a call that returned no usable note was still metered.
      try { await ctx.refresh(); render(); } catch (error) { ctx.note(error.message); }
      $("spec-refresh").disabled = false;
    });
  }

  root.PolyfaxInspector = Object.freeze({
    init,
    show,
    markdown,
    setRun(run) {
      const changed = !state.run || !run || state.run.run_id !== run.run_id;
      state.run = run;
      if (changed) { state.live = { stages: {} }; state.file = null; $("export-result").textContent = ""; }
      // An extension opens on what it changed; any other run opens on its files.
      if (run && run.sealed && state.defaulted !== run.run_id) { state.defaulted = run.run_id; setView(run.extension ? "diff" : "file"); }
      render();
    },
    // Live gate progress from the event stream, between full refreshes.
    live(event) {
      const data = event.data;
      if (event.type === "gates") {
        state.live.stages[data.wave] = data.stages_passed || 0;
        state.live.failed = state.live.failed || new Set();
        if (data.ok) state.live.failed.delete(data.wave); else state.live.failed.add(data.wave);
      } else if (event.type === "wave_commit" || event.type === "wave_restored") {
        state.live.committed = state.live.committed || new Set();
        state.live.committed.add(data.wave);
      } else if (event.type === "model_call" && data.phase === "done") {
        (state.live.calls = state.live.calls || []).push(data);
      } else if (event.type === "plan") {
        if (state.run) state.run.waves = data.waves;
      } else return;
      if (state.tab === "waves") renderWaves();
    },
  });
})(window);
