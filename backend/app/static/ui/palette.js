/* Command palette (Ctrl+K): jump to any page, folder, file, case or goal, or ask a question.
   Recognition over recall: nobody has to remember where something lives. */

const PAL = { files: null, cases: null, items: [], idx: 0 };
const PAGES = [["Home", "overview"], ["Map", "map"], ["Ask a question", "ask"], ["Health & gaps", "health"], ["Risk", "risk"], ["Findings", "findings"],
  ["Priorities: what to fix first", "recommendations"], ["Lab", "lab"], ["Goals", "goals"], ["Cases", "cases"], ["Discovery", "discovery"], ["Activity: what runs in the background", "activity"],
  ["Repositories", "repositories"], ["Connections", "connections"], ["Glossary", "glossary"]];

async function paletteData() {
  if (state.repoId && (!PAL.files || PAL.files.repo !== state.repoId)) {
    // Folders and files from the map (cheap: one level at a time, two levels deep).
    const list = [];
    try {
      const root = await api(`/api/v1/map/${encodeURIComponent(state.repoId)}`);
      const walk = (d) => (d.nodes || []).forEach((n) => { if (n.kind === "folder" || n.kind === "file") list.push(n); });
      walk(root);
      const folders = (root.nodes || []).filter((n) => n.kind === "folder").slice(0, 6);
      (await Promise.all(folders.map((f) => api(`/api/v1/map/${encodeURIComponent(state.repoId)}?path=${encodeURIComponent(f.id)}`).catch(() => null)))).forEach((d) => d && walk(d));
    } catch { /* palette still works for pages */ }
    PAL.files = { repo: state.repoId, list };
  }
  if (!PAL.cases && iceUp()) PAL.cases = await ice("/cases?limit=200").catch(() => []);
}

function paletteItems(q) {
  q = q.trim().toLowerCase();
  const out = [];
  const hit = (s) => !q || s.toLowerCase().includes(q);
  PAGES.forEach(([l, r]) => { if (hit(l)) out.push({ k: "Page", l, go: `#/${r}` }); });
  (PAL.files?.list || []).forEach((n) => { if (q && hit(n.id)) out.push({ k: n.kind === "folder" ? "Folder" : "File", l: n.id, go: `#/map?path=${encodeURIComponent(n.id)}` }); });
  (PAL.cases || []).forEach((c) => { if (q && hit(c.title)) out.push({ k: "Case", l: c.title, go: `#/case?id=${encodeURIComponent(c.case_id)}` }); });
  Object.keys(GLOSSARY).forEach((t) => { if (q && q.length > 2 && t.includes(q)) out.push({ k: "Meaning", l: `${t}: ${GLOSSARY[t].short}`, go: `#/glossary?t=${encodeURIComponent(t)}` }); });
  if (q) out.push({ k: "Ask", l: `Ask: “${q}”`, ask: q });
  if (q && /^[A-Za-z_][\w.]*$/.test(q)) out.push({ k: "Impact", l: `What breaks if ${q} changes`, impact: q });
  return out.slice(0, 40);
}

function openPalette() {
  if ($("#palette")) return;
  const el = document.createElement("div");
  el.innerHTML = `<div class="scrim open" id="pal-scrim"></div><div class="palette" id="palette" role="dialog" aria-modal="true" aria-label="Search or jump">
    <input id="pal-q" placeholder="Type a page, file, case, word… or a question" aria-label="Search" autocomplete="off">
    <ul id="pal-list" role="listbox"></ul>
    <div class="hint"><span><kbd>↑</kbd><kbd>↓</kbd> choose</span><span><kbd>Enter</kbd> open</span><span><kbd>Esc</kbd> close</span></div></div>`;
  document.body.appendChild(el);
  const draw = () => {
    PAL.items = paletteItems($("#pal-q").value);
    PAL.idx = Math.min(PAL.idx, Math.max(0, PAL.items.length - 1));
    $("#pal-list").innerHTML = PAL.items.map((it, i) => `<li role="option" data-i="${i}" aria-selected="${i === PAL.idx}"><span class="k">${esc(it.k)}</span><span class="l">${esc(it.l)}</span></li>`).join("")
      || `<li><span class="l subtle">Nothing matches.</span></li>`;
  };
  const close = () => el.remove();
  const choose = (it) => {
    if (!it) return;
    close();
    if (it.ask) { state.ask.prefill = it.ask; location.hash = "#/ask"; return; }
    if (it.impact) { if (currentRoute().name !== "map") location.hash = "#/map"; setTimeout(() => openImpact(it.impact), 300); return; }
    location.hash = it.go;
  };
  $("#pal-scrim").onclick = close;
  $("#pal-q").oninput = () => { PAL.idx = 0; draw(); };
  $("#pal-q").onkeydown = (e) => {
    if (e.key === "Escape") { close(); return; }
    if (e.key === "ArrowDown") { PAL.idx = Math.min(PAL.items.length - 1, PAL.idx + 1); draw(); e.preventDefault(); }
    if (e.key === "ArrowUp") { PAL.idx = Math.max(0, PAL.idx - 1); draw(); e.preventDefault(); }
    if (e.key === "Enter") { choose(PAL.items[PAL.idx]); e.preventDefault(); }
    $(`#pal-list [aria-selected="true"]`)?.scrollIntoView({ block: "nearest" });
  };
  $("#pal-list").onclick = (e) => { const li = e.target.closest("[data-i]"); if (li) choose(PAL.items[+li.dataset.i]); };
  draw();
  $("#pal-q").focus();
  paletteData().then(draw);
}

$("#palette-btn").onclick = openPalette;
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
});
$("#repo-select").addEventListener("change", () => { PAL.files = null; });
