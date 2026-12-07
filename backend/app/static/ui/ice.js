/* ICE workbench (FIX-UI-ICE): goals, cases, one workspace per case, discovery. ICE is reached
   through RepoIntel's allow-listed pass-through (/api/v1/ice/x/...). Writes are explicit clicks,
   confirmed when they change something, and a failure is reported as "nothing was sent". */

const ice = (path, opts) => api(`/api/v1/ice/x${path}`, opts);
const iceUp = () => !SYS.ice || ["working", "slow"].includes(SYS.ice.state);
const txt = (x) => (x == null ? "" : typeof x === "string" ? x
  : x.statement || x.summary || x.needed_evidence || x.title || x.description || x.content || x.rationale || x.target || JSON.stringify(x));
const ago = (ts) => (ts ? timeAgo(ts) : "");
const EV_TYPE = { TOOL_RESULT: "from a tool", DOCUMENT_CLAIM: "from a paper", HUMAN_OBSERVATION: "from a person", LOG: "from a log", OBSERVATION: "observation",
  MODEL_INFERENCE: "AI inference", CODE: "from the code", WEB: "from the web", AGENT_NOTE: "agent's note" };
const ACT_STATUS = { PROPOSED: "waiting for you", APPROVED: "approved", EXECUTING: "running", COMPLETED: "done", FAILED: "failed", REJECTED: "rejected" };
const ACT_TYPE = { SEARCH: "Search", REPO_INTEL: "Ask RepoIntel", INSPECT: "Read code", TEST_HYPOTHESIS: "Test an explanation", REVISIT_HYPOTHESIS: "Revisit an explanation",
  WEB_SEARCH: "Search the web", LAB_PROPOSE: "Draft a fix in the Lab", ASK_HUMAN: "Ask you" };
const CASE_TYPE = { debug: "Debugging an incident", research: "Research & improvement", explore: "Exploring" };
const DECISION = { ACT: "Act", INVESTIGATE: "Investigate", ABSTAIN: "Abstain" };

function iceDownHtml(what) {
  const s = iceState(SYS.ice);
  return `<section class="card"><div class="card-body" style="padding:22px">
    <div style="display:flex;gap:10px;align-items:center"><span class="shape ${s.state}"></span><b>ICE is ${esc(STATE_WORD[s.state].toLowerCase())}</b></div>
    <p class="muted" style="margin:8px 0 0">${s.why}</p>
    <p class="subtle" style="margin:6px 0 0">${esc(what)} will appear here when ICE answers. <a href="#/connections">Connections</a> shows what to do.</p></div></section>`;
}

// ------------------------------------------------------------------ Goals
route("goals", async (view) => {
  const repo = currentRepo();
  view.innerHTML = `
    <div class="page-head"><div><h1>Goals</h1>
      <div class="desc">What ${esc(repo?.name || "this project")} should achieve. ICE keeps each ${term("goal", "goal")} across sessions and checks it against the code: "Check code" looks for the functions that implement it and records its ${term("maturity", "maturity")}.</div></div></div>
    ${!state.repoId ? empty("Pick a repository first", "Goals belong to a repository. Add one on the Repositories page.") : !iceUp() ? iceDownHtml("Goals") : `<div id="ice-goals">${skeleton(5)}</div>`}
    ${state.repoId ? `<h2 class="section-title">Ask ICE what to do next</h2>
    <div class="grid split"><div>${card("Next-step advice", `
      <form id="adv-form" style="display:grid;gap:8px">
        <label class="field">What do you want to achieve?<input type="text" id="adv-goal" required placeholder="e.g. Add rate limiting to login"></label>
        <label class="field">How clear is it? <span class="explain">(${term("clarity", "clarity")})</span><select id="adv-clarity"><option value="1">Exploring: I am not sure what I want yet</option><option value="2" selected>Taking shape: I know roughly</option><option value="3">Partly specified: I know most details</option><option value="4">Defined: it is measurable</option></select></label>
        <div><button class="btn primary">Get advice</button></div>
      </form><div id="adv-out" style="margin-top:12px"></div>`, { sub: "combines how clear the goal is with what the code already has" })}</div><div></div></div>` : ""}`;
  if (state.repoId && iceUp()) {
    renderGoals(true);
    repoCase().then((k) => { if (k && view.isConnected) view.querySelector(".page-head")?.insertAdjacentHTML("beforeend", `<div class="actions">${runButtonsHtml({ caseId: k.case_id, label: "Let ICE work on these goals" })}</div>`); });
  }
  $("#adv-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#adv-out").innerHTML = skeleton(3);
    try {
      const r = await api("/api/v1/ice/advise", { method: "POST", body: { statement: $("#adv-goal").value, clarity_level: +$("#adv-clarity").value } });
      $("#adv-out").innerHTML = `
        ${r.source && /fallback/.test(r.source) ? `<span class="fallback-tag">${term("fallback", "fallback")}: ICE was not reachable</span>` : ""}
        <p class="voice" style="margin:8px 0">${esc(r.status_diagnosis || "")}</p>
        <dl class="kv"><dt>Code ${term("maturity", "maturity")}</dt><dd>${esc((r.code_maturity || "—").replace(/_/g, " "))}</dd>
        ${(r.candidate_symbols || []).length ? `<dt>Likely code</dt><dd class="mono">${r.candidate_symbols.map(esc).join("<br>")}</dd>` : ""}</dl>
        <ol style="margin:10px 0 0;padding-left:20px">${(r.recommended_actions || []).map((a) => `<li>${esc(a)}</li>`).join("")}</ol>`;
    } catch (err) { $("#adv-out").innerHTML = errorBox(err); }
  });
});

// ------------------------------------------------------------------ Cases
route("cases", async (view) => {
  view.innerHTML = `<div class="page-head"><div><h1>Cases</h1>
    <div class="desc">Each ${term("case", "case")} is one investigation ICE keeps across sessions: what it is trying to find out, the ${term("evidence", "evidence")}, the competing ${term("hypothesis", "explanations")}, and what is still unknown.</div></div></div>
    <div id="cases-body">${iceUp() ? skeleton(6) : iceDownHtml("Cases")}</div>`;
  if (!iceUp()) return;
  let cases;
  try { cases = await ice("/cases?limit=200"); } catch (e) { $("#cases-body").innerHTML = errorBox(e); return; }
  const open = cases.filter((c) => !["resolved", "abandoned"].includes(c.status));
  const closed = cases.filter((c) => ["resolved", "abandoned"].includes(c.status));
  $("#nav-cases").textContent = open.length || "";
  const mine = state.repoId ? open.find((c) => c.title === `RepoIntel: ${currentRepo()?.name}` || c.title === `RepoIntel: ${state.repoId}`) : null;
  const row = (c, s) => `<div class="case-row" data-case="${esc(c.case_id)}" tabindex="0" role="link">
      <div><div class="t">${esc(c.title)}</div><div class="kind" style="margin-top:2px">${esc(CASE_TYPE[c.case_type] || c.case_type)} · ${esc(c.status)} · updated ${esc(ago(c.updated_at))}</div></div>
      <div class="pill-row" style="justify-content:flex-end">${s ? `
        <span class="badge">${fmt(s.counts?.evidence_active)} evidence</span>
        <span class="badge">${fmt(s.counts?.hypotheses)} hypotheses</span>
        ${s.counts?.gaps_unresolved ? `<span class="badge">${fmt(s.counts.gaps_unresolved)} open questions</span>` : ""}
        ${s.counts?.actions_proposed ? `<span class="badge" style="border-color:var(--accent)">${fmt(s.counts.actions_proposed)} waiting for you</span>` : ""}` : ""}</div>
      ${s?.leading_hypothesis ? `<div class="h"><span class="kind">Leading explanation</span><div class="voice">${esc(s.leading_hypothesis.statement)}</div></div>` : `<div class="h subtle">${esc(c.objective || "")}</div>`}
    </div>`;
  const sums = {};
  await Promise.all(open.slice(0, 15).map(async (c) => { sums[c.case_id] = await ice(`/cases/${c.case_id}/summary`).catch(() => null); }));
  $("#cases-body").innerHTML = `
    ${mine ? `<p class="answer-line">${esc(currentRepo()?.name)} has its own case; ${sums[mine.case_id]?.counts?.actions_proposed ? `${sums[mine.case_id].counts.actions_proposed} proposed steps are waiting for you.` : "nothing is waiting for you right now."}</p>` : ""}
    <section class="card"><div class="card-head"><h2>Open</h2><span class="sub">${fmt(open.length)}</span></div><div class="card-body flush">${open.map((c) => row(c, sums[c.case_id])).join("") || empty("No open cases", "Send a finding to ICE, or add a goal, and a case is created for that repository.")}</div></section>
    ${closed.length ? `<details class="card disclosure" style="margin-top:16px"><summary>Closed <span class="subtle" style="font-weight:400">(${closed.length})</span></summary><div class="card-body flush">${closed.map((c) => row(c, null)).join("")}</div></details>` : ""}`;
  view.onclick = (e) => { const r = e.target.closest("[data-case]"); if (r) location.hash = `#/case?id=${encodeURIComponent(r.dataset.case)}`; };
  view.onkeydown = (e) => { const r = e.target.closest("[data-case]"); if (r && e.key === "Enter") location.hash = `#/case?id=${encodeURIComponent(r.dataset.case)}`; };
});

// ------------------------------------------------------------------ Case workspace
const CASE_TABS = [["briefing", "Briefing"], ["hypotheses", "Explanations"], ["evidence", "Evidence"], ["questions", "Open questions"], ["actions", "Proposed steps"], ["decisions", "Decisions"], ["timeline", "Timeline"]];

route("case", async (view, params) => {
  const id = params.get("id");
  const tab = params.get("tab") || "briefing";
  if (!id) { location.hash = "#/cases"; return; }
  if (!iceUp()) { view.innerHTML = `<div class="page-head"><h1>Case</h1></div>${iceDownHtml("This case")}`; return; }
  const [s, dec] = await Promise.all([ice(`/cases/${encodeURIComponent(id)}/summary`), ice(`/cases/${encodeURIComponent(id)}/decisions`).catch(() => [])]);
  const last = (dec || [])[0];
  const c = s.counts || {};
  const n = { hypotheses: c.hypotheses, evidence: c.evidence_active, questions: (c.gaps_unresolved || 0) + (c.contradictions_active || 0), actions: c.actions_proposed, decisions: c.decisions, timeline: c.events };
  view.innerHTML = `
    <nav class="crumbs"><button data-back>Cases</button><span class="sep">/</span><span class="here">${esc(s.title)}</span></nav>
    <div class="page-head"><div style="flex:1;min-width:0"><div class="kind">${esc(CASE_TYPE[s.case_type] || s.case_type)} · ${esc(s.status)}</div><h1>${esc(s.title)}</h1>
      <div class="desc">${esc(s.objective || "")}</div></div>
      <div class="actions" style="align-items:center">
        ${last ? `<span class="subtle" style="font-size:12.5px">${term("decision ladder", "Verdict")}</span><span class="ladder">${["ACT", "INVESTIGATE", "ABSTAIN"].map((d) => `<span class="${last.decision_type === d ? "on" : ""}">${DECISION[d]}</span>`).join("")}</span>` : ""}
        ${runButtonsHtml({ caseId: id, label: "Work on this case" })}
        ${explainButton({ kind: "case", title: s.title, text: [s.objective, s.leading_hypothesis && `Leading explanation so far: ${s.leading_hypothesis.statement}`].filter(Boolean).join(" ").slice(0, 3500) }, "Explain this case")}
      </div></div>
    ${s.leading_hypothesis ? `<section class="card"><div class="card-body" style="padding:14px 16px">
      <div class="kind">${term("leading hypothesis", "Leading explanation")} · score ${fmt(s.leading_hypothesis.confidence, 2)} <span class="explain">(a score, not a probability)</span></div>
      <p class="voice" style="margin:4px 0 0;font-size:16px">${esc(s.leading_hypothesis.statement)}</p>
      <div class="toolbar" style="margin:8px 0 0">${explainButton({ kind: "case", title: s.leading_hypothesis.statement, text: `The leading explanation in the ICE case “${s.title}”.` }, "What does this mean?", "btn sm")}${askAboutButton({ title: s.leading_hypothesis.statement, text: `Leading explanation in the case “${s.title}”` }, "Check it against the code", "btn sm")}</div>
      ${last ? `<div class="explain" style="margin-top:6px">Latest verdict ${esc(ago(last.created_at))}: ${esc(last.rationale)}</div>` : ""}</div></section>` : ""}
    <div class="tabs" role="tablist">${CASE_TABS.filter(([k]) => k === "briefing" || k === tab || n[k] || !(k in n)).map(([k, l]) => `<button role="tab" aria-selected="${k === tab}" data-tab="${k}">${l}${n[k] ? `<span class="n">${fmt(n[k])}</span>` : ""}</button>`).join("")}</div>
    <div id="case-tab">${skeleton(6)}</div>`;
  view.onclick = async (e) => {
    if (e.target.closest("[data-back]")) { location.hash = "#/cases"; return; }
    const t = e.target.closest("[data-tab]");
    if (t) { location.hash = `#/case?id=${encodeURIComponent(id)}&tab=${t.dataset.tab}`; return; }
    const a = e.target.closest("[data-act]");
    if (a) await actOnAction(a, id);
    const m = e.target.closest("[data-more]");
    if (m) { const el = m.previousElementSibling; el.style.webkitLineClamp = "unset"; el.style.display = "block"; m.remove(); }
  };
  const box = $("#case-tab");
  try { box.innerHTML = await CASE_RENDER[tab](id, s); } catch (err) { box.innerHTML = errorBox(err); }
  decorateTerms(box);
});

const clamp = (html, lines = 4) => `<div style="display:-webkit-box;-webkit-line-clamp:${lines};-webkit-box-orient:vertical;overflow:hidden">${html}</div><button class="btn ghost sm" data-more style="padding:0;height:auto;margin-top:2px">Show all</button>`;

const CASE_RENDER = {
  async briefing(id) {
    const b = await ice(`/cases/${encodeURIComponent(id)}/briefing`);
    const f = b.found || {}, u = b.unsure || {}, y = b.needs_you || {};
    const li = (arr, empty_ = "Nothing.") => (arr || []).length ? `<ul class="list" style="margin:0 -16px">${arr.slice(0, 8).map((x) => `<li><div class="grow">${clamp(esc(txt(x)), 3)}</div></li>`).join("")}</ul>` : `<div class="subtle">${empty_}</div>`;
    return `<div class="grid cols-3">
      ${card("What ICE found", `${f.claims_count != null ? `<p class="muted" style="margin:0 0 8px">${fmt(f.claims_count)} claims extracted from the evidence.</p>` : ""}
        <h3 style="margin:8px 0 4px">From the code (RepoIntel)</h3>${li(f.repointel_insights)}
        <h3 style="margin:12px 0 4px">Notes left by agents</h3>${li(f.agent_notes)}`)}
      ${card("What it is unsure about", `<p class="muted" style="margin:0 0 8px">${fmt(u.active_contradictions || 0)} unresolved ${term("contradiction", "contradictions")}.</p>
        <h3 style="margin:8px 0 4px">${term("gap", "Open questions")}</h3>${li(u.open_gaps)}
        ${(u.stale_insights || []).length ? `<h3 style="margin:12px 0 4px">Possibly out of date</h3>${li(u.stale_insights)}` : ""}`)}
      ${card("What needs you", `${y.next_recommended_action ? `<p class="voice">${esc(txt(y.next_recommended_action))}</p>` : ""}
        <h3 style="margin:8px 0 4px">Proposed steps</h3>${li(y.proposed_actions, "Nothing to approve.")}
        <h3 style="margin:12px 0 4px">Help requests</h3>${li(y.help_requests, "None.")}`)}
    </div>
    ${(f.active_goals || []).length ? `<h2 class="section-title">Goals in this case</h2>${card("", li(f.active_goals))}` : ""}`;
  },
  async hypotheses(id) {
    const a = await ice(`/cases/${encodeURIComponent(id)}/ach`);
    const hs = (a.hypotheses || []).slice().sort((x, y) => (y.confidence || 0) - (x.confidence || 0));
    if (!hs.length) return empty("No explanations yet", "Once there is evidence, ICE proposes competing explanations for it and keeps score of which one the evidence supports.");
    const claims = (a.claims || []).filter((cl) => hs.some((h) => /[SCsc]/.test(a.matrix?.[cl.claim_id]?.[h.hypothesis_id] || "-")));
    const shown = claims.slice(0, 40);
    const sym = { S: "●", s: "○", C: "✕", c: "×", "-": "·" };
    const explicit = Object.values(a.matrix || {}).flatMap((r) => Object.values(r)).filter((v) => v === "S" || v === "C").length;
    const heuristic = Object.values(a.matrix || {}).flatMap((r) => Object.values(r)).filter((v) => v === "s" || v === "c").length;
    const lead = a.diagnostics?.least_contradicted || [];
    return `
      ${heuristic && explicit < heuristic / 10 ? `<div class="notice" style="margin-bottom:12px">Read with care: ${fmt(heuristic)} of the ${fmt(heuristic + explicit)} marks below are word-overlap guesses (hollow), and only ${fmt(explicit)} ${explicit === 1 ? "is an explicit link" : "are explicit links"} in the evidence graph (solid). A grid of guesses can make every explanation look supported.</div>` : ""}
      <section class="card"><div class="card-head"><h2>${term("ach", "Explanations against evidence")}</h2><span class="sub">rows: claims · columns: explanations, best score first</span></div>
      <div class="card-body flush ach-wrap"><table class="ach">
        <thead><tr><th style="text-align:left;left:0;z-index:3">Claim</th>${hs.map((h, i) => `<th class="${lead.includes(h.hypothesis_id) ? "lead" : ""}" data-tip="${esc(h.statement)}">H${i + 1}</th>`).join("")}</tr></thead>
        <tbody>${shown.map((cl) => `<tr><th>${esc(String(cl.statement).slice(0, 160))}</th>${hs.map((h) => { const v = a.matrix?.[cl.claim_id]?.[h.hypothesis_id] || "-"; return `<td class="${v === "-" ? "z" : v}" data-tip="${esc(a.legend?.[v] || "")}">${sym[v] || "·"}</td>`; }).join("")}</tr>`).join("")}</tbody>
      </table></div>
      <div class="map-help"><span>● explicit support</span><span>○ word-overlap support (a guess)</span><span>✕ explicit contradiction</span><span>× word-overlap contradiction</span><span>· unrelated</span>${claims.length > shown.length ? `<span style="margin-left:auto">first ${shown.length} of ${claims.length} related claims</span>` : ""}</div></section>
      <h2 class="section-title">The explanations</h2>
      <section class="card"><div class="card-body flush"><ol class="list" style="list-style:none">${hs.map((h, i) => `<li><span class="kind" style="width:30px">H${i + 1}</span><div class="grow"><div class="voice">${esc(h.statement)}</div>
        <div class="meta">score ${fmt(h.confidence, 2)} · ${fmt(h.support_count)} supporting · ${fmt(h.contradiction_count)} contradicting${lead.includes(h.hypothesis_id) ? " · least contradicted" : ""}</div></div></li>`).join("")}</ol></div></section>`;
  },
  async evidence(id) {
    const ev = await ice(`/cases/${encodeURIComponent(id)}/evidence?limit=100`);
    if (!ev.length) return empty("No evidence yet", "Evidence arrives from RepoIntel findings, web research, agents' notes and the autopilot's searches.");
    return `<section class="card"><div class="card-body flush"><ul class="list">${ev.map((e) => `<li>
      <span class="badge" style="min-width:92px;justify-content:center">${esc(EV_TYPE[e.evidence_type] || String(e.evidence_type || "").replace(/_/g, " ").toLowerCase())}</span>
      <div class="grow">${clamp(`<span style="white-space:pre-wrap">${esc(e.content || "")}</span>`, 3)}
      <div class="meta">${esc(ago(e.created_at || e.observed_at))}${e.status && e.status !== "ACTIVE" ? ` · ${esc(e.status.toLowerCase())}` : ""}${e.credibility != null ? ` · credibility ${fmt(e.credibility, 2)}` : ""} · <span class="mono">${esc(e.evidence_id)}</span></div></div></li>`).join("")}</ul></div></section>`;
  },
  async questions(id) {
    const [gaps, cons] = await Promise.all([ice(`/cases/${encodeURIComponent(id)}/gaps`), ice(`/cases/${encodeURIComponent(id)}/contradictions`)]);
    const openGaps = gaps.filter((g) => !g.resolved_at).sort((a, b) => (b.priority || 0) - (a.priority || 0));
    const openCons = cons.filter((c) => !["RESOLVED", "resolved"].includes(c.status));
    return `<div class="grid cols-2">
      ${card(`${term("gap", "What ICE still needs to know")}`, openGaps.length ? `<ul class="list" style="margin:0 -16px">${openGaps.map((g) => `<li><span class="badge" data-tip="priority">${fmt(g.priority, 2)}</span><div class="grow"><div>${esc(g.needed_evidence)}</div>${g.why_needed ? `<div class="meta voice">${esc(g.why_needed)}</div>` : ""}</div></li>`).join("")}</ul>` : `<div class="subtle">No open questions.</div>`, { flush: false })}
      ${card(`${term("contradiction", "Things that cannot both be true")}`, openCons.length ? `<ul class="list" style="margin:0 -16px">${openCons.map((c) => `<li><div class="grow">${esc(txt(c.description || c))}</div></li>`).join("")}</ul>` : `<div class="subtle">No unresolved contradictions.</div>`)}
    </div>`;
  },
  async actions(id) {
    const acts = await ice(`/cases/${encodeURIComponent(id)}/actions`);
    if (!acts.length) return empty("No proposed steps", "When ICE wants to search code or the web, or test an explanation, the step appears here for you to approve, unless the autonomy level lets it run on its own.");
    const order = { PROPOSED: 0, APPROVED: 1, EXECUTING: 2, COMPLETED: 3, FAILED: 4, REJECTED: 5 };
    return `<section class="card"><div class="card-body flush"><ul class="list">${acts.sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9)).map((a) => `<li>
      <span class="badge" style="min-width:86px;justify-content:center">${esc(ACT_STATUS[a.status] || String(a.status).toLowerCase())}</span>
      <div class="grow"><div><b>${esc(ACT_TYPE[a.action_type] || String(a.action_type).toLowerCase().replace(/_/g, " "))}</b>: ${esc(a.target || "")}</div>
        <div class="meta">${a.rationale ? `<span class="voice">${esc(a.rationale)}</span> · ` : ""}${esc(ago(a.created_at))}${a.score != null ? ` · score ${fmt(a.score, 2)}` : ""}</div></div>
      <div class="pill-row">${a.status === "PROPOSED" ? `<button class="btn sm primary" data-act="approve" data-id="${esc(a.action_id)}">Approve</button><button class="btn sm" data-act="reject" data-id="${esc(a.action_id)}">Reject</button>` : ""}
        ${a.status === "APPROVED" ? `<button class="btn sm primary" data-act="execute" data-id="${esc(a.action_id)}">Run now</button>` : ""}</div></li>`).join("")}</ul></div></section>`;
  },
  async decisions(id) {
    const d = await ice(`/cases/${encodeURIComponent(id)}/decisions`);
    if (!d.length) return empty("No verdict yet", "After each investigation cycle ICE says whether to act, keep investigating, or wait for more evidence. Those verdicts appear here, with the reason.");
    return `<section class="card"><div class="card-body flush"><ul class="tl">${d.map((x) => `<li><span class="when">${esc(ago(x.created_at))}</span><div class="what"><b>${esc(DECISION[x.decision_type] || x.decision_type)}</b> <span class="voice">${esc(x.rationale)}</span></div></li>`).join("")}</ul></div></section>`;
  },
  async timeline(id) {
    const ev = await ice(`/cases/${encodeURIComponent(id)}/events?limit=150`);
    const list = ev.slice().reverse();
    const brief = (p) => { if (!p) return ""; const t = txt(p); return t.length > 220 ? t.slice(0, 220) + "…" : t; };
    return `<section class="card"><div class="card-body flush"><ul class="tl">${list.map((e) => `<li><span class="when">${esc(new Date(e.wall_clock_time).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }))}</span>
      <div class="what"><b>${esc(String(e.event_type).replace(/_/g, " "))}</b><div class="detail">${esc(brief(e.payload))}</div></div></li>`).join("")}</ul></div></section>
      ${ev.length >= 150 ? `<p class="subtle" style="font-size:12.5px">Showing the latest 150 events.</p>` : ""}`;
  },
};

async function actOnAction(btn, caseId) {
  const kind = btn.dataset.act, aid = btn.dataset.id;
  let body;
  if (kind === "reject") {
    const reason = prompt("Why reject this step? (ICE learns from the reason)", "not useful for this case");
    if (reason == null) return;
    body = { reason };
  }
  if (kind === "execute" && !confirm("Run this step now? It may search the code or the web and add the results as evidence.")) return;
  btn.disabled = true;
  try {
    await ice(`/actions/${encodeURIComponent(aid)}/${kind}`, { method: "POST", body: body || {} });
    toast({ approve: "Approved", reject: "Rejected", execute: "Ran the step; new evidence is in the Evidence tab" }[kind]);
    render();
  } catch (e) { toast(`${e.message}${e.status === 503 ? "" : ""}`, true); btn.disabled = false; }
}

// ------------------------------------------------------------------ Discovery
route("discovery", async (view) => {
  const repo = currentRepo();
  view.innerHTML = `<div class="page-head"><div><h1>Discovery</h1>
    <p class="answer-line" id="disc-answer"></p>
    <div class="desc">Ideas borrowed from other fields. ICE restates a problem without jargon, finds fields that solve the same kind of problem, and keeps each idea as a ${term("mechanism card", "mechanism card")} that cites its paper. Your verdict (reuse, adapt, reject) teaches it which fields to search next.</div></div></div>
    <div id="disc-body">${iceUp() ? skeleton(5) : iceDownHtml("Mechanism cards")}</div>`;
  if (!iceUp()) return;
  const showAll = new URLSearchParams(location.hash.split("?")[1] || "").get("all") === "1";
  const kase = await repoCase();
  let ms, all, goals = [];
  try {
    [all, ms, goals] = await Promise.all([ice("/mechanisms"), kase ? ice(`/mechanisms?case_id=${encodeURIComponent(kase.case_id)}`) : Promise.resolve([]),
      kase ? ice(`/cases/${encodeURIComponent(kase.case_id)}/goals`).catch(() => []) : Promise.resolve([])]);
  } catch (e) { $("#disc-body").innerHTML = errorBox(e); return; }
  const list = showAll ? all : ms;
  const status = (m) => m.decision || m.experiment_status || "pending";
  const fields = [...new Set(list.map((m) => String(m.original_domain || "").replace(/^Your /, "your ")).filter(Boolean))];
  $("#disc-answer").textContent = showAll ? `${all.length} ideas across every repository, from ${fields.length} fields.`
    : !kase ? `${repo?.name || "This repository"} has no ICE case yet, so no ideas are linked to it.`
    : ms.length ? `${ms.length} ${ms.length === 1 ? "idea" : "ideas"} found for ${repo.name}, from ${fields.slice(0, 3).join(", ")}${fields.length > 3 ? ` and ${fields.length - 3} more fields` : ""}.`
    : `No ideas found for ${repo.name} yet.`;
  const open = goals.filter((g) => !["satisfied", "abandoned", "superseded"].includes(g.status));
  const ask = kase ? card(`Find ideas for ${repo.name}`, `
      <form id="disc-form" style="display:grid;gap:8px">
        <label class="field">What problem should ICE look for ideas on?
          ${open.length ? `<select id="disc-goal"><option value="">Write your own below…</option>${open.map((g) => `<option value="${esc(g.statement)}">${esc(g.statement.slice(0, 110))}</option>`).join("")}</select>` : ""}
          <textarea id="disc-problem" rows="2" minlength="8" placeholder="e.g. answers get slower as more evidence piles up"></textarea></label>
        <div class="toolbar" style="margin:0"><button class="btn primary">Look in other fields</button><span class="explain">takes 1 to 2 minutes; you can watch each step</span></div>
      </form>`, { sub: "searches papers, then GitHub, then this repository's own code" }) : "";
  $("#disc-body").innerHTML = `
    <div class="toolbar" style="margin:0 0 12px"><div class="seg" role="group" aria-label="Which ideas"><button aria-pressed="${!showAll}" data-all="0">For ${esc(repo?.name || "this repository")} (${fmt(ms.length)})</button><button aria-pressed="${showAll}" data-all="1">Everything (${fmt(all.length)})</button></div></div>
    ${!showAll ? ask : ""}
    ${list.length ? `<div class="grid cols-2 cards-even" style="margin-top:12px">${list.slice(0, 60).map((m) => `<section class="card"><div class="card-body" style="padding:16px">
      <div class="kind">${esc(m.original_domain || "")}</div>
      <h2 style="font-family:var(--display);font-weight:400;font-size:17px;margin:4px 0 6px">${esc(m.name)}</h2>
      ${m.original_problem ? `<div class="subtle" style="font-size:12.5px">Originally solved: ${esc(m.original_problem)}</div>` : ""}
      ${m.borrowed_principle ? `<p style="margin:10px 0 4px">${esc(m.borrowed_principle)}</p>` : ""}
      ${m.inverted_use ? `<p class="aside" style="margin:6px 0"><span class="lead">Use it here:</span> ${esc(String(m.inverted_use).replace(/^Proposed adaptation:\s*/i, ""))}</p>` : ""}
      ${(m.adaptations || []).length ? `<div class="explain">Watch out: ${m.adaptations.map(esc).join("; ")}</div>` : ""}
      <div class="toolbar" style="margin:12px 0 0">
        ${explainButton({ kind: "idea", title: m.name, text: [m.original_domain && `From ${m.original_domain}.`, m.original_problem && `Originally solved: ${m.original_problem}.`, m.borrowed_principle, m.inverted_use && `Proposed use here: ${m.inverted_use}`].filter(Boolean).join(" ").slice(0, 3500) }, "Explain", "btn sm")}
        ${askAboutButton({ title: `the idea “${m.name}”`, text: String(m.inverted_use || m.borrowed_principle || "").slice(0, 380) }, "Ask how it fits", "btn sm")}
        ${m.source_ref ? `<a class="btn sm" href="${esc(String(m.source_ref).replace(/\*+$/, ""))}" target="_blank" rel="noopener noreferrer">Read the source</a>` : ""}
        <span class="grow"></span><span class="subtle" style="font-size:12px">${esc(status(m) === "pending" ? "not judged yet" : status(m))}</span>
        ${["reuse", "adapt", "reject"].map((d) => `<button class="btn sm${status(m) === d ? " primary" : ""}" data-decide="${d}" data-id="${esc(m.mechanism_id)}">${d[0].toUpperCase() + d.slice(1)}</button>`).join("")}
      </div></div></section>`).join("")}</div>`
    : showAll ? empty("No mechanism cards yet", "Run a discovery above.") : `<p class="muted" style="margin-top:12px">When a goal stops improving, ICE looks in other fields by itself. You can also ask it now with the form above.</p>`}`;
  decorateTerms(view);
  $("#disc-goal")?.addEventListener("change", (e) => { if (e.target.value) $("#disc-problem").value = e.target.value; });
  $("#disc-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const problem = $("#disc-problem").value.trim();
    if (problem.length < 8) { toast("Describe the problem in a few more words.", true); return; }
    startIceRun({ discover_problem: problem, case_ids: [kase.case_id], repo: repo?.name });
  });
  view.onclick = async (e) => {
    const a = e.target.closest("[data-all]");
    if (a) { location.hash = a.dataset.all === "1" ? "#/discovery?all=1" : "#/discovery"; return; }
    const b = e.target.closest("[data-decide]");
    if (!b) return;
    b.disabled = true;
    try { await ice(`/discovery/mechanisms/${encodeURIComponent(b.dataset.id)}/decision`, { method: "POST", body: { decision: b.dataset.decide, note: "from the dashboard" } }); toast(`Marked “${b.dataset.decide}”: ICE will search that field ${b.dataset.decide === "reject" ? "less" : "more"} often`); render(); }
    catch (err) { toast(err.message, true); b.disabled = false; }
  };
});
