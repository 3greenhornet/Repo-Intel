/* Guidance (FIX-UI-GUIDE): every page ends with "what next" links to the page that usually comes
   after it, a short tour walks a newcomer through the six pages that matter, and the "?" button
   explains the page you are on. The same text serves all three, so it stays consistent. */

const PAGE_HELP = {
  overview: { t: "Home", d: "The state of this repository in one sentence, whether the index is current, and its main parts. Start here after you add a repository.",
    next: [["See how it is built", "#/map"], ["Let ICE investigate it", "#/goals"]] },
  map: { t: "Map", d: "How the code is organised. Boxes are folders or files; lines show which code uses which. Point at a box to light up its connections, double-click to go inside, and open a function to see what breaks if it changes.",
    next: [["Find the problems in this code", "#/findings"], ["Ask what a part does", "#/ask"]] },
  ask: { t: "Ask", d: "Ask about the code in plain words. Answers quote the exact lines they rely on, and say so when the evidence is thin.",
    next: [["See it on the map", "#/map"], ["What to fix first", "#/recommendations"]] },
  health: { t: "Health & gaps", d: "A grade for the whole repository, and the features that look half-built (a create without a delete, a route nothing calls).",
    next: [["What to fix first", "#/recommendations"], ["Files most likely to break", "#/risk"]] },
  risk: { t: "Risk", d: "Files most likely to contain a defect, estimated from their findings, size and history. A guide for review, not a verdict.",
    next: [["Open the riskiest part on the map", "#/map"], ["What to fix first", "#/recommendations"]] },
  findings: { t: "Findings", d: "Problems found by reading the code (it is never run): security, bugs, dead code, complexity. Start with the critical ones.",
    next: [["Rank them by impact", "#/recommendations"], ["Ask ICE to investigate", "#/goals"]] },
  recommendations: { t: "Priorities", d: "Findings ranked by how serious they are times how much other code depends on the place they are in.",
    next: [["Let the Lab draft a fix", "#/lab"], ["See the code on the map", "#/map"]] },
  lab: { t: "Lab", d: "Drafts a fix for a finding in a sandbox copy, checks it, and only changes your files when you press Apply. Revert is always one click.",
    next: [["Back to priorities", "#/recommendations"]] },
  goals: { t: "Goals", d: "What this project should achieve. ICE keeps goals across sessions, checks them against the code, and can work on them for you.",
    next: [["Watch ICE work", "#/activity"], ["Ideas from other fields", "#/discovery"]] },
  cases: { t: "Cases", d: "Each case is one investigation ICE keeps: the question, the evidence, competing explanations and what is still unknown.",
    next: [["Goals", "#/goals"], ["What ICE is doing now", "#/activity"]] },
  case: { t: "A case", d: "Everything ICE knows about one investigation. The briefing says what is found, what is unsure and what needs you; the other tabs show the evidence behind it.",
    next: [["Ideas from other fields", "#/discovery"], ["All activity", "#/activity"]] },
  discovery: { t: "Discovery", d: "Ideas borrowed from other fields for this repository's problems, each citing its paper. Mark them reuse, adapt or reject, and ICE learns where to look.",
    next: [["Back to goals", "#/goals"], ["Watch ICE work", "#/activity"]] },
  activity: { t: "Activity", d: "What ICE does on its own, step by step, why it chose each step, and what came of it. You can pause it, run one step and watch, or change how much it may do alone.",
    next: [["Cases it worked on", "#/cases"], ["Connections", "#/connections"]] },
  repositories: { t: "Repositories", d: "Add a folder or a Git URL. RepoIntel reads it without running it; a large project takes a few minutes.",
    next: [["Home", "#/overview"], ["Map", "#/map"]] },
  connections: { t: "Connections", d: "Whether each service is working, slow, busy or down, and what to do about it.",
    next: [["Activity", "#/activity"]] },
  glossary: { t: "Glossary", d: "Every word the app uses that you might not know, in plain language.", next: [["Home", "#/overview"]] },
};
const TOUR = ["overview", "map", "findings", "ask", "goals", "activity"];

function nextStepsHtml(name) {
  const h = PAGE_HELP[name];
  if (!h?.next?.length) return "";
  return `<nav class="next-steps" aria-label="What next"><span class="kind">Next</span>${h.next.map(([l, href]) => `<a href="${href}">${esc(l)} <span aria-hidden="true">→</span></a>`).join("")}</nav>`;
}

function showGuide(name, tourIdx = -1) {
  $("#guide-card")?.remove();
  const h = PAGE_HELP[name];
  if (!h) return;
  const el = document.createElement("div");
  el.id = "guide-card"; el.className = "guide-card"; el.setAttribute("role", "dialog"); el.setAttribute("aria-label", `About ${h.t}`);
  const inTour = tourIdx >= 0;
  el.innerHTML = `<div class="kind">${inTour ? `Tour · ${tourIdx + 1} of ${TOUR.length}` : "About this page"}</div>
    <h3>${esc(h.t)}</h3><p>${esc(h.d)}</p>
    <div class="toolbar" style="margin:10px 0 0">${inTour ? `${tourIdx > 0 ? `<button class="btn sm" data-tour="${tourIdx - 1}">Back</button>` : ""}
      ${tourIdx < TOUR.length - 1 ? `<button class="btn sm primary" data-tour="${tourIdx + 1}">Next: ${esc(PAGE_HELP[TOUR[tourIdx + 1]].t)}</button>` : `<button class="btn sm primary" data-tour-end>Done</button>`}
      <span class="grow"></span><button class="btn sm ghost" data-tour-end>End tour</button>`
      : `<span class="grow"></span><button class="btn sm ghost" data-tour-start>Take the tour</button><button class="btn sm" data-guide-close>Close</button>`}</div>`;
  document.body.appendChild(el);
  $$(`#nav a`).forEach((a) => a.classList.toggle("tour-here", inTour && a.dataset.route === name));
}

document.addEventListener("click", (e) => {
  const t = e.target.closest("[data-tour]");
  if (t) { const i = +t.dataset.tour; location.hash = `#/${TOUR[i]}`; setTimeout(() => showGuide(TOUR[i], i), 50); return; }
  if (e.target.closest("[data-tour-start]")) { location.hash = "#/overview"; setTimeout(() => showGuide("overview", 0), 50); return; }
  if (e.target.closest("[data-tour-end], [data-guide-close]")) { $("#guide-card")?.remove(); $$("#nav a.tour-here").forEach((a) => a.classList.remove("tour-here")); store.set("ri.toured", 1); }
  if (e.target.closest("#help-btn")) showGuide(currentRoute().name);
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && $("#guide-card") && !$("#drawer").classList.contains("open")) $("#guide-card").remove(); });

/** Called after every page renders: adds the "Next" links, keeps the tour card in step. */
function afterRender(view, name) {
  view.insertAdjacentHTML("beforeend", nextStepsHtml(name));
  const card = $("#guide-card");
  if (card && !card.querySelector("[data-tour], [data-tour-end]")) card.remove();  // page help belongs to the old page
  if (!store.get("ri.toured", 0) && state.repoId && name === "overview" && !card) {
    setTimeout(() => {
      if ($("#guide-card") || currentRoute().name !== "overview") return;
      const el = document.createElement("div");
      el.id = "guide-card"; el.className = "guide-card";
      el.innerHTML = `<div class="kind">New here?</div><h3>A one-minute tour</h3><p>Six stops on your own repository: what it is, how it is built, what is wrong with it, how to ask about it, and how ICE investigates it for you.</p>
        <div class="toolbar" style="margin:10px 0 0"><button class="btn sm primary" data-tour="0">Start the tour</button><span class="grow"></span><button class="btn sm ghost" data-tour-end>No thanks</button></div>`;
      document.body.appendChild(el);
    }, 1200);
  }
}
