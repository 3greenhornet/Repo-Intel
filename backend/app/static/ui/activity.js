/* Activity (FIX-UI-ACTIVITY): the gears. What ICE's autopilot is doing now, what it did (errors
   first), what it has learned, and RepoIntel's own background work. Shows ICE's recorded journal
   and factor breakdowns as they are: no invented narration. */

const ACT = { data: null, at: 0, timer: null, jobs: [], audit: null };
const MECH = {
  execute_readonly_actions: "ran approved read-only steps",
  investigation_cycle: "ran an investigation cycle",
  falsify_leading_hypothesis: "tried to disprove the leading explanation",
  form_goals: "proposed goals",
  check_goal_maturity: "checked goals against the code",
  extract_claims: "extracted claims from evidence",
  induce_hypotheses: "proposed explanations",
  consult_repointel: "asked RepoIntel about the code",
  discover: "searched other fields for ideas",
  detect_contradictions: "looked for contradictions",
  resolve_predictions: "checked earlier predictions",
  check_contradictions: "looked for contradictions",
  check_predictions: "checked earlier predictions",
  research_open_gap: "researched an open question",
  commonsense_probe: "sanity-checked the leading explanation",
  decompose_vague_goal: "split a vague goal into smaller ones",
  causal_links_from_timeline: "learned cause-and-effect links from the timeline",
  self_examine: "reviewed its own recent work",
  diagnose: "diagnosed a stuck investigation",
};
const mechText = (m) => MECH[m] || String(m || "").replace(/_/g, " ");
// The same mechanisms while they run ("ICE is checking goals against the code").
const MECH_NOW = {
  execute_readonly_actions: "running approved read-only steps", investigation_cycle: "running an investigation cycle",
  falsify_leading_hypothesis: "trying to disprove the leading explanation", form_goals: "proposing goals",
  check_goal_maturity: "checking goals against the code", extract_claims: "pulling claims out of evidence",
  induce_hypotheses: "proposing explanations", consult_repointel: "asking RepoIntel about the code",
  discover: "looking for ideas in other fields", check_contradictions: "looking for contradictions",
  detect_contradictions: "looking for contradictions", check_predictions: "checking earlier predictions",
  resolve_predictions: "checking earlier predictions", research_open_gap: "researching an open question",
  commonsense_probe: "sanity-checking the leading explanation", decompose_vague_goal: "splitting a vague goal into smaller ones",
  causal_links_from_timeline: "learning cause-and-effect links from the timeline", self_examine: "reviewing its own recent work",
  diagnose: "diagnosing a stuck investigation",
};
const mechNow = (m) => MECH_NOW[m] || `running ${String(m || "").replace(/_/g, " ")}`;
const AUTONOMY = (n) => n == null ? "unknown" : n <= 0 ? "off: ICE only answers when asked" : n <= 2 ? "proposes steps; you approve each one" : n <= 5 ? "runs safe, read-only steps on its own; asks for the rest" : n <= 8 ? "runs most steps on its own" : "fully autonomous";
const AUTONOMY_SHORT = { 0: "Off: answers only", 1: "Suggests steps", 3: "Runs safe, read-only steps", 6: "Runs most steps", 10: "Fully on its own" };
const dialOf = (n) => [0, 1, 3, 6, 10].reduce((a, b) => (Math.abs(b - n) < Math.abs(a - n) ? b : a), 0);
const secs = (iso) => Math.round((new Date(iso).getTime() - Date.now()) / 1000);

async function pollActivity() {
  if (document.hidden) return;
  if (SYS.ice && !["working", "slow"].includes(SYS.ice.state)) { paintStrip(); return; }
  try { ACT.data = await ice("/autopilot"); ACT.at = Date.now(); } catch { ACT.data = null; }
  paintStrip();
  document.dispatchEvent(new CustomEvent("activity:update"));
}

function paintStrip() {
  const el = $("#activity-strip"), t = $("#activity-text");
  const d = ACT.data, live = d?.live || {};
  el.classList.toggle("running", !!live.running);
  const errs = (d?.recent || []).filter((r) => r.error && Date.now() - new Date(r.at).getTime() < 3600e3).length;
  $("#nav-activity").textContent = errs ? `${errs} failed` : "";
  if (!d) {
    const s = iceState(SYS.ice);
    t.textContent = SYS.ice ? `ICE is ${STATE_WORD[s.state].toLowerCase()}: no autopilot information right now.` : "Waiting for the first activity check…";
    return;
  }
  const tr = live.trace;
  if (live.running || live.queued) {
    const last = tr && !tr.done ? (tr.steps || []).slice(-1)[0] : null;
    t.innerHTML = live.running
      ? `ICE is <b>${esc(mechNow(live.running.mechanism))}</b> on “${esc(live.running.title)}”${last ? ` · ${esc(last.text.slice(0, 90))}` : ""} <a href="#" class="strip-open" data-watch-run>Watch</a>`
      : `Your ICE run is about to start <a href="#" class="strip-open" data-watch-run>Watch</a>`;
    return;
  }
  const r = (d.recent || [])[0];
  const next = live.paused ? "autopilot paused" : live.next_run_at ? (secs(live.next_run_at) > 0 ? `next check in about ${fmtDur(secs(live.next_run_at))}` : "next check due now") : "";
  t.innerHTML = r ? `Last: ICE ${esc(mechText(r.mechanism))} on “${esc(r.title)}” ${esc(timeAgo(r.at))}${r.error ? " · <b>failed</b>" : ""}${next ? ` · ${esc(next)}` : ""}`
    : `The autopilot has not run yet${next ? ` · ${esc(next)}` : ""}.`;
}
function fmtDur(s) { return s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${Math.round(s / 3600)} h`; }

document.addEventListener("DOMContentLoaded", () => {
  setTimeout(pollActivity, 1500);
  ACT.timer = setInterval(() => pollActivity(), currentRoute().name === "activity" ? 5000 : 15000);
});
document.addEventListener("sys:update", () => { if (!ACT.at || Date.now() - ACT.at > 14000) pollActivity(); });

route("activity", async (view) => {
  clearInterval(ACT.timer);
  ACT.timer = setInterval(pollActivity, 5000);
  const [jobs, audit] = await Promise.all([api("/api/v1/jobs").then((j) => j.jobs || []).catch(() => []), api("/api/v1/self-audit/latest").catch(() => null)]);
  ACT.jobs = jobs; ACT.audit = audit;
  const draw = () => {
    if (!view.isConnected || currentRoute().name !== "activity") {
      document.removeEventListener("activity:update", draw);
      clearInterval(ACT.timer); ACT.timer = setInterval(pollActivity, 15000);
      return;
    }
    const d = ACT.data, live = d?.live || {};
    const recent = (d?.recent || []);
    const failed = recent.filter((r) => r.error);
    const lastHour = recent.filter((r) => Date.now() - new Date(r.at).getTime() < 3600e3);
    const open = new Set(), keep = $$("details.run[open]", view).map((x) => x.dataset.k);
    keep.forEach((k) => open.add(k));
    view.innerHTML = `
      <div class="page-head"><div><h1>Activity</h1>
        <p class="answer-line">${!d ? "No word from ICE's autopilot right now." : live.running ? `ICE is ${esc(mechNow(live.running.mechanism))} right now.` : live.paused ? "The autopilot is paused." : `${lastHour.length ? `${lastHour.length} ${lastHour.length === 1 ? "step" : "steps"} in the last hour` : "Quiet in the last hour"}${failed.length ? `, ${failed.length} failed recently` : ""}.`}</p>
        <div class="desc">What runs in the background: ICE's ${term("autopilot", "autopilot")} picks the step most likely to move an investigation forward, runs it and learns from the result. Below is its own record, unedited.</div></div>
        <div class="actions">
          ${d ? `<button class="btn" id="ap-pause">${live.paused ? "Resume autopilot" : "Pause autopilot"}</button>${runButtonsHtml({ label: "Run one step and watch" })}` : ""}
        </div></div>
      ${!d ? iceDownHtml("The autopilot's record") : `
      <section class="card"><div class="now">
        <svg viewBox="0 0 16 16" width="28" height="28" fill="none" stroke="currentColor" stroke-width="1.3" style="color:${live.running ? "var(--accent)" : "var(--text-3)"}" class="${live.running ? "spinning" : ""}"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.8v2M8 12.2v2M1.8 8h2M12.2 8h2M3.6 3.6l1.4 1.4M11 11l1.4 1.4M3.6 12.4L5 11M11 5l1.4-1.4"/></svg>
        <div>${live.running ? `<div class="big">${esc(mechNow(live.running.mechanism)).replace(/^./, (c) => c.toUpperCase())}</div><div class="muted">on “${esc(live.running.title)}” · started ${esc(timeAgo(live.running.at))}</div><div class="voice" style="margin-top:4px">${esc(live.running.why || "")}</div>`
          : `<div class="big">${live.paused ? "Paused" : "Waiting"}</div><div class="muted">${live.paused ? "No background steps until you resume. “Run one step now” still works." : live.next_run_at ? `Next check ${secs(live.next_run_at) > 0 ? `in about ${fmtDur(secs(live.next_run_at))}` : "is due now"}; it runs every ${fmtDur(live.interval_s || 45)} while there is work and every ${fmtDur(live.idle_s || 600)} when there is none.` : live.loop === false ? "The background loop is not running in this ICE process (ICE_AUTOPILOT=0?)." : ""}</div>`}</div>
        <div style="text-align:right">${live.running || live.queued ? `<button class="btn sm" data-watch-run>Watch it work</button>` : ""}</div>
      </div></section>
      <section class="card" style="margin-top:12px"><div class="card-head"><h2>${term("autonomy level", "Autonomy")}: how much ICE may do on its own</h2><span class="sub">changes apply until ICE restarts</span></div>
        <div class="card-body"><div class="dial" role="radiogroup" aria-label="Autonomy level">${[0, 1, 3, 6, 10].map((n) => `<button role="radio" aria-checked="${dialOf(d.autonomy_level) === n}" data-autonomy="${n}"><b>${n}</b><span>${esc(AUTONOMY_SHORT[n])}</span></button>`).join("")}</div>
        <p class="muted" style="margin:10px 0 0">Now <b>${esc(d.autonomy_level)}</b>: ${esc(AUTONOMY(d.autonomy_level))}. Steps that change code or call outside services always wait for you at every level below 6.</p></div></section>
      ${failed.length ? `<h2 class="section-title">Problems first</h2><section class="card"><div class="card-body flush">${failed.slice(0, 5).map((r) => runRow(r, open, true)).join("")}</div></section>` : ""}
      <h2 class="section-title">Recent steps</h2>
      <section class="card"><div class="card-body flush">${recent.map((r) => runRow(r, open)).join("") || empty("No steps yet", "The autopilot starts about 30 seconds after ICE starts.")}</div></section>
      <h2 class="section-title">What it has learned</h2>
      <section class="card"><div class="card-head"><h2>Which kinds of step help</h2><span class="sub">mean ${term("reward", "reward")} per ${term("mechanism", "mechanism")}: progress signals, not proof</span></div>
        <div class="card-body flush"><div class="table-wrap"><table><thead><tr><th>Step</th><th>Case type</th><th class="num">Runs</th><th>Mean reward</th></tr></thead>
        <tbody>${(d.stats || []).map((s) => `<tr><td>${esc(mechText(s.mechanism))} <span class="mono subtle" style="font-size:11px">${esc(s.mechanism)}</span></td><td>${esc(s.case_type)}</td><td class="num">${fmt(s.runs)}</td><td>${meter(s.mean_reward)} <span class="num-tab">${fmt(s.mean_reward, 2)}</span></td></tr>`).join("")}</tbody></table></div></div></section>`}
      <h2 class="section-title">RepoIntel in the background</h2>
      <div class="grid cols-2">
        ${card("Indexing", ACT.jobs.length ? `<ul class="list" style="margin:0 -16px">${ACT.jobs.slice(0, 6).map((j) => `<li><span class="badge">${esc(j.status)}</span><div class="grow mono" style="font-size:12.5px">${esc(shortPath(j.repo_url, 60))}</div></li>`).join("")}</ul>` : `<div class="subtle">No indexing running.</div>`)}
        ${card("Self-audit", ACT.audit?.started ? `<p style="margin:0">Last run ${esc(timeAgo(ACT.audit.started))} over ${fmt((ACT.audit.repos || []).length)} repositories.</p>
          <ul class="list" style="margin:8px -16px 0">${(ACT.audit.repos || []).slice(0, 6).map((r) => `<li><div class="grow">${esc(r.name)}</div><span class="subtle" style="font-size:12.5px">${fmt((r.new || []).length)} new · ${fmt((r.resolved || []).length)} resolved · ${esc(r.reindex?.status || "")}</span></li>`).join("")}</ul>` : `<div class="subtle">No self-audit report yet.</div>`, { sub: "re-checks every repository daily" })}
      </div>`;
    decorateTerms(view);
    $("#ap-pause") && ($("#ap-pause").onclick = async (e) => {
      e.target.disabled = true;
      try { await ice(`/autopilot/${live.paused ? "resume" : "pause"}`, { method: "POST", body: {} }); toast(live.paused ? "Autopilot resumed" : "Autopilot paused; a step already running will finish"); }
      catch (err) { toast(err.status === 404 || err.status === 405 ? "This ICE version cannot pause yet: restart ICE to load the new version." : err.message, true); }
      pollActivity();
    });
  };
  document.addEventListener("activity:update", draw);
  if (!ACT.data) await pollActivity(); else draw();
});

function runRow(r, open, problem = false) {
  const k = `${r.at}|${r.mechanism}|${problem ? "p" : ""}`;
  const ev = Object.entries(r.events || {}).map(([e, n]) => `${n} ${e.replace(/_/g, " ")}`).join(", ");
  const res = r.result && typeof r.result === "object" ? Object.entries(r.result).filter(([, v]) => v != null && typeof v !== "object").slice(0, 6).map(([kk, v]) => `${kk.replace(/_/g, " ")}: ${v}`).join(" · ") : "";
  return `<details class="run" data-k="${esc(k)}"${open.has(k) ? " open" : ""}><summary>
      <span class="subtle num-tab" style="font-size:12px">${esc(new Date(r.at).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }))}</span>
      <span>${r.error ? `<span class="shape down" style="margin-right:6px" aria-label="failed"></span>` : ""}ICE ${esc(mechText(r.mechanism))} on “${esc(r.title)}”</span>
      <span class="subtle num-tab" style="font-size:12px">${fmt(r.seconds, 1)} s · ${fmt(r.llm_calls)} LLM · reward ${fmt(r.reward, 2)}</span></summary>
    <div class="body">
      <div><span class="kind">Why this step</span> <span class="voice">${esc(r.why || "")}</span></div>
      ${r.error ? `<div class="error-box">${esc(r.error)}</div>` : ""}
      ${ev ? `<div><span class="kind">What changed</span> ${esc(ev)}</div>` : `<div><span class="kind">What changed</span> nothing recorded</div>`}
      ${res ? `<div><span class="kind">Result</span> ${esc(res)}</div>` : ""}
      ${r.factors ? `<div class="factor">score ${fmt(r.score, 3)} · ${esc(Object.entries(r.factors).map(([kk, v]) => `${kk}=${Array.isArray(v) ? v.join("/") : v}`).join(" · "))}</div>` : ""}
      ${(r.delayed_credit || []).length ? `<div class="factor">credit passed back to: ${esc(r.delayed_credit.map((c) => `${c.to} (${c.reward})`).join(", "))}</div>` : ""}
      <div><a href="#/case?id=${encodeURIComponent(r.case)}">Open the case</a></div>
    </div></details>`;
}
