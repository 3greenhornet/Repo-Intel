/* Plain-language layer (FIX-UI-GLOSSARY): every technical word on screen can explain itself.
   term(key, text) marks a word; hovering or focusing it shows the one-line explanation, and the
   Glossary page lists everything. decorateTerms() also marks known words in headings and labels
   of the older pages, so they gain explanations without being rewritten. */

const GLOSSARY = {
  "blast radius": { short: "Everything that could break if this piece of code changes: the code that calls it, and the code that calls those.", long: "Measured on the call graph. Direct callers are one step away; indirect callers are two or more steps away. A large blast radius means change it carefully and test widely.", where: "Map, Priorities" },
  "call graph": { short: "A map of which functions call which other functions.", long: "Built when the repository is indexed, by reading the code (not by running it). Dynamic calls such as plugins or callbacks can be missed.", where: "Map" },
  "caller": { short: "Code that uses this function.", where: "Map" },
  "callee": { short: "Code that this function uses.", where: "Map" },
  "import": { short: "One file pulling in code from another file.", long: "Drawn as a dashed line on the Map; calls are solid lines.", where: "Map" },
  "dependency cycle": { short: "Parts that depend on each other in a loop (A uses B, B uses A).", long: "Not always wrong, but loops make code harder to change and to understand in isolation. Shown in amber on the Map.", where: "Map" },
  "most-called": { short: "The functions the rest of the code relies on most (many callers).", long: "Changing one of these touches a lot of the codebase. Often called hub symbols.", where: "Map, Home" },
  "finding": { short: "Something an analyzer flagged in the code: a possible bug, risk, smell or gap.", long: "Comes from tools such as ruff, Bandit rules, vulture, radon, gitleaks and pip-audit, plus RepoIntel's own analyses. A finding is a lead, not a verdict: you can dismiss or accept it.", where: "Findings, Priorities, Map" },
  "severity": { short: "How serious a finding is: Blocker, Critical, Major, Minor or Info.", where: "Findings" },
  "hotspot": { short: "A file that a trained model predicts is likely to hold defects or debt.", long: "Predicted from code metrics and history; it is a statistical guess, not a found bug.", where: "Risk" },
  "technical debt": { short: "Shortcuts in code that make future changes slower or riskier.", where: "Findings, Risk" },
  "test gap": { short: "Code with no tests that exercise it.", where: "Findings, Health & gaps" },
  "index": { short: "RepoIntel's stored understanding of a repository: files, functions, calls, findings and searchable text.", long: "Built once when you add a repository and updated when its files change. Answers are only as current as the index.", where: "Repositories, header" },
  "case": { short: "One investigation in ICE: a question or goal, with everything learned about it.", long: "A case keeps evidence, claims, hypotheses, contradictions, gaps, actions and decisions across sessions, so work continues where it stopped.", where: "Cases" },
  "evidence": { short: "Something observed: a log, a code search result, a web page, a note.", long: "Only evidence enters ICE's state; everything else is derived from it. Each item records its source.", where: "Case → Evidence" },
  "claim": { short: "One statement taken out of a piece of evidence.", where: "Case → Hypotheses" },
  "hypothesis": { short: "A possible explanation that ICE is testing.", long: "Hypotheses compete. ICE keeps versions instead of overwriting them, and its confidence is a score, not a probability.", where: "Case" },
  "leading hypothesis": { short: "The explanation with the highest current score in this case.", long: "Leading does not mean proven: look at the evidence for and against it.", where: "Cases, Case" },
  "contradiction": { short: "Two pieces of evidence or claims that cannot both be true.", where: "Case" },
  "gap": { short: "Something ICE still needs to know before it can decide.", long: "An information gap names the missing evidence and why it matters.", where: "Case" },
  "action": { short: "A step ICE proposes, such as a code search or a web search.", long: "Depending on the autonomy level, actions wait for your approval or run on their own.", where: "Case → Actions, Activity" },
  "decision ladder": { short: "ICE's verdict on a case: Act, Investigate further, or Abstain.", long: "Act when the evidence is strong enough, Investigate when important gaps remain, Abstain when acting would be a guess.", where: "Case" },
  "briefing": { short: "A short page of what ICE found, what it is unsure about, and what needs you.", where: "Case → Briefing" },
  "ach": { short: "Analysis of Competing Hypotheses: a grid of explanations against evidence.", long: "Each cell says whether a claim supports or contradicts a hypothesis. A solid mark is an explicit link in the evidence graph; a hollow mark is only a word-overlap guess, so read those with care.", where: "Case → Hypotheses" },
  "goal": { short: "Something the project should achieve, recorded in ICE and checked against the code.", where: "Goals" },
  "clarity": { short: "How well a goal is defined, from 1 (exploring) to 4 (defined, measurable).", where: "Goals" },
  "maturity": { short: "How far the code is towards a goal: from no candidate code, through connected and tested, to observed running.", long: "Assessed from RepoIntel's code graph and search. It is evidence-backed, but it is not a full proof that the goal is met.", where: "Goals" },
  "autopilot": { short: "ICE working on its own: it looks at open cases, picks the step most likely to help, runs it and learns from the result.", long: "Runs inside the ICE server every few minutes. What it may do on its own is limited by the autonomy level and a daily budget of LLM calls.", where: "Activity" },
  "autonomy level": { short: "How much ICE may do without asking (0 = nothing, 10 = everything).", long: "Low levels only propose; higher levels approve and run safe, read-only steps automatically.", where: "Activity, Connections" },
  "mechanism": { short: "One kind of step the autopilot can take, such as checking a goal against the code or testing a hypothesis.", where: "Activity" },
  "reward": { short: "The autopilot's own score for how much a step moved a case forward (0 to 1).", long: "Used to learn which mechanisms help. It measures progress signals such as new evidence or resolved gaps; it is not a measure of truth.", where: "Activity" },
  "discovery": { short: "Looking for a solution in other fields: the problem is restated without jargon and searched across disciplines.", long: "Results are mechanism cards that cite their sources. Marking a card reuse, adapt or reject teaches ICE which fields help.", where: "Discovery" },
  "mechanism card": { short: "A borrowed idea from another field: what it does, where it comes from, and how it could transfer.", where: "Discovery" },
  "outbox": { short: "Notes RepoIntel will send to ICE as soon as ICE is reachable again.", long: "Writes are queued, not lost, and never reported as done until ICE has them.", where: "Connections" },
  "circuit breaker": { short: "After a failed call, RepoIntel pauses calls to ICE for a few seconds, so pages stay fast.", where: "Connections" },
  "fallback": { short: "An answer made without ICE (or without an LLM) because it was not reachable. Shown with a label; never stored as real ICE state.", where: "anywhere" },
  "llm": { short: "A large language model: the AI that writes summaries and explanations.", long: "Text written by an LLM is labelled. It can be wrong; the cited code and evidence are the ground truth.", where: "Ask, Home" },
  "transitive": { short: "Indirect: reached through one or more steps in between.", where: "Map" },
  "symbol": { short: "A named piece of code: a function, method or class.", where: "Map" },
};
const TERM_KEYS = Object.keys(GLOSSARY).sort((a, b) => b.length - a.length);

function term(key, text) {
  const g = GLOSSARY[key];
  if (!g) return esc(text ?? key);
  return `<span class="term" tabindex="0" data-term="${esc(key)}" data-tip="${esc(g.short)}">${esc(text ?? key)}</span>`;
}

/** Mark known words in short labels of any page (headings, table heads, stat labels). */
function decorateTerms(root) {
  if (!root) return;
  root.querySelectorAll(".card-head h2, th, .stat .label, .legend span").forEach((el) => {
    if (el.querySelector(".term") || el.children.length > 2) return;
    for (const node of [...el.childNodes]) {
      if (node.nodeType !== 3) continue;
      const lower = node.textContent.toLowerCase();
      const key = TERM_KEYS.find((k) => {
        const i = lower.indexOf(k);
        return i >= 0 && !/[a-z]/.test(lower[i - 1] || "") && !/[a-z]/.test(lower[i + k.length] || "");
      });
      if (!key) continue;
      const i = lower.indexOf(key);
      const span = document.createElement("span");
      span.className = "term"; span.tabIndex = 0; span.dataset.term = key; span.dataset.tip = GLOSSARY[key].short;
      span.textContent = node.textContent.slice(i, i + key.length);
      const after = node.splitText(i);
      after.textContent = after.textContent.slice(key.length);
      el.insertBefore(span, after);
      return;
    }
  });
}

// Keyboard users get the same explanation as mouse users.
document.addEventListener("focusin", (e) => {
  const t = e.target.closest?.(".term");
  const tip = $("#tooltip");
  if (!t) { if (!tip.matches(":hover")) tip.hidden = true; return; }
  const r = t.getBoundingClientRect();
  tip.textContent = t.dataset.tip;
  tip.hidden = false;
  tip.style.left = Math.min(r.left, innerWidth - tip.offsetWidth - 8) + "px";
  tip.style.top = (r.bottom + 6) + "px";
});
document.addEventListener("click", (e) => {
  const t = e.target.closest(".term");
  if (t && !e.target.closest("a, button")) location.hash = `#/glossary?t=${encodeURIComponent(t.dataset.term)}`;
});

route("glossary", async (view, params) => {
  const focus = params.get("t") || "";
  const keys = Object.keys(GLOSSARY).sort();
  view.innerHTML = `
    <div class="page-head"><div><h1>Glossary</h1>
      <div class="desc">Every word the workbench uses that you might not know, in plain language. Words with a dotted underline anywhere in the app link here.</div></div></div>
    <div class="toolbar"><input type="search" id="gl-q" class="grow" placeholder="Find a word…" aria-label="Find a word" value="${esc(focus)}"></div>
    <section class="card"><div class="card-body"><dl class="glossary" id="gl-list"></dl></div></section>`;
  const draw = () => {
    const q = $("#gl-q").value.trim().toLowerCase();
    const hit = keys.filter((k) => !q || k.includes(q) || GLOSSARY[k].short.toLowerCase().includes(q));
    $("#gl-list").innerHTML = hit.map((k) => `<dt id="t-${esc(k.replace(/\s+/g, "-"))}">${esc(/^(ach|llm|mcp|sast|api|kb)$/.test(k) ? k.toUpperCase() : k[0].toUpperCase() + k.slice(1))}</dt>
      <dd>${esc(GLOSSARY[k].short)}${GLOSSARY[k].long ? `<div class="more">${esc(GLOSSARY[k].long)}</div>` : ""}
      <div class="explain">Seen on: ${esc(GLOSSARY[k].where || "")}</div></dd>`).join("") || empty("No match", "Try a shorter word.");
  };
  $("#gl-q").oninput = debounce(draw, 120);
  draw();
  if (focus) $(`#t-${CSS.escape(focus.replace(/\s+/g, "-"))}`)?.scrollIntoView({ block: "center" });
});
