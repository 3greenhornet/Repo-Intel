/* Learn as you go (FIX-UI-LEARN): anything on screen can be explained at your level, and carried
   to Ask without copy-pasting.
   - "Explain this" on findings, Discovery ideas, cases and Ask answers; or select any text and
     press the "Explain" pill that appears.
   - Three levels: new to coding, some experience, expert. The choice is remembered.
   - Each explanation lists the basics you need first; each basic can be explained in turn, so a
     beginner can walk down to the foundations and back ("Back to …").
   - "Ask about this" opens Ask with the item attached as context. */

const LEARN_LEVELS = [["new", "New to coding"], ["some", "Some experience"], ["expert", "Expert"]];
const LEARN = { stack: [], seq: 0 };
const learnLevel = () => store.get("ri.level", "new");

/** item: { kind, title, text?, rule?, file_path?, line?, context? } */
function explainButton(item, label = "Explain this", cls = "btn") {
  return `<button class="${cls}" data-explain='${esc(JSON.stringify(item))}' title="Explains it at your level, starting from the basics you need">${esc(label)}</button>`;
}
function askAboutButton(item, label = "Ask about this", cls = "btn") {
  return `<button class="${cls}" data-ask-about='${esc(JSON.stringify(item))}' title="Opens Ask with this attached, so you only type your question">${esc(label)}</button>`;
}

function askAbout(item, question = "") {
  state.ask.about = { title: String(item.title || "").slice(0, 200), text: String(item.text || "").slice(0, 400),
    file_path: item.file_path || "", line: item.line || null };
  state.ask.prefill = question || null;
  state.ask.last = null;
  closeDrawer();
  if (currentRoute().name === "ask") render(); else location.hash = "#/ask";
}

/** Open (or replace) the explanation in the drawer. push: keep the previous one for "Back". */
async function openExplain(item, { push = false } = {}) {
  if (push && LEARN.stack.length) { /* keep stack */ } else if (!push) LEARN.stack = [];
  LEARN.stack.push(item);
  const seq = ++LEARN.seq;
  const lvl = learnLevel();
  openDrawer(item.kind === "term" ? `What is “${item.title}”?` : "Explained", esc(item.kind === "term" ? (item.context || "") : (item.title || "")), `<div id="learn-body">${learnHead(lvl)}${skeleton(5)}<p class="explain">Asking a language model to explain it for ${esc(LEARN_LEVELS.find((l) => l[0] === lvl)[1].toLowerCase())}… usually 5 to 20 seconds.</p></div>`);
  let res;
  try {
    res = await api("/api/v1/explain", { method: "POST", body: { ...item, level: lvl, repo_id: state.repoId } });
  } catch (e) { res = { source: "offline_fallback", error: e.message }; }
  if (seq !== LEARN.seq || !$("#learn-body")) return;
  $("#learn-body").innerHTML = learnHead(lvl) + learnHtml(item, res);
}

function learnHead(lvl) {
  const prev = LEARN.stack.length > 1 ? LEARN.stack[LEARN.stack.length - 2] : null;
  return `<div class="toolbar" style="margin:0 0 14px">
    ${prev ? `<button class="btn sm ghost" data-learn-back>← Back to “${esc(String(prev.title).slice(0, 40))}”</button>` : ""}
    <span class="grow"></span>
    <div class="seg" role="group" aria-label="Explain for">${LEARN_LEVELS.map(([k, l]) => `<button data-learn-level="${k}" aria-pressed="${k === lvl}">${l}</button>`).join("")}</div>
  </div>`;
}

function learnHtml(item, r) {
  if (r.error || r.source === "offline_fallback") {
    const words = TERM_KEYS.filter((k) => `${item.title} ${item.text || ""}`.toLowerCase().includes(k)).slice(0, 5);
    return `<div class="notice">${esc(r.error || "No explanation available right now.")}</div>
      ${words.length ? `<h3 style="margin-top:16px">Words from the Glossary</h3><dl class="kv">${words.map((k) => `<dt>${esc(k)}</dt><dd>${esc(GLOSSARY[k].short)}</dd>`).join("")}</dl>` : ""}
      <div class="toolbar">${askAboutButton(item, "Ask about this instead", "btn primary")}</div>`;
  }
  const basics = r.basics || [];
  return `<p class="answer-line" style="font-size:17px;margin-top:0">${esc(r.in_short)}</p>
    ${basics.length ? `<h3>First, the basics</h3><p class="explain" style="margin-top:0">Click one you do not know yet; it is explained the same way.</p>
      <ul class="learn-basics">${basics.map((b) => `<li><button class="linkish" data-explain-term="${esc(b.term)}" data-ctx="${esc(item.title || "")}"><b>${esc(b.term)}</b></button> — ${esc(b.meaning)}</li>`).join("")}</ul>` : ""}
    ${r.why_it_matters ? `<h3>Why it matters${item.file_path ? " here" : ""}</h3><p>${esc(r.why_it_matters)}</p>` : ""}
    ${r.when_it_is_fine ? `<p class="aside"><span class="lead">When it is fine to leave it:</span> ${esc(r.when_it_is_fine)}</p>` : ""}
    ${(r.what_to_do || []).length ? `<h3>What to do</h3><ol class="learn-steps">${r.what_to_do.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>` : ""}
    <h3>Ask about it in the code</h3>
    <div class="chips">${(r.try_asking || []).map((q) => `<button class="chip" data-ask-q="${esc(q)}">${esc(q)}</button>`).join("")}</div>
    <div class="toolbar">${askAboutButton(item, "Ask my own question about this", "btn primary")}</div>
    <p class="explain" style="margin-top:14px">Written by a language model from ${r.used_code ? "this item and the code around it" : "this item"}; it can be wrong. ${r.cached ? "Shown from earlier." : ""}</p>`;
}

document.addEventListener("click", (e) => {
  const ex = e.target.closest("[data-explain]");
  if (ex) { e.preventDefault(); try { openExplain(JSON.parse(ex.dataset.explain)); } catch { /* bad payload */ } return; }
  const t = e.target.closest("[data-explain-term]");
  if (t) { e.preventDefault(); openExplain({ kind: "term", title: t.dataset.explainTerm, context: `while reading about: ${t.dataset.ctx}` }, { push: true }); return; }
  const lv = e.target.closest("[data-learn-level]");
  if (lv) { store.set("ri.level", lv.dataset.learnLevel); const it = LEARN.stack.pop(); if (it) openExplain(it, { push: true }); return; }
  if (e.target.closest("[data-learn-back]")) { LEARN.stack.pop(); const it = LEARN.stack.pop(); if (it) openExplain(it, { push: true }); return; }
  const ab = e.target.closest("[data-ask-about]");
  if (ab) { e.preventDefault(); try { askAbout(JSON.parse(ab.dataset.askAbout)); } catch { /* bad payload */ } return; }
  const q = e.target.closest("[data-ask-q]");
  if (q) { const it = LEARN.stack[LEARN.stack.length - 1] || {}; askAbout(it, q.dataset.askQ); return; }
  if (e.target.closest("#sel-explain")) {
    const p = $("#sel-explain"); const text = p.dataset.text; p.remove();
    openExplain({ kind: "term", title: text, context: p.dataset.ctx });
  }
});

/* Select any text on a page or in a panel: a small "Explain" pill appears next to it. */
document.addEventListener("mouseup", () => setTimeout(() => {
  const sel = window.getSelection(); const text = sel ? sel.toString().trim().replace(/\s+/g, " ") : "";
  $("#sel-explain")?.remove();
  if (text.length < 2 || text.length > 200 || !sel.rangeCount) return;
  const node = sel.anchorNode?.parentElement;
  if (!node || node.closest("textarea, input, #sel-explain") || !node.closest("#view, #drawer")) return;
  const r = sel.getRangeAt(0).getBoundingClientRect();
  const b = document.createElement("button");
  b.id = "sel-explain"; b.className = "sel-explain"; b.type = "button";
  b.dataset.text = text;
  b.dataset.ctx = `seen on the ${PAGE_HELP[currentRoute().name]?.t || "current"} page${$("#drawer").classList.contains("open") ? `, in “${($("#drawer-title")?.textContent || "").slice(0, 80)}”` : ""}`;
  b.textContent = `Explain “${text.length > 28 ? text.slice(0, 27) + "…" : text}”`;
  b.style.left = `${Math.min(window.innerWidth - 240, Math.max(8, r.left))}px`;
  b.style.top = `${Math.max(8, r.top - 38)}px`;
  document.body.appendChild(b);
}, 10));
document.addEventListener("mousedown", (e) => { if (!e.target.closest("#sel-explain")) $("#sel-explain")?.remove(); });
