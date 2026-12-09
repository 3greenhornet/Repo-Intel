/* ui/controls.js — Live Controls, Beta-Tester Notes, and Zero-Terminal User Manual. */

const AUTONOMY_LABELS = [
  "0 — Passive: ICE only answers when asked",
  "1 — Cautious: investigates & proposes actions for approval",
  "2 — Proactive: runs low-risk checks automatically",
  "3 — Autonomous: full background investigation within budget",
];

route("controls", async (view) => {
  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1>Controls & Guide</h1>
        <div class="desc">Turn ICE &amp; RepoIntel features on or off live, tune thresholds with sliders, record beta-tester notes or vague ideas into your project case, and read the zero-terminal manual.</div>
      </div>
      <div class="row" style="gap:8px;align-items:center">
        <button class="btn btn-sm" id="ctl-refresh">Refresh</button>
      </div>
    </div>

    <div id="ctl-status" class="card" style="margin-bottom:14px">
      <div class="card-body">Loading live controls…</div>
    </div>

    <div class="split" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px;align-items:start">
      <section class="card">
        <div class="card-head"><strong>1. Quick Actions &amp; RepoIntel Feed</strong></div>
        <div class="card-body" id="ctl-actions"></div>
      </section>

      <section class="card">
        <div class="card-head"><strong>2. Beta-Tester Note / Vague Idea &rarr; ICE Case</strong></div>
        <div class="card-body" id="ctl-note-box"></div>
      </section>
    </div>

    <section class="card" style="margin-top:14px">
      <div class="card-head">
        <strong>3. Autonomy Dial &amp; Phase 1&ndash;6 Atlas Mechanisms</strong>
        <span class="muted" style="font-size:12px">Applies immediately &amp; saves across restarts</span>
      </div>
      <div class="card-body" id="ctl-phases">Loading…</div>
    </section>

    <section class="card" style="margin-top:14px">
      <div class="card-head">
        <strong>4. Experimental Switches (<code>ICE_EXPERIMENTAL</code>)</strong>
        <button class="btn btn-sm" id="ctl-exp-all">Enable Safe Defaults</button>
      </div>
      <div class="card-body" id="ctl-exp">Loading…</div>
    </section>

    <section class="card" style="margin-top:14px">
      <div class="card-head">
        <strong>5. Threshold &amp; Budget Sliders (<code>adaptive_params</code>)</strong>
        <button class="btn btn-sm btn-primary" id="ctl-save-params">Apply Sliders</button>
      </div>
      <div class="card-body" id="ctl-params">Loading…</div>
    </section>

    <section class="card" style="margin-top:14px">
      <div class="card-head"><strong>6. Zero-Terminal User Manual &amp; Troubleshooting (When Working Alone)</strong></div>
      <div class="card-body" id="ctl-manual"></div>
    </section>
  `;

  async function loadAll() {
    const [iceCtl, rpCtl, casesData] = await Promise.all([
      api("/api/v1/ice/x/controls").catch((e) => ({ _error: e.message || "ICE offline" })),
      api("/api/v1/controls/repointel").catch(() => ({ REPOINTEL_EVENT_LEDGER: false })),
      api("/api/v1/ice/x/cases").catch(() => ({ cases: [] })),
    ]);

    const cases = Array.isArray(casesData) ? casesData : (casesData?.cases || []);
    const defaultCase = cases.find((c) => /dhriti/i.test(c.title || c.name || "")) || cases[0];
    const defaultCaseId = defaultCase?.case_id || defaultCase?.id || "case_842deb1aa91d";

    if (iceCtl._error) {
      $("#ctl-status").innerHTML = `<div class="card-body"><strong>ICE Controls offline:</strong> ${esc(iceCtl._error)}. RepoIntel controls and the manual below still work. Start ICE or click <a href="#/connections">Connections</a>.</div>`;
    } else {
      const enabledExp = (iceCtl.experimental || []).filter((x) => x.enabled).length;
      const enabledPhase = (iceCtl.phase_toggles || []).filter((x) => x.enabled).length;
      $("#ctl-status").innerHTML = `<div class="card-body row" style="gap:16px;flex-wrap:wrap;align-items:center">
        <span><strong>ICE Live Controls Connected</strong></span>
        <span class="badge">${enabledPhase}/${(iceCtl.phase_toggles || []).length} Phase Toggles ON</span>
        <span class="badge">${enabledExp}/${(iceCtl.experimental || []).length} Experimental ON</span>
        <span class="badge">Autonomy Level: ${esc(String(iceCtl.autonomy_level ?? 0))}</span>
        <span class="muted" style="font-size:12px">Saved to: <code>${esc(iceCtl.file_path || "runtime_controls.json")}</code></span>
      </div>`;
    }

    // 1. Quick Actions & RepoIntel Toggle
    $("#ctl-actions").innerHTML = `
      <label class="row" style="gap:8px;align-items:center;margin-bottom:12px;cursor:pointer">
        <input type="checkbox" id="ctl-rp-ledger" ${rpCtl.REPOINTEL_EVENT_LEDGER ? "checked" : ""}>
        <span><strong>RepoIntel Event Ledger</strong> (<code>REPOINTEL_EVENT_LEDGER</code>) &mdash; records file/graph changes so ICE sees what changed</span>
      </label>
      <div class="row" style="gap:8px;flex-wrap:wrap">
        <button class="btn btn-sm btn-primary" id="act-step" ${iceCtl._error ? "disabled" : ""}>Run 1 Autopilot Step</button>
        <button class="btn btn-sm" id="act-observer" ${iceCtl._error ? "disabled" : ""}>Run Atlas Observer (Selected Case)</button>
        <button class="btn btn-sm" id="act-flush">Flush ICE Outbox</button>
        <a class="btn btn-sm" href="#/lab">Open Code Lab (Aider)</a>
        <a class="btn btn-sm" href="#/repositories">Index / Refresh Repo</a>
      </div>
      <pre id="ctl-action-out" class="muted" style="margin-top:10px;font-size:12px;white-space:pre-wrap;max-height:140px;overflow:auto"></pre>
    `;

    $("#ctl-rp-ledger").onchange = async (e) => {
      try {
        await api("/api/v1/controls/repointel", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ REPOINTEL_EVENT_LEDGER: e.target.checked }),
        });
        toast(`RepoIntel Event Ledger ${e.target.checked ? "enabled" : "disabled"}`);
      } catch (err) {
        toast(err.message, true);
      }
    };

    const showActionOut = (obj) => {
      $("#ctl-action-out").textContent = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
    };

    $("#act-step").onclick = async () => {
      showActionOut("Running 1 autopilot step…");
      try {
        const res = await api("/api/v1/ice/x/autopilot/step", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
        showActionOut(res);
        toast("Autopilot step finished");
      } catch (err) { showActionOut(err.message); toast(err.message, true); }
    };

    $("#act-observer").onclick = async () => {
      const cid = $("#ctl-note-case")?.value || defaultCaseId;
      showActionOut(`Running Atlas Observer for ${cid}…`);
      try {
        const res = await api(`/api/v1/ice/x/cases/${encodeURIComponent(cid)}/observer/run`, { method: "POST" });
        showActionOut(res);
        toast("Atlas Observer finished");
      } catch (err) { showActionOut(err.message); toast(err.message, true); }
    };

    $("#act-flush").onclick = async () => {
      showActionOut("Flushing ICE outbox…");
      try {
        const res = await api("/api/v1/ice/outbox/flush", { method: "POST" });
        showActionOut(res);
        toast("Outbox flush complete");
      } catch (err) { showActionOut(err.message); toast(err.message, true); }
    };

    // 2. Beta-Tester Note / Vague Idea Box
    const caseOptions = cases.length
      ? cases.map((c) => {
          const cid = c.case_id || c.id;
          const label = c.title || c.name || cid;
          return `<option value="${esc(cid)}" ${cid === defaultCaseId ? "selected" : ""}>${esc(label)} (${esc(cid)})</option>`;
        }).join("")
      : `<option value="${esc(defaultCaseId)}">${esc(defaultCaseId)}</option>`;

    $("#ctl-note-box").innerHTML = `
      <div style="display:flex;flex-direction:column;gap:8px">
        <label style="font-size:12px">Target ICE Case
          <select id="ctl-note-case" style="width:100%;margin-top:4px">${caseOptions}</select>
        </label>
        <div class="row" style="gap:8px">
          <label style="font-size:12px;flex:1">Save As
            <select id="ctl-note-kind" style="width:100%;margin-top:4px">
              <option value="goal">Project Goal / Vague Idea (ICE turns this into goals &amp; questions)</option>
              <option value="observation">Beta-Tester Observation / Note</option>
              <option value="help_request">Help Request (for next agent/session)</option>
              <option value="decision">Architectural Decision</option>
              <option value="dead_end">Dead End (avoid repeating)</option>
            </select>
          </label>
          <label style="font-size:12px;width:110px">Priority (1-5)
            <input id="ctl-note-pri" type="number" min="1" max="5" value="3" style="width:100%;margin-top:4px">
          </label>
        </div>
        <input id="ctl-note-title" type="text" placeholder="Optional short title (e.g. Dhriti audio latency bug)" />
        <textarea id="ctl-note-text" rows="3" placeholder="Write a plain-English idea, problem you noticed, or feature request…"></textarea>
        <div class="row" style="gap:8px;align-items:center">
          <button class="btn btn-sm btn-primary" id="ctl-note-send" ${iceCtl._error ? "disabled" : ""}>Save to ICE</button>
          <span id="ctl-note-msg" class="muted" style="font-size:12px"></span>
        </div>
      </div>
    `;

    $("#ctl-note-send").onclick = async () => {
      const text = $("#ctl-note-text").value.trim();
      if (!text) { toast("Please write a note or idea first.", true); return; }
      try {
        const res = await api("/api/v1/ice/x/controls/note", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            case_id: $("#ctl-note-case").value,
            kind: $("#ctl-note-kind").value,
            title: $("#ctl-note-title").value.trim() || null,
            priority: Number($("#ctl-note-pri").value || 3),
            text,
          }),
        });
        $("#ctl-note-text").value = "";
        $("#ctl-note-title").value = "";
        $("#ctl-note-msg").textContent = `Saved (${res.saved_as})!`;
        toast("Saved to ICE!");
      } catch (err) {
        toast(err.message, true);
      }
    };

    if (iceCtl._error) {
      $("#ctl-phases").innerHTML = `<div class="muted">Unavailable while ICE is offline.</div>`;
      $("#ctl-exp").innerHTML = `<div class="muted">Unavailable while ICE is offline.</div>`;
      $("#ctl-params").innerHTML = `<div class="muted">Unavailable while ICE is offline.</div>`;
    } else {
      // 3. Autonomy + Phases
      const autoVal = Number(iceCtl.autonomy_level ?? 0);
      const phases = iceCtl.phase_toggles || [];
      $("#ctl-phases").innerHTML = `
        <div style="margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--border)">
          <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px">
            <strong>Autonomy Dial: <span id="ctl-auto-label">${esc(AUTONOMY_LABELS[autoVal] || String(autoVal))}</span></strong>
          </div>
          <input type="range" id="ctl-autonomy" min="0" max="3" step="1" value="${autoVal}" style="width:100%">
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:10px">
          ${phases.map((p) => `
            <label style="display:flex;gap:8px;align-items:flex-start;padding:8px;border:1px solid var(--border);border-radius:6px;cursor:pointer">
              <input type="checkbox" class="ctl-phase-chk" data-env="${esc(p.env)}" ${p.enabled ? "checked" : ""}>
              <div>
                <div><strong>${esc(p.label)}</strong> <span class="badge" style="font-size:11px">${esc(p.cost_hint)}</span></div>
                <div class="muted" style="font-size:12px">${esc(p.description)}</div>
                <div class="muted" style="font-size:11px"><code>${esc(p.env)}</code></div>
              </div>
            </label>
          `).join("")}
        </div>
      `;

      $("#ctl-autonomy").onchange = async (e) => {
        const lvl = Number(e.target.value);
        $("#ctl-auto-label").textContent = AUTONOMY_LABELS[lvl] || String(lvl);
        try {
          await api("/api/v1/ice/x/controls", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ autonomy_level: lvl }),
          });
          toast(`Autonomy set to ${lvl}`);
        } catch (err) { toast(err.message, true); }
      };

      view.querySelectorAll(".ctl-phase-chk").forEach((chk) => {
        chk.onchange = async () => {
          const env = chk.dataset.env;
          try {
            await api("/api/v1/ice/x/controls", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ phase_toggles: { [env]: chk.checked } }),
            });
            toast(`${env} = ${chk.checked ? "ON" : "OFF"}`);
          } catch (err) { toast(err.message, true); }
        };
      });

      // 4. Experimental flags
      const exps = iceCtl.experimental || [];
      $("#ctl-exp").innerHTML = `
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:10px">
          ${exps.map((f) => `
            <label style="display:flex;gap:8px;align-items:flex-start;padding:8px;border:1px solid var(--border);border-radius:6px;cursor:pointer">
              <input type="checkbox" class="ctl-exp-chk" data-name="${esc(f.name)}" ${f.enabled ? "checked" : ""}>
              <div>
                <div><code>${esc(f.name)}</code></div>
                <div class="muted" style="font-size:12px">${esc(f.description)}</div>
              </div>
            </label>
          `).join("")}
        </div>
      `;

      view.querySelectorAll(".ctl-exp-chk").forEach((chk) => {
        chk.onchange = async () => {
          const name = chk.dataset.name;
          try {
            await api("/api/v1/ice/x/controls", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ experimental: { [name]: chk.checked } }),
            });
            toast(`${name} = ${chk.checked ? "ON" : "OFF"}`);
          } catch (err) { toast(err.message, true); }
        };
      });

      $("#ctl-exp-all").onclick = async () => {
        const safe = {
          "autopilot.consume_feed": true,
          "consult.ranked_findings": true,
          "autopilot.problemogenesis": true,
          "autopilot.adjudicate": true,
          "autopilot.verify_integrity": true,
          "autopilot.consolidate": true,
          "drives.interest_boost": true,
        };
        try {
          await api("/api/v1/ice/x/controls", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ experimental: safe }),
          });
          toast("Enabled safe experimental defaults");
          loadAll();
        } catch (err) { toast(err.message, true); }
      };

      // 5. Adaptive Params sliders
      const params = iceCtl.params || [];
      $("#ctl-params").innerHTML = `
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px">
          ${params.map((p) => {
            const step = (p.hi - p.lo) <= 2 ? 0.05 : 1;
            return `
              <div style="padding:8px;border:1px solid var(--border);border-radius:6px">
                <div class="row" style="justify-content:space-between">
                  <strong><code>${esc(p.key)}</code></strong>
                  <span class="muted" style="font-size:12px">default ${esc(String(p.default))} [${esc(String(p.lo))}..${esc(String(p.hi))}]</span>
                </div>
                <div class="row" style="gap:8px;align-items:center;margin-top:6px">
                  <input type="range" class="ctl-param-range" data-key="${esc(p.key)}" min="${p.lo}" max="${p.hi}" step="${step}" value="${p.value}" style="flex:1">
                  <input type="number" class="ctl-param-num" data-key="${esc(p.key)}" min="${p.lo}" max="${p.hi}" step="${step}" value="${p.value}" style="width:76px">
                </div>
              </div>
            `;
          }).join("")}
        </div>
      `;

      view.querySelectorAll(".ctl-param-range").forEach((r) => {
        r.oninput = () => {
          const n = view.querySelector(`.ctl-param-num[data-key="${CSS.escape(r.dataset.key)}"]`);
          if (n) n.value = r.value;
        };
      });
      view.querySelectorAll(".ctl-param-num").forEach((n) => {
        n.oninput = () => {
          const r = view.querySelector(`.ctl-param-range[data-key="${CSS.escape(n.dataset.key)}"]`);
          if (r) r.value = n.value;
        };
      });

      $("#ctl-save-params").onclick = async () => {
        const out = {};
        view.querySelectorAll(".ctl-param-num").forEach((n) => {
          out[n.dataset.key] = Number(n.value);
        });
        try {
          await api("/api/v1/ice/x/controls", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ params: out }),
          });
          toast("Saved adaptive parameters");
        } catch (err) { toast(err.message, true); }
      };
    }

    // 6. Zero-Terminal User Manual
    $("#ctl-manual").innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;line-height:1.5">
        <div>
          <h3 style="margin-top:0">Working on <code>dhriti-repo</code> with Zero AI Credits</h3>
          <ol style="padding-left:18px">
            <li><strong>Start everything with 1 click:</strong> Double-click <code>Launch-Workbench.bat</code> in <code>C:\\claude.env\\intel-ice-workspace</code>. Wait until <code>http://localhost:8000</code> opens.</li>
            <li><strong>Open <code>dhriti-repo</code> in VS Code</strong> so you can view files or review git diffs visually.</li>
            <li><strong>Capture ideas / bugs here first:</strong> Use <em>Box 2 (Beta-Tester Note / Vague Idea)</em> above to write what you want in plain English as a <strong>Project Goal</strong> for <code>RepoIntel: dhriti-repo</code>.</li>
            <li><strong>Clarify &amp; investigate:</strong> Go to <a href="#/cases">Cases</a> &rarr; open <code>dhriti-repo</code> to see hypotheses, contradictions, and questions ICE raised, OR use <a href="#/ask">Ask</a> to query exact code with citations.</li>
            <li><strong>Implement with Aider + LiteLLM:</strong> Open <a href="#/lab">Lab</a>, pick your repository, choose <strong>Aider</strong> as the engine, describe the change, and run it. RepoIntel &amp; ICE will re-check the result.</li>
          </ol>
        </div>
        <div>
          <h3 style="margin-top:0">What Each Toggle Group Does</h3>
          <ul style="padding-left:18px">
            <li><strong>Atlas &amp; Reasoning (Free):</strong> Deterministic checks that find disconnected features, temporal contradictions, and goal-ranked code findings without burning LLM tokens.</li>
            <li><strong>Safety &amp; Self-Tuning (Free):</strong> Keeps drives balanced (homeostasis) and adapts thresholds to how young or mature the case is.</li>
            <li><strong>Proactive LLM (<code>ICE_GENERATIVE_OBSERVER</code>, <code>autopilot.generative_observer</code>):</strong> Uses your configured LiteLLM/free-tier keys to ask open-ended curious questions. Turn OFF if you hit rate limits.</li>
            <li><strong>Autonomy 0 vs 1 vs 2:</strong> Leave at <code>1</code> while beta testing so ICE investigates and prepares proposals but waits for your approval before big actions.</li>
          </ul>
          <h3>Quick Troubleshooting</h3>
          <ul style="padding-left:18px">
            <li><strong>"ICE is not reachable":</strong> Wait 15 seconds after launching <code>Launch-Workbench.bat</code> (PostgreSQL + local embedder warm-up), then click <em>Refresh</em> or check <a href="#/connections">Connections</a>.</li>
            <li><strong>Outbox has pending notes:</strong> Click <em>Flush ICE Outbox</em> in Box 1 once ICE is online.</li>
            <li><strong>Code changed in VS Code, RepoIntel looks stale:</strong> Go to <a href="#/repositories">Repositories</a> and click refresh/index, with <em>RepoIntel Event Ledger</em> checked above.</li>
          </ul>
        </div>
      </div>
    `;
  }

  $("#ctl-refresh").onclick = loadAll;
  await loadAll();
});
