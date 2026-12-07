/* Home (FIX-UI-HOME): what is this repository, is the picture current, where to start, and what
   happened since the last visit. The detailed overview stays underneath, unchanged. */

const overviewDetail = routes.overview;
const LAST_VISIT_KEY = "ri.lastVisit";

function gradeWord(g) { return { A: "in good shape", B: "mostly healthy", C: "fair, with some problems", D: "in poor shape", E: "in poor shape", F: "in trouble" }[String(g || "").toUpperCase()[0]] || "indexed"; }

route("overview", async (view, params) => {
  const repo = currentRepo();
  const rid = encodeURIComponent(state.repoId);
  const last = +(store.get(LAST_VISIT_KEY, 0) || 0);
  view.innerHTML = `<div id="home-hero">${skeleton(5)}</div><h2 class="section-title">In detail</h2><div id="home-detail">${skeleton(6)}</div>`;
  const detailEl = $("#home-detail");
  const detailP = overviewDetail(detailEl, params).catch((e) => { detailEl.innerHTML = errorBox(e); });
  const [health, map, fresh, audit] = await Promise.all([
    cached(repoPath("/health-score")).catch(() => null),
    cached(`/api/v1/map/${rid}`).catch(() => null),
    api(repoPath("/freshness")).catch(() => null),
    api("/api/v1/self-audit/latest").catch(() => null),
  ]);
  const bySev = health?.by_severity || {};
  const crit = (bySev.critical || 0) + (bySev.blocker || 0);
  const parts = (map?.nodes || []).filter((n) => n.kind !== "group");
  const total = parts.reduce((s, n) => s + n.symbols, 0) || 1;
  const top = parts[0];
  const answer = `${repo?.name || "This repository"} is ${gradeWord(health?.grade)}${health ? ` (grade ${health.grade}, ${fmt(health.health_score, 0)}/100)` : ""}${crit ? `, with ${fmt(crit)} critical ${crit === 1 ? "finding" : "findings"} to look at first` : ", with no critical findings"}${top && parts.length > 1 ? `; most of the code is in ${top.name} (${Math.round((top.symbols / total) * 100)}%)` : ""}.`;
  const freshLine = !fresh ? "" : fresh.state === "current" ? `The index matches the latest commit${fresh.head ? ` (<span class="mono">${esc(fresh.head.slice(0, 7))}</span>)` : ""}.`
    : fresh.state === "behind" ? `<b>The index is ${fmt(fresh.commits_behind)} ${fresh.commits_behind === 1 ? "commit" : "commits"} behind</b> the code on disk: answers may miss recent changes. <a href="#/repositories">Re-index</a>`
    : fresh.state === "local_changes" ? `The index matches the latest commit, but ${fmt(fresh.uncommitted_files)} ${fresh.uncommitted_files === 1 ? "file has" : "files have"} uncommitted changes it has not seen.`
    : `Indexed ${esc(timeAgo(fresh.last_indexed_at))}${fresh.reason ? ` (${esc(fresh.reason)}, so freshness cannot be checked)` : ""}.`;
  const sa = (audit?.repos || []).find((r) => r.repo_id === state.repoId);
  const since = [];
  if (last) {
    const steps = (ACT.data?.recent || []).filter((r) => new Date(r.at).getTime() > last);
    if (steps.length) since.push(`ICE took <b>${steps.length}</b> ${steps.length === 1 ? "step" : "steps"} on its own <a href="#/activity">(see Activity)</a>`);
    if (sa && !sa.baseline_run && audit?.finished && new Date(audit.finished).getTime() > last) since.push(`the daily self-audit found <b>${fmt(sa.new_count)}</b> new and <b>${fmt(sa.resolved_count)}</b> resolved findings`);
  }
  $("#home-hero").innerHTML = `
    <section class="card hero">
      <div class="eyebrow">Repository</div>
      <h1 style="margin:2px 0 8px">${esc(repo?.name || "")}</h1>
      <p class="answer-line">${esc(answer)}</p>
      <p class="muted" style="margin:6px 0 0;font-size:13px">${freshLine}</p>
      ${since.length ? `<p class="muted" style="margin:6px 0 0;font-size:13px">Since your last visit (${esc(timeAgo(new Date(last).toISOString()))}): ${since.join("; ")}.</p>` : ""}
      <div class="toolbar" style="margin:16px 0 0">
        <a class="btn primary" href="#/map">See the map</a>
        <a class="btn" href="#/ask">Ask a question</a>
        <a class="btn" href="#/recommendations">What to fix first</a>
        <a class="btn" href="#/goals">Set goals with ICE</a>
      </div>
      <div id="home-run" class="home-run"></div>
    </section>
    ${parts.length ? `<h2 class="section-title">The main parts</h2>
    <div class="parts">${parts.slice(0, 8).map((n) => `<button class="part" data-path="${esc(n.id)}">
      <div class="nm">${esc(n.name)}${n.kind === "folder" ? "/" : ""}</div>
      <div class="mt">${Math.round((n.symbols / total) * 100)}% of the code · ${fmt(n.files)} ${n.files === 1 ? "file" : "files"}${n.critical ? ` · ${fmt(n.critical)} critical` : ""}</div></button>`).join("")}
    </div>
    <p class="explain" style="margin-top:8px">Open a part to see how it is built. New here? Start with the largest part, or ask “What does this project do?”.</p>` : ""}`;
  $("#home-hero").onclick = (e) => { const b = e.target.closest("[data-path]"); if (b) location.hash = `#/map?path=${encodeURIComponent(b.dataset.path)}`; };
  decorateTerms(view);
  store.set(LAST_VISIT_KEY, Date.now());
  repoCase().then((k) => {
    const el = $("#home-run");
    if (!el || !k) return;
    el.innerHTML = `<div class="home-run-text"><b>See ICE at work on ${esc(repo?.name || "this repository")}.</b> It picks the most useful next step on this repository's case and shows each step as it happens: what it chose and why, what it asked RepoIntel, and what changed.</div>${runButtonsHtml({ caseId: k.case_id })}`;
  }).catch(() => {});
  await detailP;
  // The detailed overview had its own big title; the hero shows the name now.
  detailEl.querySelector(".page-head")?.remove();
});

/** Shown instead of a page when no repository has been indexed yet. */
function firstRunHtml() {
  return `<section class="card hero" style="max-width:820px;margin:6vh auto 0;padding:34px 34px 30px">
    <div class="brand-name" style="font-size:30px">RepoIntel</div>
    <p class="answer-line" style="font-size:21px;margin-top:14px">Understand any codebase, then investigate it like a scientist.</p>
    <p class="muted" style="max-width:62ch">Add a repository (a folder on this computer or a Git URL). RepoIntel reads it, without running it, and draws a map of how it is built, finds risks, and answers questions with the exact lines. ICE then keeps goals and investigations about it across sessions.</p>
    <ul class="checklist" style="margin:16px 0 20px">
      <li><span class="mark">1</span>Add a repository</li><li><span class="mark">2</span>Watch it index (a few minutes for a large project)</li><li><span class="mark">3</span>Open the map, ask a question, or set a goal</li>
    </ul>
    <a class="btn primary" href="#/repositories">Add a repository</a>
  </section>`;
}
