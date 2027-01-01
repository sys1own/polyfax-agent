"use strict";
/* Planner-chat-first workspace. All server text is inserted as text nodes. */
(function () {
  const F = window.PolyfaxFormat;
  const Inspector = window.PolyfaxInspector;
  const Terminal = window.PolyfaxTerminal;
  const Vault = window.PolyfaxVault;
  const $ = (id) => document.getElementById(id);

  const MODE_NAMES = { SEED_SKELETON: "SEED", KAHN_WAVE_SYNTH: "KAHN SYNTH", LOCAL_REPAIR: "LOCAL REPAIR", PRIMAL_ARCH_PIVOT: "ARCH PIVOT", DUAL_AUDIT_AND_INFEASIBILITY: "DUAL AUDIT", TERMINATE: "TERMINATE" };
  // A build is checked against the server this often, so a lost event stream cannot leave it looking alive.
  const POLL_MS = 8000;
  // The server speaks at least every 15 seconds during a build; a stream this quiet is dead though still open.
  const STALE_MS = 40000;
  const MAX_BACKOFF_MS = 30000;
  // How long the live stream has to deliver rows the server reports before they are asked for outright.
  const CATCH_UP_MS = 2000;
  const APPROVABLE = ["READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL", "STALE_EDITED"];
  const GROUP_BADGE = { CERTIFIED: "ok", "INFEASIBLE PROOF": "proof", "ESCALATION PAUSED": "warn", CHECKPOINTED: "warn", INTERRUPTED: "warn", FAILED: "bad", RUNNING: "live", REFUSED: "bad", STALLED: "bad", STOPPED: "bad", UNVERIFIED: "bad", "SECURITY HALT": "fatal", "STALE CORE": "fatal", "TOOLCHAIN FAULT": "bad", "AWAITING APPROVAL": "warn", "AWAITING ANSWER": "warn", DRAFT: "" };
  const STAGES = [["stage1_structural", "S1 Struct"], ["stage2_boundaries", "S2 Bounds"], ["stage3_z3_consistency", "S3 Z3 SAT"], ["stage4_oracle_adequacy", "S4 Oracles"], ["stage5_assumptions_pinned", "S5 Ledger"]];
  const COMMANDS = [
    ["/status", "Run state from disk"], ["/audit", "Re-check every seal"], ["/dossier", "Open the sealed dossier"],
    ["/spec", "Open the unsealed note"], ["/waves", "Open the Kahn-wave grid"], ["/diff", "Open changes.diff"],
    ["/verify", "Rebuild and re-check, no model"], ["/export", "Open export actions"], ["/terminal", "Toggle the terminal"],
  ];
  const EXAMPLES = [
    "A Python retry policy: given an attempt count and a base delay, return whether to retry and the delay in milliseconds with exponential backoff capped at 30000. Refuse negative attempts with E_ATTEMPT.",
    "A Rust function that validates a frame header {version: int, length: int} and accepts version 2 only with length from 1 to 512, returning E_VERSION or E_LENGTH; plus a Python function that calls it and formats the verdict.",
  ];

  const state = {
    capabilities: null, projects: [], projectId: null, view: null, compose: "chat", link: "Auto",
    trashed: [], creating: null, pending: null, streamKey: "", source: null, seen: new Set(), events: 0, beats: new Map(), planning: false, notes: [], openFolds: new Set(),
    slashIndex: 0, clock: null,
    timer: { phase: "idle", planStart: null, planEnd: null, buildStart: null, buildEnd: null },
    renaming: false, scrollActive: false, grow: "extend", revision: null, revisionView: null,
    telemetry: {}, hud: {}, loading: 0,
    budgetProject: null, cardEditEpoch: 0, acceptedChecks: new Set(),
    plannerBudget: { spent: null, reserved: 0, cap: null },
    lastId: 0, lastHeard: 0, retries: 0, retryTimer: null, poll: null, polling: false, misses: 0,
    latest: 0, catchUp: null,
  };

  // ---- plumbing ------------------------------------------------------------------------------------------

  async function api(url, options = {}) {
    const init = { method: options.method || "GET", headers: { ...options.headers } };
    if (options.body instanceof FormData) init.body = options.body;
    else if (options.body !== undefined) { init.body = JSON.stringify(options.body); init.headers["Content-Type"] = "application/json"; }
    const response = await fetch(url, init);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error((data.error && data.error.message) || `HTTP ${response.status}`);
      error.status = response.status;
      error.code = data.error && data.error.code;
      throw error;
    }
    return data;
  }

  function applyPlannerBudget(budget) {
    if (!budget || typeof budget.planner_spent_usd !== "number") return;
    state.plannerBudget = {
      spent: budget.planner_spent_usd,
      reserved: typeof budget.planner_reserved_usd === "number" ? budget.planner_reserved_usd : 0,
      cap: typeof budget.planner_daily_cap_usd === "number" ? budget.planner_daily_cap_usd : state.plannerBudget.cap,
    };
    if (state.view) {
      state.view.planner_spent_today = budget.planner_spent_usd;
      state.view.planner_spent_usd = budget.planner_spent_usd;
      state.view.planner_reserved_usd = state.plannerBudget.reserved;
    }
    renderSpend();
  }

  // A planner request can run for minutes, longer than a proxy holds a request open. The server answers at once
  // with a job id and the answer is collected with short requests.
  const JOB_POLL_MS = 1000;
  const MAX_POLL_MISSES = 60;
  async function planned(url, body) {
    let data = await api(url, { method: "POST", body, headers: { Prefer: "respond-async" } });
    const job = data.job_id;
    let misses = 0;
    while (data.job_state === "running") {
      if (data.last_event_id) expectRows(data.last_event_id);
      if (data.planner_budget) applyPlannerBudget(data.planner_budget);
      await new Promise((resolve) => setTimeout(resolve, JOB_POLL_MS));
      try {
        data = await api(`/api/v1/plan/jobs/${job}`);
        misses = 0;
      } catch (error) {
        // An answer from this server carries a code. Anything else is the path to it, which is worth waiting out.
        if (error.code || (misses += 1) > MAX_POLL_MISSES) throw error;
        data = { job_state: "running" };
      }
    }
    return data;
  }

  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    for (const child of children) if (child !== null && child !== undefined && child !== false) node.append(child);
    return node;
  }
  function button(className, label, onClick) {
    const node = el("button", className, label);
    node.type = "button";
    if (onClick) node.addEventListener("click", onClick);
    return node;
  }
  const badge = (text, kind) => el("span", `badge ${kind || ""}`, text);
  const projectUrl = (suffix = "", id = state.projectId) => `/api/v1/projects/${id}${suffix}`;
  const run = () => state.view && state.view.run;
  // The revision the inspector shows: an earlier one when picked in the switcher, else the latest run.
  const inspected = () => (state.revision && state.revisionView && state.revisionView.run_id === state.revision ? state.revisionView : run());
  // The certified build a follow-up grows: the last one of this project that can be extended.
  // A build that is running, or paused on a question, is answered first: nothing is grown from under it.
  const extendHead = (view = state.view) => {
    const r = view && view.run;
    if (r && (r.active || r.certificate_tag === 0x27)) return null;
    return [...((view && view.runs) || [])].reverse().find((item) => item.extendable) || null;
  };
  const card = () => state.view && state.view.card;
  const busy = () => state.planning || Boolean(run() && run().active);
  const committedWaves = (r) => (r.completed_waves || []).length;
  // A run whose code passed every locked case, and still did after deliberate changes: the cases are too weak.
  const weakCases = (r) => r.certificate_tag === 0x24 && Boolean(r.certificates[0]) && r.certificates[0].reason === "LOW_EFF_MUTATION_SCORE";
  // The card that adds cases for this run, if one has been drafted.
  function enrichmentFor(r) {
    const c = card() && card().card;
    return c && c.entry_flow === "ORACLE_ENRICHMENT" && c.parent_blueprint_digest === r.blueprint_digest_0x07 ? c : null;
  }
  const awaitingApproval = (r) => Boolean(enrichmentFor(r)) && APPROVABLE.includes(enrichmentFor(r).card_state);

  function note(text) {
    state.notes.push(String(text));
    renderStream();
  }
  const report = (error) => note(`${error.code || "Error"}: ${error.message}`);
  const chatErrors = () => ((state.view && state.view.chat) || []).filter((entry) => entry.role === "error");
  // The server writes a planning failure into the chat. A note saying it again would show the same error twice.
  async function reportPlanning(error, before) {
    await refresh().catch(() => {});
    const added = chatErrors().slice(before);
    if (!added.some((entry) => error.message.startsWith(entry.text))) report(error);
  }

  // ---- projects rail -------------------------------------------------------------------------------------

  async function loadProjects() {
    state.projects = (await api("/api/v1/projects")).projects;
    renderProjects();
  }

  // The rail's tag: the first six characters of the id, more only where two projects would share them.
  function shortTag(id) {
    let end = 8;
    while (end < id.length && state.projects.some((p) => p.project_id !== id && p.project_id.startsWith(id.slice(0, end)))) end += 1;
    return id.slice(2, end);
  }

  function renderProjects() {
    const query = $("project-search").value.trim().toLowerCase();
    const verdict = $("verdict-filter").value;
    const shown = state.projects.filter((p) => (!query || p.name.toLowerCase().includes(query) || p.project_id.includes(query)) && (!verdict || p.group === verdict));
    const list = $("projects-list");
    list.textContent = "";
    if (!shown.length) list.append(el("li", "empty", state.projects.length ? "Nothing matches." : "No projects yet. Type below to start one."));
    let activeNode = null;
    for (const p of shown) {
      const open = button("project-open", null, () => pickProject(p.project_id).catch(report));
      open.append(el("span", "project-name", p.name), el("span", "project-meta", badge(p.group, GROUP_BADGE[p.group]), el("span", "mono", `@project:${shortTag(p.project_id)}`)));
      open.title = `@project:${p.project_id}`;
      const trash = button("project-trash", "\u00D7", () => trashProject(p.project_id).catch(report));
      trash.title = "Move to trash";
      trash.setAttribute("aria-label", `Move ${p.name} to trash`);
      const item = el("li", p.project_id === state.projectId ? "project active" : "project", open, trash);
      if (p.project_id === state.projectId) activeNode = item;
      list.append(item);
    }
    if (state.scrollActive && activeNode) {
      state.scrollActive = false;
      activeNode.scrollIntoView({ block: "nearest" });
    }
  }

  async function pickProject(id) {
    if (state.link === "Ask") {
      const view = await api(projectUrl("", id));
      const r = view.run;
      let tampered = Boolean(r && r.tampered);
      let stale = Boolean(r && r.stale_core);
      if (r && r.sealed && !tampered && !stale) {
        try { await api(projectUrl(`/runs/${r.run_id}/audit`, id)); } catch (error) {
          if (error.status !== 422) throw error;
          stale = F.staleCore(error);
          tampered = !stale;
        }
      }
      if (stale) {
        note(`@project:${id} (${view.project.name}), run ${r.run_id}: certified by an earlier verifier core, so it cannot be re-verified and no summary is given.`);
        return;
      }
      if (tampered) {
        note(`TAMPERED \u2014 seal verification failed\n@project:${id} (${view.project.name}), run ${r.run_id}: nothing read from its files can be trusted, so no summary is given.`);
        return;
      }
      note(`@project:${id} (from disk, no model call)\n${view.project.name}: ${view.project.group}.${r ? ` Run ${r.run_id}: ${r.verdict}, ${F.usd(r.spent_usd)} spent.` : ""}`);
      return;
    }
    if (state.link === "Iterate") {
      const view = await api(projectUrl("", id));
      const first = view.chat.find((m) => m.role === "user");
      await newProject(id);
      fillComposer(first ? first.text : "");
      return;
    }
    await selectProject(id);
    if (state.link === "Resume") {
      if (run() && run().resumable && run().certificate_tag !== 0x27 && !awaitingApproval(run())) await resumeRun();
      else note(`@project:${id} has nothing to resume (${state.view.project.group}).`);
    }
  }

  // A leading project tag is looked up on disk first. Text after it reaches the planner only in Iterate mode,
  // as the request of a new project linked to the tagged one; it is never sent with the tag itself.
  async function openTagged(id, rest, text) {
    // A short tag, as the rail shows it, stands for the one project whose id starts with it.
    const short = /^(?:p_)?([0-9a-f]{6,10})$/.exec(id);
    if (short) {
      await loadProjects();
      const matches = state.projects.filter((p) => p.project_id.startsWith(`p_${short[1]}`));
      if (matches.length > 1) {
        fillComposer(text);
        note(`@project:${id} matches ${matches.length} projects: ${matches.map((p) => `@project:${p.project_id} (${p.name})`).join(", ")}. Write more of the id. Nothing was sent to the planner.`);
        return;
      }
      if (matches.length) id = matches[0].project_id;
    }
    let view;
    try {
      view = await api(projectUrl("", id)); // an unknown id stops here, before anything on screen changes
    } catch (error) {
      if (error.status !== 404) throw error;
      fillComposer(text);
      note(`404: unknown project @project:${id}. Nothing was sent to the planner.`);
      return;
    }
    if (!rest) { await pickProject(id); return; }
    if (state.link === "Iterate") {
      const first = view.chat.find((m) => m.role === "user");
      await newProject(id);
      await sendMessage(first ? `${first.text}\n\nChange for this iteration: ${rest}` : rest);
      return;
    }
    const unsent = `@project:${id} was a lookup only, so the text after the tag was not sent to the planner.`;
    if (state.link === "Ask") {
      await pickProject(id);
      note(unsent);
      return;
    }
    await selectProject(id); // Resume would start a paid build, so a tag with text after it only opens
    fillComposer(rest);
    note(`${unsent} It is back in the composer: send it to act on this project.`);
  }

  function provisionalTitleFromPrompt(text) {
    const clean = String(text || "").replace(/\s+/g, " ").trim().replace(/^["'`]+|["'`]+$/g, "");
    if (!clean) return "";
    if (clean.length <= 60) return clean;
    const cut = clean.slice(0, 60);
    const space = cut.lastIndexOf(" ");
    return (space > 24 ? cut.slice(0, space) : cut).replace(/[,;:\s]+$/, "");
  }

  function shouldCreateNewProjectForPrompt(view, mode) {
    if (!state.projectId || !view) return true;
    if (extendHead(view)) return state.grow === "new"; // a certified project grows in place unless asked not to
    const r = view.run;
    if (r) {
      // Only stay in the project when actively paused on a mid-build EscalationWitness (0x27).
      if (r.certificate_tag === 0x27 && !r.active) return false;
      return true;
    }
    const c = view.card && view.card.card;
    if (c) {
      if (["LOCKED_DISPATCHED", "INFEASIBLE", "REFUSED"].includes(c.card_state)) return true;
      return false;
    }
    return false;
  }

  // One project at a time: a file dropped or a message sent while one is being made joins it.
  function newProject(parent, options = {}) {
    if (state.creating) return state.creating;
    state.creating = (async () => {
      const body = { name: options.name || "", parent_id: parent || null };
      if (options.provisionalName !== undefined) body.provisional_name = Boolean(options.provisionalName);
      const created = await api("/api/v1/projects", { method: "POST", body });
      await loadProjects();
      await selectProject(created.project_id);
      if (!options.keepFocus) $("prompt").focus();
      return created.project_id;
    })().finally(() => { state.creating = null; });
    return state.creating;
  }

  async function ensureProject() {
    if (state.creating) await state.creating;
    else if (!state.projectId) await newProject();
    else if (!state.view) await refresh();
    return state.projectId;
  }

  function showContext(context) {
    if (state.view) state.view.context = context;
    renderContext();
  }

  async function trashProject(id) {
    await api(projectUrl("", id), { method: "DELETE" });
    state.trashed.push(id);
    $("undo-trash").hidden = false;
    if (state.projectId === id) closeProject();
    await loadProjects();
  }

  async function undoTrash() {
    const id = state.trashed.pop();
    if (!id) return;
    await api(projectUrl("/restore", id), { method: "POST" });
    $("undo-trash").hidden = !state.trashed.length;
    await loadProjects();
    await selectProject(id);
  }

  // ---- project lifecycle ---------------------------------------------------------------------------------

  function closeStream() {
    clearTimeout(state.retryTimer);
    state.retryTimer = null;
    if (state.source) state.source.close();
    state.source = null;
  }

  function startPlanTimer(ts) {
    state.timer.phase = "plan";
    state.timer.planStart = ts || Date.now() / 1000;
    state.timer.planEnd = null;
  }

  function stopPlanTimer(ts) {
    if (state.timer.phase === "plan" && state.timer.planStart && !state.timer.planEnd) {
      state.timer.planEnd = ts || Date.now() / 1000;
    }
  }

  function startBuildTimer(ts) {
    state.timer.phase = "build";
    state.timer.buildStart = ts || Date.now() / 1000;
    state.timer.buildEnd = null;
  }

  function stopBuildTimer(ts) {
    if (state.timer.phase === "build" && state.timer.buildStart && !state.timer.buildEnd) {
      state.timer.buildEnd = ts || Date.now() / 1000;
    }
  }

  function resetDeck() {
    if (state.clock) { clearInterval(state.clock); state.clock = null; }
    state.lastId = 0;
    state.retries = 0;
    state.misses = 0;
    state.seen = new Set();
    state.events = 0;
    state.beats = new Map();
    clearTimeout(state.catchUp);
    state.catchUp = null;
    state.latest = 0;
    state.hud = { waves: 0, total: 0, stages: null, gatesOk: true, progress: null, belief: null, mode: null, seen: new Set() };
    state.telemetry = {};
    state.plannerBudget = { spent: null, reserved: 0, cap: null };
    state.timer = { phase: "idle", planStart: null, planEnd: null, buildStart: null, buildEnd: null };
    $("log").textContent = "";
    $("log-count").textContent = "0 entries";
  }

  function closeProject() {
    closeStream();
    state.projectId = null;
    state.view = null;
    state.revision = null;
    state.revisionView = null;
    state.notes = [];
    state.renaming = false;
    history.replaceState(null, "", location.pathname);
    resetDeck();
    renderAll();
  }

  async function selectProject(id) {
    closeStream();
    state.projectId = id;
    state.notes = [];
    state.openFolds = new Set();
    state.renaming = false;
    state.scrollActive = true;
    state.grow = "extend";
    state.revision = null;
    state.revisionView = null;
    Vault.clearError();
    resetDeck();
    history.replaceState(null, "", `#${id}`);
    await refresh();
    openStream(id);
  }

  async function refresh() {
    const id = state.projectId;
    if (!id) return;
    const ticket = ++state.loading;
    const view = await api(projectUrl("", id));
    if (id !== state.projectId || ticket !== state.loading) return;
    state.view = view;
    if (typeof view.planner_spent_usd === "number" || typeof view.planner_spent_today === "number") {
      state.plannerBudget = {
        spent: typeof view.planner_spent_usd === "number" ? view.planner_spent_usd : view.planner_spent_today,
        reserved: typeof view.planner_reserved_usd === "number" ? view.planner_reserved_usd : 0,
        cap: typeof view.planner_daily_cap_usd === "number" ? view.planner_daily_cap_usd : state.plannerBudget.cap,
      };
    }
    syncFromRun();
    renderAll();
    updateAuditPill();
    expectRows(view.last_event_id);
  }

  function syncFromRun() {
    const r = run();
    if (!r) return;
    const total = (r.waves && r.waves.length) || 0;
    if (total) state.hud.total = total;
    if (r.completed_waves && r.completed_waves.length > state.hud.waves) state.hud.waves = r.completed_waves.length;
    if (r.active) {
      if (state.timer.phase !== "build" || !state.timer.buildStart) {
        startBuildTimer(r.started_at || Date.now() / 1000);
      }
    } else {
      if (r.sealed && r.exit_code === 0) { state.hud.stages = 6; state.hud.gatesOk = true; }
      // A reload, or a run opened later, takes both from its sealed summary.
      if (typeof r.progress === "number") state.hud.progress = r.progress;
      if (typeof r.p_impossible === "number") state.hud.belief = r.p_impossible;
      if (state.telemetry.spent_usd === undefined) state.telemetry.spent_usd = r.spent_usd;
    }
  }

  function activeProjectStatus() {
    const p = state.view && state.view.project;
    if (!p) return ["", ""];
    if (state.planning) return ["PLANNING", "live"];
    const r = run();
    const pending = card() && card().card;
    // A card that would grow the certified build speaks for the project while it waits.
    const growing = Boolean(pending && pending.extension && !["LOCKED_DISPATCHED", "INFEASIBLE"].includes(pending.card_state));
    if (r && !(growing && !r.active)) {
      if (r.active) return ["BUILDING", "live"];
      return [r.group || p.group || "DRAFT", GROUP_BADGE[r.group || p.group] || ""];
    }
    const c = card() && card().card;
    if (c) {
      const waiting = waitingChecks(c);
      if (c.card_state === "READY_FOR_APPROVAL" && waiting) return [`NEEDS DECISIONS (${waiting})`, "warn"];
      if (c.card_state === "READY_FOR_APPROVAL") return ["READY", "ok"];
      if (c.card_state === "AWAITING_ASSUMPTIONS_APPROVAL") return ["AWAITING APPROVAL", "warn"];
      if (c.card_state === "NEEDS_CLARIFICATION") return ["AWAITING ANSWER", "warn"];
      if (c.card_state === "INFEASIBLE") return ["INFEASIBLE", "proof"];
      if (c.card_state === "REFUSED") return ["REFUSED", "bad"];
    }
    return [p.group || "DRAFT", GROUP_BADGE[p.group] || ""];
  }

  function renderActiveProject() {
    const nameNode = $("active-project-name");
    const inputNode = $("active-project-input");
    const idNode = $("active-project-id");
    const statusNode = $("active-project-status");
    const parentNode = $("active-project-parent");
    const renameBtn = $("active-project-rename");
    const p = state.view && state.view.project;
    if (!p) {
      nameNode.textContent = "No project open";
      nameNode.hidden = false;
      inputNode.hidden = true;
      idNode.hidden = true;
      statusNode.hidden = true;
      parentNode.hidden = true;
      renameBtn.hidden = true;
      return;
    }
    nameNode.textContent = p.name;
    nameNode.title = p.name;
    nameNode.hidden = state.renaming;
    inputNode.hidden = !state.renaming;
    idNode.textContent = p.project_id;
    idNode.title = `@project:${p.project_id}`;
    idNode.hidden = false;
    const [label, kind] = activeProjectStatus();
    statusNode.textContent = label;
    statusNode.className = `badge ${kind}`;
    statusNode.hidden = !label;
    if (p.parent_id) {
      parentNode.textContent = `Follow-up of: ${p.parent_name || shortTag(p.parent_id)}`;
      parentNode.title = `Open parent project @project:${p.parent_id}`;
      parentNode.dataset.parentId = p.parent_id;
      parentNode.hidden = false;
    } else {
      parentNode.hidden = true;
      delete parentNode.dataset.parentId;
    }
    renameBtn.hidden = state.renaming;
  }

  // ---- revisions ----------------------------------------------------------------------------------------

  // Every certified revision, and the latest run when it is something else, so it can still be inspected.
  function shownRevisions() {
    const runs = (state.view && state.view.runs) || [];
    return runs.filter((r, index) => r.certified || index === runs.length - 1).filter((r) => r.revision !== null || r.active);
  }

  function renderRevisions() {
    const box = $("revisions");
    const shown = shownRevisions();
    box.textContent = "";
    box.hidden = shown.length < 2;
    if (box.hidden) return;
    const latest = run() && run().run_id;
    for (const item of shown) {
      const chosen = (state.revision || latest) === item.run_id;
      const label = item.active ? "building" : item.certified ? `v${item.revision}` : `v${item.revision} not certified`;
      const node = button(chosen ? "active" : "", label, () => showRevision(item.run_id).catch(report));
      node.setAttribute("role", "radio");
      node.setAttribute("aria-checked", String(chosen));
      node.dataset.run = item.run_id;
      node.title = `${item.run_id}${item.verdict ? ` ${item.verdict}` : ""}${item.parent_run_id ? `, extends ${item.parent_run_id}` : ""}`;
      box.append(node);
    }
  }

  async function showRevision(runId) {
    const id = state.projectId;
    if (run() && run().run_id === runId) {
      state.revision = null;
      state.revisionView = null;
    } else {
      const view = await api(projectUrl(`/runs/${runId}`, id));
      if (state.projectId !== id) return;
      state.revision = runId;
      state.revisionView = view;
    }
    openInspector();
    renderRevisions();
    Inspector.setRun(inspected() || null);
  }

  // The composer says where the next request goes once there is a certified build to grow.
  function renderGrow() {
    const head = extendHead();
    const box = $("grow-mode");
    box.hidden = !head || state.compose === "command";
    for (const item of box.children) {
      item.classList.toggle("active", item.dataset.grow === state.grow);
      item.setAttribute("aria-checked", String(item.dataset.grow === state.grow));
    }
    if (head) $("grow-extend").textContent = `Extend Build (v${head.revision} \u2192 v${head.revision + 1})`;
    if (state.compose !== "command") {
      $("prompt").placeholder = head && state.grow === "extend"
        ? `Describe what to add or change. Certified units that the change does not touch are reused from v${head.revision}.`
        : state.compose === "direct" ? "Direct Builder: one pass, then you approve the inferred assumptions before anything is built."
          : "Describe the system you want built. The planner drafts a card; nothing is built until you approve it.";
    }
  }

  function startRename() {
    if (!state.view || !state.view.project) return;
    state.renaming = true;
    renderActiveProject();
    const input = $("active-project-input");
    input.value = state.view.project.name;
    input.focus();
    input.select();
  }

  async function finishRename(commit) {
    if (!state.renaming) return;
    const input = $("active-project-input");
    const next = input.value.trim();
    state.renaming = false;
    if (commit && state.projectId && next && state.view && next !== state.view.project.name) {
      try {
        const updated = await api(projectUrl(""), { method: "PATCH", body: { name: next } });
        if (state.view && state.view.project) state.view.project.name = updated.name;
        await loadProjects();
      } catch (error) { report(error); }
    }
    renderActiveProject();
  }

  function renderAll() {
    if (state.revision && !shownRevisions().some((r) => r.run_id === state.revision)) state.revision = null;
    renderProjects();
    renderActiveProject();
    renderRevisions();
    renderGrow();
    renderContext();
    renderStream();
    renderDeck();
    renderSpend();
    syncBudget();
    Inspector.setRun(inspected() || null);
    Terminal.setWorkspace(state.projectId, state.view ? state.view.workspace_dir : "");
  }

  // Two decimals when that is exact; a finer cap is shown in full so a resume never reads it as lowered.
  const dollars = (value) => (Math.abs(value * 100 - Math.round(value * 100)) < 1e-7 ? value.toFixed(2) : String(value));

  function syncBudget() {
    const r = run();
    const persisted = (r && r.budget_cap_usd) || (state.view && state.view.project.budget_cap_usd);
    if (persisted) {
      if (document.activeElement !== $("budget")) $("budget").value = dollars(persisted);
    } else if (state.budgetProject !== state.projectId && state.capabilities) {
      // A project with no cap of its own starts from the default, not from the previous project's figure.
      $("budget").value = dollars(state.capabilities.default_run_usd);
    }
    state.budgetProject = state.projectId;
  }

  // ---- live events ---------------------------------------------------------------------------------------

  function openStream(id) {
    closeStream();
    // A reload replays the whole history. The browser's own reconnect sends Last-Event-ID and a stream opened
    // again here asks for what follows the last row. Either way rows are keyed once, by run_id:event_id.
    const source = new EventSource(projectUrl(state.lastId ? `/events?after=${state.lastId}` : "/events", id));
    state.source = source;
    state.lastHeard = Date.now();
    source.addEventListener("polyfax", (message) => {
      if (state.projectId !== id || state.source !== source) return;
      state.lastHeard = Date.now();
      state.retries = 0;
      receive(JSON.parse(message.data));
    });
    // The browser retries a dropped connection by itself. A reconnect answered with anything but a stream, as a
    // proxy does with 502, closes the source for good, so it is opened again here.
    source.addEventListener("error", () => {
      if (state.source !== source || source.readyState !== EventSource.CLOSED) return;
      closeStream();
      const wait = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** state.retries);
      state.retries += 1;
      state.retryTimer = setTimeout(() => { if (state.projectId === id) openStream(id); }, wait);
    });
  }

  function receive(event) {
    if (event.event_id !== undefined) state.lastId = Math.max(state.lastId, event.event_id);
    onEvent(event);
  }

  // A live stream can stay open and deliver nothing, as behind a proxy that holds a response back, and once a run
  // has ended nothing else would read the log. So when the server reports rows the page does not have, and they do
  // not arrive, they are fetched with an ordinary request, which ends and therefore gets through.
  function expectRows(latest) {
    if (!(latest > state.lastId)) return;
    state.latest = Math.max(state.latest, latest);
    if (!state.catchUp) scheduleCatchUp(CATCH_UP_MS);
  }

  function scheduleCatchUp(wait) {
    const id = state.projectId;
    const deck = state.seen;  // replaced when the project on screen changes
    state.catchUp = setTimeout(async () => {
      try {
        if (state.latest > state.lastId) {
          const response = await fetch(projectUrl(`/events?after=${state.lastId}&follow=false`, id));
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const text = await response.text();
          if (state.seen !== deck) return;
          for (const block of text.split("\n\n")) {
            const line = block.split("\n").find((part) => part.startsWith("data: "));
            if (line) receive(JSON.parse(line.slice(6)));
          }
          openStream(id);  // the stream that missed them is not delivering
        }
        if (state.seen === deck) state.catchUp = null;
      } catch (error) {
        if (state.seen === deck) scheduleCatchUp(Math.min(MAX_BACKOFF_MS, wait * 2));
      }
    }, wait);
  }

  function watchRun() {
    const active = Boolean(run() && run().active);
    if (active && !state.poll) state.poll = setInterval(() => checkRun(), POLL_MS);
    if (!active && state.poll) { clearInterval(state.poll); state.poll = null; }
  }

  async function checkRun() {
    const id = state.projectId;
    const r = run();
    if (!r || !r.active || state.polling) return;
    state.polling = true;
    try {
      const view = await api(projectUrl(`/runs/${r.run_id}`, id));
      state.misses = 0;
      if (state.projectId !== id || !run() || run().run_id !== r.run_id) return;
      expectRows(view.last_event_id);
      if (!view.active) await settle(id);
      else if (!state.retryTimer && Date.now() - state.lastHeard > STALE_MS) openStream(id);
    } catch (error) {
      state.misses += 1;
      if (state.misses === 3) note(`Cannot read the run's status (${error.message}). Still trying.`);
    } finally {
      state.polling = false;
    }
  }

  // The run is over on the server: show what is on disk, then fetch the rows the old stream never delivered.
  async function settle(id) {
    await refresh();
    if (state.projectId !== id) return;
    if (run() && !run().active) stopBuildTimer(Date.now() / 1000);
    renderDeck();
    openStream(id);
    await loadProjects();
  }

  function logClass(event) {
    const code = event.data.exit_code;
    if (event.type === "vault_bundled") return "ok";
    if (event.type === "vault_failed") return "bad";
    if (event.type === "terminate" || event.type === "run_finished") return code === 0 ? "ok" : code === 2 ? "proof" : code === 4 || code === 3 ? "warn" : "bad";
    if (event.type === "wave_commit") return "ok";
    if (event.type === "repair_attempt") return event.data.ok ? "ok" : "warn";
    if (["escalation", "halt_requested", "card_stale", "rung0_block", "retry"].includes(event.type)) return "warn";
    if (["run_failed", "plan_failed"].includes(event.type)) return "bad";
    return "";
  }

  function provenanceLabel(provenance, cardState) {
    if (provenance === "USER_EXPLICIT") return "stated by you";
    if (provenance === "REPO_EXTRACTED") return "read from the repository";
    return cardState === "LOCKED_DISPATCHED" ? "inferred by the planner, approved" : "inferred by the planner";
  }

  function appendLog(event) {
    if (event.type === "planner_budget_update") return;
    const list = $("log");
    const pinned = list.scrollTop + list.clientHeight >= list.scrollHeight - 12;
    const item = el("li", logClass(event), el("time", "", new Date(event.ts * 1000).toTimeString().slice(0, 8)), el("span", "", event.data.text || event.type));
    item.dataset.key = rowKey(event);
    // A planner call has one progress row: its heartbeats rewrite it where it stands, however many other calls
    // are running, and it goes when the call finishes, whose own line then says what came of it.
    const call = event.data.call_id ? `${event.run_id}:${event.data.call_id}` : "";
    const running = call ? state.beats.get(call) : null;
    if (call && event.type === "heartbeat") {
      item.dataset.beat = call;
      state.beats.set(call, item);
      if (running && running.isConnected) running.replaceWith(item);
      else { list.append(item); state.events += 1; }
      countLog(list, pinned);
      return;
    }
    if (running && event.data.phase === "done") {
      if (running.isConnected) { running.remove(); state.events -= 1; }
      state.beats.delete(call);
    }
    // One row per active call's heartbeat, kept up to date without clobbering start/audit/finish lines.
    let last = list.lastElementChild;
    const beatKey = `${event.run_id}:${event.data.label || ""}`;
    if (event.type === "heartbeat") item.dataset.beat = beatKey;
    // A check that reports again (a mutation audit counting up) keeps one row too, and ends the "Still working" line.
    const stageKey = event.type === "stage" ? `${event.run_id}:${event.data.stage}:${event.data.wave}` : "";
    if (stageKey) item.dataset.stage = stageKey;
    if (stageKey && last && last.dataset.beat && last.previousElementSibling?.dataset.stage === stageKey) {
      last.remove();
      state.events -= 1;
      last = list.lastElementChild;
    }
    if ((event.type === "heartbeat" && last && last.dataset.beat === beatKey)
        || (stageKey && last && last.dataset.stage === stageKey)) last.replaceWith(item);
    else {
      list.append(item);
      state.events += 1;
    }
    countLog(list, pinned);
  }

  function countLog(list, pinned) {
    $("log-count").textContent = `${state.events} ${state.events === 1 ? "entry" : "entries"}`;
    if (pinned) list.scrollTop = list.scrollHeight;
  }

  // The server numbers every row. A frame without a number is told apart by when it was sent and what it says.
  const rowKey = (event) => `${event.run_id}:${event.event_id ?? `${event.ts}:${(event.data && event.data.text) || event.type}`}`;

  function onEvent(event) {
    const key = rowKey(event);
    if (state.seen.has(key)) return;
    state.seen.add(key);
    if (event.type === "planner_budget_update") {
      applyPlannerBudget(event.data);
      return;
    }
    appendLog(event);
    const r = run();
    const live = r && event.run_id === r.run_id;
    const age = Date.now() / 1000 - event.ts;
    if (event.type === "run_initiated") {
      $("log-box").open = true;
      startBuildTimer(event.ts);
      state.hud = { waves: 0, total: 0, stages: null, gatesOk: true, progress: null, belief: null, mode: null, seen: new Set() };
      state.telemetry = { ...event.data.telemetry };
      if (!live && age < 20) refresh().catch(report);
    } else if (event.data.telemetry) {
      state.telemetry = { ...event.data.telemetry };
    }
    const hud = state.hud;
    if (event.type === "mode") { hud.mode = event.data.mode; hud.seen.add(event.data.mode); if (event.data.p_impossible !== undefined) hud.belief = event.data.p_impossible; }
    if (event.type === "plan") hud.total = event.data.waves.length;
    if (event.type === "gates") { hud.stages = event.data.stages_passed || 0; hud.gatesOk = event.data.ok; }
    if (event.type === "wave_commit" || event.type === "wave_restored") hud.waves = Math.max(hud.waves, event.data.wave + 1);
    if (event.type === "progress") { hud.progress = Math.max(hud.progress ?? 0, event.data.progress); if (event.data.p_impossible !== undefined) hud.belief = event.data.p_impossible; }
    if (["run_finished", "run_failed"].includes(event.type)) stopBuildTimer(event.ts);
    if (event.type === "plan_initiated") {
      $("log-box").open = true;
      if (state.planning) {
        if (!state.timer.planStart) startPlanTimer(event.ts);
      } else if (state.timer.phase !== "build") {
        startPlanTimer(event.ts);
      }
    }
    if (["card_ready", "plan_failed"].includes(event.type)) {
      stopPlanTimer(event.ts);
      for (const node of state.beats.values()) {
        if (node.isConnected) { node.remove(); state.events -= 1; }
      }
      state.beats.clear();
      countLog($("log"), false);
    }
    // Planning is over: give the card the room. A running build keeps the log open.
    if (event.type === "card_ready" && !(r && r.active)) $("log-box").open = false;
    if (!state.revision) Inspector.live(event);
    // A vault change made before a reload, or in another tab, shows up without one.
    if (["vault_bundled", "vault_project_attached", "vault_removed", "vault_toggled"].includes(event.type) && age < 30) Vault.refresh().catch(report);
    // The end of the run on screen is acted on however late it arrives, or whatever the browser's clock says.
    if (["run_finished", "run_failed"].includes(event.type) && (age < 60 || (live && r.active))) { refresh().then(loadProjects).catch(report); }
    renderDeck();
    renderActiveProject();
    renderSpend();
  }

  // ---- telemetry deck ------------------------------------------------------------------------------------

  function phase() {
    const r = run();
    if (state.planning) return ["PLANNING", "live"];
    if (!r) return ["IDLE", ""];
    if (r.active) return [MODE_NAMES[state.hud.mode] || "STARTING", "live"];
    const kind = r.exit_code === 0 ? "ok" : r.exit_code === 2 ? "proof" : ["CHECKPOINTED", "ESCALATION PAUSED", "INTERRUPTED"].includes(r.group) ? "warn" : "bad";
    return [r.group, kind];
  }

  function renderDeck() {
    const r = run();
    const [label, kind] = phase();
    const badgeNode = $("phase-badge");
    badgeNode.textContent = label;
    badgeNode.className = `phase ${kind}`;
    $("deck").classList.toggle("processing", busy());
    for (const item of $("mode-strip").children) {
      const mode = item.dataset.mode;
      item.classList.toggle("seen", Boolean(state.hud.seen && state.hud.seen.has(mode)));
      item.classList.toggle("current", Boolean(r && state.hud.mode === mode));
    }
    $("hud-waves").textContent = `${state.hud.waves}/${state.hud.total}`;
    const gates = (state.capabilities && state.capabilities.gates) || [];
    for (const pip of $("hud-gates").children) {
      const gate = gates.find((g) => g.id === pip.dataset.gate);
      const stages = state.hud.stages;
      const passed = gate && stages !== null && stages >= gate.stage;
      const first = gate && !state.hud.gatesOk && stages !== null && gates.find((g) => g.stage > stages);
      pip.className = passed ? "pass" : first && first.id === pip.dataset.gate ? "fail" : "";
      if (gate) pip.title = `${gate.id}: ${gate.label}`;
    }
    $("hud-progress").textContent = state.hud.progress === null ? F.DASH : F.prob(state.hud.progress);
    $("hud-belief").textContent = state.hud.belief === null ? F.DASH : F.prob(state.hud.belief);
    const t = state.telemetry;
    $("hud-cache").textContent = t.prompt_tokens ? F.percent(t.cached_tokens / t.prompt_tokens) : F.DASH;
    $("hud-spend").textContent = F.usd(t.spent_usd ?? (r ? r.spent_usd : 0));
    const cap = (r && r.budget_cap_usd) || t.budget_cap_usd;
    $("hud-cap").textContent = cap ? F.usd(cap, { cap: true }) : F.DASH;
    $("run-pause").hidden = !(r && r.active);
    $("run-stop").hidden = !(r && r.active);
    $("run-resume").hidden = !(r && !r.active && r.resumable && r.certificate_tag !== 0x27 && !awaitingApproval(r));
    $("run-resume").textContent = r && committedWaves(r) ? "Resume" : "Retry";
    watchRun();
    tick();
    if (busy() && !state.clock) state.clock = setInterval(tick, 500);
    if (!busy() && state.clock) { clearInterval(state.clock); state.clock = null; }
  }

  function tick() {
    const node = $("hud-clock");
    const timer = state.timer;
    if (timer.phase === "plan" && timer.planStart) {
      const end = timer.planEnd || (state.planning ? Date.now() / 1000 : timer.planStart);
      node.dataset.phase = "plan";
      node.textContent = `Plan ${F.clock(end - timer.planStart)}`;
      return;
    }
    if (timer.phase === "build" && timer.buildStart) {
      const activeBuild = Boolean(run() && run().active);
      const end = timer.buildEnd || (activeBuild ? Date.now() / 1000 : timer.buildStart);
      node.dataset.phase = "build";
      node.textContent = `Build ${F.clock(end - timer.buildStart)}`;
      return;
    }
    node.dataset.phase = "idle";
    node.textContent = "Idle 00:00";
  }

  function renderSpend() {
    const caps = state.capabilities;
    if (!caps) return;
    const r = run();
    const planner = state.plannerBudget.spent !== null
      ? state.plannerBudget.spent
      : (state.view ? state.view.planner_spent_today : 0);
    const reserved = state.plannerBudget.reserved || 0;
    const plannerCap = state.plannerBudget.cap || caps.planner_daily_usd;
    const holdText = reserved > 0 ? ` (+${F.usd(reserved)} held)` : "";
    const spent = state.telemetry.spent_usd ?? (r ? r.spent_usd : 0);
    const cap = (r && r.budget_cap_usd) || Number($("budget").value);
    $("spend-readout").textContent = `Planner ${F.usd(planner)}${holdText} / ${F.usd(plannerCap, { cap: true })} \u00B7 Run ${F.usd(spent)} / ${F.usd(cap, { cap: true })}`;
  }

  async function updateAuditPill() {
    const pill = $("audit-pill");
    const r = run();
    pill.className = "pill";
    if (!r || !r.sealed) { pill.textContent = r && r.active ? "AUDIT: PENDING" : "AUDIT: NO RUN"; return; }
    try {
      await api(projectUrl(`/runs/${r.run_id}/audit`));
      if (run() && run().run_id === r.run_id) { pill.textContent = "AUDIT: VERIFIED \u00B7 0x16"; pill.classList.add(r.exit_code === 2 ? "proof" : "ok"); }
    } catch (error) {
      pill.textContent = F.staleCore(error) ? "AUDIT: EARLIER CORE" : error.status === 422 ? "AUDIT: TAMPERED" : "AUDIT: FAILED";
      pill.classList.add("bad");
    }
  }

  // ---- chat stream ---------------------------------------------------------------------------------------

  function fold(id, title, body, openByDefault) {
    const node = el("details", "fold", el("summary", "", title), el("div", "fold-body", ...body));
    node.open = state.openFolds.has(id) ? true : state.openFolds.has(`!${id}`) ? false : Boolean(openByDefault);
    node.addEventListener("toggle", () => {
      state.openFolds.delete(id);
      state.openFolds.delete(`!${id}`);
      state.openFolds.add(node.open ? id : `!${id}`);
    });
    return node;
  }

  function message(entry) {
    if (entry.role === "error") return el("div", "msg error", entry.text);
    const mine = entry.role === "user";
    const node = el("div", mine ? "msg user" : "msg planner",
      el("span", "micro-label msg-who", mine ? (entry.direct ? "You \u00B7 Direct Builder" : "You") : "Planner"), entry.text);
    if (mine && ((entry.files && entry.files.length) || entry.repo || (entry.vault && entry.vault.length) || (entry.attached_projects && entry.attached_projects.length))) {
      node.append(el("span", "msg-attach", ...(entry.files || []).map((f) => badge(f, "live")), entry.repo ? badge(`repo ${entry.repo.split("/").pop()}`, "live") : null,
        ...(entry.vault || []).map((name) => badge(`vault ${name}`, "live")),
        ...(entry.attached_projects || []).map((pid) => badge(`project ${shortTag(pid)}`, "ok"))));
    }
    return node;
  }

  function welcome() {
    const examples = el("div", "examples", ...EXAMPLES.map((text, index) => button("chip", index ? "Two-language frame check" : "Retry policy", () => fillComposer(text))));
    return el("div", "welcome",
      el("h2", "", "Plan first, then build"),
      el("p", "", "Describe a system. The planner drafts an Action Card with its contracts, locked test cases and assumptions. You edit and approve it; only then does the isolated builder start."),
      examples);
  }

  async function saveEdits(changes) {
    const c = card();
    try {
      const result = await api(`/api/v1/plan/${c.card.plan_session_id}/card`, { method: "PATCH", body: { project_id: state.projectId, ...changes } });
      state.view.card = result;
      renderStream();
    } catch (error) { report(error); }
  }

  function editable(value, label, onSave, onDirty) {
    const box = el("textarea", "well");
    box.value = value;
    box.setAttribute("aria-label", label);
    box.rows = Math.min(5, Math.ceil(value.length / 70) || 1);
    box.addEventListener("input", onDirty);
    box.addEventListener("change", () => { if (box.value !== value) onSave(box.value); });
    return box;
  }

  // A card edit that asks the planner for new cases runs like any other planner request: shown, and not doubled.
  async function draftingCases(url, body) {
    if (state.planning) return;
    state.planning = true;
    startPlanTimer(Date.now() / 1000);
    $("log-box").open = true;
    renderDeck();
    renderActiveProject();
    const approve = document.querySelector("#approve-run");
    if (approve) approve.disabled = true;
    try {
      await planned(url, body);
    } catch (error) { report(error); }
    stopPlanTimer(Date.now() / 1000);
    state.planning = false;
    await refresh().catch(report);
  }

  async function correctCase(body) {
    const url = `/api/v1/plan/${card().card.plan_session_id}/case`;
    const payload = { project_id: state.projectId, ...body };
    if (body.replace_if_needed) return draftingCases(url, payload);
    try {
      state.view.card = await api(url, { method: "POST", body: payload });
      await refresh();
    } catch (error) { report(error); }
  }

  const PREVIEW_CHARS = 280;

  // One locked case: its expected result can be replaced or the case removed, on a card that is still undecided.
  function caseRow(s, canCorrect) {
    // A repeat marker is shown as written, with the length the host counted for it.
    const shown = s.sizes ? `${s.input} (${s.sizes})` : s.input;
    const full = `${shown} \u2192 ${s.expect}`;
    const text = el("span", "case-text", full);
    const row = el("div", "scenario", badge(s.kind, s.kind === "ok" ? "ok" : "warn"), s.new ? badge("new", "live") : null, text);
    // A long case, such as a full ledger, shows as a preview: the card stays readable and nothing is left out.
    const parts = [s.input, s.expect].map((part) => (part.length > PREVIEW_CHARS ? `${part.slice(0, PREVIEW_CHARS)}\u2026` : part));
    const preview = `${parts[0]}${s.sizes ? ` (${s.sizes})` : ""} \u2192 ${parts[1]}`;
    let toggle = null;
    if (s.input.length > PREVIEW_CHARS || s.expect.length > PREVIEW_CHARS) {
      text.textContent = preview;
      toggle = button("link-btn", "Show full", () => {
        const opening = toggle.textContent === "Show full";
        text.textContent = opening ? full : preview;
        toggle.textContent = opening ? "Collapse" : "Show full";
        toggle.setAttribute("aria-expanded", String(opening));
      });
      toggle.setAttribute("aria-expanded", "false");
      row.append(toggle);
    }
    if (!canCorrect) return row;
    const correct = button("link-btn spacer", "Correct", () => {
      const box = editable(s.expect, `Expected result of ${s.case_id}`, (value) => {
        let expect;
        try { expect = JSON.parse(value); } catch (error) { report(error); return; }
        correctCase({ case_id: s.case_id, expect });
      }, () => {});
      text.replaceChildren(`${shown} \u2192 `, box);
      correct.remove();
      if (toggle) toggle.remove();
      box.focus();
    });
    row.append(correct, button("link-btn", "Remove", () => correctCase({ case_id: s.case_id, drop: true })));
    return row;
  }

  // An acceptance belongs to the card it was given on: a redraft or a correction has a new digest.
  const DECISIONS = { ACCEPTED: "Accepted as is", SECOND_ANSWER: "Used second answer", REMOVED: "Removed", CORRECTED: "Corrected by hand" };

  const checkKey = (c, f) => `${c.blueprint_digest}:${f.id}`;

  // Checks still waiting for the approver: blocking ones, and those not yet accepted.
  const waitingChecks = (c) => ((c.checks && c.checks.flags) || []).filter((f) => f.blocking || !state.acceptedChecks.has(checkKey(c, f))).length;
  const checksTitle = (total, waiting) => waiting ? `Checks to decide (${waiting}${waiting < total ? ` of ${total}` : ""})` : `Checks: all ${total} accepted`;

  // What the card asks the approver to decide. Approval stays off until each one is accepted or gone.
  function checkRow(f, key, canCorrect, onToggle) {
    const head = el("div", "row", badge(f.code.replace(/_/g, " "), f.blocking ? "bad" : "warn"), el("span", "mono muted", f.id));
    const row = el("div", "assumption", head, el("span", "", f.message));
    if (!canCorrect) return row;
    const actions = el("div", "row");
    if (!f.blocking) {
      const box = el("input");
      box.type = "checkbox";
      box.checked = state.acceptedChecks.has(key);
      box.addEventListener("change", () => {
        if (box.checked) state.acceptedChecks.add(key); else state.acceptedChecks.delete(key);
        onToggle();
      });
      actions.append(el("label", "", box, " Accept as it is"));
    }
    if (f.other_expect) actions.append(button("link-btn", "Use the second answer", () => correctCase({ case_id: f.case_id, expect: JSON.parse(f.other_expect), kind: f.other_kind || null })));
    if (f.case_id) {
      const breaks = Boolean(f.drop_would_break_s4);
      const remove = button("link-btn", breaks ? "Remove & replace" : "Remove case", () => correctCase({ case_id: f.case_id, drop: true, replace_if_needed: breaks }));
      if (breaks) remove.title = `Removing it would leave the unit short of cases (${f.drop_gap}). One fast planner call drafts a replacement, so the card can still be approved.`;
      actions.append(remove);
    }
    row.append(actions);
    return row;
  }

  // An output that no case could vary: the approver can state that it has one value, which is then audited and read.
  function constantRow(c, constants) {
    const row = el("div", "row constant-outputs");
    for (const gap of constants) {
      row.append(el("p", "notice warn", `${gap.unit}: no case shows ${gap.field} as anything but ${gap.value}. If it can only be that, confirm it.`));
      const confirm = button("ghost-btn confirm-constant", `Confirm "${gap.field}" is always ${gap.value}`,
        () => draftingCases(`/api/v1/plan/${c.plan_session_id}/confirm-constant`,
          { project_id: state.projectId, unit: gap.unit, field: gap.field, value: gap.value }));
      confirm.disabled = state.planning;
      row.append(confirm);
    }
    return row;
  }

  // Optional changes to a finished draft. Approving does not wait for any of them.
  function refinements(chips) {
    return el("div", "refinements", el("span", "micro-label", "Refine this draft (optional)"),
      el("div", "chips", ...chips.slice(0, 3).map((text) => button("chip", text, () => sendMessage(text)))));
  }

  // What an extension reuses, changes, adds and takes away, before anything is approved.
  function extensionBlock(c) {
    const x = c.extension;
    const cost = c.cost_projection;
    const group = (kind, title, items) => (items.length
      ? el("div", `ext-group ${kind}`, el("span", "micro-label", title), el("div", "ext-items", ...items)) : null);
    const pinned = x.pinned.map((name) => {
      const again = x.rechecked.includes(name);
      const chip = el("span", "ext-chip pinned", el("span", "mono", name), again ? el("span", "ext-tag", "re-verify") : null);
      chip.title = again ? "Same code as the certified parent; a callee changed, so it is tested and audited again."
        : "Same code as the certified parent. No model call.";
      return chip;
    });
    const modified = x.modified.map((change) => el("span", "ext-chip modified", el("span", "mono", `~ ${change.name}`),
      ...change.change_reasons.map((reason) => el("span", "ext-tag", reason.replace(/_/g, " ").toLowerCase()))));
    const added = x.added.map((unit) => el("span", "ext-chip added", el("span", "mono", `+ ${unit.name}`),
      el("span", "ext-tag", unit.language), el("span", "ext-tag", unit.lane),
      unit.callees.length ? el("span", "ext-tag", `calls ${unit.callees.join(", ")}`) : null));
    const removed = x.removed.map((name) => el("span", "ext-chip removed", el("span", "mono", `- ${name}`)));
    const contracts = [
      x.new_types.length ? `new types ${x.new_types.join(", ")}` : "",
      x.changed_types.length ? `changed types ${x.changed_types.join(", ")}` : "",
      ...x.new_contracts,
    ].filter(Boolean).join(" \u00B7 ");
    const block = el("section", "extension",
      el("div", "row", badge(`EXTENSION \u00B7 v${x.revision_number - 1} \u2192 v${x.revision_number}`, "proof"),
        el("span", "mono muted ext-base", `Base ${x.parent_run_id}`)),
      group("pinned", "Pinned & reused (0 LLM)", pinned),
      group("modified", "Modified (~)", modified),
      group("added", "Added (+)", added),
      group("removed", "Removed (-)", removed),
      contracts ? el("p", "sig", contracts) : null,
      cost.reused_units === undefined ? null : el("p", "notice", `Delta build: ${cost.llm_units} unit(s) to write, reusing ${cost.reused_units} verified unit(s). Building everything again was projected at ${F.usd(cost.full_rebuild_expected_usd)}.`));
    block.id = "extension-contract";
    return block;
  }

  function actionCard(view) {
    const c = view.card;
    const shape = view.shape;
    const stale = c.card_state === "STALE_EDITED";
    const direct = c.card_state === "AWAITING_ASSUMPTIONS_APPROVAL";
    const revision = c.entry_flow === "ESCALATION_REVISION";
    const enrichment = c.entry_flow === "ORACLE_ENRICHMENT";
    const open = ["READY_FOR_APPROVAL", "AWAITING_ASSUMPTIONS_APPROVAL", "STALE_EDITED"].includes(c.card_state);
    const locked = c.card_state === "LOCKED_DISPATCHED";
    const frame = c.card_state === "INFEASIBLE" ? "proof" : direct || stale ? "warn" : c.card_state === "REFUSED" ? "bad" : "";
    const node = el("article", `card action-card ${frame}`);
    node.id = "action-card";
    node.dataset.state = c.card_state;
    node.dataset.digest = (locked && run() && run().blueprint_digest_0x07) || c.blueprint_digest || "";

    const flags = (c.checks && c.checks.flags) || [];
    const undecided = () => waitingChecks(c);
    const stateBadge = badge("", "");
    // A card is not ready while it still asks something of the approver, whatever the audit said of the design.
    const paintState = () => {
      const waiting = open && !stale ? undecided() : 0;
      stateBadge.textContent = waiting ? `NEEDS DECISIONS (${waiting})` : stale ? "STALE_EDITED" : c.card_state.replace(/_/g, " ");
      const tone = waiting || stale || direct ? "warn" : c.card_state === "INFEASIBLE" ? "proof" : locked || c.card_state === "READY_FOR_APPROVAL" ? "ok" : "";
      stateBadge.className = `badge ${tone}`;
    };
    paintState();
    node.append(el("div", "card-head",
      el("h3", "card-title", direct ? "Direct-to-Builder assumptions" : revision ? `Revision card: ${c.architecture_summary.title}`
        : enrichment ? `Oracle enrichment: ${c.architecture_summary.title}` : c.architecture_summary.title),
      stateBadge));

    const receipt = (c.autospec_audit && c.autospec_audit.receipt) || {};
    const failKind = c.card_state === "INFEASIBLE" ? "proof" : "bad";
    node.append(el("div", "audit-row", ...STAGES.map(([field, label]) => badge(label, stale ? "warn" : receipt[field] === "PASS" ? "ok" : receipt[field] ? failKind : ""))));
    // A certified contradiction has no design to show; the proof card below carries the cores.
    if (c.card_state === "INFEASIBLE") return node;

    // Once dispatched, the digest that matters is the one the run sealed (it includes the approval).
    const lockDigest = (locked && run() && run().blueprint_digest_0x07) || c.blueprint_digest;
    node.append(el("div", "strip",
      el("span", "", "Mode ", el("b", "", shape.mode === "BROWNFIELD_PATCH" ? "BROWNFIELD_PATCH" : "GREENFIELD")),
      el("span", "", "Languages ", el("b", "", shape.languages.join(", ") || F.DASH)),
      el("span", "", "Kahn waves ", el("b", "num", String(shape.waves.length))),
      el("span", "", "Deterministic emitters ", el("b", "num", String(shape.emitted.length))),
      el("span", "", "LLM BLUs ", el("b", "num", String(shape.model_compiled.length))),
      lockDigest ? el("span", "", "INIT_LOCK ", el("b", "mono digest", F.digest(lockDigest))) : el("span", "", "INIT_LOCK ", el("b", "", "void"))));

    if (c.extension) node.append(extensionBlock(c));

    const problems = [...(c.autospec_audit.findings || []), ...(c.open_questions || [])];
    if (problems.length && !stale) node.append(el("p", "notice warn", problems.slice(0, 5).join(" \u00B7 ")));

    const canCorrect = !locked && !stale && (open || c.card_state === "NEEDS_CLARIFICATION");
    const unaccepted = () => undecided() > 0;
    const toggled = () => {
      paintState();
      renderActiveProject();  // the header and the heading count the same checks as the badge
      const heading = node.querySelector("details.checks > summary");
      if (heading) heading.textContent = checksTitle(flags.length, undecided());
      const approve = node.querySelector("#approve-run");
      if (approve) approve.disabled = stale || unaccepted() || Boolean(run() && run().active) || state.planning;
    };
    // Once dispatched nothing is left to decide: what was chosen for each check is shown instead.
    const resolved = [...((c.checks && c.checks.resolved) || [])];
    if (locked) for (const f of flags) if (!resolved.some((d) => d.flag_id === f.id)) resolved.push({ flag_id: f.id, message: f.message, action: "ACCEPTED" });
    if (flags.length && !locked) {
      const checks = fold("checks", checksTitle(flags.length, undecided()), flags.map((f) => checkRow(f, checkKey(c, f), canCorrect, toggled)), true);
      checks.classList.add("checks");
      node.append(checks);
    }
    if (resolved.length) node.append(fold("resolved", `Resolved checks (${resolved.length})`, resolved.map((d) => el("div", "check-row", badge(DECISIONS[d.action] || d.action, "ok"), el("p", "", d.message))), false));
    for (const note of (c.checks && c.checks.notes) || []) node.append(el("p", "notice", note));
    const constants = (c.checks && c.checks.constants) || [];
    if (constants.length) node.append(constantRow(c, constants));
    const short = c.checks && c.checks.replace;
    // Where a one-valued output is all that is open, no new case can help, so only confirming is offered.
    if (short && !c.checks.constants_only) {
      const draft = button("ghost-btn", "Draft replacement case", () => draftingCases(`/api/v1/plan/${c.plan_session_id}/replace`, { project_id: state.projectId }));
      draft.id = "draft-replacement";
      draft.disabled = state.planning;
      node.append(el("div", "row", el("p", "notice warn", `${short.units.join(", ")} ${short.units.length > 1 ? "have" : "has"} too few locked cases for the audit. One fast planner call drafts what is missing and leaves every other case as it is.`), draft));
    }

    const dirty = () => {
      state.cardEditEpoch += 1;
      stateBadge.textContent = "STALE_EDITED";
      stateBadge.className = "badge warn";
      const approve = node.querySelector("#approve-run");
      if (approve) approve.disabled = true;
    };
    const readOnly = !open;
    const units = view.design.units.map((u) => {
      const spec = readOnly ? el("p", "", u.spec) : editable(u.spec, `Specification of ${u.name}`, (value) => saveEdits({ units: [{ name: u.name, spec: value }] }), dirty);
      return el("div", "unit",
        el("div", "row", el("b", "mono", u.name), badge(u.language), u.emitter_kind ? badge(u.emitter_kind, "ok") : badge("LLM BLU", "live"),
          c.extension && c.extension.pinned.includes(u.name) ? badge("pinned", "ok") : null),
        el("div", "sig", u.signature), spec,
        u.preconditions.length ? el("p", "sig", `requires ${u.preconditions.join("; ")}`) : null,
        u.postconditions.length ? el("p", "sig", `ensures ${u.postconditions.join("; ")}`) : null,
        u.callees.length ? el("p", "sig", `calls ${u.callees.join(", ")}`) : null);
    });
    node.append(fold("contracts", `Boundary contracts (${units.length})`, units, false));

    const scenarios = Object.entries(c.oracle_preview).map(([name, preview]) => {
      if (!preview.scenarios) return el("div", "unit", el("b", "mono", name), el("p", "sig", preview.content || ""));
      return el("div", "unit", el("div", "row", el("b", "mono", name), badge(`${preview.ok} ok`, "ok"), badge(`${preview.nok} nok`, "warn"),
        preview.added ? badge(`${preview.added} new`, "live") : null),
        ...preview.scenarios.map((s) => caseRow(s, canCorrect && (!enrichment || s.new))));
    });
    node.append(fold("oracles", "Locked oracle ok / nok scenarios", scenarios, enrichment && open));

    if (open && c.clarification_chips && c.clarification_chips.length) node.append(refinements(c.clarification_chips));

    const assumptions = c.assumptions.map((a) => {
      const head = el("div", "row", badge(a.category, "warn"), el("span", "muted", provenanceLabel(a.provenance, c.card_state)));
      if (readOnly) return el("div", "assumption", head, el("span", "", a.statement));
      const remove = button("link-btn spacer", "Remove", () => saveEdits({ assumptions: [{ id: a.id, remove: true }] }));
      head.append(remove);
      return el("div", "assumption", head, editable(a.statement, `Assumption ${a.category}`, (value) => saveEdits({ assumptions: [{ id: a.id, statement: value }] }), dirty));
    });
    node.append(fold("assumptions", `Editable assumptions ledger (${assumptions.length})`, assumptions.length ? assumptions : [el("p", "muted", "No defaults were inferred.")], direct));

    const cost = c.cost_projection;
    node.append(el("div", "strip",
      el("span", "", "--dry-run expected ", el("b", "num", F.usd(cost.expected_usd))),
      el("span", "", "worst case ", el("b", "num", F.usd(cost.worst_case_usd))),
      el("span", "", "model-compiled ", el("b", "num", String(cost.llm_units))),
      el("span", "", "zero-token ", el("b", "num", String(cost.deterministic_units)))));
    node.append(el("div", "strip",
      el("span", "", "builder ", el("b", "num", cost.builder_model || "")),
      el("span", "", "planner ", el("b", "num", cost.planner_model || "")),
      el("span", "", "one more planner call, at most ", el("b", "num", F.usd(cost.planner_call_worst_case_usd))),
      el("span", "", "of ", el("b", "num", F.usd(cost.planner_daily_allowance_usd, { cap: true })), " a day")));

    if (open) {
      const budget = el("input", "well num budget-input");
      budget.type = "number";
      budget.id = "card-budget";
      budget.min = "0.05";
      budget.step = "0.05";
      budget.value = $("budget").value;
      budget.addEventListener("input", () => { $("budget").value = budget.value; renderSpend(); });
      const row = el("div", "row end", el("label", "budget", "Budget Cap (USD) ", budget));
      if (stale) {
        const again = button("ghost-btn", "Re-Audit Blueprint", async () => {
          again.disabled = true;
          const epoch = state.cardEditEpoch;
          try {
            const audited = await api(`/api/v1/plan/${c.plan_session_id}/reaudit`, { method: "POST", body: { project_id: state.projectId } });
            if (epoch !== state.cardEditEpoch) { again.disabled = false; return; }
            state.view.card = audited;
            await refresh();
          } catch (error) { report(error); again.disabled = false; }
        });
        again.id = "reaudit";
        row.append(again);
      }
      const label = revision ? "Approve Revision & Resume (0 Re-Buy)" : enrichment ? "Approve & Re-Verify"
        : direct ? "Approve Assumptions & Run" : c.extension ? "Approve & Launch Extension Build" : "Approve & Launch Builder";
      const approve = button("primary-btn", label, () => approveCard(approve, c, revision || enrichment));
      approve.id = "approve-run";
      approve.disabled = stale || unaccepted() || Boolean(run() && run().active) || state.planning;
      row.append(approve);
      node.append(el("p", "notice", "Approving accepts every assumption listed above and locks the blueprint."), row);
    }
    return node;
  }

  async function approveCard(node, c, resumes) {
    node.disabled = true;
    try {
      const body = {
        project_id: state.projectId, session_id: c.plan_session_id, blueprint_digest: c.blueprint_digest,
        assumptions_digest: c.assumptions_digest, approved_assumption_ids: c.assumptions.map((a) => a.id),
        accepted_flag_ids: ((c.checks && c.checks.flags) || []).filter((f) => state.acceptedChecks.has(checkKey(c, f))).map((f) => f.id),
        budget_cap_usd: Number($("budget").value), resume_run_id: resumes && run() ? run().run_id : null,
      };
      $("log-box").open = true;
      state.revision = null;
      await api("/api/v1/runs", { method: "POST", body });
      startBuildTimer(Date.now() / 1000);
      await refresh();
      await loadProjects();
    } catch (error) { report(error); node.disabled = false; }
  }

  async function resumeRun() {
    try {
      await api("/api/v1/runs", { method: "POST", body: { project_id: state.projectId, resume_run_id: run().run_id, budget_cap_usd: Number($("budget").value) } });
      startBuildTimer(Date.now() / 1000);
      await refresh();
      await loadProjects();
    } catch (error) { report(error); }
  }

  async function enrichOracles(node, runId) {
    if (state.planning) return;
    node.disabled = true;
    state.planning = true;
    startPlanTimer(Date.now() / 1000);
    $("log-box").open = true;
    renderDeck();
    renderActiveProject();
    const errorsBefore = chatErrors().length;
    try {
      await planned(projectUrl("/enrich-oracles"), { run_id: runId });
    } catch (error) { await reportPlanning(error, errorsBefore); }
    stopPlanTimer(Date.now() / 1000);
    state.planning = false;
    await refresh().catch(report);
  }

  // Ready-made decisions for an EscalationWitness, read from the certificate alone: no model is asked. Each is
  // [label, the text it puts in the answer box]. The text quotes no number the design may not hold.
  function escalationChoices(witness) {
    let behaviors = [];
    try { behaviors = JSON.parse(witness.competing_behaviors_jcs) || []; } catch (error) { behaviors = []; }
    const unit = (/^([A-Za-z_]\w*) \(/.exec(witness.ambiguous_contract_or_uid || "") || [])[1] || "the unit";
    const cases = [...new Set(behaviors.map((b) => (/^case ([\w.-]+):/.exec(b) || [])[1]).filter(Boolean))];
    if (witness.witness_kind === "CONTRACT_CONFLICT" && cases.length) {
      const ids = cases.join(", ");
      const named = `case${cases.length > 1 ? "s" : ""} ${ids}`;
      return [
        ["Follow the contract rule (fix the conflicting case)",
          `Keep the contract rule of ${unit} exactly as it is written. Fix ${named}, which contradicts it: replace it with a case that obeys the rule, writing any long list or string as a $repeat marker, and remove ${ids} where its input changes.`],
        ["Keep the locked case (update the contract rule)",
          `Keep the locked outcome of ${named} of ${unit}. Update the rule in its spec so that it requires exactly that outcome, and leave every other case as it is.`],
        ["Remove conflicting case & adjust spec",
          `Remove ${named} of ${unit}. Drop or tighten any rule or error branch that cannot be tested with an allowed input, and keep the remaining cases.`],
      ];
    }
    const state_it = "State it in the spec and add a case that shows it.";
    const choices = behaviors.slice(0, 3).map((b) => [b.length > 70 ? `${b.slice(0, 68)}\u2026` : b,
      `Decide the open behaviour of ${unit} this way: ${b}. ${state_it}`]);
    if (choices.length < 2) {
      choices.push(["Return an error on this edge case", `On this edge case ${unit} returns an error: use a declared error code that fits, or add one. ${state_it}`]);
      choices.push(["Return an ok value (specify)", `On this edge case ${unit} succeeds and returns this value: (write it here). ${state_it}`]);
    }
    return choices.slice(0, 3);
  }

  function escalationCard(r) {
    const witness = r.certificates[0];
    const answer = el("textarea", "well");
    answer.id = "escalation-answer";
    answer.rows = 2;
    answer.setAttribute("aria-label", "Your decision");
    answer.placeholder = "Decide the behaviour. The planner turns it into a revision card.";
    const send = button("primary-btn", "Draft revision card", async () => {
      if (!answer.value.trim()) return;
      send.disabled = true;
      state.planning = true;
      startPlanTimer(Date.now() / 1000);
      renderDeck();
      renderActiveProject();
      try {
        await planned(`/api/v1/plan/${state.view.project.session_id}/escalation`, { project_id: state.projectId, run_id: r.run_id, answer: answer.value });
      } catch (error) { report(error); }
      stopPlanTimer(Date.now() / 1000);
      state.planning = false;
      await refresh().catch(report);
    });
    const node = el("article", "card warn",
      el("div", "card-head", el("h3", "card-title", "EscalationWitness (0x27): the builder needs a decision"), badge(`wave ${witness.origin_wave_id}`, "warn")),
      el("p", "notice", witness.ambiguous_contract_or_uid),
      el("div", "sig", `repro: ${witness.minimal_repro_trace}`),
      el("div", "sig", `competing: ${witness.competing_behaviors_jcs}`),
      el("p", "muted", `Waves before wave ${witness.origin_wave_id} are preserved (root 0x0E ${F.digest(witness.preserved_wave_root_0x0e)}).`));
    node.id = "escalation-card";
    // Only a revision that can be approved replaces the answer box; a failed one stays answerable.
    const current = card() && card().card;
    if (current && APPROVABLE.includes(current.card_state)) {
      node.append(el("p", "notice warn", "Approve the revision card above to resume."));
    } else {
      if (current && ["NEEDS_CLARIFICATION", "REFUSED"].includes(current.card_state)) {
        const findings = (current.autospec_audit.findings || []).slice(0, 5).join(" \u00B7 ");
        node.append(el("p", "notice warn", `The revision did not pass the audit. Say more about the behaviour and draft it again. ${findings}`));
      }
      const chips = escalationChoices(witness).map(([label, text]) => {
        const chip = button("chip", label, () => {
          answer.value = text;
          answer.rows = Math.min(6, Math.ceil(text.length / 70));
          for (const other of chip.parentElement.children) other.classList.toggle("picked", other === chip);
          answer.focus();
        });
        chip.title = text;
        return chip;
      });
      node.append(el("p", "muted", "Pick a resolution, edit it if you like, or write your own."),
        el("div", "chips resolutions", ...chips), answer, el("div", "row end", send));
    }
    return node;
  }

  function runCard(r) {
    if (r.active) return null;
    if (r.stale_core) {
      const node = el("article", "card bad",
        el("div", "card-head", el("h3", "card-title", "Certified by an earlier verifier core"), badge("exit 6", "fatal")),
        el("p", "notice", "Its seals are intact, but the verifier has changed since, so the certificate no longer holds. Build again to certify it."),
        el("p", "sig", r.message));
      node.id = "run-card";
      return node;
    }
    if (r.tampered) {
      const node = el("article", "card bad",
        el("div", "card-head", el("h3", "card-title", "TAMPERED \u2014 seal verification failed"), badge("exit 6", "fatal")),
        el("p", "notice", "This run's files no longer match their seals. Its results are withheld; restore the run directory or build again."),
        el("p", "sig", r.message));
      node.id = "run-card";
      return node;
    }
    if (r.certificate_tag === 0x27) return escalationCard(r);
    if (r.exit_code === 2) {
      const node = el("article", "card proof",
        el("div", "card-head", el("h3", "card-title", "SPEC_INFEASIBILITY_CERTIFIED"), badge("exit 2 \u00B7 proof", "proof")),
        el("p", "notice", `These requirements cannot all hold. Builder spend ${F.usd(r.spent_usd)}. Each core below is a minimal set of clauses that contradict each other.`),
        ...(r.certificates || []).map((c) => el("div", "", el("span", "micro-label", c.prover_backend), el("ul", "clauses", ...c.mus_clause_ids.map((id) => el("li", "", F.clause(r.design && r.design.constraints, id)))))));
      node.id = "infeasible-card";
      return node;
    }
    const ok = r.exit_code === 0;
    const weak = weakCases(r);
    const held = weak && awaitingApproval(r);
    const drafted = weak ? enrichmentFor(r) : null;
    const enrich = weak && !held ? button("primary-btn", "Enrich Oracles", () => enrichOracles(enrich, r.run_id)) : null;
    // "Re-Buy" is only promised when there is a committed wave to keep.
    const resume = r.resumable && !held ? button(weak ? "ghost-btn" : "primary-btn", committedWaves(r) ? "Resume (0 Re-Buy)" : "Retry Build", resumeRun) : null;
    const node = el("article", `card ${ok ? "ok" : ["CHECKPOINTED", "INTERRUPTED"].includes(r.group) ? "warn" : "bad"}`,
      el("div", "card-head", el("h3", "card-title", r.verdict), badge(ok ? r.tcb_tier : `exit ${r.exit_code ?? F.DASH}`, ok ? "ok" : GROUP_BADGE[r.group])),
      el("p", "notice", ok ? `Every gate passed for ${r.committed_units} unit(s); spend ${F.usd(r.spent_usd)} of ${F.usd(r.budget_cap_usd, { cap: true })}.` : r.message || `The run ended ${r.group.toLowerCase()}.`),
      weak ? el("p", "notice warn", "Locked test cases did not cover enough boundary/branch conditions for mutation gating; enrich the locked test pack before rebuilding.") : null,
      held ? el("p", "notice", "Check the new cases on the card above, and any contract change it notes, then approve it to verify against them.") : null,
      drafted && ["NEEDS_CLARIFICATION", "REFUSED"].includes(drafted.card_state) ? el("p", "notice warn", "The last enrichment did not pass the audit. It can be drafted again.") : null,
      el("div", "row", button("ghost-btn", "Open code", () => openTab("waves")), button("ghost-btn", "Open dossier", () => openTab("dossier")), enrich, resume));
    node.id = "run-card";
    return node;
  }

  function renderStream() {
    const stream = $("stream");
    const box = $("chat");
    const pinned = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
    const key = `${state.projectId}:${state.view ? state.view.chat.length : 0}:${state.notes.length}:${card() ? `${card().card.plan_session_id}:${card().card.card_state}` : ""}:${run() ? run().verdict : ""}`;
    const scroll = box.scrollTop;
    stream.textContent = "";
    const view = state.view;
    if (!view || (!view.chat.length && !view.card)) stream.append(welcome());
    if (view) {
      for (const entry of view.chat) stream.append(message(entry));
      const last = view.chat[view.chat.length - 1];
      if (last && last.chips && last.chips.length && view.card && view.card.card.card_state === "NEEDS_CLARIFICATION") {
        stream.append(el("div", "chips", ...last.chips.slice(0, 3).map((text) => button("chip", text, () => sendMessage(text)))));
      }
      // A card that would grow the latest build belongs below that build's result.
      const after = view.card && view.card.card.extension && view.card.card.card_state !== "LOCKED_DISPATCHED";
      const result = view.run ? runCard(view.run) : null;
      if (result && after) stream.append(result);
      if (view.card) stream.append(actionCard(view.card));
      if (result && !after) stream.append(result);
    }
    for (const text of state.notes) stream.append(el("div", text.startsWith("TAMPERED") ? "msg note refusal" : "msg note", text));
    if (state.pending) stream.append(message({ role: "user", text: state.pending, direct: state.compose === "direct" }));
    // Stay where the reader is unless something new arrived.
    if (key !== state.streamKey) {
      state.streamKey = key;
      const node = stream.querySelector("#action-card");
      const waiting = node && !["LOCKED_DISPATCHED", "INFEASIBLE"].includes(node.dataset.state);
      if (waiting && !state.notes.length) node.scrollIntoView({ block: "start" });
      else box.scrollTop = box.scrollHeight;
    } else box.scrollTop = pinned ? box.scrollHeight : scroll;
  }

  // ---- composer ------------------------------------------------------------------------------------------

  function fillComposer(text) {
    const box = $("prompt");
    box.value = text;
    onInput();
    box.focus();
  }

  function onInput() {
    const box = $("prompt");
    $("char-count").textContent = F.count(box.value.length);
    box.style.height = "auto";
    box.style.height = `${Math.min(140, box.scrollHeight + 2)}px`;
    renderSlash();
  }

  function matches() {
    const text = $("prompt").value;
    if (!text.startsWith("/") || text.includes(" ")) return [];
    return COMMANDS.filter(([name]) => name.startsWith(text));
  }

  function renderSlash() {
    const menu = $("slash-menu");
    const found = matches();
    menu.textContent = "";
    menu.hidden = !found.length;
    state.slashIndex = Math.min(state.slashIndex, Math.max(0, found.length - 1));
    found.forEach(([name, help], index) => {
      const item = button(index === state.slashIndex ? "active" : "", null, () => { $("prompt").value = ""; onInput(); command(name); });
      item.setAttribute("role", "option");
      item.append(el("code", "", name), el("span", "muted", help));
      menu.append(item);
    });
  }

  function setCompose(mode) {
    state.compose = mode;
    for (const item of $("composer-mode").children) {
      item.classList.toggle("active", item.dataset.compose === mode);
      item.setAttribute("aria-checked", String(item.dataset.compose === mode));
    }
    const box = $("prompt");
    box.placeholder = mode === "direct" ? "Direct Builder: one pass, then you approve the inferred assumptions before anything is built."
      : mode === "command" ? "/status  /audit  /dossier  /spec  /waves  /diff  /verify  /export  /terminal"
        : "Describe the system you want built. The planner drafts a card; nothing is built until you approve it.";
    if (mode === "command" && !box.value) fillComposer("/");
    else if (mode !== "command" && box.value === "/") fillComposer("");
    renderGrow();
  }

  function openTab(tab) {
    openInspector();
    Inspector.show(tab);
  }

  async function command(text) {
    const name = text.split(/\s+/)[0];
    const r = run();
    if (!COMMANDS.some(([known]) => known === name)) { note(`Unknown command ${name}. Commands cost no tokens: ${COMMANDS.map((c) => c[0]).join(" ")}`); return; }
    if (name === "/terminal") return Terminal.toggle();
    if (name === "/dossier") return openTab("dossier");
    if (name === "/spec") return openTab("spec");
    if (name === "/waves") return openTab("waves");
    if (name === "/export") return openTab("audit");
    if (name === "/diff") { openTab("waves"); $("code-mode").querySelector('[data-view="diff"]').click(); return; }
    if (!r) { note(`${name}: this project has no run yet.`); return; }
    if (name === "/status") return note(`/status ${r.run_id}\n${r.verdict} (${r.group}), waves ${r.completed_waves.length}, spend ${F.usd(r.spent_usd)} of ${F.usd(r.budget_cap_usd, { cap: true })}, blueprint ${F.digest(r.blueprint_digest_0x07)}`);
    try {
      if (name === "/audit") {
        const result = await api(projectUrl(`/runs/${r.run_id}/audit`));
        note(`/audit: clean (exit 0). ${result.sealed_files} sealed files, verdict ${result.verdict}.`);
      } else {
        const result = await api(projectUrl(`/runs/${r.run_id}/verify`), { method: "POST" });
        note(`/verify: ${result.replay.ok ? "rebuild and locked checks passed" : "replay failed"}.`);
      }
    } catch (error) { note(`${name}: ${error.status === 422 && !F.staleCore(error) ? "TAMPERED. " : ""}${error.message}`); }
  }

  async function sendMessage(text) {
    if (state.planning) return;
    // Anything that starts with a project tag is a lookup, never a planner prompt.
    const tagged = /^@project:(\S+)(?:\s+([\s\S]*))?$/.exec(text);
    if (tagged) return openTagged(encodeURIComponent(tagged[1]), (tagged[2] || "").trim(), text).catch(report);
    if (text.startsWith("@project:")) return note("Write the project id straight after @project: to look it up.");
    if (text.startsWith("/")) return command(text);
    const direct = state.compose === "direct";
    const grow = state.grow;
    state.planning = true;
    $("send").disabled = true;
    let errorsBefore = 0;
    try {
      if (state.creating) await state.creating;
      if (state.projectId && !state.view) await refresh();
      if (shouldCreateNewProjectForPrompt(state.view, state.compose)) {
        const parentId = state.projectId || null;
        await newProject(parentId, { name: provisionalTitleFromPrompt(text), provisionalName: true, keepFocus: true });
      }
      const id = state.projectId;
      const head = grow === "extend" ? extendHead() : null;
      startPlanTimer(Date.now() / 1000);
      state.pending = text;
      $("log-box").open = true;
      renderDeck();
      renderActiveProject();
      if (!state.source || state.source.readyState === EventSource.CLOSED) openStream(id);
      errorsBefore = chatErrors().length;
      const current = card();
      const reusable = current && !["LOCKED_DISPATCHED", "INFEASIBLE", "REFUSED"].includes(current.card.card_state);
      renderStream();
      await planned(`/api/v1/plan/${direct ? "direct" : "chat"}`, { project_id: id, message: text, session_id: reusable ? current.card.plan_session_id : null, extend_run_id: head ? head.run_id : null });
    } catch (error) {
      await reportPlanning(error, errorsBefore);
      fillComposer(text);
    } finally {
      stopPlanTimer(Date.now() / 1000);
      state.planning = false;
      state.pending = null;
      $("send").disabled = false;
      state.notes = state.notes.filter((n) => !n.startsWith("/"));
      await refresh().catch(report);
      await loadProjects().catch(report);
    }
  }

  function submit() {
    const box = $("prompt");
    const text = box.value.trim();
    if (!text || state.planning) return;
    box.value = "";
    onInput();
    sendMessage(text);
  }

  // ---- workspace context ---------------------------------------------------------------------------------

  function renderContext() {
    const context = (state.view && state.view.context) || { files: [], tokens_used: 0, token_budget: 6800 };
    Vault.render(context);
    const pills = $("file-pills");
    pills.textContent = "";
    for (const file of context.files) {
      const remove = button("", "\u00D7", async () => {
        try { showContext(await api(projectUrl(`/uploads/${encodeURIComponent(file.name)}`), { method: "DELETE" })); } catch (error) { report(error); }
      });
      remove.setAttribute("aria-label", `Remove ${file.name}`);
      const item = el("li", "", el("span", "", file.name), el("span", "muted", file.representation), remove);
      item.title = `quarantined in planner_store, ${F.count(file.size)} bytes`;
      pills.append(item);
    }
    $("token-meter").max = context.token_budget;
    $("token-meter").value = context.tokens_used;
    $("token-text").textContent = `${F.count(context.tokens_used)} / ${F.count(context.token_budget)} tok`;
    if (document.activeElement !== $("repo-path")) $("repo-path").value = context.repo || "";
    const reportBox = $("repo-report");
    reportBox.textContent = "";
    const repo = context.repo_report;
    if (repo) {
      reportBox.append(el("div", "", `${repo.backend}: ${repo.modules} modules, ${repo.units} units, dirty cone ${repo.dirty_cone_size}`),
        el("div", "chips", ...repo.dirty_cone.slice(0, 12).map((name) => badge(name, "live"))));
    }
  }

  async function uploadFiles(files) {
    if (!files.length) return;
    const id = await ensureProject();
    for (const file of files) {
      const form = new FormData();
      form.append("file", file);
      try { showContext(await api(projectUrl("/uploads", id), { method: "POST", body: form })); } catch (error) { report(error); }
    }
  }

  async function scanRepo() {
    const path = $("repo-path").value.trim();
    const id = await ensureProject();
    const scan = $("repo-scan");
    scan.disabled = true;
    try {
      showContext(await api(projectUrl("/repo", id), { method: "POST", body: { path } }));
    } catch (error) { report(error); }
    scan.disabled = false;
  }

  // ---- model key -----------------------------------------------------------------------------------------

  const KEY_SOURCES = { env: "the shell environment", dotenv: "a .env file", session: "this session (server memory)" };
  const KEY_URL = "/api/v1/session/api-key";

  function renderKey() {
    const caps = state.capabilities;
    if (!caps) return;
    const ready = caps.api_key_configured;
    const from = KEY_SOURCES[caps.key_source];
    const pill = $("key-pill");
    pill.textContent = ready ? "Key: Ready" : "Key: Missing";
    pill.className = `pill ${ready ? "ok" : "warn"}`;
    pill.title = ready ? `DeepSeek API key from ${from}` : "No DeepSeek API key. Add one for this session.";
    $("key-banner").hidden = caps.provider.ready;
    $("key-state").textContent = !ready ? "No key is configured."
      : caps.key_source === "session" ? `In use: the key from ${from}. Clear Key forgets it.`
        : `In use: the key from ${from}. A key saved here takes its place until it is cleared.`;
    $("key-clear").disabled = caps.key_source !== "session";
  }

  function applyKey(status) {
    const caps = state.capabilities;
    caps.api_key_configured = status.configured;
    caps.deepseek_configured = status.configured;
    caps.key_source = status.source;
    caps.provider.ready = status.configured;
    renderKey();
  }

  function keyError(text) {
    $("key-error").textContent = text;
    $("key-error").hidden = !text;
  }

  function openKeyModal() {
    if (!state.capabilities) return;
    keyError("");
    renderKey();
    $("key-modal").showModal();
    $("key-input").focus();
  }

  async function saveKey() {
    const value = $("key-input").value.trim();
    if (!value) { keyError("Paste a key first."); return; }
    $("key-input").value = "";
    try {
      applyKey(await api(KEY_URL, { method: "POST", body: { provider: "deepseek", api_key: value } }));
      $("key-modal").close();
    } catch (error) { keyError(error.message); }
  }

  async function clearKey() {
    $("key-input").value = "";
    try {
      applyKey(await api(KEY_URL, { method: "DELETE" }));
      keyError("");
    } catch (error) { keyError(error.message); }
  }

  function bindKey() {
    $("key-pill").addEventListener("click", openKeyModal);
    $("key-banner-open").addEventListener("click", openKeyModal);
    $("key-close").addEventListener("click", () => $("key-modal").close());
    $("key-modal").addEventListener("close", () => { $("key-input").value = ""; });
    $("key-save").addEventListener("click", saveKey);
    $("key-clear").addEventListener("click", clearKey);
    $("key-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); saveKey(); }
    });
  }

  // ---- shell ---------------------------------------------------------------------------------------------

  const shell = () => $("shell");
  const toggleRail = () => shell().classList.toggle("rail-collapsed");
  const toggleInspector = () => { shell().classList.toggle("insp-collapsed"); shell().classList.remove("insp-wide"); };
  const openInspector = () => shell().classList.remove("insp-collapsed");

  function renderCapabilities() {
    const caps = state.capabilities;
    const notes = caps.toolchain_notes || [];
    const blocking = notes.filter((n) => n.required);
    const optional = notes.length - blocking.length;
    $("toolchain-dot").className = `dot ${blocking.length ? "warn" : "ok"}`;
    $("toolchain-text").textContent = blocking.length ? `Toolchain: ${blocking[0].name} missing (required)`
      : optional ? `Toolchain ready \u00B7 ${optional} optional off` : "Toolchain ready";
    $("toolchain-pill").title = notes.length ? notes.map((n) => n.message).join("\n") : "Open toolchain detail";
    $("budget").max = String(caps.max_run_usd);
    $("budget").value = dollars(caps.default_run_usd);
    Terminal.setTicket(caps.socket_ticket);
    $("planner-model").textContent = caps.planner_model;
    $("planner-model").title = `Planner model: ${caps.planner_model}. Builder units: ${caps.builder_model}.`;
    renderKey();
  }

  function bind() {
    $("rail-toggle").addEventListener("click", toggleRail);
    $("inspector-toggle").addEventListener("click", toggleInspector);
    $("terminal-toggle").addEventListener("click", () => Terminal.toggle());
    $("inspector-wide").addEventListener("click", () => {
      const wide = shell().classList.toggle("insp-wide");
      $("inspector-wide").setAttribute("aria-pressed", String(wide));
      $("inspector-wide").title = wide ? "Back to the narrow inspector" : "Widen to half the window";
    });
    $("toolchain-pill").addEventListener("click", () => openTab("audit"));
    $("audit-pill").addEventListener("click", () => openTab("audit"));
    $("new-project").addEventListener("click", () => newProject().catch(report));
    $("active-new-project").addEventListener("click", () => newProject().catch(report));
    $("active-project-rename").addEventListener("click", startRename);
    $("active-project-name").addEventListener("dblclick", startRename);
    $("active-project-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); finishRename(true).catch(report); }
      else if (event.key === "Escape") { event.preventDefault(); finishRename(false).catch(report); }
    });
    $("active-project-input").addEventListener("blur", () => { finishRename(true).catch(report); });
    $("active-project-parent").addEventListener("click", () => {
      const parentId = $("active-project-parent").dataset.parentId;
      if (parentId) selectProject(parentId).catch(report);
    });
    $("undo-trash").addEventListener("click", () => undoTrash().catch(report));
    $("project-search").addEventListener("input", renderProjects);
    $("verdict-filter").addEventListener("change", renderProjects);
    for (const item of $("link-mode").children) {
      item.addEventListener("click", () => {
        state.link = item.dataset.link;
        for (const other of $("link-mode").children) {
          other.classList.toggle("active", other === item);
          other.setAttribute("aria-checked", String(other === item));
        }
      });
    }
    for (const item of $("composer-mode").children) item.addEventListener("click", () => setCompose(item.dataset.compose));
    for (const item of $("grow-mode").children) item.addEventListener("click", () => { state.grow = item.dataset.grow; renderGrow(); $("prompt").focus(); });
    $("composer").addEventListener("submit", (event) => { event.preventDefault(); submit(); });
    $("prompt").addEventListener("input", onInput);
    $("prompt").addEventListener("keydown", (event) => {
      const found = matches();
      if (found.length && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
        event.preventDefault();
        state.slashIndex = (state.slashIndex + (event.key === "ArrowDown" ? 1 : found.length - 1)) % found.length;
        renderSlash();
      } else if (found.length && event.key === "Tab") {
        event.preventDefault();
        fillComposer(found[state.slashIndex][0]);
      } else if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        if (found.length) $("prompt").value = found[state.slashIndex][0];
        submit();
      } else if (event.key === "Escape") $("slash-menu").hidden = true;
    });
    $("budget").addEventListener("input", () => {
      const other = $("stream").querySelector(".budget-input");
      if (other) other.value = $("budget").value;
      renderSpend();
    });
    $("add-file").addEventListener("click", () => {
      shell().classList.remove("rail-collapsed");
      Vault.reveal("files", "pick-file");
      $("file-input").click();
    });
    $("pick-file").addEventListener("click", () => $("file-input").click());
    $("file-input").addEventListener("change", (event) => {
      uploadFiles([...event.target.files]).catch(report).finally(() => { event.target.value = ""; });
    });
    const zone = $("dropzone");
    zone.addEventListener("dragover", (event) => { event.preventDefault(); zone.classList.add("over"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("over"));
    zone.addEventListener("drop", (event) => { event.preventDefault(); zone.classList.remove("over"); uploadFiles([...event.dataTransfer.files]).catch(report); });
    $("add-repo").addEventListener("click", () => { shell().classList.remove("rail-collapsed"); Vault.reveal("github", "github-url"); });
    $("add-project").addEventListener("click", () => { shell().classList.remove("rail-collapsed"); Vault.reveal("projects", "attachable-list"); });
    $("repo-scan").addEventListener("click", () => scanRepo().catch(report));
    $("run-pause").addEventListener("click", () => halt("pause"));
    $("run-stop").addEventListener("click", () => halt("stop"));
    $("run-resume").addEventListener("click", resumeRun);
    $("term-audit").addEventListener("click", () => Terminal.run(run() ? `polyfax audit ${run().run_id}` : "polyfax --help"));
    document.addEventListener("keydown", (event) => {
      if (!event.ctrlKey || event.altKey || event.metaKey) return;
      if (event.key === "`") { event.preventDefault(); Terminal.toggle(); return; }
      if (document.activeElement === $("term-screen")) return;
      if (event.key.toLowerCase() === "b") { event.preventDefault(); toggleRail(); }
      else if (event.key.toLowerCase() === "i") { event.preventDefault(); toggleInspector(); }
    });
  }

  async function halt(action) {
    const id = state.projectId;
    const r = run();
    if (!r) return;
    const buttons = [$("run-pause"), $("run-stop")];
    for (const item of buttons) item.disabled = true;
    try {
      let outcome;
      try {
        outcome = await api(projectUrl(`/runs/${r.run_id}/halt`, id), { method: "POST", body: { action } });
      } catch (error) {
        if (error.status !== 409) throw error;
        outcome = { already_inactive: true };
      }
      if (!outcome.already_inactive) return;
      await settle(id);
      const now = run();
      if (state.projectId === id && now && !now.active) note(`Run ${now.run_id} had already ended: ${now.verdict}.${now.message ? ` ${now.message}` : ""}`);
    } catch (error) {
      report(error);
    } finally {
      for (const item of buttons) item.disabled = false;
    }
  }

  // A reader at the foot of the chat stays there when the log or the window changes the room it has.
  function keepChatPinned() {
    const box = $("chat");
    const size = () => `${box.clientWidth}x${box.clientHeight}`;
    let pinned = true;
    let seen = size();
    // A scroll that comes with a new size is the browser re-anchoring, not the reader moving.
    box.addEventListener("scroll", () => { if (size() === seen) pinned = box.scrollTop + box.clientHeight >= box.scrollHeight - 40; });
    new ResizeObserver(() => { seen = size(); if (pinned) box.scrollTop = box.scrollHeight; }).observe(box);
  }

  async function start() {
    Terminal.init();
    Inspector.init({
      api,
      note,
      openInspector,
      runUrl: () => projectUrl(`/runs/${inspected().run_id}`),
      design: () => (inspected() && inspected().design && inspected().design.units ? inspected().design : card() ? card().design : null),
      capabilities: () => state.capabilities,
      gates: () => (state.capabilities ? state.capabilities.gates : []),
      auditResult: () => updateAuditPill(),
      refresh: () => refresh(),
    });
    Vault.init({
      api,
      report,
      ensureProject,
      projectId: () => state.projectId,
      openLog: () => { $("log-box").open = true; },
      onVault: (vault) => { if (state.view) { state.view.context = { ...state.view.context, vault }; renderContext(); } },
    });
    bind();
    bindKey();
    keepChatPinned();
    resetDeck();
    if (window.innerWidth < 1100) shell().classList.add("insp-collapsed");
    try {
      state.capabilities = await api("/api/v1/capabilities");
    } catch (error) {
      note(error.status === 401 ? "Open the link that `polyfax serve` printed: it carries the access token." : error.message);
      return;
    }
    renderCapabilities();
    await loadProjects();
    const wanted = location.hash.slice(1);
    if (state.projects.some((p) => p.project_id === wanted)) await selectProject(wanted);
    else renderAll();
    $("prompt").focus();
  }

  start().catch(report);
})();
