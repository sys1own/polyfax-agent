"use strict";
/* The collapsible per-project Context Vault: GitHub repo maps and explicitly attached Polyfax projects. Text nodes only. */
(function () {
  const F = window.PolyfaxFormat;
  const $ = (id) => document.getElementById(id);
  const OPEN_KEY = "polyfax.contextOpen";
  const TIERS = { tiny: "Tiny", small: "Small", medium: "Medium", large: "Large", very_large: "Very large" };
  const ADDRESS = "https://github.com/";

  let deps = null;
  let context = { files: [], tokens_used: 0, vault: null };
  const busy = new Map(); // project id -> repository being bundled

  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    for (const child of children) if (child !== null && child !== undefined && child !== false) node.append(child);
    return node;
  }
  function button(className, label, onClick) {
    const node = el("button", className, label);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  }
  const compact = (n) => (n < 1000 ? String(n) : `${(n / 1000).toFixed(1)}k`);
  const projectVaultUrl = (id, suffix = "") => `/api/v1/projects/${encodeURIComponent(id)}/vault${suffix}`;
  const repoItems = () => (context.vault ? (context.vault.repos || context.vault.items || []) : []);
  const attachedItems = () => (context.vault ? (context.vault.attached_projects || []) : []);
  const attachableItems = () => (context.vault ? (context.vault.attachable_projects || []) : []);

  // ---- panel -------------------------------------------------------------------------------------------

  function setOpen(open) {
    $("context-box").classList.toggle("open", open);
    $("context-toggle").setAttribute("aria-expanded", String(open));
    $("context-body").hidden = !open;
    try { localStorage.setItem(OPEN_KEY, open ? "1" : "0"); } catch (error) { /* private mode: not remembered */ }
  }

  function source(name) {
    for (const tab of $("context-tabs").children) {
      const on = tab.dataset.source === name;
      tab.classList.toggle("active", on);
      tab.setAttribute("aria-selected", String(on));
    }
    $("ctx-github").hidden = name !== "github";
    $("ctx-files").hidden = name !== "files";
    $("ctx-local").hidden = name !== "local";
    $("ctx-projects").hidden = name !== "projects";
  }

  function reveal(name, focusId) {
    setOpen(true);
    source(name);
    const target = $(focusId);
    if (target) {
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "nearest" });
    }
  }

  function summary() {
    const vault = context.vault || { active_count: 0, count: 0, active_tokens: 0, attached_count: 0, attached_active_count: 0, attached_active_tokens: 0, pool_tokens: 24000 };
    const files = (context.files || []).length;
    const repos = repoItems().length;
    const attached = attachedItems().length;
    if (!files && !repos && !attached) return { text: "Empty", title: "No files, attached projects, or repositories in this project's Context Vault" };
    const parts = [];
    if (files) parts.push(`${files} ${files === 1 ? "file" : "files"}`);
    if (attached) parts.push(`${attached} ${attached === 1 ? "project" : "projects"}`);
    if (repos) parts.push(`${repos} ${repos === 1 ? "repo" : "repos"}`);
    const vaultActive = (vault.total_active_tokens !== undefined ? vault.total_active_tokens : (vault.active_tokens || 0) + (vault.attached_active_tokens || 0));
    const tokens = vaultActive + (files ? (context.tokens_used || 0) : 0);
    const budget = vault.vault_token_budget || vault.pool_tokens || 24000;
    const muted = (repos - (vault.active_count || 0)) + (attached - (vault.attached_active_count || 0));
    parts.push(`${(tokens / 1000).toFixed(1)}k / ${(budget / 1000).toFixed(0)}k tok`);
    return {
      text: parts.join(" \u00B7 "),
      title: muted ? `${muted} item(s) muted or unavailable: not counted and not sent to the planner` : "All active items in this project's Context Vault are available to the planner",
    };
  }

  // ---- cards -------------------------------------------------------------------------------------------

  function repoCard(item) {
    if (item.tampered || item.unsealed) {
      const drop = button("link-btn vault-remove", "Remove", () => changeRepo(item, { remove: true }));
      drop.setAttribute("aria-label", `Remove ${item.vault_id} from the vault`);
      const broken = el("li", "vault-card tampered-card", el("div", "vault-line", el("span", "vault-name", item.vault_id)),
        el("span", "vault-pill", item.unsealed ? "Stored by an earlier version. Remove it and bundle again." : "TAMPERED \u2014 seal mismatch. Not used by the planner."), el("div", "vault-actions", drop));
      broken.dataset.vault = item.vault_id;
      return broken;
    }
    const name = el("span", "vault-name", item.owner_repo);
    name.title = item.repo_url;
    const sha = el("span", "badge mono", item.commit_sha.slice(0, 7));
    sha.title = `${item.branch} @ ${item.commit_sha}`;
    const pill = el("span", "vault-pill num", `${TIERS[item.size_tier]} \u00B7 ${compact(item.actual_bundled_tokens)} / ${compact(item.scaled_budget_tokens)} tok \u00B7 ${item.compression_ratio}\u00D7`);
    pill.title = `${F.count(item.estimated_raw_tokens)} raw tokens, budget ${F.count(item.scaled_budget_tokens)}, compacted to ${F.count(item.actual_bundled_tokens)}`;

    const toggle = button("switch", item.active_in_planner ? "In Planner" : "Muted", () => changeRepo(item, { active: !item.active_in_planner }));
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", String(item.active_in_planner));
    toggle.setAttribute("aria-label", `Use ${item.owner_repo} in the planner`);
    const preview = button("link-btn vault-preview", "Preview", () => openRepoPreview(item).catch(deps.report));
    const remove = button("link-btn vault-remove", "Remove", () => changeRepo(item, { remove: true }));
    remove.setAttribute("aria-label", `Remove ${item.owner_repo} from the vault`);

    const node = el("li", item.active_in_planner ? "vault-card" : "vault-card muted-card",
      el("div", "vault-line", name, sha), item.ref ? el("div", "vault-ref mono", item.ref) : null, pill,
      el("div", "vault-actions", toggle, preview, remove));
    node.dataset.vault = item.vault_id;
    return node;
  }

  function projectCard(item) {
    const pid = item.source_project_id;
    const shortId = pid.slice(0, 8);
    if (item.tampered || item.unsealed || item.source_unavailable) {
      const drop = button("link-btn vault-remove", "Remove", () => changeProject(item, { remove: true }));
      drop.setAttribute("aria-label", `Remove attached project ${pid}`);
      const warnClass = item.source_tampered || item.tampered ? "vault-card tampered-card" : "vault-card warn-card";
      const reason = item.source_tampered || item.tampered
        ? "Source tampered \u2014 excluded from Planner"
        : "Source unavailable / tampered \u2014 excluded from Planner";
      const broken = el("li", warnClass,
        el("div", "vault-line", el("span", "vault-name", item.source_name || pid), el("span", "badge mono", shortId)),
        el("span", "vault-pill", reason),
        el("div", "vault-actions", drop));
      broken.dataset.attachedProject = pid;
      return broken;
    }
    const name = el("span", "vault-name", item.source_name || pid);
    name.title = `${item.source_name} (${pid})`;
    const tag = el("span", "badge mono", shortId);
    tag.title = `${pid} · ${item.source_run_id}`;
    const tierPart = item.source_tcb_tier ? ` \u00B7 ${item.source_tcb_tier}` : "";
    const langsPart = item.source_languages && item.source_languages.length ? ` \u00B7 ${item.source_languages.join(", ")}` : "";
    const pill = el("span", "vault-pill num", `Project${tierPart}${langsPart} \u00B7 ${compact(item.token_estimate || 0)} tok`);
    pill.title = `Verified run ${item.source_run_id} (${item.source_verdict})`;

    const toggle = button("switch", item.active_in_planner ? "In Planner" : "Muted", () => changeProject(item, { active: !item.active_in_planner }));
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", String(item.active_in_planner));
    toggle.setAttribute("aria-label", `Use attached project ${item.source_name || pid} in the planner`);
    const preview = button("link-btn vault-preview", "Preview", () => openProjectPreview(item).catch(deps.report));
    const remove = button("link-btn vault-remove", "Remove", () => changeProject(item, { remove: true }));
    remove.setAttribute("aria-label", `Remove attached project ${item.source_name || pid}`);

    const node = el("li", item.active_in_planner ? "vault-card" : "vault-card muted-card",
      el("div", "vault-line", name, tag),
      pill,
      el("div", "vault-actions", toggle, preview, remove));
    node.dataset.attachedProject = pid;
    return node;
  }

  function renderAttachable() {
    const list = $("attachable-list");
    list.textContent = "";
    const candidates = attachableItems();
    $("attachable-count").textContent = candidates.length ? `${candidates.length} verified` : "";
    if (!deps || !deps.projectId()) {
      list.append(el("li", "empty", "Open or create a project to attach verified projects."));
      return;
    }
    if (!candidates.length) {
      list.append(el("li", "empty", "No other verified projects in this workspace."));
      return;
    }
    for (const candidate of candidates) {
      const title = el("span", "attachable-name", candidate.name || candidate.project_id);
      title.title = `${candidate.name} (${candidate.project_id})`;
      const langs = candidate.languages && candidate.languages.length ? candidate.languages.join(", ") : "-";
      const shortTier = candidate.tcb_tier ? candidate.tcb_tier.replace(/^TIER_(\d+).*/, "T$1") : "";
      const tierBadge = shortTier ? el("span", "badge ok", shortTier) : null;
      if (tierBadge) tierBadge.title = candidate.tcb_tier;
      const meta = el("div", "attachable-meta mono",
        el("span", "", candidate.project_id.slice(0, 8)),
        tierBadge,
        el("span", "", langs));
      const action = button("ghost-btn", candidate.already_attached ? "Re-attach" : "Attach",
        () => attachProject(candidate.project_id).catch(deps.report));
      action.dataset.attachSource = candidate.project_id;
      const row = el("li", "attachable-row", el("div", "attachable-info", title, meta), action);
      list.append(row);
    }
  }

  function render(next) {
    if (next) context = { files: [], tokens_used: 0, vault: null, ...next };
    const { text, title } = summary();
    $("context-pill").textContent = text;
    $("context-pill").title = title;
    renderAttachable();
    const list = $("vault-list");
    list.textContent = "";
    const attached = attachedItems();
    const repos = repoItems();
    for (const item of attached) list.append(projectCard(item));
    for (const item of repos) list.append(repoCard(item));
    if (!attached.length && !repos.length) list.append(el("li", "empty", "No attached projects or bundled repositories."));
    const vault = context.vault;
    const storedTokens = (vault ? (vault.total_tokens || 0) + (vault.attached_tokens || 0) : 0);
    $("vault-tokens").textContent = (attached.length || repos.length) ? `${F.count(storedTokens)} tok stored` : "";
    renderProgress();
  }

  function renderProgress() {
    const repo = deps ? busy.get(deps.projectId()) : null;
    $("github-bundle").disabled = Boolean(repo);
    $("bundle-progress").hidden = !repo;
    $("bundle-progress").textContent = repo ? `Cloning & scaling budget with context-bundler\u2026 ${repo}` : "";
  }

  function showError(message, code) {
    const box = $("vault-error");
    box.textContent = "";
    box.hidden = !message;
    if (message) box.append(el("strong", "mono", code || "ERROR"), el("span", "", message));
  }

  // ---- actions -----------------------------------------------------------------------------------------

  async function refresh() {
    const id = deps.projectId();
    if (!id) return;
    const vault = await deps.api(projectVaultUrl(id));
    if (id === deps.projectId()) deps.onVault(vault);
  }

  async function changeRepo(item, what) {
    const id = deps.projectId();
    showError("");
    try {
      const reply = what.remove
        ? await deps.api(projectVaultUrl(id, `/repos/${item.vault_id}`), { method: "DELETE" })
        : await deps.api(projectVaultUrl(id, `/repos/${item.vault_id}`), { method: "PATCH", body: { active: what.active } });
      if (id === deps.projectId()) deps.onVault(reply.vault);
    } catch (error) { showError(error.message, error.code); }
  }

  async function attachProject(sourceProjectId) {
    showError("");
    let id = null;
    try {
      id = await deps.ensureProject();
      const reply = await deps.api(projectVaultUrl(id, "/projects"), {
        method: "POST",
        body: { source_project_id: sourceProjectId },
      });
      if (id === deps.projectId()) deps.onVault(reply.vault);
    } catch (error) {
      if (!id || id === deps.projectId()) showError(error.message, error.code);
    }
  }

  async function changeProject(item, what) {
    const id = deps.projectId();
    const pid = encodeURIComponent(item.source_project_id);
    showError("");
    try {
      const reply = what.remove
        ? await deps.api(projectVaultUrl(id, `/projects/${pid}`), { method: "DELETE" })
        : await deps.api(projectVaultUrl(id, `/projects/${pid}`), { method: "PATCH", body: { active: what.active } });
      if (id === deps.projectId()) deps.onVault(reply.vault);
    } catch (error) { showError(error.message, error.code); }
  }

  async function bundle() {
    const url = $("github-url").value.trim();
    if (!url) { $("github-url").focus(); return; }
    showError("");
    // The server is the authority; this only spares a request for what can never be one of its addresses.
    if (!url.startsWith(ADDRESS)) { showError(`Only public repositories at ${ADDRESS}owner/repo can be bundled.`, "GITHUB_URL_INVALID"); return; }
    if ($("github-bundle").disabled) return;
    $("github-bundle").disabled = true;
    let id = null;
    try {
      id = await deps.ensureProject();
      if (busy.has(id)) return;
      busy.set(id, url.slice(ADDRESS.length));
      deps.openLog();
      renderProgress();
      const reply = await deps.api(projectVaultUrl(id, "/repos"), { method: "POST", body: { repo_url: url, preset: $("github-preset").value } });
      if (id === deps.projectId()) { $("github-url").value = ""; deps.onVault(reply.vault); }
    } catch (error) {
      if (!id || id === deps.projectId()) showError(error.message, error.code);
    } finally {
      busy.delete(id);
      renderProgress();
    }
  }

  async function openRepoPreview(item) {
    const full = await deps.api(projectVaultUrl(deps.projectId(), `/repos/${item.vault_id}/preview`));
    $("vault-modal-kind").textContent = "Compacted repository map \u00B7 Plane 1 only";
    $("vault-modal-title").textContent = full.owner_repo;
    const facts = $("vault-modal-facts");
    facts.textContent = "";
    for (const [label, value] of [
      ["Branch", full.branch], ["Commit", full.commit_sha], ["Size tier", `${TIERS[full.size_tier]} \u00B7 ${full.preset} profile`],
      ["Source", `${F.count(full.source_file_count)} files, ${F.count(full.module_count)} modules, ${F.count(full.unit_count)} symbols`],
      ["Raw estimate", `${F.count(full.estimated_raw_tokens)} tok`], ["Scaled budget", `${F.count(full.scaled_budget_tokens)} tok`],
      ["Compacted", `${F.count(full.actual_bundled_tokens)} tok (${full.compression_ratio}\u00D7)`], ["Masked strings", String(full.redactions)],
      ["BLAKE3", full.spec_blake3_digest],
    ]) facts.append(el("dt", "micro-label", label), el("dd", "mono", value));
    $("vault-modal-spec").textContent = full.spec;
    $("vault-modal").showModal();
    $("vault-modal-spec").scrollTop = 0;
  }

  async function openProjectPreview(item) {
    const pid = encodeURIComponent(item.source_project_id);
    const full = await deps.api(projectVaultUrl(deps.projectId(), `/projects/${pid}/preview`));
    $("vault-modal-kind").textContent = "Attached verified project \u00B7 Plane 1 only (non-transitive)";
    $("vault-modal-title").textContent = `${full.source_name} (${full.source_project_id})`;
    const facts = $("vault-modal-facts");
    facts.textContent = "";
    for (const [label, value] of [
      ["Source project", full.source_project_id],
      ["Verified run", full.source_run_id],
      ["Verdict / Tier", `${full.source_verdict}${full.source_tcb_tier ? ` \u00B7 ${full.source_tcb_tier}` : ""}`],
      ["Languages", (full.source_languages || []).join(", ") || "none"],
      ["Units", String(full.source_unit_count || 0)],
      ["Token estimate", `${F.count(full.token_estimate || 0)} tok`],
      ["Cert digest (0x0c)", full.source_certificate_digest_0x0c || "\u2014"],
      ["Summary BLAKE3", full.summary_blake3_digest],
    ]) facts.append(el("dt", "micro-label", label), el("dd", "mono", value));
    $("vault-modal-spec").textContent = full.summary;
    $("vault-modal").showModal();
    $("vault-modal-spec").scrollTop = 0;
  }

  function init(wiring) {
    deps = wiring;
    let open = true;
    try { open = localStorage.getItem(OPEN_KEY) !== "0"; } catch (error) { /* keep it open */ }
    setOpen(open);
    source("github");
    $("context-toggle").addEventListener("click", () => setOpen($("context-body").hidden));
    for (const tab of $("context-tabs").children) tab.addEventListener("click", () => source(tab.dataset.source));
    $("github-form").addEventListener("submit", (event) => { event.preventDefault(); bundle().catch(deps.report); });
    $("vault-modal-close").addEventListener("click", () => $("vault-modal").close());
    $("vault-modal").addEventListener("click", (event) => { if (event.target === $("vault-modal")) $("vault-modal").close(); });
  }

  window.PolyfaxVault = { init, render, refresh, reveal, clearError: () => showError("") };
})();
