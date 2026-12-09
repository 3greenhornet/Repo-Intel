/* RepoIntel dashboard — dependency-free SPA (hash routing). Every server string
 * goes through esc() before it touches innerHTML. */
"use strict";

// ------------------------------------------------------------------ utilities
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
const fmt = (n, d = 0) => (n == null || Number.isNaN(+n) ? "—" : (+n).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d }));
const pct = (n, d = 0) => (n == null ? "—" : `${fmt(n * 100, d)}%`);
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch { return d; } },
  set(k, v) { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch { /* private mode */ } },
};

function timeAgo(ts) {
  if (!ts) return "—";
  const t = new Date(String(ts).includes("T") || String(ts).endsWith("Z") ? ts : String(ts).replace(" ", "T") + "Z");
  const s = (Date.now() - t.getTime()) / 1000;
  if (Number.isNaN(s)) return esc(ts);
  if (s < 60) return "just now";
  const units = [[60, "minute"], [3600, "hour"], [86400, "day"], [2592000, "month"], [31536000, "year"]];
  let label = "minute", value = s / 60;
  for (let i = units.length - 1; i >= 0; i--) {
    if (s >= units[i][0]) { value = s / units[i][0]; label = units[i][1]; break; }
  }
  const v = Math.floor(value);
  return `${v} ${label}${v === 1 ? "" : "s"} ago`;
}
function shortPath(p, max = 48) {
  p = String(p || "");
  return p.length <= max ? p : "…" + p.slice(p.length - max + 1);
}
function debounce(fn, ms = 200) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }

// ------------------------------------------------------------------ state
const state = {
  repos: [],
  repoId: store.get("ri.repo", ""),
  token: store.get("ri.token", ""),
  cache: new Map(),      // path -> {t, data}
  ask: { mode: "answer", last: null, running: false },
  findings: { sev: "", type: "", tool: "", q: "", sort: "severity", dir: -1, page: 0, showDismissed: false, scope: "focus" },
};
const SEV_ORDER = { blocker: 5, critical: 4, major: 3, minor: 2, info: 1 };
const SEV_LABEL = { blocker: "Blocker", critical: "Critical", major: "Major", minor: "Minor", info: "Info" };
const SEV_COLOR = { blocker: "var(--critical)", critical: "var(--critical)", major: "var(--serious)", minor: "var(--warning)", info: "var(--neutral)" };
const TYPE_LABEL = {
  vulnerability: "Vulnerability", bug: "Bug", code_smell: "Code smell", architecture_violation: "Architecture",
  test_gap: "Test gap", doc_gap: "Docs gap", error_handling_gap: "Error handling", incomplete_feature: "Incomplete feature",
  satd: "Self-admitted debt", security: "Security", td_prediction: "Tech-debt hotspot",
  defect_prediction: "Defect hotspot", smell_prediction: "Smell hotspot",
};
const typeLabel = (t) => TYPE_LABEL[t] || String(t || "other").replace(/_/g, " ");

// ------------------------------------------------------------------ API
class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}
async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (opts.body && typeof opts.body !== "string") { headers["content-type"] = "application/json"; opts.body = JSON.stringify(opts.body); }
  if (state.token) headers.authorization = `Bearer ${state.token}`;
  let res;
  try { res = await fetch(path, { ...opts, headers }); }
  catch (e) { throw new ApiError("Cannot reach the RepoIntel API. Is the server running?", 0); }
  if (!res.ok) {
    let detail = res.statusText;
    try { const j = await res.json(); detail = j.detail || j.error || JSON.stringify(j); } catch { /* not json */ }
    if (res.status === 401) detail = "Authentication required — set an API token (key icon, top right).";
    if (res.status === 429) detail = "Rate limited by the server — wait a moment and retry.";
    throw new ApiError(typeof detail === "string" ? detail : JSON.stringify(detail), res.status);
  }
  return res.headers.get("content-type")?.includes("json") ? res.json() : res.text();
}
async function cached(path, ttl = 30000) {
  const hit = state.cache.get(path);
  if (hit && Date.now() - hit.t < ttl) return hit.data;
  const data = await api(path);
  if (data?.ranking !== "partial") state.cache.set(path, { t: Date.now(), data });  // never keep a half-finished ranking
  return data;
}
const repoPath = (suffix = "") => `/api/v1/repos/${encodeURIComponent(state.repoId)}${suffix}`;

// ------------------------------------------------------------------ UI primitives
function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = "toast" + (isError ? " error" : "");
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), isError ? 7000 : 3500);
}
const sevBadge = (s) => {
  s = (s || "info").toLowerCase();
  return `<span class="badge sev-${esc(s)}"><span class="dot"></span>${esc(SEV_LABEL[s] || s)}</span>`;
};
const empty = (title, body = "") => `<div class="empty"><div class="title">${esc(title)}</div>${body}</div>`;
const errorBox = (e) => `<div class="error-box">${esc(e.message || e)}</div>`;
const skeleton = (rows = 4) => `<div style="display:grid;gap:10px;padding:16px">${Array.from({ length: rows }, (_, i) =>
  `<div class="skeleton" style="width:${90 - i * 12}%"></div>`).join("")}</div>`;
function card(title, body, { sub = "", right = "", flush = false, id = "" } = {}) {
  return `<section class="card"${id ? ` id="${esc(id)}"` : ""}>
    <div class="card-head"><h2>${esc(title)}</h2>${sub ? `<span class="sub">${sub}</span>` : ""}<div class="right">${right}</div></div>
    <div class="card-body${flush ? " flush" : ""}">${body}</div></section>`;
}
function stat(label, value, foot = "", extra = "") {
  return `<div class="card stat"><div class="label">${label}</div><div class="value">${value}${extra}</div>${foot ? `<div class="foot">${foot}</div>` : ""}</div>`;
}
/** Horizontal bars: single series, magnitude -> one hue; values always printed. */
function bars(items, { max, onClickAttr = null, valueFmt = (v) => fmt(v) } = {}) {
  if (!items.length) return empty("Nothing to show yet");
  const m = max ?? Math.max(...items.map((i) => i.value), 1);
  return `<div class="bars">${items.map((i) => `
    <div class="bar-row"${onClickAttr ? ` ${onClickAttr(i)} style="cursor:pointer"` : ""} data-tip="${esc(i.tip || `${i.label}: ${valueFmt(i.value)}`)}">
      <span class="name" title="${esc(i.label)}">${esc(i.label)}</span>
      <span class="bar-track"><span class="bar-fill" style="width:${Math.max(1.5, (i.value / m) * 100)}%"></span></span>
      <span class="val">${valueFmt(i.value)}</span>
    </div>`).join("")}</div>`;
}
/** Stacked severity bar with legend (status palette + text labels). */
function severityStack(bySev) {
  const order = ["blocker", "critical", "major", "minor", "info"].filter((s) => bySev[s]);
  const total = order.reduce((a, s) => a + bySev[s], 0);
  if (!total) return empty("No findings", "The analyzers found nothing to report in this repository.");
  return `<div class="stack" role="img" aria-label="Findings by severity">${order.map((s) =>
    `<span style="width:${(bySev[s] / total) * 100}%;background:${SEV_COLOR[s]}" data-tip="${esc(SEV_LABEL[s])}: ${bySev[s]} (${pct(bySev[s] / total)})"></span>`).join("")}</div>
    <div class="legend">${order.map((s) => `<span><i style="background:${SEV_COLOR[s]}"></i>${esc(SEV_LABEL[s])} <b>${fmt(bySev[s])}</b></span>`).join("")}</div>`;
}
/** Diverging bars around zero: raises (red pole) vs lowers (blue pole); the sign is
 *  also printed so direction never depends on colour alone. */
function signedBars(items) {
  const m = Math.max(...items.map((i) => Math.abs(i.c)), 1e-9);
  return `<div class="bars">${items.map((i) => {
    const w = (Math.abs(i.c) / m) * 50;
    const up = i.c >= 0;
    return `<div class="bar-row" data-tip="${esc(i.label)} ${up ? "raises" : "lowers"} the score by ${fmt(Math.abs(i.c), 3)}${i.v != null ? ` (value ${fmt(i.v, 2)})` : ""}">
      <span class="name">${esc(i.label)}</span>
      <span class="bar-track" style="position:relative;background:var(--surface-2)">
        <span style="position:absolute;left:50%;top:0;bottom:0;width:1px;background:var(--border-strong)"></span>
        <span style="position:absolute;top:0;bottom:0;${up ? "left:50%" : `right:50%`};width:${w}%;background:${up ? "var(--div-up)" : "var(--div-down)"};border-radius:${up ? "0 4px 4px 0" : "4px 0 0 4px"}"></span>
      </span>
      <span class="val mono">${up ? "+" : "−"}${fmt(Math.abs(i.c), 3)}</span></div>`;
  }).join("")}</div>
  <div class="legend"><span><i style="background:var(--div-up)"></i>Raises predicted risk</span><span><i style="background:var(--div-down)"></i>Lowers predicted risk</span></div>`;
}
function meter(v) {
  const w = Math.max(0, Math.min(1, +v || 0)) * 100;
  return `<span class="meter" aria-hidden="true"><span style="width:${w}%"></span></span>`;
}

// tooltips for any [data-tip]
document.addEventListener("mouseover", (e) => {
  const el = e.target.closest("[data-tip]");
  const tip = $("#tooltip");
  if (!el) { tip.hidden = true; return; }
  tip.textContent = el.dataset.tip;
  tip.hidden = false;
});
document.addEventListener("mousemove", (e) => {
  const tip = $("#tooltip");
  if (tip.hidden) return;
  tip.style.left = Math.min(e.clientX + 12, innerWidth - tip.offsetWidth - 8) + "px";
  tip.style.top = (e.clientY + 14) + "px";
});

// ------------------------------------------------------------------ drawer
function openDrawer(title, sub, html) {
  $("#drawer-title").textContent = title;
  $("#drawer-sub").innerHTML = sub || "";
  $("#drawer-body").innerHTML = html;
  $("#drawer").classList.add("open");
  $("#scrim").classList.add("open");
  $("#drawer-close").focus();
}
function closeDrawer() {
  $("#drawer").classList.remove("open");
  $("#scrim").classList.remove("open");
}
$("#drawer-close").addEventListener("click", closeDrawer);
$("#scrim").addEventListener("click", closeDrawer);

/** Code viewer with highlighted range; loads from the file endpoint. */
async function codeBlock(path, start, end, ctx = 6) {
  if (!path || path.startsWith("issue:") || path.startsWith("pr:")) {
    return `<div class="notice">No source file for this item (${esc(path || "unknown")}).</div>`;
  }
  try {
    const s = Math.max(1, +start || 1), e = Math.max(s, +end || s);
    const d = await api(`${repoPath("/file")}?path=${encodeURIComponent(path)}&start=${s}&end=${e}&context=${ctx}`);
    const rows = d.lines.map((l) =>
      `<tr class="${l.n >= s && l.n <= e ? "hl" : ""}"><td class="ln">${l.n}</td><td>${esc(l.text) || " "}</td></tr>`).join("");
    const vscode = d.absolute_path ? `vscode://file/${encodeURI(d.absolute_path.replace(/\\/g, "/"))}:${s}` : "";
    return `<div class="toolbar" style="margin:0">
        <span class="mono subtle">${esc(path)}:${s}${e !== s ? "-" + e : ""} · ${fmt(d.total_lines)} lines</span>
        <span class="grow"></span>
        <button class="btn sm" data-copy="${esc(path)}:${s}">Copy location</button>
        ${vscode ? `<a class="btn sm" href="${esc(vscode)}">Open in VS Code</a>` : ""}
      </div>
      <div class="code"><table><tbody>${rows}</tbody></table></div>`;
  } catch (err) {
    return `<div class="notice">Source unavailable: ${esc(err.message)}</div>`;
  }
}
document.addEventListener("click", (e) => {
  const c = e.target.closest("[data-copy]");
  if (!c) return;
  navigator.clipboard?.writeText(c.dataset.copy).then(() => toast("Copied"), () => toast("Copy failed", true));
});

// ------------------------------------------------------------------ markdown (safe subset)
function expandNums(spec) {
  const out = [];
  for (const part of spec.split(/,|\band\b/)) {
    const m = part.trim().match(/^(\d+)\s*-\s*(\d+)$/);
    if (m) { for (let i = +m[1]; i <= +m[2] && out.length < 50; i++) out.push(i); }
    else if (/^\d+$/.test(part.trim())) out.push(+part.trim());
  }
  return out;
}
function inline(text) {
  return text
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\[Evidence\s+([\d,\s\-and]+)\]/gi, (_, spec) =>
      expandNums(spec).map((n) => `<button class="cite" data-cite="${n}" title="Show source ${n}">${n}</button>`).join(""));
}
function markdown(src) {
  const lines = esc(src).split("\n");
  let html = "", list = null, inCode = false, code = [];
  const closeList = () => { if (list) { html += `</${list}>`; list = null; } };
  for (const raw of lines) {
    const line = raw.replace(/\s+$/, "");
    if (/^```/.test(line)) {
      if (inCode) { html += `<pre><code>${code.join("\n")}</code></pre>`; code = []; inCode = false; }
      else { closeList(); inCode = true; }
      continue;
    }
    if (inCode) { code.push(line); continue; }
    let m;
    if ((m = line.match(/^#{1,4}\s+(.*)/))) { closeList(); html += `<h4>${inline(m[1])}</h4>`; continue; }
    if ((m = line.match(/^\s*[-*]\s+(.*)/))) { if (list !== "ul") { closeList(); html += "<ul>"; list = "ul"; } html += `<li>${inline(m[1])}</li>`; continue; }
    if ((m = line.match(/^\s*\d+[.)]\s+(.*)/))) { if (list !== "ol") { closeList(); html += "<ol>"; list = "ol"; } html += `<li>${inline(m[1])}</li>`; continue; }
    if (!line.trim()) { closeList(); continue; }
    closeList();
    html += `<p>${inline(line)}</p>`;
  }
  if (inCode) html += `<pre><code>${code.join("\n")}</code></pre>`;
  closeList();
  return html;
}

// ------------------------------------------------------------------ repos & health chrome
async function loadRepos() {
  const d = await api("/api/v1/repos");
  state.repos = d.repositories || [];
  const sel = $("#repo-select");
  if (!state.repos.length) {
    sel.innerHTML = `<option value="">No repositories indexed</option>`;
    state.repoId = "";
  } else {
    if (!state.repos.some((r) => r.id === state.repoId)) state.repoId = state.repos[0].id;
    // Disambiguate repos that share a name (e.g. the same project indexed twice).
    const counts = {};
    state.repos.forEach((r) => { counts[r.name] = (counts[r.name] || 0) + 1; });
    sel.innerHTML = state.repos.map((r) =>
      `<option value="${esc(r.id)}"${r.id === state.repoId ? " selected" : ""}>${esc(r.name)}${counts[r.name] > 1 ? ` · ${esc(r.id.slice(0, 8))}` : ""}${r.status !== "ready" ? ` (${esc(r.status)})` : ""}</option>`).join("");
  }
  store.set("ri.repo", state.repoId);
  $("#nav-repos").textContent = state.repos.length || "";
  updateRepoMeta();
}
function currentRepo() { return state.repos.find((r) => r.id === state.repoId); }
function updateRepoMeta() {
  const r = currentRepo();
  $("#repo-meta").innerHTML = r ? `${esc(r.branch || "")}${r.last_indexed_commit ? ` @ <span class="mono">${esc(r.last_indexed_commit.slice(0, 7))}</span>` : ""} · indexed ${esc(timeAgo(r.last_indexed_at))}` : "";
}
async function loadChrome() {
  try {
    const h = await api("/api/v1/health");
    const ok = h.status === "healthy";
    $("#foot-health").innerHTML = `<span class="dot ${ok ? "good" : "warning"}"></span> API ${esc(h.status)} · v${esc(h.version || "")}`;
  } catch (e) {
    $("#foot-health").innerHTML = `<span class="dot critical"></span> API unreachable`;
  }
  // ICE status lives in ui/status.js (three states, re-checked every 10 s while visible).
}

// ------------------------------------------------------------------ routing
const routes = {};
function route(name, render) { routes[name] = render; }
// Old links keep working: Architecture became the Map, "ICE link" became Connections.
const ROUTE_ALIASES = { architecture: "map", ice: "connections" };
// Pages that make sense before any repository is indexed.
const NO_REPO_ROUTES = ["repositories", "connections", "activity", "cases", "case", "glossary", "discovery", "goals", "controls"];
function currentRoute() {
  const h = location.hash.replace(/^#\/?/, "");
  let [name, query] = h.split("?");
  name = ROUTE_ALIASES[name] || name;
  return { name: routes[name] ? name : "overview", params: new URLSearchParams(query || "") };
}
let renderSeq = 0;
async function render() {
  const { name, params } = currentRoute();
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.route === name));
  // Each render gets its own container: a slow page that finishes after the user moved on
  // writes into a detached element instead of over the page now on screen.
  const seq = ++renderSeq;
  const view = document.createElement("div");
  view.className = "view-page";
  $("#view").replaceChildren(view);
  closeDrawer();
  if (!state.repoId && !NO_REPO_ROUTES.includes(name)) {
    view.innerHTML = typeof firstRunHtml === "function" ? firstRunHtml() : `<div class="page-head"><div><h1>Welcome</h1><div class="desc">Add a repository to get started.</div></div></div>
      ${card("No repositories yet", `<p class="muted">Add a local path or a GitHub URL on the <a href="#/repositories">Repositories</a> page.</p>`)}`;
    return;
  }
  view.innerHTML = skeleton(6);
  try {
    await routes[name](view, params);
  } catch (e) {
    if (seq !== renderSeq) return;  // stale page: the error belongs to a view that is gone
    view.innerHTML = `<div class="page-head"><h1>Something went wrong</h1></div>${errorBox(e)}`;
  }
  if (seq !== renderSeq) return;
  if (typeof afterRender === "function") afterRender(view, name);
  const navLink = $(`#nav a[data-route="${name}"]`);
  const label = navLink ? [...navLink.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join("").trim() : "";
  document.title = `${label || "RepoIntel"} · RepoIntel with ICE`;
  if (typeof decorateTerms === "function") decorateTerms(view);
}
window.addEventListener("hashchange", render);

// ------------------------------------------------------------------ data helpers
async function getFindings() {
  const d = await cached(`/api/v1/findings/${encodeURIComponent(state.repoId)}?dedupe=true&limit=5000`);
  const all = d.findings || [];
  const open = all.filter((f) => !isDismissed(f) && inScope(f, "focus")).length;
  $("#nav-findings").textContent = open ? fmt(open) : "";
  return all;
}
const isDismissed = (f) => !!(f.triage && f.triage.status && f.triage.status !== "open");
// FIX-050: "focus" = worth a look (review tier, not in a legacy folder); rows from
// an older server without `tier` count as focus.
const SCOPES = {
  focus: { label: "Worth a look", tip: "Possible bugs, security problems and unfinished code, outside legacy folders" },
  maintain: { label: "Maintenance", tip: "Very complex functions, modules with no tests, errors that are silently ignored. Worth planning, not urgent" },
  legacy: { label: "Legacy folders", tip: "Everything except cleanup, in folders marked low priority for this repository" },
  cleanup: { label: "Cleanup", tip: "Missing docstrings, file or network calls without error handling, and minor style or size issues. Fine to leave for later" },
  all: { label: "Everything", tip: "Every finding, nothing grouped" },
};
function inScope(f, scope) {
  const tier = f.tier || "review", low = !!f.low_priority;
  if (scope === "focus") return f.focus !== undefined ? !!f.focus : tier === "review" && !low;
  if (scope === "maintain") return tier === "maintain" && !low;
  if (scope === "legacy") return tier !== "cleanup" && low;
  if (scope === "cleanup") return tier === "cleanup";
  return true;
}
const TRIAGE_LABEL = { dismissed: "Dismissed", accepted_risk: "Risk accepted" };
function invalidateFindingViews() {
  for (const k of [...state.cache.keys()]) {
    if (k.includes("/findings/") || k.endsWith("/health-score") || k.includes("/recommendations")) state.cache.delete(k);
  }
}
const SEV_MEANS = {
  blocker: "Fix this before shipping: it can break the product or be exploited.",
  critical: "Fix this soon: it is a likely security hole or a bug that loses data.",
  major: "Worth fixing: code like this often causes bugs.",
  minor: "Cleanup: it makes the code harder to read or change, but works.",
  info: "A note, not a problem.",
};

function findingDrawer(f) {
  const loc = `${f.file_path || "?"}:${f.line_start || 0}`;
  const tools = (f.reported_by || [{ tool: f.tool, rule_id: f.rule_id }]);
  openDrawer(f.message || f.rule_id, `${sevBadge(f.severity)} <span class="tag">${esc(typeLabel(f.finding_type))}</span> <span class="mono">${esc(loc)}</span>`, `
    <p class="answer-line" style="font-size:16px;margin-top:0">${esc(SEV_MEANS[f.severity] || "A note about the code.")}</p>
    <dl class="kv">
      <dt>Rule</dt><dd class="mono">${esc(f.rule_id)}</dd>
      <dt>Reported by</dt><dd>${tools.map((t) => `<span class="tag">${esc(t.tool)}</span> <span class="mono subtle">${esc(t.rule_id)}</span>`).join("<br>")}</dd>
      <dt>Status</dt><dd>${esc(f.status || "open")}</dd>
      <dt>How sure</dt><dd>${f.confidence != null ? `${pct(f.confidence)} (how often this rule is right, not a probability for this line)` : "—"}</dd>
      <dt>First seen</dt><dd>${esc(timeAgo(f.created_at))}</dd>
    </dl>
    <div id="fd-code">${skeleton(3)}</div>
    <div class="toolbar">
      ${explainButton({ kind: "finding", title: f.message || f.rule_id, rule: f.rule_id, file_path: f.file_path, line: f.line_start, text: `${typeLabel(f.finding_type)}, severity ${f.severity}` }, "Explain this", "btn primary")}
      <button class="btn" id="fd-ask">Ask about it</button>
      <button class="btn" id="fd-ice" title="Adds it to this repository's ICE case as evidence, so ICE can weigh it">Give it to ICE</button>
      <button class="btn" id="fd-lab" title="The Lab drafts a fix in a sandbox copy; nothing changes until you press Apply">Draft a fix</button>
    </div>
    <section class="card"><div class="card-body" style="padding-top:12px">
      <h3 style="margin-bottom:8px">Not a real problem?</h3>
      ${isDismissed(f) ? `<div class="notice" style="margin-bottom:8px">${esc(TRIAGE_LABEL[f.triage.status] || f.triage.status)}${f.triage.reason ? ` — ${esc(f.triage.reason)}` : ""} · ${esc(timeAgo(f.triage.updated_at))}</div>` : ""}
      <label class="field">Reason (optional)<input type="text" id="fd-reason" maxlength="500" placeholder="e.g. test fixture, not reachable in production"></label>
      <div class="toolbar" style="margin:10px 0 0">
        ${isDismissed(f) ? `<button class="btn" data-triage="open">Reopen</button>` : `
          <button class="btn" data-triage="dismissed">It is a false alarm</button>
          <button class="btn" data-triage="accepted_risk">Real, but we accept it</button>`}
      </div>
      <div class="subtle" style="font-size:12px;margin-top:6px">Your choice is kept when the repository is re-read, and the finding no longer counts against the grade or in Priorities.</div>
    </div></section>`);
  $$("[data-triage]", $("#drawer-body")).forEach((b) => b.onclick = async () => {
    b.disabled = true;
    try {
      await api(repoPath("/triage"), { method: "PUT", body: { fingerprint: f.fingerprint, status: b.dataset.triage, reason: $("#fd-reason").value } });
      toast(b.dataset.triage === "open" ? "Finding reopened" : `Marked: ${TRIAGE_LABEL[b.dataset.triage]}`);
      invalidateFindingViews();
      closeDrawer();
      render();
    } catch (e) { toast(e.message, true); b.disabled = false; }
  });
  codeBlock(f.file_path, f.line_start, f.line_end || f.line_start).then((h) => { const el = $("#fd-code"); if (el) el.innerHTML = h; });
  $("#fd-ask").onclick = () => {
    askAbout({ title: `${f.message || f.rule_id} (${f.rule_id})`, text: `Finding at ${loc}`, file_path: f.file_path, line: f.line_start },
      "Why is this a problem here, what code depends on it, and how should it be fixed?");
  };
  $("#fd-lab").onclick = () => {
    state.labPrefill = {
      files: f.file_path,
      instruction: `Fix this ${typeLabel(f.finding_type).toLowerCase()} reported by ${(f.reported_by || [{ tool: f.tool }]).map((t) => t.tool).join(", ")} at ${loc} (${f.rule_id}): ${f.message}\nKeep behaviour and public functions unchanged; make the smallest safe change.`,
    };
    location.hash = "#/lab";
  };
  $("#fd-ice").onclick = async (ev) => {
    ev.target.disabled = true;
    try {
      const r = await api("/api/v1/ice/ingest-finding", { method: "POST", body: { finding: f, repo_id: currentRepo()?.name || state.repoId } });
      const msg = { ingested: "Given to ICE: it is now evidence in this repository's case", queued_offline: "ICE is not answering; it will get this as soon as it is back", rejected: "ICE did not accept this finding" }[r.status] || `ICE: ${r.status}`;
      toast(msg, r.status === "rejected");
      loadChrome();
    } catch (e) { toast(e.message, true); }
    ev.target.disabled = false;
  };
}

// ================================================================== Overview
route("overview", async (view) => {
  const rid = encodeURIComponent(state.repoId);
  const [detail, health, risk, recs, queries, findings, audit, selfAudit] = await Promise.all([
    cached(repoPath()), cached(repoPath("/health-score")),
    cached(repoPath("/risk?limit=6")).catch(() => ({ files: [] })),
    cached(`/api/v1/findings/${rid}/recommendations?limit=6`).catch(() => ({ recommendations: [] })),
    cached(repoPath("/queries?limit=6")).catch(() => ({ queries: [] })),
    getFindings(),
    cached(repoPath("/audit")).catch(() => null),
    api("/api/v1/self-audit/latest").catch(() => null),
  ]);
  const saRepo = (selfAudit?.repos || []).find((r) => r.repo_id === rid);
  const st = detail.stats || {};
  const ing = st.ingestion || {}, par = st.parsing || {}, hist = st.history || {};
  const cats = ing.by_category || {};
  const q = detail.queries || {};
  // FIX-050: the first screen counts only findings worth a look; cleanup and
  // legacy folders stay one click away on the Findings page.
  const focusRows = findings.filter((f) => !isDismissed(f) && inScope(f, "focus"));
  const bySev = {}, typeCount = {};
  for (const f of focusRows) {
    bySev[f.severity || "info"] = (bySev[f.severity || "info"] || 0) + 1;
    typeCount[f.finding_type || "unknown"] = (typeCount[f.finding_type || "unknown"] || 0) + 1;
  }
  const allSev = health.by_severity || {};
  const crit = (allSev.critical || 0) + (allSev.blocker || 0);
  const tiers = health.by_tier || {};
  const setAside = (tiers.cleanup || 0) + (tiers.maintain || 0) + (tiers.low_priority || 0);
  const byType = Object.entries(typeCount).map(([k, v]) => ({ label: typeLabel(k), value: v, key: k }))
    .sort((a, b) => b.value - a.value);
  const phases = ["ingestion", "parsing", "analysis", "quality_prediction", "history"]
    .filter((p) => st[p] && st[p].seconds != null).map((p) => ({ label: p.replace("_", " "), value: st[p].seconds }));

  view.innerHTML = `
    <div class="page-head">
      <div><h1>${esc(detail.name)}</h1>
        <div class="desc">${esc(detail.url)} · ${esc(detail.branch || "")} · indexed ${esc(timeAgo(detail.last_indexed_at))}</div></div>
      <div class="actions">
        <a class="btn" href="#/findings">All findings</a>
        <a class="btn primary" href="#/ask">Ask a question</a>
      </div>
    </div>
    <div class="grid cols-4">
      ${stat("Health", `<span>${esc(health.grade)}</span>`, `${fmt(health.health_score, 0)} of 100${health.lines_of_code ? ` · ${fmt(focusRows.length / Math.max(1, health.lines_of_code / 1000), 1)} worth a look per 1,000 lines` : ""}`)}
      ${stat("Fix first", fmt(crit), `${crit ? `<a href="#/findings" data-crit>critical or blocking ${crit === 1 ? "problem" : "problems"}</a>, of ${fmt(focusRows.length)} worth a look` : bySev.major ? `nothing critical; ${fmt(focusRows.length)} worth a look, ${fmt(bySev.major)} of them major` : `nothing critical or major; the rest is cleanup`}${setAside ? `<div class="subtle" style="font-size:12px;margin-top:4px">${fmt(setAside)} more set aside as <a href="#/findings" data-scope="maintain">maintenance</a>, <a href="#/findings" data-scope="legacy">legacy</a> or <a href="#/findings" data-scope="cleanup">cleanup</a></div>` : ""}`)}
      ${stat("Files", fmt(ing.files), Object.entries(cats).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${fmt(v)} ${esc(k === "code" ? "with code" : k)}`).join(", ") || "—")}
      ${stat("Functions & classes", fmt(par.symbols), `${fmt(par.symbols_by_type?.function)} functions and ${fmt(par.symbols_by_type?.class)} classes, joined by ${fmt(par.edges_by_type?.calls)} calls`)}
    </div>
    <div class="grid split" style="margin-top:16px">
      <div>
        ${card("How serious the findings are", severityStack(bySev), { sub: "findings worth a look, each counted once even when several tools report it" })}
        ${card("What kind of problems", bars(byType, { onClickAttr: (i) => `data-goto-type="${esc(i.key)}"` }), { sub: "click a bar to see them" })}
        ${card("Fix these first", recs.recommendations?.length ? `<ul class="list">${recs.recommendations.map((r) => `
            <li class="clickable" data-rec="${esc(r.finding_id)}" style="cursor:pointer">
              ${sevBadge(r.severity)}
              <div class="grow"><div class="title">${esc(r.message)}</div>
              <div class="meta mono">${esc(r.file)}:${esc(String(r.lines).split("-")[0])} · ${esc(r.rule)}</div></div>
              <span class="subtle" data-tip="Priority = severity × impact">${meter(r.priority)} ${fmt(r.priority, 2)}</span>
            </li>`).join("")}</ul>` : empty("Nothing to prioritise"), { flush: true, sub: "most severe, in the code the most other code depends on", right: `<a class="btn sm ghost" href="#/recommendations">View all</a>` })}
      </div>
      <div>
        ${card("Files most likely to break", risk.files?.length ? `<ul class="list">${risk.files.map((f) => `
            <li data-risk="${esc(f.file_path)}" style="cursor:pointer"><div class="grow"><div class="title mono" style="font-size:12.5px">${esc(shortPath(f.file_path, 44))}</div>
            <div class="meta">${fmt(f.findings)} findings · ${pct(f.predictions.defect)} chance of a defect · ${pct(f.predictions.td)} chance of tech debt</div></div>
            <span>${meter(f.risk)}</span></li>`).join("")}</ul>` : empty("No risk estimate yet", "Re-index the repository to compute one."), { flush: true, right: `<a class="btn sm ghost" href="#/risk">View all</a>` })}
        ${card("Questions asked here", queries.queries?.length ? `<ul class="list">${queries.queries.map((x) => `
            <li data-requery="${esc(x.query)}" style="cursor:pointer"><div class="grow"><div class="title">${esc(x.query)}</div>
            <div class="meta">${esc(timeAgo(x.created_at))} · ${fmt(x.elapsed_seconds, 1)} s · confidence ${pct(x.confidence)}${x.grounded ? "" : " · not grounded"}</div></div></li>`).join("")}</ul>` : empty("No questions yet", "Ask one: answers cite the exact lines they come from."), { flush: true, sub: q.n ? `${fmt(q.n)} total · avg ${fmt(q.avg_latency, 1)} s` : "" })}
        ${card("About this index", `<dl class="kv">
            <dt>Commit</dt><dd class="mono">${esc((detail.last_indexed_commit || "—").slice(0, 12))}</dd>
            <dt>Status</dt><dd>${esc(detail.status)}</dd>
            <dt>Analyzers</dt><dd>${(st.analysis?.tools || []).map((t) => `<span class="tag">${esc(t)}</span>`).join(" ") || "—"}</dd>
            <dt>Graph</dt><dd>${fmt(st.knowledge_base?.graph?.nodes)} nodes · ${fmt(st.knowledge_base?.graph?.edges)} edges</dd>
            <dt>Vector index</dt><dd>${fmt(st.knowledge_base?.vector?.chunks)} chunks (${esc(st.knowledge_base?.vector?.backend || "—")})</dd>
            <dt>History</dt><dd>${fmt(ing.commits)} commits · ${fmt(ing.issues)} issues · ${fmt(ing.pull_requests)} PRs${hist.top_authors?.length ? ` · top author ${esc(hist.top_authors[0][0])}` : ""}</dd>
          </dl>
          ${phases.length ? `<h3 style="margin:14px 0 8px">How long each indexing stage took (seconds)</h3>${bars(phases, { valueFmt: (v) => fmt(v, 2) })}` : ""}`)}
        ${card("API and contract checks", (() => {
            if (!audit || !audit.summary) return empty("Audit unavailable", "Local repository checkout needed.");
            const s = audit.summary;
            const summaryLine = `${fmt(s.endpoints_scanned)} endpoints · ${fmt(s.lifecycle_gaps)} lifecycle · ${fmt(s.ui_contract_gaps)} UI contract · ${fmt(s.auth_gaps)} auth · ${fmt(s.stub_handlers)} stubs`;
            const topAudit = (audit.findings || []).slice(0, 6);
            return `<div class="subtle" style="font-size:12.5px;margin-bottom:8px">${summaryLine}</div>` +
              (topAudit.length ? `<ul class="list">${topAudit.map((f) => `
                <li>${sevBadge(f.severity)}<div class="grow"><div class="title">${esc(f.message)}</div>
                <div class="meta mono">${esc(f.file_path)}:${esc(f.line_start)} · ${esc(f.rule_id)}</div></div></li>`).join("")}</ul>` : empty("No structural contract gaps found"));
          })(), { sub: "endpoints without login checks, half-built features, buttons calling missing routes" })}
        ${card("Self-audit", (() => {
            if (!selfAudit || selfAudit.status === "never_run") return empty("Not run yet", "RepoIntel re-checks every repository on a schedule and lists what is new since the last run.");
            if (!saRepo) return empty("This repository was not in the last run");
            if (saRepo.skipped) return empty("Skipped", saRepo.skipped);
            const head = saRepo.baseline_run
              ? `Baseline recorded: ${fmt(saRepo.open_findings)} open findings. The next run lists what changed.`
              : `<b>${fmt(saRepo.new_count)}</b> new · <b>${fmt(saRepo.resolved_count)}</b> resolved · ${fmt(saRepo.open_findings)} open`;
            const goals = (saRepo.ice_goals?.goals || []);
            return `<div class="subtle" style="font-size:12.5px;margin-bottom:8px">${head} · ${esc(timeAgo(selfAudit.finished))}</div>` +
              ((saRepo.new || []).length ? `<ul class="list">${saRepo.new.slice(0, 6).map((f) => `
                <li>${sevBadge(f.severity)}<div class="grow"><div class="title">${esc(f.message)}</div>
                <div class="meta mono">${esc(f.file_path)}:${esc(f.line_start)} · ${esc(f.rule_id)}</div></div></li>`).join("")}</ul>` : "") +
              (goals.length ? `<h3 style="margin:12px 0 6px">ICE goals</h3><ul class="list">${goals.map((g) => `
                <li><div class="grow"><div class="title">${esc(g.goal)}</div><div class="meta">${esc(g.maturity || g.error || "")}${g.progress ? ` · ${esc(g.progress)}` : ""}${g.auto_discovery && g.auto_discovery.startsWith("scheduled") ? " · cross-domain research started" : ""}</div></div></li>`).join("")}</ul>` : "");
          })(), { sub: "RepoIntel re-reads every repository daily and lists what changed", right: `<button class="btn sm" id="sa-run">Run now</button>` })}
      </div>
    </div>`;
  $("#sa-run")?.addEventListener("click", async (e) => {
    const b = e.currentTarget; b.disabled = true; b.innerHTML = `<span class="spinner"></span> Running`;
    try {
      const r = await api("/api/v1/self-audit/run", { method: "POST" });
      toast(r.status === "already_running" ? "A self-audit is already running" : `Self-audit done in ${fmt(r.seconds, 1)} s`);
      state.cache.clear(); render();
    } catch (err) { toast(err.message, true); b.disabled = false; b.textContent = "Run now"; }
  });
  view.onclick = (e) => {
    if (e.target.closest("[data-crit]")) { e.preventDefault(); Object.assign(state.findings, { sev: "critical", scope: "all", page: 0 }); location.hash = "#/findings"; return; }
    const sc = e.target.closest("[data-scope]"); if (sc) { e.preventDefault(); Object.assign(state.findings, { scope: sc.dataset.scope, page: 0 }); location.hash = "#/findings"; return; }
    const t = e.target.closest("[data-goto-type]"); if (t) { Object.assign(state.findings, { type: t.dataset.gotoType, scope: "focus", page: 0 }); location.hash = "#/findings"; return; }
    const r = e.target.closest("[data-rec]"); if (r) { const f = findings.find((x) => x.id === r.dataset.rec); if (f) findingDrawer(f); return; }
    const k = e.target.closest("[data-risk]"); if (k) { location.hash = `#/risk?file=${encodeURIComponent(k.dataset.risk)}`; return; }
    const q2 = e.target.closest("[data-requery]"); if (q2) { state.ask.prefill = q2.dataset.requery; location.hash = "#/ask"; }
  };
});

// ================================================================== Ask
const SUGGESTED = [
  "How does authentication work, and is it secure?",
  "Which modules have the largest blast radius?",
  "What are the riskiest open issues and where are they in the code?",
  "Trace the main request flow from entry point to storage.",
];
route("ask", async (view) => {
  const repo = currentRepo();
  view.innerHTML = `
    <div class="page-head"><div><h1>Ask</h1><p class="answer-line">Ask anything about ${esc(repo?.name || "this repository")} in plain words.</p><div class="desc">Answers quote the lines of code they rely on as numbered sources you can open, and say so when the code does not settle the question. Not sure what to ask? Try “What does this project do?”, “Where is login handled?” or “What breaks if I change X?”.</div></div></div>
    <section class="card">
      <div class="ask-box">
        <label for="q" class="sr-only">Question</label>
        ${state.ask.about ? `<div class="ask-about"><span class="kind">About</span> <span>${esc(state.ask.about.title)}</span>${state.ask.about.file_path ? ` <span class="mono subtle">${esc(state.ask.about.file_path)}${state.ask.about.line ? `:${state.ask.about.line}` : ""}</span>` : ""}<button class="btn sm ghost" id="q-about-x" title="Ask without this attached">Remove</button></div>` : ""}
        <textarea id="q" placeholder="e.g. Who calls validate_credentials, and what breaks if it changes?" maxlength="1000"></textarea>
        <div class="ask-row">
          <div class="seg" role="group" aria-label="Mode">
            <button data-mode="answer" aria-pressed="${state.ask.mode === "answer"}" title="Finds the relevant code and answers in a few seconds">Quick answer</button>
            <button data-mode="investigate" aria-pressed="${state.ask.mode === "investigate"}" title="Follows calls and reads several files before answering: slower, better for “why” and “how” questions">Dig deeper</button>
          </div>
          <span class="subtle" style="font-size:12.5px"><kbd>Ctrl</kbd>+<kbd>Enter</kbd> to run</span>
          <span style="flex:1"></span>
          <button class="btn" id="q-cancel" hidden>Stop</button>
          <button class="btn primary" id="q-run">Run</button>
        </div>
        <div class="chips" style="margin-top:12px">${SUGGESTED.map((s) => `<button class="chip" data-suggest="${esc(s)}">${esc(s)}</button>`).join("")}</div>
      </div>
    </section>
    <div id="ask-out"></div>`;
  const ta = $("#q");
  if (state.ask.prefill) { ta.value = state.ask.prefill; state.ask.prefill = null; }
  else if (state.ask.last) renderAnswer(state.ask.last);
  ta.focus();
  $("#q-about-x") && ($("#q-about-x").onclick = () => { state.ask.about = null; render(); });
  if (state.ask.about && !ta.value) ta.placeholder = "What do you want to know about it?";
  $$("[data-mode]").forEach((b) => b.onclick = () => {
    state.ask.mode = b.dataset.mode;
    $$("[data-mode]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  });
  $$("[data-suggest]").forEach((b) => b.onclick = () => { ta.value = b.dataset.suggest; runAsk(); });
  $("#q-run").onclick = runAsk;
  ta.onkeydown = (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); runAsk(); } };
});

let askAbort = null;
async function runAsk() {
  const ta = $("#q"); const typed = ta?.value.trim();
  if (!typed || state.ask.running) return;
  // FIX-UI-LEARN: an item carried over with "Ask about this" goes along as context.
  const ab = state.ask.about;
  const question = ab ? `${typed}\n\nThis is about: ${ab.title}${ab.file_path ? ` (${ab.file_path}${ab.line ? `:${ab.line}` : ""})` : ""}${ab.text ? `. ${ab.text}` : ""}`.slice(0, 1000) : typed;
  state.ask.running = true;
  $("#q-run").disabled = true;
  $("#q-cancel").hidden = false;
  askAbort = new AbortController();
  $("#q-cancel").onclick = () => askAbort?.abort();
  const result = { question: typed, mode: state.ask.mode, answer: "", citations: [], contradictions: [], stages: {}, started: Date.now() };
  state.ask.last = result;
  renderAnswer(result, true);
  try {
    if (state.ask.mode === "investigate") {
      result.stages.agent = "active"; renderAnswer(result, true);
      const r = await api("/api/v1/query/investigate", { method: "POST", body: { repo_id: state.repoId, question }, signal: askAbort.signal });
      Object.assign(result, { answer: r.report || "", citations: r.citations || [], trace: r.trace || [], steps: r.steps, elapsed: r.elapsed_seconds, evidence_count: r.evidence_count, budget_exhausted: r.budget_exhausted, subtasks: r.decomposition?.subtasks });
      result.stages.agent = "done";
    } else {
      await streamAnswer(question, result);
    }
  } catch (e) {
    result.error = e.name === "AbortError" ? "Stopped." : e.message;
  }
  result.elapsed = result.elapsed ?? (Date.now() - result.started) / 1000;
  if (!result.error) Object.keys(result.stages).forEach((k) => { result.stages[k] = "done"; });
  state.ask.running = false;
  if ($("#q-run")) { $("#q-run").disabled = false; $("#q-cancel").hidden = true; }
  renderAnswer(result, false);
  state.cache.delete(repoPath("/queries?limit=6"));
}
async function streamAnswer(question, result) {
  const headers = { "content-type": "application/json" };
  if (state.token) headers.authorization = `Bearer ${state.token}`;
  const res = await fetch("/api/v1/query/stream", { method: "POST", headers, body: JSON.stringify({ repo_id: state.repoId, question }), signal: askAbort.signal });
  if (!res.ok) {
    let d = res.statusText; try { d = (await res.json()).detail || d; } catch { /* */ }
    throw new ApiError(res.status === 401 ? "Authentication required — set an API token." : d, res.status);
  }
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = "", lastPaint = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
      for (const line of chunk.split("\n")) {
        if (!line.startsWith("data: ")) continue;
        let ev; try { ev = JSON.parse(line.slice(6)); } catch { continue; }
        if (ev.error) throw new Error(ev.error);
        if (ev.stage) result.stages[ev.stage] = ev.status === "done" ? "done" : "active";
        if (ev.stage === "retrieval" && ev.evidence != null) result.evidence_count = ev.evidence;
        if (ev.token) result.answer += ev.token;
        if (ev.done) Object.keys(result.stages).forEach((k) => { result.stages[k] = "done"; });
        if (ev.done) Object.assign(result, { citations: ev.citations || [], contradictions: ev.contradictions || [], iterations: ev.iterations, evidence_count: ev.evidence_count ?? result.evidence_count });
      }
    }
    if (Date.now() - lastPaint > 60) { renderAnswer(result, true); lastPaint = Date.now(); }
  }
}
function renderAnswer(r, live = false) {
  const out = $("#ask-out");
  if (!out) return;
  const stageDefs = r.mode === "investigate"
    ? [["agent", "Agent investigating"]]
    : [["retrieval", "Retrieving evidence"], ["nli", "Checking consistency"], ["answer", "Writing answer"]];
  const stages = `<div class="stages">${stageDefs.map(([k, label]) =>
    `<span class="stage ${r.stages[k] || ""}"><span class="dot"></span>${esc(label)}${k === "retrieval" && r.evidence_count != null ? ` · ${fmt(r.evidence_count)}` : ""}</span>`).join("")}</div>`;
  const cites = r.citations || [];
  const conflicts = r.contradictions || [];
  const meta = live ? "" : `<div class="answer-meta">
      <span class="badge">${fmt(r.elapsed, 1)} s</span>
      ${r.evidence_count != null ? `<span class="badge">${fmt(r.evidence_count)} evidence</span>` : ""}
      <span class="badge ${cites.length ? "good" : ""}"><span class="dot"></span>${cites.length ? `${cites.length} cited sources` : "No sources cited"}</span>
      ${conflicts.length ? `<span class="badge sev-major"><span class="dot"></span>${conflicts.length} evidence conflict${conflicts.length > 1 ? "s" : ""}</span>` : ""}
      ${r.steps ? `<span class="badge">${fmt(r.steps)} agent steps</span>` : ""}
      ${r.budget_exhausted ? `<span class="badge sev-minor"><span class="dot"></span>budget exhausted</span>` : ""}
    </div>`;
  out.innerHTML = `
    <div class="grid split" style="margin-top:16px">
      <section class="card">
        <div class="card-head"><h2>Answer</h2><span class="sub">${esc(r.question)}</span>
          <div class="right">${!live && r.answer ? `${explainButton({ kind: "answer", title: r.question, text: r.answer.slice(0, 3500) }, "Explain it more simply", "btn sm")}<button class="btn sm ghost" data-copy="${esc(r.answer)}">Copy</button>` : ""}</div></div>
        ${stages}
        ${r.error ? `<div style="padding:0 16px 16px">${errorBox(r.error)}</div>` : ""}
        <div class="answer">${r.answer ? markdown(r.answer) : (live ? `<p class="subtle">Working…</p>` : (r.error ? "" : `<p class="subtle">No answer was produced.</p>`))}${live && r.answer ? `<span class="caret"></span>` : ""}</div>
        ${meta}
        ${r.trace?.length ? `<details class="disclosure"><summary>Agent trace · ${r.trace.length} steps</summary><ol class="trace">${r.trace.map((s) =>
          `<li><div><span class="act">${esc(s.action)}</span> <span class="subtle">step ${esc(s.step)}</span></div><div>${esc(s.thought || "")}</div></li>`).join("")}</ol></details>` : ""}
      </section>
      <div>
        <section class="card">
          <div class="card-head"><h2>Sources</h2><span class="sub">${cites.length ? "click to open" : ""}</span></div>
          ${cites.length ? cites.map((c, i) => `
            <button class="citation" data-src="${i}" id="src-${c.evidence_number ?? i + 1}">
              <div><span class="cite" aria-hidden="true">${esc(c.evidence_number ?? i + 1)}</span>
              <span class="loc">${esc(shortPath(c.source_file, 46))}:${esc(c.line_start)}${c.line_end && c.line_end !== c.line_start ? "-" + esc(c.line_end) : ""}</span>
              ${c.chunk_type ? ` <span class="tag">${esc(c.chunk_type)}</span>` : ""}</div>
              <div class="snip">${esc(c.snippet)}</div>
            </button>`).join("") : `<div class="card-body subtle">${live ? "Sources appear when the answer is complete." : "The answer did not cite specific evidence — treat it with caution."}</div>`}
        </section>
        ${conflicts.length ? `<section class="card"><details class="disclosure"><summary>Evidence conflicts (${conflicts.length})</summary>
          <div class="subtle" style="padding:0 16px 8px;font-size:12.5px">Pairs of documents an NLI model judged contradictory. Review before trusting the answer.</div>
          ${conflicts.map((c) => `<div class="conflict"><span class="badge">${pct(c.confidence)} confidence</span>
            <div class="sides">${[c.a, c.b].map((s) => s ? `<div class="side"><div class="loc">${s.evidence_number ? `[${esc(s.evidence_number)}] ` : ""}${esc(shortPath(s.file, 36))}:${esc(s.line_start)}</div><div class="ex">${esc(s.excerpt || "")}</div></div>` : "").join("")}</div></div>`).join("")}
        </details></section>` : ""}
      </div>
    </div>`;
  out.onclick = (e) => {
    const c = e.target.closest("[data-cite]");
    if (c) {
      const el = $(`#src-${c.dataset.cite}`);
      if (el) { el.scrollIntoView({ block: "nearest", behavior: "smooth" }); el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 1200); el.click(); }
      else toast(`Source ${c.dataset.cite} was used as context but not returned as a citation.`);
      return;
    }
    const s = e.target.closest("[data-src]");
    if (s) {
      const cit = cites[+s.dataset.src];
      openDrawer(`${shortPath(cit.source_file, 60)}`, `Source ${esc(cit.evidence_number ?? +s.dataset.src + 1)}${cit.commit_hash ? ` · commit <span class="mono">${esc(cit.commit_hash.slice(0, 7))}</span>` : ""}`, skeleton(4));
      codeBlock(cit.source_file, cit.line_start, cit.line_end).then((h) => { $("#drawer-body").innerHTML = h; });
    }
  };
}

// ================================================================== Findings
route("findings", async (view) => {
  const all = await getFindings();
  const F = state.findings;
  const tools = [...new Set(all.flatMap((f) => (f.reported_by || [{ tool: f.tool }]).map((t) => t.tool)))].sort();
  const types = [...new Set(all.map((f) => f.finding_type))].sort();
  const PAGE = 50;
  if (!SCOPES[F.scope]) F.scope = "focus";
  const scopeCount = Object.fromEntries(Object.keys(SCOPES).map((k) => [k, all.filter((f) => !isDismissed(f) && inScope(f, k)).length]));
  const inView = all.filter((f) => inScope(f, F.scope));
  const topSev = ["critical", "blocker", "major"].find((v) => inView.some((f) => f.severity === v && !isDismissed(f)));
  view.innerHTML = `
    <div class="page-head"><div><h1>Findings</h1>
      ${(() => {
        const open = inView.filter((f) => !isDismissed(f)), crit = open.filter((f) => ["critical", "blocker"].includes(f.severity)).length;
        const major = open.filter((f) => f.severity === "major").length;
        const head = F.scope === "focus" ? `${fmt(open.length)} worth a look. ` : "";
        return `<p class="answer-line">${head}${crit ? `Start with the ${fmt(crit)} critical or blocking ${crit === 1 ? "problem" : "problems"}` : "Nothing critical"}${major ? `, then ${fmt(major)} major` : ""}; the other ${fmt(open.length - crit - major)} are minor or informational.</p>`;
      })()}
      <div class="desc">Problems found by reading the code (it is never run). Each is counted once even when several analyzers report it${all.some(isDismissed) ? `; ${fmt(all.filter(isDismissed).length)} you already triaged are hidden` : ""}. Click one to see the code, why it matters and how to fix it.</div></div>
      <div class="actions">${!F.sev && !F.q && !F.type && !F.tool && topSev ? `<button class="btn primary" id="f-critfirst" data-sev="${topSev}">Show only ${topSev} problems</button>` : ""}<button class="btn" id="f-export">Export CSV</button></div></div>
    <div class="toolbar" role="tablist" aria-label="Which findings">
      ${Object.entries(SCOPES).map(([k, v]) => `<button class="btn sm${F.scope === k ? " primary" : ""}" role="tab" aria-selected="${F.scope === k}" data-fscope="${k}" data-tip="${esc(v.tip)}">${esc(v.label)} <span class="subtle">${fmt(scopeCount[k])}</span></button>`).join("")}
    </div>
    <div class="toolbar">
      <input type="search" class="grow" id="f-q" placeholder="Filter by message, rule or path" value="${esc(F.q)}" aria-label="Filter findings">
      <select id="f-sev" aria-label="Severity"><option value="">All severities</option>${["blocker", "critical", "major", "minor", "info"].map((s) => `<option value="${s}"${F.sev === s ? " selected" : ""}>${SEV_LABEL[s]}</option>`).join("")}</select>
      <select id="f-type" aria-label="Category"><option value="">All categories</option>${types.map((t) => `<option value="${esc(t)}"${F.type === t ? " selected" : ""}>${esc(typeLabel(t))}</option>`).join("")}</select>
      <select id="f-tool" aria-label="Analyzer"><option value="">All analyzers</option>${tools.map((t) => `<option value="${esc(t)}"${F.tool === t ? " selected" : ""}>${esc(t)}</option>`).join("")}</select>
      <label class="subtle" style="display:inline-flex;gap:6px;align-items:center;font-size:12.5px"><input type="checkbox" id="f-dis"${F.showDismissed ? " checked" : ""}> Show triaged</label>
      <button class="btn ghost" id="f-clear">Clear</button>
    </div>
    <section class="card"><div class="table-wrap" style="max-height:calc(100vh - 260px)"><table>
      <thead><tr>
        <th class="sortable" data-sort="severity">Severity</th><th class="sortable" data-sort="message">Finding</th>
        <th class="sortable" data-sort="file_path">Location</th><th class="sortable" data-sort="finding_type">Category</th><th>Analyzer</th>
      </tr></thead><tbody id="f-body"></tbody></table></div>
      <div class="table-foot"><span id="f-count"></span><div class="right"><button class="btn sm" id="f-prev">Previous</button><button class="btn sm" id="f-next">Next</button></div></div>
    </section>`;
  const filtered = () => {
    const q = F.q.toLowerCase();
    return all.filter((f) => inScope(f, F.scope) && (F.showDismissed || !isDismissed(f)) && (!F.sev || f.severity === F.sev) && (!F.type || f.finding_type === F.type)
      && (!F.tool || (f.reported_by || [{ tool: f.tool }]).some((t) => t.tool === F.tool))
      && (!q || `${f.message} ${f.rule_id} ${f.file_path}`.toLowerCase().includes(q)))
      .sort((a, b) => {
        const k = F.sort;
        const av = k === "severity" ? SEV_ORDER[a.severity] || 0 : String(a[k] || "");
        const bv = k === "severity" ? SEV_ORDER[b.severity] || 0 : String(b[k] || "");
        return (av > bv ? 1 : av < bv ? -1 : (a.file_path || "").localeCompare(b.file_path || "") || (a.line_start - b.line_start)) * F.dir;
      });
  };
  let rows = [];
  const paint = () => {
    rows = filtered();
    const pages = Math.max(1, Math.ceil(rows.length / PAGE));
    F.page = Math.min(F.page, pages - 1);
    const slice = rows.slice(F.page * PAGE, F.page * PAGE + PAGE);
    $("#f-body").innerHTML = slice.length ? slice.map((f, i) => `
      <tr class="clickable" data-i="${F.page * PAGE + i}">
        <td>${sevBadge(f.severity)}</td>
        <td><div class="msg"${isDismissed(f) ? ' style="text-decoration:line-through;color:var(--text-3)"' : ""}>${esc(f.message)}</div><div class="mono subtle" style="font-size:11.5px">${esc(f.rule_id)}${isDismissed(f) ? ` · <span class="tag">${esc(TRIAGE_LABEL[f.triage.status] || f.triage.status)}</span>` : ""}</div></td>
        <td><span class="loc">${esc(shortPath(f.file_path, 40))}:${esc(f.line_start)}</span></td>
        <td>${esc(typeLabel(f.finding_type))}</td>
        <td>${[...new Set((f.reported_by || [{ tool: f.tool }]).map((t) => t.tool))].map((t) => `<span class="tag">${esc(t)}</span>`).join(" ")}</td>
      </tr>`).join("") : `<tr><td colspan="5">${empty("No findings match these filters")}</td></tr>`;
    $("#f-count").textContent = rows.length ? `${fmt(F.page * PAGE + 1)}–${fmt(Math.min(rows.length, (F.page + 1) * PAGE))} of ${fmt(rows.length)}` : "0 results";
    $("#f-prev").disabled = F.page === 0;
    $("#f-next").disabled = F.page >= pages - 1;
    $$("th[data-sort]").forEach((th) => { th.innerHTML = th.textContent.replace(/[▲▼]/g, "") + (th.dataset.sort === F.sort ? `<span class="arrow">${F.dir > 0 ? "▲" : "▼"}</span>` : ""); });
  };
  paint();
  $("#f-q").oninput = debounce((e) => { F.q = e.target.value; F.page = 0; paint(); }, 150);
  $("#f-sev").onchange = (e) => { F.sev = e.target.value; F.page = 0; paint(); };
  $("#f-type").onchange = (e) => { F.type = e.target.value; F.page = 0; paint(); };
  $("#f-tool").onchange = (e) => { F.tool = e.target.value; F.page = 0; paint(); };
  $("#f-dis").onchange = (e) => { F.showDismissed = e.target.checked; F.page = 0; paint(); };
  $("#f-critfirst") && ($("#f-critfirst").onclick = () => { F.sev = $("#f-critfirst").dataset.sev; F.page = 0; render(); });
  $("#f-clear").onclick = () => { Object.assign(F, { sev: "", type: "", tool: "", q: "", page: 0, showDismissed: false, scope: "focus" }); render(); };
  $$("[data-fscope]").forEach((b) => b.onclick = () => { F.scope = b.dataset.fscope; F.page = 0; render(); });
  $("#f-prev").onclick = () => { F.page--; paint(); };
  $("#f-next").onclick = () => { F.page++; paint(); };
  $$("th[data-sort]").forEach((th) => th.onclick = () => { F.dir = F.sort === th.dataset.sort ? -F.dir : (th.dataset.sort === "severity" ? -1 : 1); F.sort = th.dataset.sort; paint(); });
  $("#f-body").onclick = (e) => { const tr = e.target.closest("tr[data-i]"); if (tr) findingDrawer(rows[+tr.dataset.i]); };
  $("#f-export").onclick = () => {
    const cols = ["severity", "finding_type", "rule_id", "file_path", "line_start", "message", "tool"];
    const csv = [cols.join(",")].concat(rows.map((f) => cols.map((c) => `"${String(c === "tool" ? (f.reported_by || []).map((t) => t.tool).join("|") || f.tool : f[c] ?? "").replace(/"/g, '""')}"`).join(","))).join("\r\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
    a.download = `${currentRepo()?.name || "repo"}-findings.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  };
});

// ================================================================== Priorities
route("recommendations", async (view) => {
  const [d, findings] = await Promise.all([
    cached(`/api/v1/findings/${encodeURIComponent(state.repoId)}/recommendations?limit=50`), getFindings()]);
  const recs = d.recommendations || [];
  view.innerHTML = `
    <div class="page-head"><div><h1>Priorities</h1>
      ${recs[0] ? `<p class="answer-line">Fix first: ${esc(String(recs[0].message).slice(0, 110))}${String(recs[0].message).length > 110 ? "…" : ""}</p>` : ""}
      <div class="desc">Each finding is ranked by how serious it is times its ${term("blast radius", "blast radius")}: how much other code calls the place it is in. ${fmt(d.total)} ranked; the top ${fmt(recs.length)} are below.</div></div></div>
    ${d.ranking === "partial" ? `<div class="notice" style="margin-bottom:12px"><span class="spinner"></span> Still measuring how much code depends on each finding (${fmt(d.impact_progress?.[0])} of ${fmt(d.impact_progress?.[1])} places so far, about a minute after a restart). Until then the order leans on severity. <a href="#" onclick="state.cache.clear();render();return false">Refresh</a></div>` : ""}
    <section class="card"><div class="table-wrap"><table>
      <thead><tr><th class="num">#</th><th>Priority</th><th>Severity</th><th>Finding</th><th>Location</th><th class="num">Impact</th></tr></thead>
      <tbody>${recs.length ? recs.map((r, i) => `
        <tr class="clickable" data-id="${esc(r.finding_id)}">
          <td class="num subtle">${i + 1}</td>
          <td>${meter(r.priority)} <span class="mono">${fmt(r.priority, 2)}</span></td>
          <td>${sevBadge(r.severity)}</td>
          <td><div class="msg">${esc(r.message)}</div><div class="mono subtle" style="font-size:11.5px">${esc(r.rule)}</div></td>
          <td><span class="loc">${esc(shortPath(r.file, 36))}:${esc(String(r.lines).split("-")[0])}</span></td>
          <td class="num" data-tip="${esc((r.impact || []).slice(0, 8).join("\n"))}">${fmt((r.impact || []).length)}</td>
        </tr>`).join("") : `<tr><td colspan="6">${empty("Nothing to prioritise")}</td></tr>`}</tbody>
    </table></div></section>`;
  view.querySelector("tbody").onclick = (e) => {
    const tr = e.target.closest("tr[data-id]"); if (!tr) return;
    const f = findings.find((x) => x.id === tr.dataset.id);
    if (f) findingDrawer(f);
  };
});

// ================================================================== Risk
const FEATURE_LABEL = {
  loc: "Lines of code", cyclomatic_complexity: "Cyclomatic complexity", complexity_per_loc: "Complexity per line",
  change_frequency: "Change frequency", author_count: "Authors", satd_count: "Debt markers (TODO/FIXME)",
  security_findings: "Security findings", bug_findings: "Bug findings", function_count: "Functions", class_count: "Classes",
  token_count: "Tokens", import_count: "Imports", avg_function_length: "Avg function length", ast_node_count_proxy: "AST size",
};
route("risk", async (view, params) => {
  const d = await cached(repoPath("/risk?limit=200"));
  const files = d.files || [];
  view.innerHTML = `
    <div class="page-head"><div><h1>Risk</h1>${files[0] ? `<p class="answer-line">Review ${esc(shortPath(files[0].file_path, 60))} first: it is the file most likely to hide a defect.</p>` : ""}<div class="desc">An estimate, per file, of how likely it is to contain a defect or to slow future changes (technical debt), from its size, complexity, how often it changes and its findings. Click a file to see which of those drives its score. It is a guide for where to look, not a measurement.</div></div></div>
    <section class="card"><div class="table-wrap" style="max-height:calc(100vh - 220px)"><table>
      <thead><tr><th>File</th><th>Overall</th><th class="num" title="Estimated chance of a defect">Defect</th><th class="num" title="Estimated chance of technical debt">Debt</th><th class="num">Findings</th><th class="num" title="Lines of code">Lines</th><th class="num" title="Number of paths through the code; above 10 is hard to test">Complexity</th><th class="num" title="How often the file changed in Git history">Changes</th></tr></thead>
      <tbody>${files.length ? files.map((f, i) => `
        <tr class="clickable" data-i="${i}">
          <td><span class="loc">${esc(shortPath(f.file_path, 52))}</span></td>
          <td>${meter(f.risk)}</td>
          <td class="num">${pct(f.predictions.defect)}</td>
          <td class="num">${pct(f.predictions.td)}</td>
          <td class="num">${fmt(f.findings)}${f.critical_findings ? ` <span style="color:var(--critical)" data-tip="${f.critical_findings} critical">●</span>` : ""}</td>
          <td class="num">${fmt(f.features.loc)}</td>
          <td class="num">${fmt(f.features.cyclomatic_complexity)}</td>
          <td class="num">${fmt(f.features.change_frequency)}</td>
        </tr>`).join("") : `<tr><td colspan="8">${empty("No risk estimate yet", "Re-index this repository on the Repositories page to compute one.")}</td></tr>`}</tbody>
    </table></div></section>`;
  const open = async (f) => {
    openDrawer(f.file_path, `model ${esc(f.model_version || "")} · risk ${pct(f.risk)}`, `
      <div class="grid cols-2">
        ${stat("Defect probability", pct(f.predictions.defect))}
        ${stat("Tech-debt score", pct(f.predictions.td))}
      </div>
      <section><h3 style="margin-bottom:8px">Why the model scored it this way</h3><div id="rk-explain">${skeleton(4)}</div></section>
      <section><h3 style="margin-bottom:8px">Input features</h3>
        <dl class="kv">${Object.entries(f.features).map(([k, v]) => `<dt>${esc(FEATURE_LABEL[k] || k)}</dt><dd class="mono">${fmt(v, +v % 1 ? 2 : 0)}</dd>`).join("")}</dl></section>
      <div class="toolbar"><a class="btn" href="#/findings" id="rk-findings">Findings in this file</a></div>`);
    $("#rk-findings").onclick = () => { state.findings.q = f.file_path; state.findings.page = 0; };
    try {
      const x = await api(`/api/v1/findings/${encodeURIComponent(state.repoId)}/predictions/explain?file_path=${encodeURIComponent(f.file_path)}`);
      const ex = x.explanation || {};
      const feats = (ex.top_features || []).map((t) => ({
        label: FEATURE_LABEL[t.feature] || t.feature, c: +(t.contribution ?? t.shap_value ?? 0), v: t.value }));
      const attributed = feats.some((x) => x.c);
      $("#rk-explain").innerHTML = `<div class="subtle" style="font-size:12.5px;margin-bottom:8px">${esc(ex.method || "")}${ex.units ? ` · units: ${esc(ex.units)}` : ""}${ex.base_value != null ? ` · baseline ${fmt(ex.base_value, 3)}` : ""}</div>` +
        (attributed ? signedBars(feats) : feats.length ? `<dl class="kv">${feats.map((x) => `<dt>${esc(x.label)}</dt><dd class="mono">${fmt(x.v, 2)}</dd>`).join("")}</dl>` : empty("No explanation available"));
    } catch (e) { $("#rk-explain").innerHTML = `<div class="notice">${esc(e.message)}</div>`; }
  };
  view.querySelector("tbody").onclick = (e) => { const tr = e.target.closest("tr[data-i]"); if (tr) open(files[+tr.dataset.i]); };
  const want = params.get("file");
  if (want) { const f = files.find((x) => x.file_path === want); if (f) open(f); }
});

// ================================================================== Architecture
// Architecture is now the Map (ui/map.js); impactGraph below draws its "who depends on this" view.
/** Radial layout: target in the centre, callers on rings by depth (no library). */
function impactGraph(target, items) {
  const W = 640, H = 360, cx = W / 2, cy = H / 2;
  const byDepth = {};
  items.slice(0, 60).forEach((i) => { (byDepth[i.path_length] ||= []).push(i); });
  const depths = Object.keys(byDepth).map(Number).sort((a, b) => a - b);
  const ringGap = Math.min(150, (Math.min(W, H) / 2 - 30) / Math.max(1, depths.length));
  const nodes = [], edges = [];
  depths.forEach((d, di) => {
    const ring = byDepth[d], r = ringGap * (di + 1);
    ring.forEach((n, k) => {
      const ang = (2 * Math.PI * k) / ring.length - Math.PI / 2 + di * 0.4;
      nodes.push({ ...n, x: cx + r * Math.cos(ang) * 1.6, y: cy + r * Math.sin(ang), depth: d });
    });
  });
  nodes.forEach((n) => {
    const parents = n.depth === 1 ? [{ x: cx, y: cy }] : nodes.filter((p) => p.depth === n.depth - 1);
    const p = parents.reduce((best, q) => (!best || Math.hypot(q.x - n.x, q.y - n.y) < Math.hypot(best.x - n.x, best.y - n.y) ? q : best), null);
    if (p) edges.push([n, p]);
  });
  const clampX = (x) => Math.max(40, Math.min(W - 40, x));
  return `<svg class="graph" viewBox="0 0 ${W} ${H}" role="img" aria-label="Callers of ${esc(target)}">
    ${edges.map(([a, b]) => `<line class="edge" x1="${clampX(a.x)}" y1="${a.y}" x2="${clampX(b.x)}" y2="${b.y}"/>`).join("")}
    <g class="node root" data-tip="${esc(target)} (target)"><circle cx="${cx}" cy="${cy}" r="9"/><text x="${cx}" y="${cy + 24}" text-anchor="middle" style="font-weight:600">${esc(target)}</text></g>
    ${nodes.map((n) => `<g class="node ${n.impact_type === "DIRECT" ? "direct" : "transitive"}" data-tip="${esc(n.name)} · ${esc(n.file_path)} · depth ${n.depth}">
      <circle cx="${clampX(n.x)}" cy="${n.y}" r="7"/><text x="${clampX(n.x)}" y="${n.y < cy ? n.y - 12 : n.y + 20}" text-anchor="middle">${esc(String(n.name).slice(0, 22))}</text></g>`).join("")}
  </svg>`;
}

// ================================================================== Health & gaps
route("health", async (view, params) => {
  const [h, g, intent] = await Promise.all([cached(repoPath("/health-score")), cached(repoPath("/gaps")), cached(repoPath("/intent")).catch(() => ({ violations: [] }))]);
  const gapType = params.get("type") || "";
  const gaps = (g.findings || []).filter((f) => !gapType || f.finding_type === gapType);
  const gradeColor = { A: "var(--good)", B: "var(--good)", C: "var(--warning)", D: "var(--serious)", F: "var(--critical)" }[h.grade] || "var(--text)";
  view.innerHTML = `
    <div class="page-head"><div><h1>Health &amp; gaps</h1><p class="answer-line">Grade ${esc(h.grade)}${g.total_gaps ? `, with ${fmt(g.total_gaps)} half-built ${g.total_gaps === 1 ? "feature" : "features"} or loose ends` : ", and no half-built features found"}.</p><div class="desc">The grade starts at 100 and loses points for each finding per 1,000 lines, more for serious ones (blocker 10, critical 5, major 1, minor 0.1). Gaps are features that look unfinished: something that can be created but never deleted, a route nothing calls, a button that calls a route that does not exist.</div></div></div>
    <div class="grid cols-3">
      <div class="card stat"><div class="label">Health grade</div><div class="grade"><span class="letter" style="color:${gradeColor}">${esc(h.grade)}</span><span class="score">${fmt(h.health_score, 1)} / 100</span></div>
        <div class="foot">${h.lines_of_code ? `loses ${fmt(h.penalty_per_kloc, 1)} points per 1,000 lines, over ${fmt(h.lines_of_code)} lines` : ""}</div></div>
      ${stat("Loose ends", fmt(g.total_gaps), Object.entries(g.by_type || {}).map(([k, v]) => `${fmt(v)} ${esc(typeLabel(k).toLowerCase())}`).join(" · "))}
      ${stat("Broken layering rules", fmt(intent.total ?? (intent.violations || []).length), intent.has_intent === false ? "no rules written yet (.repointel/architecture.yml)" : "code that depends on what your rules forbid")}
    </div>
    <div class="grid split" style="margin-top:16px">
      <div>${card(`Gaps${gapType ? ` · ${typeLabel(gapType)}` : ""}`, `<div class="table-wrap" style="max-height:520px"><table><thead><tr><th>Severity</th><th>Gap</th><th>Location</th></tr></thead><tbody>
          ${gaps.length ? gaps.map((f, i) => `<tr class="clickable" data-g="${i}"><td>${sevBadge(f.severity)}</td><td><div class="msg">${esc(f.message)}</div><div class="subtle" style="font-size:12px">${esc(typeLabel(f.finding_type))}</div></td><td><span class="loc">${esc(shortPath(f.file_path, 34))}:${esc(f.line_start)}</span></td></tr>`).join("") : `<tr><td colspan="3">${empty("No loose ends found", "Every feature RepoIntel can trace looks complete.")}</td></tr>`}
        </tbody></table></div>`, { flush: true, right: gapType ? `<a class="btn sm ghost" href="#/health">Show all</a>` : "" })}</div>
      <div>
        ${card("How serious the findings are", severityStack(h.by_severity || {}))}
        ${card("Kinds of loose ends", bars(Object.entries(g.by_type || {}).map(([k, v]) => ({ label: typeLabel(k), value: v, key: k })).sort((a, b) => b.value - a.value), { onClickAttr: (i) => `data-gap="${esc(i.key)}"` }), { sub: "click one to list only those" })}
        ${card("Layering rules", (intent.violations || []).length ? `<ul class="list">${intent.violations.map((v) => `<li>${sevBadge(v.severity)}<div class="grow"><div class="title">${esc(v.message)}</div><div class="meta mono">${esc(v.rule_id)}</div></div></li>`).join("")}</ul>` : empty("Nothing breaks your rules", intent.has_intent === false ? "Write which parts may depend on which in .repointel/architecture.yml, and RepoIntel checks every change against it." : "Every dependency follows the rules you wrote."), { flush: true })}
      </div>
    </div>`;
  view.onclick = (e) => {
    const t = e.target.closest("[data-gap]"); if (t) { location.hash = `#/health?type=${encodeURIComponent(t.dataset.gap)}`; return; }
    const tr = e.target.closest("tr[data-g]"); if (tr) findingDrawer(gaps[+tr.dataset.g]);
  };
});

// ================================================================== Repositories
route("repositories", async (view) => {
  await loadRepos();
  view.innerHTML = `
    <div class="page-head"><div><h1>Repositories</h1><div class="desc">The repositories RepoIntel has read. It never runs their code. “Update” re-reads only what changed since the last time; a first read of a large project takes a few minutes.</div></div></div>
    ${card("Add a repository", `
      <form id="ing-form" style="display:grid;gap:10px">
        <div class="toolbar" style="margin:0;align-items:flex-end">
          <label class="field grow">Local path or GitHub URL<input type="text" id="ing-url" required placeholder="C:\\path\\to\\repo  or  https://github.com/owner/repo"></label>
          <label class="field">Branch<input type="text" id="ing-branch" value="main" style="width:120px"></label>
          <label class="field" style="flex-direction:row;display:flex;align-items:center;gap:6px;height:32px"><input type="checkbox" id="ing-gh"> Fetch GitHub issues/PRs</label>
          <button class="btn primary" id="ing-btn">Index</button>
        </div>
        <label class="field">Exclude patterns (optional, comma-separated; added to the built-in excludes and .gitignore)
          <input type="text" id="ing-ex" placeholder="*repomix*, docs/generated/**, *.min.js"></label>
      </form>
      <div id="ing-out" style="margin-top:10px"></div>`)}
    <div id="jobs"></div>
    <section class="card"><div class="table-wrap"><table>
      <thead><tr><th>Name</th><th>Status</th><th>Last indexed</th><th>Commit</th><th>Source</th><th></th></tr></thead>
      <tbody>${state.repos.length ? state.repos.map((r) => `
        <tr>
          <td><b>${esc(r.name)}</b>${r.id === state.repoId ? ` <span class="badge good"><span class="dot"></span>selected</span>` : ""}<div class="mono subtle" style="font-size:11px">${esc(r.id)}</div></td>
          <td>${r.status === "ready" ? `<span class="badge good"><span class="dot"></span>Ready</span>` : r.status === "failed" ? `<span class="badge sev-critical"><span class="dot"></span>Failed</span>` : `<span class="badge sev-minor"><span class="dot"></span>${esc(r.status)}</span>`}</td>
          <td>${esc(timeAgo(r.last_indexed_at))}</td>
          <td class="mono">${esc((r.last_indexed_commit || "—").slice(0, 7))}</td>
          <td><span class="loc" title="${esc(r.url)}">${esc(shortPath(r.url, 44))}</span></td>
          <td class="num" style="white-space:nowrap">
            <button class="btn sm" data-select="${esc(r.id)}">Open</button>
            <button class="btn sm" data-sync="${esc(r.id)}" title="Re-read only what changed since the last time">Update</button>
            <button class="btn sm" data-remove="${esc(r.id)}" title="Remove this repository and its index">Remove</button>
          </td>
        </tr>`).join("") : `<tr><td colspan="6">${empty("No repositories yet")}</td></tr>`}</tbody>
    </table></div></section>`;
  $("#ing-form").onsubmit = async (e) => {
    e.preventDefault();
    const btn = $("#ing-btn"); btn.disabled = true;
    const exclude = $("#ing-ex").value.split(",").map((x) => x.trim()).filter(Boolean);
    try {
      const job = await api("/api/v1/ingest", { method: "POST", body: {
        repo_url: $("#ing-url").value.trim(), branch: $("#ing-branch").value.trim() || "main",
        fetch_github_data: $("#ing-gh").checked, exclude_patterns: exclude, background: true } });
      toast("Reading the repository; you can keep using the app and it will appear here when ready");
      $("#ing-out").innerHTML = "";
      watchJobs();
    } catch (err) { $("#ing-out").innerHTML = errorBox(err); }
    btn.disabled = false;
  };
  watchJobs();
  view.querySelector("tbody").onclick = async (e) => {
    const s = e.target.closest("[data-select]");
    if (s) { selectRepo(s.dataset.select); location.hash = "#/overview"; return; }
    const rm = e.target.closest("[data-remove]");
    if (rm) { confirmRemove(state.repos.find((r) => r.id === rm.dataset.remove)); return; }
    const y = e.target.closest("[data-sync]");
    if (y) {
      y.disabled = true; y.innerHTML = `<span class="spinner"></span>`;
      try {
        const r = await api(`/api/v1/ingest/update/${encodeURIComponent(y.dataset.sync)}`, { method: "POST" });
        state.cache.clear();
        toast(r.changed_files != null ? (r.changed_files ? `Updated: ${r.changed_files} changed ${r.changed_files === 1 ? "file" : "files"} re-read` : "Already up to date") : "Updated");
        render();
      } catch (err) { toast(err.message, true); y.disabled = false; y.textContent = "Update"; }
    }
  };
});

function confirmRemove(repo) {
  if (!repo) return;
  const isClone = /[\\/]data[\\/]repos[\\/]/.test(repo.url) || /^https?:/.test(repo.url) || repo.url.startsWith("data/repos");
  openDrawer(`Remove ${repo.name}?`, `<span class="mono">${esc(repo.id)}</span>`, `
    <div class="error-box">This permanently deletes RepoIntel's data for this repository: findings and triage, the code graph, the vector index, quality predictions, commit/issue history and question history. It cannot be undone; re-index to bring it back.</div>
    <dl class="kv"><dt>Source</dt><dd class="mono">${esc(repo.url)}</dd><dt>Indexed</dt><dd>${esc(timeAgo(repo.last_indexed_at))}</dd></dl>
    ${isClone ? `<label style="display:flex;gap:8px;align-items:flex-start;font-size:13px"><input type="checkbox" id="rm-files">
      <span>Also delete the cloned source folder. Only folders RepoIntel cloned under <span class="mono">data/repos</span> are eligible, and never one another repository still uses.</span></label>`
      : `<div class="notice">Your source folder is not touched.</div>`}
    <label class="field">Type the repository name to confirm<input type="text" id="rm-name" autocomplete="off" placeholder="${esc(repo.name)}"></label>
    <div class="toolbar"><button class="btn" id="rm-cancel">Cancel</button><button class="btn primary" id="rm-go" style="background:var(--critical);border-color:var(--critical)" disabled>Remove repository</button></div>`);
  $("#rm-name").oninput = (e) => { $("#rm-go").disabled = e.target.value.trim() !== repo.name; };
  $("#rm-cancel").onclick = closeDrawer;
  $("#rm-go").onclick = async () => {
    $("#rm-go").disabled = true;
    try {
      const r = await api(`/api/v1/repos/${encodeURIComponent(repo.id)}?delete_files=${$("#rm-files")?.checked ? "true" : "false"}`, { method: "DELETE" });
      const rows = Object.values(r.rows || {}).reduce((a, b) => a + b, 0);
      toast(`Removed ${repo.name} (${fmt(rows)} rows${r.source_deleted ? ", source folder deleted" : ""})${r.source_kept_reason ? ` — source kept: ${r.source_kept_reason}` : ""}`);
      state.cache.clear();
      if (state.repoId === repo.id) { state.repoId = ""; state.ask.last = null; }
      closeDrawer();
      await loadRepos();
      render();
    } catch (e) { toast(e.message, true); $("#rm-go").disabled = false; }
  };
}

let jobTimer = null;
async function watchJobs() {
  clearTimeout(jobTimer);
  let jobs = [];
  try { jobs = (await api("/api/v1/jobs")).jobs || []; } catch { return; }
  const box = $("#jobs");
  const recent = jobs.filter((j) => Date.now() / 1000 - j.created_at < 3600).slice(0, 5);
  if (box) {
    box.innerHTML = recent.length ? card("Reading now", `<ul class="list">${recent.map((j) => {
      const el = j.started_at ? Math.round((j.finished_at || Date.now() / 1000) - j.started_at) : 0;
      const badge = j.status === "succeeded" ? `<span class="badge good"><span class="dot"></span>Done</span>`
        : j.status === "failed" ? `<span class="badge sev-critical"><span class="dot"></span>Failed</span>`
        : `<span class="badge"><span class="spinner"></span> ${esc(j.status === "queued" ? "Queued" : "Indexing")}</span>`;
      return `<li>${badge}<div class="grow"><div class="title mono" style="font-size:12.5px">${esc(shortPath(j.repo_url, 70))}</div>
        <div class="meta">${el ? `${fmt(el)} s` : "waiting"}${j.error ? ` · ${esc(j.error)}` : ""}</div></div></li>`;
    }).join("")}</ul>`, { flush: true }) : "";
  }
  const running = jobs.some((j) => j.status === "running" || j.status === "queued");
  const justFinished = jobs.filter((j) => j.finished_at && Date.now() / 1000 - j.finished_at < 6 && j.status === "succeeded");
  if (justFinished.length) {
    state.cache.clear();
    await loadRepos();
    if (!state.repoId && justFinished[0].repo_id) selectRepo(justFinished[0].repo_id);
  }
  if (running || justFinished.length) jobTimer = setTimeout(watchJobs, running ? 3000 : 6000);
}

// ================================================================== ICE
// The old "ICE link" page is now ui/status.js (Connections) and ui/ice.js (Goals, Cases).

// ------------------------------------------------------------------ ICE goals & research
const KINDS = ["goal", "requirement", "quality_objective", "constraint", "risk", "open_question", "milestone", "assumption", "decision"];
const MATURITY_WORDS = { no_candidate: "nothing found yet", scaffolded: "started, skeleton only", candidate: "probably there", connected: "built and wired in",
  tested: "built and tested", verified: "verified", runtime_observed: "seen working" };
const CLARITY_WORDS = { 1: "vague", 2: "taking shape", 3: "mostly clear", 4: "measurable" };
const MATURITY = ["no_candidate", "scaffolded", "candidate", "connected", "tested", "verified", "runtime_observed"];
async function renderGoals(connected) {
  const box = $("#ice-goals");
  if (!box) return;
  const repo = currentRepo();
  if (!connected) { box.innerHTML = ""; return; }
  let data;
  try { data = await api(`/api/v1/ice/repo/${encodeURIComponent(state.repoId)}/goals`); }
  catch (e) { box.innerHTML = errorBox(e); return; }
  // archived (abandoned) and superseded goals stay in ICE's history but leave this list
  const goals = (data.goals || []).filter((g) => !["abandoned", "superseded"].includes(g.status)).sort((a, b) => (a.priority ?? 9) - (b.priority ?? 9));
  const mat = (g) => {
    const m = g.latest_maturity?.maturity;
    if (!m) return `<span class="subtle">not checked yet</span>`;
    const i = MATURITY.indexOf(m);
    return `<span data-tip="${esc(g.latest_maturity.note || "")}">${meter((i + 1) / MATURITY.length)} ${esc(MATURITY_WORDS[m] || m.replace(/_/g, " "))}</span>`;
  };
  box.innerHTML = `<div class="grid split">
    <div>${card(`Goals for ${repo?.name || ""}`, goals.length ? `<div class="table-wrap"><table>
        <thead><tr><th title="Priority">P</th><th>Goal</th><th title="How clearly the goal is defined">How clear</th><th title="What RepoIntel found in the code for this goal">In the code</th><th></th></tr></thead>
        <tbody>${goals.map((g) => `<tr>
          <td class="num">${g.priority ? `P${esc(g.priority)}` : "—"}</td>
          <td><div class="msg">${esc(g.statement)}</div>
            <div class="subtle" style="font-size:12px">${esc(g.kind.replace(/_/g, " "))}${(g.tags || []).map((t) => ` <span class="tag">${esc(t)}</span>`).join("")}${g.success_criteria ? ` · done when: ${esc(g.success_criteria)}` : ""}${g.target_date ? ` · by ${esc(g.target_date)}` : ""}</div></td>
          <td>${esc(CLARITY_WORDS[g.clarity_level] || `${g.clarity_level} / 4`)}</td>
          <td>${mat(g)}</td>
          <td><div class="row-actions"><button class="btn sm" data-sync="${esc(g.goal_id)}" title="Check this goal against ${esc(repo?.name || "")}'s code graph">Check code</button>
            ${g.status === "satisfied" ? `<span class="badge good"><span class="dot"></span>Done</span>` : `<button class="btn sm" data-gstatus="satisfied" data-goal="${esc(g.goal_id)}" title="Mark this goal as achieved">Done</button>`}
            <button class="btn sm" data-gstatus="abandoned" data-goal="${esc(g.goal_id)}" title="Archive: hide this goal (ICE keeps its history)">Archive</button></div></td>
        </tr>`).join("")}</tbody></table></div>`
      : empty("No goals yet", "Record what this project should achieve; ICE tracks it across sessions and checks it against the code."),
      { flush: !!goals.length, sub: data.case_id ? `ICE case <span class="mono">${esc(data.case_id)}</span>` : "" })}
    </div>
    <div>
      ${card("Add a goal", `<form id="goal-form" style="display:grid;gap:8px">
        <label class="field">Statement<input type="text" id="g-st" required minlength="3" placeholder="e.g. Answer questions in under 10 seconds on a laptop"></label>
        <div class="toolbar" style="margin:0">
          <label class="field">Kind<select id="g-kind">${KINDS.map((k) => `<option value="${k}">${k.replace(/_/g, " ")}</option>`).join("")}</select></label>
          <label class="field">Clarity<select id="g-cl"><option value="1">1 exploratory</option><option value="2" selected>2 emerging</option><option value="3">3 partly specified</option><option value="4">4 defined</option></select></label>
          <label class="field">Priority<select id="g-pr"><option value="">—</option>${[1, 2, 3, 4, 5].map((p) => `<option value="${p}">P${p}</option>`).join("")}</select></label>
        </div>
        <label class="field">Done when (optional)<input type="text" id="g-sc" placeholder="measurable success criteria"></label>
        <label class="field">Tags (optional, comma-separated)<input type="text" id="g-tags" placeholder="performance, ux"></label>
        <div><button class="btn primary">Add goal</button></div></form>`)}
      ${card("Research", `<form id="rs-form" style="display:grid;gap:8px">
        <label class="field">What should ICE look up?<input type="text" id="rs-q" required minlength="3" placeholder="e.g. faster CPU reranking than MiniLM-L-12"></label>
        <label style="display:flex;gap:6px;align-items:center;font-size:12.5px;color:var(--text-2)"><input type="checkbox" id="rs-gh" checked> Include GitHub repositories</label>
        <div><button class="btn primary">Search the web</button></div></form>
        <div id="rs-out" style="margin-top:10px"></div>`, { sub: "results are saved as evidence in this repo's ICE case" })}
    </div></div>`;
  box.onclick = async (e) => {
    const st = e.target.closest("[data-gstatus]");
    if (st) {
      if (st.dataset.gstatus === "abandoned" && !confirm("Archive this goal? It disappears from this list; ICE keeps its history.")) return;
      st.disabled = true;
      try {
        await api(`/api/v1/ice/repo/${encodeURIComponent(state.repoId)}/goals/${encodeURIComponent(st.dataset.goal)}/status`, { method: "POST", body: { status: st.dataset.gstatus } });
        toast(st.dataset.gstatus === "abandoned" ? "Goal archived" : "Goal marked done");
        renderGoals(true);
      } catch (err) { toast(err.message, true); st.disabled = false; }
      return;
    }
    const b = e.target.closest("[data-sync]");
    if (!b) return;
    b.disabled = true; b.innerHTML = `<span class="spinner"></span>`;
    try {
      const r = await api(`/api/v1/ice/repo/${encodeURIComponent(state.repoId)}/goals/${encodeURIComponent(b.dataset.sync)}/sync-maturity`, { method: "POST" });
      toast(`Maturity: ${r.maturity.replace(/_/g, " ")}${r.candidate_symbols?.length ? ` · ${r.candidate_symbols.length} candidate symbols` : ""}`);
      renderGoals(true);
    } catch (err) { toast(err.message, true); b.disabled = false; b.textContent = "Check code"; }
  };
  $("#goal-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      await api(`/api/v1/ice/repo/${encodeURIComponent(state.repoId)}/goals`, { method: "POST", body: {
        statement: $("#g-st").value.trim(), kind: $("#g-kind").value, clarity_level: +$("#g-cl").value,
        priority: $("#g-pr").value ? +$("#g-pr").value : null, success_criteria: $("#g-sc").value.trim() || null,
        tags: $("#g-tags").value.split(",").map((t) => t.trim()).filter(Boolean) } });
      toast("Goal recorded in ICE");
      renderGoals(true);
    } catch (err) { toast(err.message, true); }
  };
  $("#rs-form").onsubmit = async (e) => {
    e.preventDefault();
    const out = $("#rs-out");
    out.innerHTML = `<div class="notice"><span class="spinner"></span> Searching and reading pages — this can take up to a minute.</div>`;
    try {
      const r = await api(`/api/v1/ice/repo/${encodeURIComponent(state.repoId)}/research`, { method: "POST", body: { query: $("#rs-q").value.trim(), include_github: $("#rs-gh").checked } });
      out.innerHTML = (r.results || []).length ? `<ul class="list" style="margin:0 -16px">${r.results.map((x) => `<li>
          <span class="tag">${esc(x.kind)}</span>
          <div class="grow"><div class="title"><a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.title || x.url)}</a>${x.stars != null ? ` <span class="subtle">★ ${fmt(x.stars)}</span>` : ""}</div>
          <div class="meta">${esc(x.snippet || "")}</div></div></li>`).join("")}</ul>
          <div class="subtle" style="font-size:12px;margin-top:6px">${fmt((r.evidence_ids || []).length)} items saved as evidence${(r.errors || []).length ? ` · ${esc(r.errors.join("; "))}` : ""}</div>`
        : empty("Nothing found", (r.errors || []).map(esc).join("<br>"));
    } catch (err) { out.innerHTML = errorBox(err); }
  };
}

// ================================================================== Lab
const LAB_RUNNING = ["queued", "snapshotting", "baseline_tests", "editing", "evaluating"];
const LAB_BADGE = {
  ready: '<span class="badge good"><span class="dot"></span>Ready</span>',
  review: '<span class="badge sev-minor"><span class="dot"></span>Needs review</span>',
  rejected: '<span class="badge sev-critical"><span class="dot"></span>Rejected by guards</span>',
  failed: '<span class="badge sev-major"><span class="dot"></span>Failed</span>',
  applied: '<span class="badge sev-minor"><span class="dot"></span>Applied</span>',
  reverted: '<span class="badge"><span class="dot"></span>Reverted</span>',
};
const labBadge = (s) => LAB_BADGE[s] || `<span class="badge"><span class="spinner"></span> ${esc(String(s).replace(/_/g, " "))}</span>`;
let labTimer = null;
route("lab", async (view) => {
  const repo = currentRepo();
  const [status, list] = await Promise.all([api("/api/v1/lab/status"), api("/api/v1/lab/proposals")]);
  const pre = state.labPrefill || {};
  state.labPrefill = null;
  const mine = (list.proposals || []).filter((p) => p.repo_id === state.repoId);
  view.innerHTML = `
    <div class="page-head"><div><h1>Improvement Lab <span class="badge">beta</span></h1>
      <p class="answer-line">Describe a change; the Lab drafts it, tests it, and waits for your yes.</p>
      <div class="desc">A language model writes the change in a copy of ${esc(repo?.name || "the repository")}, never in your files. Safety checks and your tests run on the copy. Your files change only when you press Apply, and Revert undoes it in one click.</div></div></div>
    <div class="grid split">
      <div>${card("Drafts", mine.length ? `<div class="table-wrap"><table>
          <thead><tr><th>Status</th><th>Task</th><th>Files</th><th>Result</th></tr></thead>
          <tbody>${mine.map((p) => `<tr class="clickable" data-p="${esc(p.id)}">
            <td>${labBadge(p.status)}</td>
            <td><div class="msg">${esc(p.instruction.slice(0, 140))}</div><div class="subtle" style="font-size:12px">${esc(p.engine)} · ${esc(timeAgo(new Date(p.created_at * 1000).toISOString()))}</div></td>
            <td class="mono" style="font-size:12px">${(p.files || []).map(esc).join("<br>")}</td>
            <td class="subtle" style="font-size:12.5px">${esc(p.summary || "")}</td></tr>`).join("")}</tbody></table></div>`
        : empty("No drafts yet", "Describe a change on the right, or press “Draft a fix” on any finding."), { flush: !!mine.length })}</div>
      <div>${card("Describe a change", `<form id="lab-form" style="display:grid;gap:8px">
          <label class="field">What should change?<textarea id="lab-ins" rows="5" required minlength="10" placeholder="e.g. Use hashlib.sha256 with a per-user salt instead of md5 in hash_password; keep the function signature.">${esc(pre.instruction || "")}</textarea></label>
          <label class="field">Files it may change (optional: leave empty and it finds them from the code map)<input type="text" id="lab-files" value="${esc(pre.files || "")}" placeholder="auto-discover (or e.g. demo_shop/auth.py)"></label>
          <div class="toolbar" style="margin:0">
            <label class="field">Engine<select id="lab-engine"><option value="litellm">LiteLLM (SEARCH/REPLACE)</option>${status.engines.aider.path ? '<option value="aider">aider</option>' : ""}</select></label>
            <label class="field grow">Test command (optional: it finds your tests itself)<input type="text" id="lab-test" placeholder="python -m pytest tests -q"></label>
          </div>
          <div><button class="btn primary">Draft it</button></div></form>
          <div class="subtle" style="font-size:12px;margin-top:10px">Models (in fallback order): ${(status.engines.litellm.models || []).map((m) => `<span class="tag">${esc(m)}</span>`).join(" ")}<br>
          Writes are limited to <span class="mono">${esc(status.allowed_root)}</span>.</div>`)}</div>
    </div>`;
  $("#lab-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      const p = await api("/api/v1/lab/proposals", { method: "POST", body: {
        repo_id: state.repoId, instruction: $("#lab-ins").value.trim(),
        files: $("#lab-files").value.split(",").map((x) => x.trim()).filter(Boolean),
        engine: $("#lab-engine").value, test_command: $("#lab-test").value.trim() || null } });
      toast("Drafting in a sandbox copy: tests before, the edit, safety checks, tests after");
      render();
      setTimeout(() => openLab(p.id), 300);
    } catch (err) { toast(err.message, true); }
  };
  view.querySelector("tbody")?.addEventListener("click", (e) => { const tr = e.target.closest("tr[data-p]"); if (tr) openLab(tr.dataset.p); });
  clearTimeout(labTimer);
  if (mine.some((p) => LAB_RUNNING.includes(p.status))) labTimer = setTimeout(() => { if (currentRoute().name === "lab") render(); }, 4000);
});

function diffHtml(diff) {
  return `<div class="diff">${(diff || "").split("\n").map((l) => {
    const cls = l.startsWith("+++") || l.startsWith("---") ? "file" : l.startsWith("@@") ? "hunk" : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "";
    return `<div class="${cls}">${esc(l) || " "}</div>`;
  }).join("")}</div>`;
}

async function openLab(pid) {
  let p;
  try { p = await api(`/api/v1/lab/proposals/${encodeURIComponent(pid)}`); } catch (e) { toast(e.message, true); return; }
  const v = p.verdict || {};
  const issues = (v.issues || []);
  const tb = p.tests_before || {}, ta = p.tests_after || {};
  openDrawer(p.instruction.slice(0, 90), `${labBadge(p.status)} <span class="mono">${esc(p.id)}</span> · ${esc(p.engine)}${p.edit?.model ? ` · ${esc(p.edit.model)}` : ""}`, `
    ${LAB_RUNNING.includes(p.status) ? `<div class="notice"><span class="spinner"></span> ${esc(p.status.replace(/_/g, " "))}… this view refreshes automatically.</div>` : ""}
    ${p.error ? errorBox(p.error) : ""}
    <section><h3 style="margin-bottom:6px">Checks</h3>
      <dl class="kv">
        <dt>Guards</dt><dd>${v.ok === undefined ? "—" : v.ok ? "all passed" : `${issues.filter((i) => i.blocking).length} blocking issue(s)`}</dd>
        <dt>Your tests, before</dt><dd>${tb.skipped ? "no test command" : `${fmt(tb.passed)} passed · ${fmt(tb.failed)} failed${tb.seconds ? ` · ${fmt(tb.seconds, 1)} s` : ""}`}</dd>
        <dt>Your tests, after</dt><dd>${ta.skipped || !Object.keys(ta).length ? "—" : `${fmt(ta.passed)} passed · ${fmt(ta.failed)} failed`}${(v.tests_fixed || []).length ? ` · fixes ${v.tests_fixed.length}` : ""}</dd>
        <dt>How big the change is</dt><dd>${v.files_changed ? `${v.files_changed} file(s) · +${fmt(v.lines_added)} / −${fmt(v.lines_removed)}` : "—"}</dd>
        <dt>Stopped by a safety check</dt><dd>${(v.rejected_blocks || p.edit?.rejected || []).length || 0} (SEARCH text not found / ambiguous / out of scope)</dd>
      </dl>
      ${issues.length ? `<ul class="list" style="margin:8px -18px 0">${issues.map((i) => `<li>${i.blocking ? sevBadge("critical") : sevBadge("minor")}<div class="grow"><div class="title">${esc(i.guard.replace(/_/g, " "))}</div><div class="meta">${esc(i.file)} ${esc(i.detail)}</div></div></li>`).join("")}</ul>` : ""}
    </section>
    ${p.review && p.review.verdict ? `<section><h3 style="margin-bottom:6px">Second opinion (another model)</h3>
      <div class="notice"><b>${esc(p.review.verdict)}</b> by <span class="mono">${esc(p.review.model || "—")}</span>${p.review.independent === false ? " (same model as the author)" : ""} — ${esc(p.review.summary || "")}
      ${(p.review.issues || []).length ? `<ul style="margin:6px 0 0;padding-left:18px">${p.review.issues.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}</div></section>` : ""}
    ${p.diff ? `<section><h3 style="margin-bottom:6px">The change</h3>${diffHtml(p.diff)}</section>` : ""}
    <div class="toolbar">
      ${p.status === "ready" ? `<button class="btn primary" data-lab="apply">Apply to my files</button>` : ""}
      ${p.status === "review" ? `<label class="subtle" style="font-size:12.5px;display:inline-flex;gap:6px;align-items:center"><input type="checkbox" id="lab-ack"> I read the warnings and the diff</label><button class="btn primary" data-lab="apply" id="lab-ack-btn" disabled>Apply to my files</button>` : ""}
      ${p.status === "rejected" && p.diff ? `<label class="subtle" style="font-size:12.5px;display:inline-flex;gap:6px;align-items:center"><input type="checkbox" id="lab-force"> I reviewed it — allow applying despite the guards</label><button class="btn" data-lab="apply" id="lab-force-btn" disabled>Apply anyway</button>` : ""}
      ${p.status === "applied" ? `<button class="btn primary" data-lab="revert">Revert</button>` : ""}
      ${["ready", "review", "rejected", "failed", "reverted"].includes(p.status) ? `<button class="btn" data-lab="discard">Discard</button>` : ""}
    </div>
    ${(p.events || []).length ? `<details class="disclosure"><summary>Timeline</summary><ol class="trace">${p.events.map((e) => `<li><span class="act">${esc(e.status)}</span> ${esc(e.note || "")}</li>`).join("")}</ol></details>` : ""}`);
  $("#lab-force")?.addEventListener("change", (e) => { $("#lab-force-btn").disabled = !e.target.checked; });
  $("#lab-ack")?.addEventListener("change", (e) => { $("#lab-ack-btn").disabled = !e.target.checked; });
  $$("[data-lab]", $("#drawer-body")).forEach((b) => b.onclick = async () => {
    const act = b.dataset.lab;
    b.disabled = true;
    try {
      if (act === "discard") await api(`/api/v1/lab/proposals/${pid}`, { method: "DELETE" });
      else await api(`/api/v1/lab/proposals/${pid}/${act}${act === "apply" && p.status === "rejected" ? "?force=true" : act === "apply" && p.status === "review" ? "?acknowledge=true" : ""}`, { method: "POST" });
      toast({ apply: "Applied to your files. Revert undoes it.", revert: "Reverted to the original files", discard: "Draft thrown away" }[act]);
      state.cache.clear();
      if (act === "discard") closeDrawer(); else openLab(pid);
      if (currentRoute().name === "lab") render();
    } catch (err) { toast(err.message, true); b.disabled = false; }
  });
  if (LAB_RUNNING.includes(p.status)) setTimeout(() => { if ($("#drawer").classList.contains("open")) openLab(pid); }, 3000);
}

// ------------------------------------------------------------------ global wiring
function selectRepo(id) {
  state.repoId = id;
  store.set("ri.repo", id);
  $("#repo-select").value = id;
  state.ask.last = null;
  state.findings.page = 0;
  updateRepoMeta();
}
$("#repo-select").onchange = (e) => { selectRepo(e.target.value); render(); };
$("#refresh-btn").onclick = async () => { state.cache.clear(); await loadRepos(); loadChrome(); render(); };
$("#theme-btn").onclick = () => {
  const cur = document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  const next = cur === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  store.set("ri.theme", next);
};
$("#auth-btn").onclick = () => {
  openDrawer("API token", "Only needed when the server runs with REQUIRE_AUTH=1", `
    <form id="tok-form" style="display:grid;gap:10px">
      <label class="field">Username<input type="text" id="tok-user" value="dashboard"></label>
      <label class="field">API key<input type="text" id="tok-key" autocomplete="off" placeholder="server API_KEY_SALT"></label>
      <div class="toolbar"><button class="btn primary">Get token</button><button type="button" class="btn" id="tok-clear">Clear stored token</button></div>
      <div class="subtle" style="font-size:12.5px">${state.token ? "A token is stored in this browser." : "No token stored."}</div>
    </form>`);
  $("#tok-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/v1/auth/token", { method: "POST", body: { username: $("#tok-user").value, api_key: $("#tok-key").value } });
      state.token = r.access_token; store.set("ri.token", r.access_token); toast("Token stored"); closeDrawer();
    } catch (err) { toast(err.message, true); }
  };
  $("#tok-clear").onclick = () => { state.token = ""; store.set("ri.token", null); toast("Token cleared"); closeDrawer(); };
};
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { closeDrawer(); return; }
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName);
  if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "/") { e.preventDefault(); location.hash = "#/ask"; setTimeout(() => $("#q")?.focus(), 50); }
  if (e.key === "g") { state.goKey = Date.now(); return; }
  if (state.goKey && Date.now() - state.goKey < 900) {
    const to = { h: "overview", m: "map", f: "findings", g: "goals", c: "cases", a: "activity", s: "connections" }[e.key];
    state.goKey = 0;
    if (to) { location.hash = "#/" + to; return; }
  }
  if (e.key === "r") $("#refresh-btn").click();
});

// Boot after every page script (ui/*.js) has registered its routes.
document.addEventListener("DOMContentLoaded", async function boot() {
  $("#view").innerHTML = `<div class="notice"><span class="spinner"></span> Connecting to RepoIntel — the first load after a restart can take a little while.</div>${skeleton(6)}`;
  try { await loadRepos(); } catch (e) { $("#view").innerHTML = errorBox(e); return; }
  loadChrome();
  setInterval(loadChrome, 30000);
  if (!location.hash) location.hash = "#/overview";
  else render();
});
