/* Map (FIX-UI-MAP): the repository draws itself. Level 1 = top-level parts, then folders, then a
   file's functions, then "what breaks if this changes" for one function. No typing needed; the
   URL keeps the place (#/map?path=...), so a view can be shared as a link.
   Layout: layered, no library. Code that USES other code sits above the code it uses. */

const MAP = { data: null, sel: null, path: "", list: false, allEdges: false, wide: false };

function mapSub(n) {
  return n.kind === "outside" ? "outside this view" : n.kind === "group" ? `${fmt(n.symbols)} functions & classes`
    : n.kind === "function" || n.kind === "class" ? `${n.kind}${n.line ? ` · line ${n.line}` : ""}${n.callers_outside ? ` · used ${n.callers_outside}× from outside` : ""}`
    : `${fmt(n.symbols)} fn/classes${n.files > 1 ? ` · ${fmt(n.files)} files` : ""}${n.findings ? ` · ${fmt(n.findings)} findings` : ""}`;
}
// Wide enough for the name (12.5px) and the detail line (11px), so nothing spills out of a box.
function mapNodeWidth(n) { return Math.round(Math.max(120, Math.min(300, Math.max(Math.min(30, String(n.name).length) * 7.4, mapSub(n).length * 6.1) + 40))); }
const MAP_H = 46, MAP_GX = 16, MAP_GY = 50, MAP_PAD = 24;

function mapLayout(nodes, edges, width) {
  const ids = nodes.map((n) => n.id), byId = new Map(nodes.map((n) => [n.id, n]));
  const adj = new Map(ids.map((i) => [i, []]));
  edges.forEach((e) => { if (adj.has(e.source) && adj.has(e.target) && e.source !== e.target) adj.get(e.source).push(e.target); });
  // Drop back edges (DFS) so loops cannot make ranks infinite; loops are still drawn.
  const seen = new Map(), dag = new Map(ids.map((i) => [i, []]));
  const order = [...ids].sort((a, b) => (byId.get(b).symbols || 0) - (byId.get(a).symbols || 0));
  const visit = (u) => {
    seen.set(u, 1);
    for (const v of adj.get(u)) {
      if (!seen.has(v)) { dag.get(u).push(v); visit(v); } else if (seen.get(v) === 2) dag.get(u).push(v);
    }
    seen.set(u, 2);
  };
  order.forEach((u) => { if (!seen.has(u)) visit(u); });
  const indeg = new Map(ids.map((i) => [i, 0]));
  dag.forEach((vs) => vs.forEach((v) => indeg.set(v, indeg.get(v) + 1)));
  const rank = new Map(ids.map((i) => [i, 0]));
  const queue = ids.filter((i) => indeg.get(i) === 0);
  while (queue.length) {
    const u = queue.shift();
    for (const v of dag.get(u)) {
      rank.set(v, Math.max(rank.get(v), rank.get(u) + 1));
      indeg.set(v, indeg.get(v) - 1);
      if (!indeg.get(v)) queue.push(v);
    }
  }
  // Unconnected nodes go to the top rank but after the connected ones.
  const ranks = [];
  ids.forEach((i) => { (ranks[rank.get(i)] ||= []).push(i); });
  const pos = new Map();
  let y = MAP_PAD + 8;
  const preds = new Map(ids.map((i) => [i, []]));
  dag.forEach((vs, u) => vs.forEach((v) => preds.get(v).push(u)));
  ranks.forEach((layer) => {
    if (!layer) return;
    layer.sort((a, b) => {
      const bc = (i) => { const p = preds.get(i).filter((q) => pos.has(q)); return p.length ? p.reduce((s, q) => s + pos.get(q).cx, 0) / p.length : Infinity; };
      const d = bc(a) - bc(b);
      return Number.isFinite(d) ? d : (bc(a) === Infinity) - (bc(b) === Infinity) || (byId.get(b).symbols || 0) - (byId.get(a).symbols || 0);
    });
    let x = MAP_PAD, row = [];
    const flush = () => {
      const used = row.reduce((s, r) => s + r.w, 0) + MAP_GX * (row.length - 1);
      let xx = Math.max(MAP_PAD, (width - used) / 2);
      row.forEach((r) => { pos.set(r.id, { x: xx, y, w: r.w, h: MAP_H, cx: xx + r.w / 2 }); xx += r.w + MAP_GX; });
      row = []; x = MAP_PAD; y += MAP_H + MAP_GY;
    };
    layer.forEach((id) => {
      const w = mapNodeWidth(byId.get(id));
      if (row.length && x + w > width - MAP_PAD) flush();
      row.push({ id, w }); x += w + MAP_GX;
    });
    if (row.length) flush();
  });
  return { pos, height: y };
}

function mapMajor(d, sameCycle) {
  // Declutter: by default draw each part's three strongest links in and out, plus every loop.
  // The rest appear when a part is focused, or with "Show all connections".
  const major = new Set();
  if (d.edges.length > 30) {
    const top = (key) => {
      const by = new Map();
      d.edges.forEach((e, i) => { const k = e[key]; if (!by.has(k)) by.set(k, []); by.get(k).push(i); });
      by.forEach((ix) => ix.sort((a, b) => (d.edges[b].calls + d.edges[b].imports) - (d.edges[a].calls + d.edges[a].imports)).slice(0, 3).forEach((i) => major.add(i)));
    };
    top("source"); top("target");
    d.edges.forEach((e, i) => { if (sameCycle(e.source, e.target)) major.add(i); });
  } else d.edges.forEach((e, i) => major.add(i));
  return major;
}

function mapSvg(d) {
  // Drawn at 1:1 into the real canvas width, so text stays at its CSS size (never scaled down).
  const wrap = $("#map-canvas");
  const width = Math.max(560, Math.round(wrap?.clientWidth || 900));
  const inner = d.nodes || [];
  const outside = d.outside || [];
  const cyc = new Set((d.cycles || []).flat());
  const sameCycle = (a, b) => (d.cycles || []).some((c) => c.includes(a) && c.includes(b));
  let layoutNodes = inner, layoutEdges = d.edges;
  const { pos, height } = mapLayout(layoutNodes, layoutEdges, width);
  // Outside things in their own lanes: callers above ("uses this part"), the rest below.
  const usedBy = [], uses = [];
  outside.forEach((o) => {
    const inbound = d.edges.filter((e) => e.source === o.id).length, outbound = d.edges.filter((e) => e.target === o.id).length;
    (inbound > outbound ? usedBy : uses).push(o);
  });
  const shift = usedBy.length ? MAP_H + MAP_GY + 14 : 0;
  pos.forEach((p) => { p.y += shift; });
  const lane = (list, y) => {
    let x = MAP_PAD;
    list.forEach((o) => { const w = mapNodeWidth(o); if (x + w > width - MAP_PAD) return; pos.set(o.id, { x, y, w, h: MAP_H, cx: x + w / 2 }); x += w + MAP_GX; });
  };
  lane(usedBy, MAP_PAD + 14);
  const bottom = height + shift + (uses.length ? 14 : 0);
  lane(uses, bottom);
  const H = bottom + (uses.length ? MAP_H + MAP_PAD : 0) + 6;
  const all = [...inner, ...outside].filter((n) => pos.has(n.id));
  const maxCount = Math.max(1, ...d.edges.map((e) => e.calls + e.imports));
  const major = mapMajor(d, sameCycle);
  const edgeSvg = d.edges.map((e, i) => [e, i]).filter(([e]) => pos.has(e.source) && pos.has(e.target)).map(([e, i]) => {
    const a = pos.get(e.source), b = pos.get(e.target);
    const down = b.y > a.y + 4;
    const x1 = a.cx, y1 = down ? a.y + a.h : a.y, x2 = b.cx, y2 = down ? b.y : b.y + b.h;
    const dy = Math.max(30, Math.abs(y2 - y1) / 2);
    const path = down ? `M${x1},${y1} C${x1},${y1 + dy} ${x2},${y2 - dy} ${x2},${y2}`
      : `M${x1},${y1} C${x1},${y1 - dy} ${x2},${y2 + dy} ${x2},${y2}`;
    const n = e.calls + e.imports;
    const w = (1 + Math.log2(1 + (n / maxCount) * 15) * 0.7).toFixed(2);
    const cls = `edge${e.calls ? "" : " imports"}${sameCycle(e.source, e.target) ? " cycle" : ""}${major.has(i) ? "" : " minor"}`;
    return `<path class="${cls}" data-s="${esc(e.source)}" data-t="${esc(e.target)}" d="${path}" stroke-width="${w}" marker-end="url(#arrow)"><title>${esc(nameOf(e.source))} uses ${esc(nameOf(e.target))}: ${fmt(e.calls)} calls, ${fmt(e.imports)} imports</title></path>`;
  }).join("");
  function nameOf(id) { const n = all.find((x) => x.id === id); return n ? n.name : id; }
  const nodeSvg = all.map((n) => {
    const p = pos.get(n.id);
    const nm = String(n.name).length > 30 ? String(n.name).slice(0, 29) + "…" : n.name;
    const sub = mapSub(n);
    const label = `${n.name}, ${n.kind}${n.symbols ? `, ${n.symbols} functions and classes` : ""}${n.critical ? `, ${n.critical} critical findings` : ""}${cyc.has(n.id) ? ", part of a dependency loop" : ""}`;
    return `<g class="node ${esc(n.kind)}${MAP.sel === n.id ? " sel" : ""}" tabindex="0" role="button" data-id="${esc(n.id)}" aria-label="${esc(label)}" transform="translate(${p.x.toFixed(1)},${p.y.toFixed(1)})">
      <rect width="${p.w}" height="${MAP_H}" rx="7"/>
      <text x="12" y="19">${esc(nm)}</text><text class="sub" x="12" y="35">${esc(sub)}</text>
      ${n.critical ? `<g transform="translate(${p.w - 14},10)"><title>${fmt(n.critical)} critical findings</title><path class="crit" d="M0,-5 L5,4 L-5,4 Z"/></g>` : ""}
      ${cyc.has(n.id) ? `<circle cx="${p.w - (n.critical ? 26 : 12)}" cy="12" r="3.5" fill="none" stroke="var(--warning)" stroke-width="1.5"><title>Part of a dependency loop</title></circle>` : ""}
    </g>`;
  }).join("");
  const lanes = `${usedBy.length ? `<text class="lane" x="${MAP_PAD}" y="${MAP_PAD + 6}">Uses this part (outside)</text>` : ""}${uses.length ? `<text class="lane" x="${MAP_PAD}" y="${bottom - 6}">Used by this part (outside)</text>` : ""}`;
  return `<svg class="map-svg${MAP.allEdges ? " all-edges" : ""}" id="map-svg" width="${width}" height="${Math.max(H, 240)}" viewBox="0 0 ${width} ${Math.max(H, 240)}" role="group" aria-label="Map of ${esc(d.path || "the repository")}">
    <defs><marker id="arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="var(--border-strong)"/></marker></defs>
    ${lanes}<g id="map-edges">${edgeSvg}</g><g id="map-trails"></g>${nodeSvg}</svg>`;
}

function mapListHtml(d) {
  const ins = (id) => d.edges.filter((e) => e.target === id).length, outs = (id) => d.edges.filter((e) => e.source === id).length;
  return `<div class="table-wrap"><table><thead><tr><th>Name</th><th>Kind</th><th class="num">Functions & classes</th><th class="num">Uses</th><th class="num">Used by</th><th class="num">Findings</th></tr></thead>
    <tbody>${[...d.nodes, ...(d.outside || [])].map((n) => `<tr class="clickable" data-open="${esc(n.id)}" tabindex="0"><td class="mono">${esc(n.name)}</td><td>${esc(n.kind)}</td><td class="num">${fmt(n.symbols)}</td><td class="num">${outs(n.id)}</td><td class="num">${ins(n.id)}</td><td class="num">${fmt(n.findings)}</td></tr>`).join("")}</tbody></table></div>`;
}

function mapSummary(d, repo) {
  if (d.level === "file") {
    const used = d.nodes.filter((n) => n.callers_outside).sort((a, b) => b.callers_outside - a.callers_outside);
    return `${shortPath(d.path, 60)} has ${d.nodes.length} functions and classes${used.length ? `; the most used from elsewhere is ${used[0].name} (${used[0].callers_outside}×)` : "; none is called from other files"}.`;
  }
  const n = d.nodes.filter((x) => x.kind !== "group");
  if (!n.length) return "Nothing with code here.";
  const total = d.nodes.reduce((s, x) => s + x.symbols, 0);
  const top = n[0];
  const where = d.path ? `${d.path.replace(/\/$/, "")}` : (repo?.name || "This repository");
  return `${where} has ${n.length} ${n.length === 1 ? "part" : "parts"} with code; the largest is ${top.name} (${Math.round((top.symbols / Math.max(1, total)) * 100)}% of its functions and classes)${d.cycles?.length ? `, and ${d.cycles.length === 1 ? "one dependency loop" : `${d.cycles.length} dependency loops`}` : ""}.`;
}

function mapSide(d) {
  const n = [...d.nodes, ...(d.outside || [])].find((x) => x.id === MAP.sel);
  if (!n) {
    const hub = [...d.nodes].filter((x) => x.kind !== "group").sort((a, b) => d.edges.filter((e) => e.target === b.id).length - d.edges.filter((e) => e.target === a.id).length)[0];
    return card("How to read this", `
      <ul class="checklist">
        <li><span class="mark">▭</span><span>A box is a ${d.level === "file" ? "function or class" : "folder or file"}. Bigger numbers mean more code.</span></li>
        <li><span class="mark">↓</span><span>Lines point from the code that <b>uses</b> to the code that <b>is used</b>. Solid = calls, dashed = ${term("import", "imports")}.</span></li>
        <li><span class="mark" style="color:var(--warning)">○</span><span>Amber means a ${term("dependency cycle", "dependency loop")}.</span></li>
        <li><span class="mark" style="color:var(--critical)">▲</span><span>Critical ${term("finding", "findings")} inside.</span></li>
        <li><span class="mark" style="color:var(--accent)">⋯</span><span>Point at a box and its lines light up: <b>blue light</b> flows to what it uses, <b>white light</b> comes in from what uses it. Everything else fades.</span></li>
        <li><span class="mark">⏎</span><span>Click to keep that view and see details; double-click (or Enter) to open it.</span></li>
      </ul>
      ${hub ? `<div class="notice" style="margin-top:12px">A good place to start: <a href="#" data-pick="${esc(hub.id)}"><b>${esc(hub.name)}</b></a>, ${d.level === "file" ? "the function the others in this file call most" : "the part the others here use most"}.</div>` : ""}`);
  }
  const into = d.edges.filter((e) => e.target === n.id), outOf = d.edges.filter((e) => e.source === n.id);
  const nm = (id) => ([...d.nodes, ...(d.outside || [])].find((x) => x.id === id)?.name || id);
  const lst = (arr, key) => arr.length ? `<ul class="list" style="margin:0 -16px">${arr.sort((a, b) => (b.calls + b.imports) - (a.calls + a.imports)).slice(0, 8).map((e) =>
    `<li><a href="#" data-pick="${esc(e[key])}" class="grow mono" style="font-size:12.5px">${esc(nm(e[key]))}</a><span class="subtle num-tab" style="font-size:12px">${e.calls ? `${fmt(e.calls)} calls` : ""}${e.calls && e.imports ? " · " : ""}${e.imports ? `${fmt(e.imports)} imports` : ""}</span></li>`).join("")}</ul>` : `<div class="subtle" style="font-size:13px">None in this view.</div>`;
  const canOpen = n.kind === "folder" || n.kind === "file" || n.kind === "outside" || n.kind === "group";
  const isSym = n.kind === "function" || n.kind === "class";
  return card(n.name, `
    <div class="pill-row" style="margin-bottom:10px">
      <span class="badge">${esc(n.kind)}</span>
      ${n.symbols ? `<span class="badge">${fmt(n.symbols)} functions & classes</span>` : ""}
      ${n.findings ? `<span class="badge">${fmt(n.findings)} findings</span>` : ""}
      ${n.critical ? `<span class="badge sev-critical"><span class="dot"></span>${fmt(n.critical)} critical</span>` : ""}
      ${(d.cycles || []).some((c) => c.includes(n.id)) ? `<span class="badge" style="border-color:var(--warning)">in a dependency loop</span>` : ""}
    </div>
    <div class="toolbar" style="margin-bottom:6px">
      ${canOpen ? `<button class="btn primary sm" data-open="${esc(n.id)}">Open ${n.kind === "file" ? "file" : n.kind === "group" ? "group" : "folder"}</button>` : ""}
      ${isSym ? `<button class="btn primary sm" data-impact="${esc(n.name)}">What breaks if this changes</button><button class="btn sm" data-code="${esc(d.path)}" data-line="${esc(n.line || 1)}">Read the code</button>` : ""}
      ${n.kind === "file" ? `<button class="btn sm" data-code="${esc(n.id)}" data-line="1">Read the code</button>` : ""}
      ${n.findings ? `<button class="btn sm" data-findings="${esc(n.id.replace(/\/$/, ""))}">Show findings</button>` : ""}
    </div>
    <h3 style="margin:12px 0 4px">Uses</h3>${lst(outOf, "target")}
    <h3 style="margin:12px 0 4px">Used by</h3>${lst(into, "source")}`, { sub: d.level === "file" ? "" : esc(n.id) });
}

async function mapLoad(view, path) {
  MAP.path = path;
  const d = await api(`/api/v1/map/${encodeURIComponent(state.repoId)}?path=${encodeURIComponent(path)}`);
  if (!view.isConnected) return;  // the user already moved on; keep the newer page's state
  MAP.path = path;
  MAP.data = d;
  MAP.hidden = d.edges.length - mapMajor(d, (a, b) => (d.cycles || []).some((c) => c.includes(a) && c.includes(b))).size;
  if (MAP.sel && ![...d.nodes, ...(d.outside || [])].some((n) => n.id === MAP.sel)) MAP.sel = null;
  const repo = currentRepo();
  const crumbs = [`<button data-go="">${esc(repo?.name || "repository")}</button>`,
    ...(d.breadcrumb || []).map((c, i, a) => i === a.length - 1 ? `<span class="here">${esc(c.name)}</span>` : `<button data-go="${esc(c.path)}">${esc(c.name)}</button>`)];
  view.innerHTML = `
    <div class="page-head"><div><h1>Map</h1>
      <p class="answer-line">${esc(mapSummary(d, repo))}</p>
      <div class="desc">How the code is organised and how its parts depend on each other, drawn from the ${term("call graph", "call graph")} and imports. Open any part to go deeper; open a file to see its functions.</div></div>
      <div class="actions"><div class="seg" role="group" aria-label="View"><button aria-pressed="${!MAP.list}" data-view="map">Diagram</button><button aria-pressed="${MAP.list}" data-view="list">List</button></div></div></div>
    <nav class="crumbs" aria-label="Where you are">${crumbs.join('<span class="sep">/</span>')}${d.auto_descended?.length ? `<span class="subtle" style="margin-left:8px">(skipped folders with nothing else in them)</span>` : ""}</nav>
    ${d.level === "empty" ? empty("No code map for this repository", "It has no parsed code yet. Re-index it on the Repositories page.") : `
    <div class="grid split${MAP.wide ? " map-wide" : ""}">
      <div>
        <div class="map-wrap" id="map-canvas"><div id="map-draw">${MAP.list ? mapListHtml(d) : ""}</div>
          <div class="map-help"><span>${fmt(d.nodes.length)} parts</span>${d.outside?.length ? `<span>${fmt(d.outside.length)} outside</span>` : ""}<span>${fmt(d.edges.length)} connections${MAP.hidden && !MAP.allEdges ? ` (${fmt(d.edges.length - MAP.hidden)} drawn)` : ""}</span>${d.cycles?.length ? `<span>${fmt(d.cycles.length)} ${d.cycles.length === 1 ? "loop" : "loops"}</span>` : ""}${MAP.hidden ? `<button class="linkish" data-alledges>${MAP.allEdges ? "Show the main connections only" : `Show all ${fmt(d.edges.length)} connections`}</button>` : ""}<span style="margin-left:auto">Hover to follow the lines · double-click to open</span><button class="linkish" data-wide>${MAP.wide ? "Show the side panel" : "Wider picture"}</button></div>
        </div>
        ${(d.other || []).length ? `<details class="card disclosure" style="margin-top:12px"><summary>Docs and configuration here <span class="subtle" style="font-weight:400">(${d.other.length}, no code)</span></summary><div class="card-body"><div class="pill-row">${d.other.map((o) => `<span class="tag" title="${esc(o.id)}">${esc(o.name)}${o.kind === "folder" ? "/" : ""}</span>`).join("")}</div></div></details>` : ""}
      </div>
      <div class="map-side" id="map-side">${mapSide(d)}</div>
    </div>`}`;
  const draw = view.querySelector("#map-draw");
  if (!MAP.list && draw && view.isConnected) draw.innerHTML = mapSvg(d);
  decorateTerms(view);
}

// Redraw at the new width when the window size changes (the layout wraps rows to fit).
let mapResizeT = 0, mapLastW = 0;
window.addEventListener("resize", () => {
  clearTimeout(mapResizeT);
  mapResizeT = setTimeout(() => {
    const c = $("#map-canvas"), dr = $("#map-draw");
    if (!c || !dr || MAP.list || !MAP.data || Math.abs(c.clientWidth - mapLastW) < 40) return;
    mapLastW = c.clientWidth; dr.innerHTML = mapSvg(MAP.data); if (MAP.sel) mapFocus(MAP.sel);
  }, 200);
});

function mapFocus(id) {
  const svg = $("#map-svg");
  if (!svg) return;
  const trails = svg.querySelector("#map-trails");
  if (trails) trails.innerHTML = "";
  if (!id) { svg.classList.remove("focus"); $$(".dim, .lit", svg).forEach((x) => x.classList.remove("dim", "lit")); return; }
  const near = new Set([id]);
  MAP.data.edges.forEach((e) => { if (e.source === id) near.add(e.target); if (e.target === id) near.add(e.source); });
  svg.classList.add("focus");
  $$(".node", svg).forEach((g) => { g.classList.toggle("dim", !near.has(g.dataset.id)); g.classList.toggle("lit", g.dataset.id === id); });
  // Light travels along each connected line in its direction: out of the focused part in the
  // accent colour (what it uses), into it in a soft light (what uses it), amber on loops.
  $$(".edge", svg).forEach((p) => {
    const out = p.dataset.s === id, inn = p.dataset.t === id;
    p.classList.toggle("dim", !(out || inn));
    p.classList.toggle("lit", out || inn);
    if ((out || inn) && trails) {
      const t = p.cloneNode(false);
      t.removeAttribute("marker-end");
      t.setAttribute("class", `trail ${out ? "out" : "in"}${p.classList.contains("imports") ? " imports" : ""}${p.classList.contains("cycle") ? " cycle" : ""}`);
      t.setAttribute("stroke-width", Math.max(1.6, +p.getAttribute("stroke-width") + 0.6));
      trails.appendChild(t);
    }
  });
}

route("map", async (view, params) => {
  if (params.get("symbol")) {  // old Architecture links: #/architecture?symbol=x
    await mapLoad(view, params.get("path") || "");
    openImpact(params.get("symbol"));
  } else {
    await mapLoad(view, params.get("path") || "");
  }
  const go = (path) => { MAP.sel = null; location.hash = `#/map?path=${encodeURIComponent(path)}`; };
  const open = (id) => {
    const n = [...MAP.data.nodes, ...(MAP.data.outside || [])].find((x) => x.id === id);
    if (!n) return;
    if (n.kind === "group") { toast("These are the smaller parts, folded together to keep the picture readable. Use the List view to see them all."); MAP.list = true; mapLoad(view, MAP.path).then(wire); return; }
    if (n.kind === "function" || n.kind === "class") { openImpact(n.name); return; }
    go(n.kind === "outside" && MAP.data.level === "file" ? n.file : id);
  };
  const select = (id) => {
    MAP.sel = id;
    $$("#map-svg .node").forEach((g) => g.classList.toggle("sel", g.dataset.id === id));
    $("#map-side").innerHTML = mapSide(MAP.data);
    mapFocus(id);
    decorateTerms($("#map-side"));
  };
  const wire = () => {
    view.onclick = (e) => {
      const crumb = e.target.closest("[data-go]");
      if (crumb) { go(crumb.dataset.go); return; }
      if (e.target.closest("[data-alledges]")) { MAP.allEdges = !MAP.allEdges; mapLoad(view, MAP.path).then(wire); return; }
      if (e.target.closest("[data-wide]")) { MAP.wide = !MAP.wide; mapLoad(view, MAP.path).then(wire); return; }
      const v = e.target.closest("[data-view]");
      if (v) { MAP.list = v.dataset.view === "list"; mapLoad(view, MAP.path).then(wire); return; }
      const o = e.target.closest("[data-open]");
      if (o) { open(o.dataset.open); return; }
      const p = e.target.closest("[data-pick]");
      if (p) { e.preventDefault(); select(p.dataset.pick); return; }
      const im = e.target.closest("[data-impact]");
      if (im) { openImpact(im.dataset.impact); return; }
      const c = e.target.closest("[data-code]");
      if (c) { openCode(c.dataset.code, +c.dataset.line || 1); return; }
      const f = e.target.closest("[data-findings]");
      if (f) { state.findings.q = f.dataset.findings; state.findings.page = 0; location.hash = "#/findings"; return; }
      const g = e.target.closest("#map-svg .node");
      if (g) { select(g.dataset.id); return; }
      if (e.target.closest("#map-svg")) select(null);
    };
    view.ondblclick = (e) => { const g = e.target.closest("#map-svg .node"); if (g) open(g.dataset.id); };
    view.onkeydown = (e) => {
      const g = e.target.closest?.("#map-svg .node, tr[data-open]");
      if (g && e.key === "Enter") { open(g.dataset.id || g.dataset.open); e.preventDefault(); }
      if (g && e.key === " ") { select(g.dataset.id); e.preventDefault(); }
      if (e.key === "Escape") select(null);
    };
    const svg = $("#map-svg");
    if (svg) {
      // Hover previews a part's connections after a short pause (so sweeping the mouse across the
      // picture does not flicker); leaving restores the selected part, or the whole picture.
      let hoverT = 0;
      svg.onmouseover = (e) => { const g = e.target.closest(".node"); if (!g) return; clearTimeout(hoverT); hoverT = setTimeout(() => mapFocus(g.dataset.id), 90); };
      svg.onmouseout = (e) => { if (e.relatedTarget?.closest?.(".node")) return; clearTimeout(hoverT); hoverT = setTimeout(() => mapFocus(MAP.sel), 120); };
      if (MAP.sel) mapFocus(MAP.sel);
    }
  };
  wire();
});

async function openCode(path, line) {
  openDrawer(shortPath(path, 70), "read-only view of the indexed code", skeleton(8));
  $("#drawer-body").innerHTML = await codeBlock(path, line, line, line > 1 ? 30 : 60);
}

async function openImpact(sym) {
  openDrawer(`What breaks if ${sym} changes`, `the ${term("blast radius", "blast radius")} of <span class="mono">${esc(sym)}</span>: code that calls it, directly or through other code`, skeleton(6));
  try {
    const d = await api(`/api/v1/impact/${encodeURIComponent(state.repoId)}?symbol=${encodeURIComponent(sym)}`);
    const items = d.impacted || [];
    if (!items.length) { $("#drawer-body").innerHTML = empty("Nothing depends on it", `No other code in this repository calls <span class="mono">${esc(sym)}</span>, so changing it should not break callers here. (Code called dynamically, by name or from outside the repository, cannot be seen.)`); return; }
    const direct = items.filter((i) => i.impact_type === "DIRECT").length;
    const files = new Set(items.map((i) => i.file_path)).size;
    $("#drawer-body").innerHTML = `
      <p class="answer-line" style="font-size:17px">${direct} ${direct === 1 ? "function calls" : "functions call"} it directly; ${items.length - direct} more depend on it through those, across ${files} ${files === 1 ? "file" : "files"}.</p>
      <div class="legend" style="margin:0"><span><i style="background:var(--accent)"></i>${esc(sym)}</span><span><i style="background:var(--text-2)"></i>Direct ${term("caller", "callers")} (${direct})</span><span><i style="background:var(--border-strong)"></i>${term("transitive", "Indirect")} (${items.length - direct})</span></div>
      ${impactGraph(sym, items)}
      <div class="table-wrap" style="max-height:340px"><table><thead><tr><th>Caller</th><th>File</th><th class="num">Steps away</th><th class="num">Paths</th></tr></thead>
      <tbody>${items.map((i) => `<tr class="clickable" data-code="${esc(i.file_path)}" data-line="${esc(i.line || 1)}"><td class="mono">${esc(i.name)}</td><td><span class="loc">${esc(shortPath(i.file_path, 44))}</span></td><td class="num">${esc(i.path_length)}</td><td class="num">${esc(i.num_call_paths)}</td></tr>`).join("")}</tbody></table></div>`;
    $("#drawer-body").onclick = (e) => { const r = e.target.closest("[data-code]"); if (r) openCode(r.dataset.code, +r.dataset.line || 1); };
  } catch (e) { $("#drawer-body").innerHTML = errorBox(e); }
}
