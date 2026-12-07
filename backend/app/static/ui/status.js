/* System status (FIX-UI-STATUS): one poller, three honest states per service, every reading
   with its age. Replaces the old "ICE offline" pill, which could not tell busy from down and
   never refreshed on the ICE page. */

const SYS = { ri: null, ice: null, ready: null, at: 0, timer: null };
const STATE_WORD = { working: "Working", slow: "Slow", busy: "Busy", down: "Not reachable", error: "Error", unknown: "Checking" };

/** " while it is checking goals on “Hari_Core”", from the last activity poll; "" when unknown. */
function iceDoing(prefix) {
  const r = typeof ACT !== "undefined" ? ACT.data?.live?.running : null;
  return r ? `${prefix}${mechNow(r.mechanism)} on “${r.title}”` : "";
}
function iceState(s) {
  if (!s) return { state: "unknown", why: "Not checked yet." };
  const ms = s.latency_ms != null ? `${(s.latency_ms / 1000).toFixed(s.latency_ms < 1000 ? 2 : 1)} s` : "";
  switch (s.state) {
    case "working": return { state: "working", why: `Answering quickly (${ms}).` };
    case "slow": return { state: "slow", why: `Answered in ${ms}, slower than usual${iceDoing(" while it is ")}. Pages that use ICE take a moment longer.` };
    case "busy": return { state: "busy", why: `ICE is running but has not answered for ${ms}${iceDoing(": it is ") || " (usually loading a model or reading a lot of text)"}. Anything you save waits and is sent when it is free; nothing is lost.` };
    case "down": return { state: "down", why: "ICE is not running. Double-click Start-IntelIce.bat in the workspace folder to start it. Anything you save meanwhile waits and is sent when it is back." };
    case "error": return { state: "error", why: `Answered with an error (${esc(s.failure || "")}).` };
    default: return s.connected ? { state: "working", why: "Connected." } : { state: "down", why: "Not reachable." };
  }
}

async function checkSystems() {
  const t0 = performance.now();
  const [ri, ice] = await Promise.all([
    api("/api/v1/health").then((h) => ({ ...h, latency_ms: Math.round(performance.now() - t0) })).catch((e) => ({ status: "unreachable", error: e.message })),
    api("/api/v1/ice/status").catch(() => null),
  ]);
  SYS.ri = ri; SYS.ice = ice;
  SYS.ready = ice && ["working", "slow"].includes(ice.state) ? await api("/api/v1/ice/x/health/ready").catch(() => null) : null;
  SYS.at = Date.now();
  paintSystems();
  document.dispatchEvent(new CustomEvent("sys:update"));
}

function sysRows() {
  const ri = SYS.ri, ice = iceState(SYS.ice), rd = SYS.ready;
  const riOk = ri && ri.status === "healthy";
  const rows = [
    { name: "RepoIntel", what: "code index, search, findings, this page",
      state: !ri ? "unknown" : riOk ? "working" : ri.status === "unreachable" ? "down" : "slow",
      why: !ri ? "Checking…" : riOk ? `Answered in ${(ri.latency_ms / 1000).toFixed(2)} s · ${fmt(ri.repositories)} repositories indexed.` : esc(ri.error || ri.status) },
    { name: "ICE", what: "investigations, goals, autopilot", state: ice.state, why: ice.why },
  ];
  if (rd) {
    rows.push({ name: "ICE database", what: "Postgres + pgvector (Docker container ice-pgvector)",
      state: rd.db === "ok" ? "working" : "down", why: rd.db === "ok" ? "Connected." : "Not connected, so cases cannot be read or saved. Start Docker Desktop, then the ice-pgvector container." });
    rows.push({ name: "Language models", what: "providers ICE can call",
      state: rd.llm === "ok" ? "working" : "slow", why: rd.llm === "ok" ? "At least one AI provider is set up." : "No AI provider answered. ICE keeps working with rules and marks anything it could not do." });
  }
  return rows;
}

function paintSystems() {
  const rows = sysRows();
  const worst = ["down", "error", "busy", "slow", "unknown", "working"].find((s) => rows.some((r) => r.state === s)) || "unknown";
  const bad = rows.find((r) => r.state === worst);
  const label = worst === "working" ? "All systems working" : worst === "unknown" ? "Checking systems…" : `${bad.name}: ${STATE_WORD[worst].toLowerCase()}`;
  $("#sys-shape").className = `shape ${worst}`;
  $("#sys-label").textContent = label;
  $("#sys-btn").title = `${label}. Click for details.`;
  if (!$("#sys-panel").hidden) $("#sys-panel").innerHTML = sysPanelHtml(rows);
}

function sysPanelHtml(rows) {
  return rows.map((r) => `<div class="sys-row"><span class="shape ${r.state}" style="margin-top:5px" aria-hidden="true"></span>
      <div><div class="what">${esc(r.name)} <span class="subtle" style="font-weight:400">· ${esc(STATE_WORD[r.state])}</span></div><div class="why">${r.why}</div></div>
      <span class="age">${SYS.at ? `${Math.max(0, Math.round((Date.now() - SYS.at) / 1000))} s ago` : ""}</span></div>`).join("")
    + `<div class="sys-row" style="grid-template-columns:1fr auto"><span class="subtle" style="font-size:12.5px">Checked every 10 s while this tab is open.</span><a href="#/connections">Details</a></div>`;
}

$("#sys-btn").onclick = (e) => {
  e.stopPropagation();
  const p = $("#sys-panel");
  p.hidden = !p.hidden;
  $("#sys-btn").setAttribute("aria-expanded", String(!p.hidden));
  if (!p.hidden) p.innerHTML = sysPanelHtml(sysRows());
};
document.addEventListener("click", (e) => {
  if (!e.target.closest("#sys-panel") && !e.target.closest("#sys-btn")) { $("#sys-panel").hidden = true; $("#sys-btn").setAttribute("aria-expanded", "false"); }
});
function startSystemPolling() {
  clearInterval(SYS.timer);
  checkSystems();
  SYS.timer = setInterval(() => { if (!document.hidden) checkSystems(); }, 10000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - SYS.at > 8000) checkSystems(); });
document.addEventListener("DOMContentLoaded", startSystemPolling);

// ------------------------------------------------------------------ Connections page
route("connections", async (view) => {
  const draw = async () => {
    if (!view.isConnected || currentRoute().name !== "connections") { document.removeEventListener("sys:update", draw); return; }
    const s = SYS.ice || {};
    const ob = await api("/api/v1/ice/outbox").catch(() => null);
    const pending = ob?.pending ?? s.outbox_pending ?? 0;
    view.innerHTML = `
      <div class="page-head"><div><h1>Connections</h1>
        <div class="desc">The services behind this workbench, how each one is doing right now, and what to do when one is not.</div></div>
        <div class="actions"><button class="btn" id="cx-recheck">Check now</button></div></div>
      <section class="card"><div class="card-body flush">${sysPanelHtml(sysRows()).replace(/<div class="sys-row" style="grid-template-columns:1fr auto">.*$/s, "")}</div></section>
      <div class="grid cols-3" style="margin-top:16px">
        ${stat(term("outbox", "Outbox"), fmt(pending), pending ? "notes waiting to be sent to ICE" : "nothing waiting: every note reached ICE")}
        ${stat(term("circuit breaker", "Circuit breaker"), s.breaker_open ? "Paused" : "Passing calls", s.breaker_open ? "a call just failed; RepoIntel waits a few seconds before trying ICE again" : "calls go straight to ICE")}
        ${stat("Measured response", s.latency_ms != null ? `${fmt(s.latency_ms)}<small>ms</small>` : "—", `ICE health check · slow above ${fmt(s.slow_threshold_ms || 1500)} ms`)}
      </div>
      <div class="toolbar" style="margin-top:14px">
        <button class="btn" id="cx-flush"${pending ? "" : " disabled"}>Send waiting notes now</button>
        <span class="subtle" style="font-size:12.5px">ICE at <span class="mono">${esc(s.base_url || "")}</span> · <a href="${esc((s.base_url || "http://127.0.0.1:8001") + "/docs")}" target="_blank" rel="noopener">ICE API reference</a> · <a href="/docs" target="_blank" rel="noopener">RepoIntel API reference</a></span>
      </div>
      <h2 class="section-title">When something is not working</h2>
      <section class="card"><div class="card-body">
        <ul class="checklist" style="gap:10px">
          <li class="done"><span class="mark">1</span><span><b>Start everything:</b> double-click <span class="mono">Start-IntelIce.bat</span> in the workspace folder. Services already running are left alone.</span></li>
          <li class="done"><span class="mark">2</span><span><b>ICE says busy or slow:</b> it is running but the computer is under load (often the autopilot embedding text). Wait a minute, or pause the autopilot on the <a href="#/activity">Activity</a> page.</span></li>
          <li class="done"><span class="mark">3</span><span><b>ICE database not connected:</b> start Docker Desktop, then the <span class="mono">ice-pgvector</span> container.</span></li>
          <li class="done"><span class="mark">4</span><span><b>Stop everything:</b> <span class="mono">Stop-IntelIce.bat</span>. Your data is kept.</span></li>
        </ul></div></section>`;
    $("#cx-recheck").onclick = () => checkSystems();
    $("#cx-flush").onclick = async (e) => {
      e.target.disabled = true;
      try {
        const r = await api("/api/v1/ice/outbox/flush", { method: "POST" });
        toast(r.connected ? `Sent ${r.sent} · dropped ${r.dropped} · ${r.remaining} still waiting` : "ICE is still not reachable; the notes stay queued", !r.connected);
      } catch (err) { toast(err.message, true); }
      checkSystems();
    };
  };
  document.addEventListener("sys:update", draw);
  if (!SYS.at) await checkSystems(); else await draw();
});
