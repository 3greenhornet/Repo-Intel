/* "ICE at work" (FIX-UI-RUN): start an ICE run from anywhere and watch it happen, step by step,
   the way a terminal shows a running job: which case and mechanism ICE chose and why, every
   RepoIntel mechanism and language-model call it made, then what changed. The run itself is ICE's
   own autopilot step (or a discovery); this file only starts it and draws its live log. */

const RUN = { id: null, kind: "", watching: false, timer: null, caseId: null };
const STEP_ICON = { step: "●", tool: "⌁", llm: "◇", result: "✓", warn: "!" };
const STEP_WHO = { tool: "RepoIntel", llm: "Model", result: "Result", warn: "Problem" };

/** The ICE case that belongs to the selected repository ("RepoIntel: <name>"), or null. */
async function repoCase() {
  const name = currentRepo()?.name;
  if (!name || !iceUp()) return null;
  const cases = await ice("/cases?limit=200").catch(() => []);
  return cases.find((c) => c.title === `RepoIntel: ${name}` || c.title === `RepoIntel: ${state.repoId}`) || null;
}

/** Buttons that start a run. ctx: { caseId?, label? }. */
function runButtonsHtml(ctx = {}) {
  const ids = ctx.caseId ? JSON.stringify({ case_ids: [ctx.caseId] }) : "{}";
  const surprise = JSON.stringify({ ...(ctx.caseId ? { case_ids: [ctx.caseId] } : {}), explore: true });
  return `<div class="run-buttons">
    <button class="btn primary" data-ice-run='${esc(ids)}' title="ICE picks the step most likely to help and shows each step as it happens">
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M4 2.8v10.4L13 8z"/></svg>${esc(ctx.label || "Let ICE investigate")}</button>
    <button class="btn" data-ice-run='${esc(surprise)}' title="ICE picks at random among its five best options: a good way to see what else it can do">Surprise me</button>
  </div>`;
}

document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-ice-run]");
  if (b) { e.preventDefault(); let body = {}; try { body = JSON.parse(b.dataset.iceRun || "{}"); } catch { /* empty run */ } startIceRun(body); return; }
  if (e.target.closest("#activity-strip.running .strip-open, [data-watch-run]")) { e.preventDefault(); watchRun(); }
});

async function startIceRun(body) {
  if (!iceUp()) { toast("ICE is not answering right now; see Connections.", true); return; }
  const level = ACT.data?.autonomy_level;
  if (!body.discover_problem && level != null && level < 1) {
    openDrawer("ICE at work", "", autonomyAskHtml(body));
    return;
  }
  RUN.kind = body.discover_problem ? "discovery" : body.explore ? "surprise" : "step";
  RUN.caseId = (body.case_ids || [])[0] || null;
  try {
    const r = await ice("/autopilot/run", { method: "POST", body });
    if (!r.started) { toast(r.reason || "ICE did not start the run.", true); return; }
    RUN.id = r.run_id || null;
  } catch (err) {
    toast(err.status === 404 || err.status === 403 ? "This ICE version cannot start live runs: restart ICE and RepoIntel to load the new version." : err.message, true);
    return;
  }
  watchRun();
}

function autonomyAskHtml(body) {
  return `<p class="answer-line" style="font-size:17px">ICE's autonomy is 0, so it only answers when asked and will not run steps on its own.</p>
    <p class="muted">Level 3 lets it run safe, read-only steps (search code, read findings, re-score explanations) and still asks you before anything else. It applies until ICE restarts.</p>
    <div class="toolbar"><button class="btn primary" data-autonomy="3" data-then='${esc(JSON.stringify(body))}'>Set autonomy to 3 and start</button><button class="btn" onclick="closeDrawer()">Not now</button></div>`;
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-autonomy]");
  if (!b) return;
  if (+b.dataset.autonomy >= 6 && !confirm(`Autonomy ${b.dataset.autonomy} lets ICE run most steps without asking, including ones that call outside services. Set it until ICE restarts?`)) return;
  try {
    await ice("/autonomy", { method: "POST", body: { level: +b.dataset.autonomy } });
    await pollActivity();
    toast(`Autonomy set to ${b.dataset.autonomy} (until ICE restarts)`);
    if (b.dataset.then) startIceRun(JSON.parse(b.dataset.then));
    else if (currentRoute().name === "activity") render();
  } catch (err) { toast(err.message, true); }
});

/** Open the live log and follow it until the run is finished. */
function watchRun() {
  RUN.watching = true;
  openDrawer("ICE at work", "", `<div id="run-live">${runLogHtml()}</div>`);
  clearInterval(RUN.timer);
  const tick = async () => {
    if (!$("#drawer").classList.contains("open") || !$("#run-live")) { RUN.watching = false; clearInterval(RUN.timer); RUN.timer = setInterval(pollActivity, 4000); setTimeout(() => clearInterval(RUN.timer), 120000); return; }
    await pollActivity();
    $("#run-live").innerHTML = runLogHtml();
    const tr = ourTrace();
    if (tr?.done) clearInterval(RUN.timer);
  };
  RUN.timer = setInterval(tick, 1500);
  tick();
}
/** The trace of the run this page started (by run_id), or null while it waits its turn. */
function ourTrace() {
  const live = ACT.data?.live || {};
  if (!RUN.id) return live.trace || null;
  return live.runs?.[RUN.id] || (live.trace?.run_id === RUN.id ? live.trace : null);
}

function runLogHtml() {
  const live = ACT.data?.live || {};
  const own = ourTrace();
  const waiting = !own && !!RUN.id;
  const tr = own || live.trace;
  if (!tr) return `<div class="subtle">Waiting for ICE…</div>`;
  const ours = !!own;
  const steps = tr?.steps || [];
  const done = ours && tr.done;
  const elapsed = tr ? (done ? tr.seconds : Math.max(0, Math.round(Date.now() / 1000 - tr.started))) : 0;
  const head = waiting
    ? `<div class="run-head"><span class="spinner"></span><div><b>Your run is next.</b> ICE finishes the step already in progress first (it is shown below, so you can watch that one too).</div></div>`
    : `<div class="run-head">${done ? `<span class="shape working"></span>` : `<span class="spinner"></span>`}<div><b>${done ? "Finished" : "Working"}</b> · ${esc(RUN.kind === "discovery" && ours ? "looking for ideas in other fields" : done && tr.outcome?.mechanism ? `${mechText(tr.outcome.mechanism)} on “${tr.outcome.title || ""}”` : live.running ? `${mechNow(live.running.mechanism)} on “${live.running.title}”` : "choosing a step")} <span class="subtle num-tab">${fmtDur(elapsed)}</span></div></div>`;
  const out = tr?.outcome;
  const summary = done && out ? `<div class="run-outcome">
      ${out.status === "idle" ? `<p class="answer-line" style="font-size:17px">Nothing to do right now: every mechanism has already done what it can with the evidence there is.</p><p class="muted">Add a goal, or ask ICE to look for ideas on the Discovery page; new evidence gives it something to work with.</p>`
        : out.status === "off" ? `<p class="answer-line" style="font-size:17px">The autopilot is off (autonomy 0).</p>`
        : `<p class="answer-line" style="font-size:17px">${esc(outcomeLine(out, steps))}</p>
           <div class="toolbar">${out.case ? `<a class="btn primary" href="#/case?id=${encodeURIComponent(out.case)}" onclick="closeDrawer()">Open the case</a><a class="btn" href="#/case?id=${encodeURIComponent(out.case)}&tab=timeline" onclick="closeDrawer()">See it on the timeline</a>` : ""}
           ${out.cards ? `<a class="btn" href="#/discovery" onclick="closeDrawer()">See the new ideas</a>` : ""}<a class="btn" href="#/activity" onclick="closeDrawer()">All activity</a></div>`}
    </div>` : "";
  return `${head}
    <ol class="run-log${waiting ? " other" : ""}">${steps.map((s, i) => `<li class="k-${esc(s.kind)}${!done && i === steps.length - 1 ? " now" : ""}">
      <span class="ic" aria-hidden="true">${STEP_ICON[s.kind] || "●"}</span>
      <span class="tx">${STEP_WHO[s.kind] && s.kind !== "tool" ? `<span class="who">${STEP_WHO[s.kind]}</span> ` : ""}${esc(s.text)}</span>
      <span class="t num-tab">${fmt(s.t, 1)} s</span></li>`).join("")}
      ${!done && !waiting ? `<li class="k-step pending"><span class="ic"><span class="dotpulse"></span></span><span class="tx subtle">working…</span><span class="t"></span></li>` : ""}</ol>
    ${summary}
    <p class="explain" style="margin-top:14px">You can close this: the run continues in the background and the bar at the bottom of the page says when it is done.</p>`;
}

function outcomeLine(out, steps) {
  if (out.error) return `The step failed: ${out.error}`;
  if (out.mechanism === "discover") return out.cards ? `ICE found ${out.cards} ${out.cards === 1 ? "idea" : "ideas"} from other fields and saved ${out.cards === 1 ? "it" : "them"} with sources.` : "ICE looked in other fields but found nothing it could cite.";
  const res = [...steps].reverse().find((s) => s.kind === "result");
  const tools = steps.filter((s) => s.kind === "tool").length, llm = steps.filter((s) => s.kind === "llm").length;
  const what = res ? res.text.replace(/^Result:\s*/, "") : "Done";
  return `${what[0].toUpperCase() + what.slice(1)}. It used ${tools} RepoIntel ${tools === 1 ? "lookup" : "lookups"} and ${llm} model ${llm === 1 ? "call" : "calls"} in ${out.seconds >= 1 ? fmtDur(Math.round(out.seconds)) : "under a second"}.`;
}
