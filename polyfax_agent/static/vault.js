"use strict";
/* The collapsible context panel and the Context Vault of compacted public repositories. Text nodes only. */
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
  const vaultUrl = (suffix, id) => `/api/v1/plan/vault${suffix}?project_id=${id}`;
  const items = () => (context.vault ? context.vault.items : []);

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
  }

  function reveal(name, focusId) {
    setOpen(true);
    source(name);
    const target = $(focusId);
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: "nearest" });
  }

  // "2 files \u00B7 1 repo \u00B7 4.2k tok": files held, repositories vaulted, tokens the planner is given now.
  function summary() {
    const vault = context.vault || { active_count: 0, count: 0, active_tokens: 0 };
    const files = context.files.length;
    if (!files && !vault.count) return { text: "Empty", title: "No files or repositories" };
    const tokens = vault.active_tokens + (files ? context.tokens_used : 0);
    const muted = vault.count - vault.active_count;
    return {
      text: `${files} ${files === 1 ? "file" : "files"} \u00B7 ${vault.count} ${vault.count === 1 ? "repo" : "repos"} \u00B7 ${(tokens / 1000).toFixed(1)}k tok`,
      title: muted ? `${muted} of the repositories muted: not counted and not sent to the planner` : "All of it is available to the planner",
    };
  }

  // ---- list --------------------------------------------------------------------------------------------

  function card(item) {
    if (item.tampered || item.unsealed) {
      const drop = button("link-btn vault-remove", "Remove", () => change(item, { remove: true }));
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

    const toggle = button("switch", item.active_in_planner ? "In Planner" : "Muted", () => change(item, { active: !item.active_in_planner }));
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", String(item.active_in_planner));
    toggle.setAttribute("aria-label", `Use ${item.owner_repo} in the planner`);
    const preview = button("link-btn vault-preview", "Preview", () => openPreview(item).catch(deps.report));
    const remove = button("link-btn vault-remove", "Remove", () => change(item, { remove: true }));
    remove.setAttribute("aria-label", `Remove ${item.owner_repo} from the vault`);

    const node = el("li", item.active_in_planner ? "vault-card" : "vault-card muted-card",
      el("div", "vault-line", name, sha), item.ref ? el("div", "vault-ref mono", item.ref) : null, pill,
      el("div", "vault-actions", toggle, preview, remove));
    node.dataset.vault = item.vault_id;
    return node;
  }

  function render(next) {
    if (next) context = { files: [], tokens_used: 0, vault: null, ...next };
    const { text, title } = summary();
    $("context-pill").textContent = text;
    $("context-pill").title = title;
    const list = $("vault-list");
    list.textContent = "";
    for (const item of items()) list.append(card(item));
    if (!items().length) list.append(el("li", "empty", "No bundled repositories."));
    const vault = context.vault;
    $("vault-tokens").textContent = vault && vault.count ? `${F.count(vault.total_tokens)} tok stored` : "";
    renderProgress();
  }

  function renderProgress() {
    const repo = busy.get(deps.projectId());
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
    const vault = await deps.api(vaultUrl("", id));
    if (id === deps.projectId()) deps.onVault(vault);
  }

  async function change(item, what) {
    const id = deps.projectId();
    showError("");
    try {
      const reply = what.remove
        ? await deps.api(vaultUrl(`/${item.vault_id}`, id), { method: "DELETE" })
        : await deps.api(`/api/v1/plan/vault/${item.vault_id}`, { method: "PATCH", body: { project_id: id, active_in_planner: what.active } });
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
      const reply = await deps.api("/api/v1/plan/vault/bundle-github", { method: "POST", body: { repo_url: url, preset: $("github-preset").value, project_id: id } });
      if (id === deps.projectId()) { $("github-url").value = ""; deps.onVault(reply.vault); }
    } catch (error) {
      if (!id || id === deps.projectId()) showError(error.message, error.code);
    } finally {
      busy.delete(id);
      renderProgress();
    }
  }

  async function openPreview(item) {
    const full = await deps.api(vaultUrl(`/${item.vault_id}`, deps.projectId()));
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
