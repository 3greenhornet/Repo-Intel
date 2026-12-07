"""SQLite Recursive CTE Graph Store — 2026 In-Process Graph Engine (§Task 1).

Eliminates in-memory NetworkX and external graph servers (Neo4j).
Uses a unified local SQLite database with tables:
- `nodes` (id, qualified_name, entity_type, file_path, source_code, structural_hash)
- `edges` (source_id, target_id, edge_type)

Executes sub-millisecond graph traversals (Upstream Blast Radius, Downstream Call Chains)
using SQLite WITH RECURSIVE Common Table Expressions (CTEs) with cycle prevention.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from app.models.code import CodeIntelligence
from app.models.evidence import GraphIntent
from app.models.finding import Finding
from app.models.repository import RepositorySnapshot
from app.utils.logger import get_logger

logger = get_logger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    qualified_name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    file_path TEXT NOT NULL,
    source_code TEXT DEFAULT '',
    structural_hash TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_nodes_qname ON nodes(qualified_name);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(entity_type);
CREATE INDEX IF NOT EXISTS idx_nodes_file ON nodes(file_path);

CREATE TABLE IF NOT EXISTS edges (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    edge_type TEXT NOT NULL,
    PRIMARY KEY (source_id, target_id, edge_type)
);

CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id, edge_type);
CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id, edge_type);
"""


def _cycles(node_ids: list[str], edges: list[tuple[str, str]]) -> list[list[str]]:
    """Groups of nodes that depend on each other in a loop (strongly connected components > 1).

    Iterative Tarjan, so a deep graph cannot hit the recursion limit. Shown on the Map: a folder
    that imports a folder that imports it back is worth knowing about when learning a codebase.
    """
    nodes = set(node_ids)
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in edges:
        if a in nodes and b in nodes and a != b:
            adj[a].append(b)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    out: list[list[str]] = []
    counter = 0
    for root in sorted(nodes):
        if root in index:
            continue
        work = [(root, iter(adj[root]))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            v, it = work[-1]
            nxt = next(it, None)
            if nxt is not None:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(adj[nxt])))
                elif nxt in on_stack:
                    low[v] = min(low[v], index[nxt])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    out.append(sorted(comp))
    return sorted(out, key=len, reverse=True)


class SQLiteGraphStore:
    """Persistent, zero-infrastructure graph store using SQLite + Recursive CTEs."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        from app.config import get_settings

        if db_path is None:
            db_path = get_settings().data_dir / "repointel.db"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    @property
    def conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            c = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode = WAL")
            c.execute("PRAGMA synchronous = NORMAL")
            self._local.conn = c
        return self._local.conn

    def _init_db(self) -> None:
        with self.conn:
            self.conn.executescript(SCHEMA_SQL)

    # ------------------------------------------------------------------ basic api
    def add_node(
        self,
        node_id: str,
        qualified_name: str,
        entity_type: str,
        file_path: str,
        source_code: str = "",
        structural_hash: str = "",
    ) -> None:
        """Insert or replace a node in the graph."""
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO nodes (id, qualified_name, entity_type, file_path, source_code, structural_hash)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (node_id, qualified_name, entity_type, file_path, source_code, structural_hash),
            )

    def add_edge(self, source_id: str, target_id: str, edge_type: str) -> None:
        """Insert or ignore an edge between two nodes."""
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO edges (source_id, target_id, edge_type)
                VALUES (?, ?, ?)
                """,
                (source_id, target_id, edge_type.upper()),
            )

    @staticmethod
    def _q_node(repo_id: str, node_id: str) -> str:
        """Repo-qualify symbol/module node IDs while leaving already-scoped IDs untouched."""
        if node_id.startswith(("repo:", "file:", "finding:", "sym:")):
            return node_id
        return f"sym:{repo_id}:{node_id}"

    def remove_file_graph(self, repo_id: str, file_paths: list[str]) -> None:
        """Delete all nodes and edges associated with specific files in THIS repo only."""
        if not file_paths:
            return
        with self.conn:
            file_node_ids = [f"file:{repo_id}:{p}" for p in file_paths]
            file_id_placeholders = ",".join("?" for _ in file_node_ids)
            repo_file_prefix = f"file:{repo_id}:"

            # 1. Collect target nodes owned by these file nodes (symbols/findings), keeping any
            # legacy un-qualified symbol still referenced via CONTAINS by another repository.
            cur = self.conn.execute(
                f"SELECT DISTINCT target_id FROM edges "
                f"WHERE source_id IN ({file_id_placeholders}) "
                f"AND edge_type IN ('CONTAINS', 'HAS_FINDING')",
                file_node_ids,
            )
            owned_targets = [r[0] for r in cur.fetchall()]
            doomed_targets: list[str] = []
            for tid in owned_targets:
                if tid.startswith((f"sym:{repo_id}:", f"finding:{repo_id}:")):
                    doomed_targets.append(tid)
                else:
                    other = self.conn.execute(
                        "SELECT 1 FROM edges WHERE edge_type = 'CONTAINS' AND target_id = ? "
                        "AND source_id LIKE 'file:%' AND substr(source_id, 1, ?) != ? LIMIT 1",
                        (tid, len(repo_file_prefix), repo_file_prefix),
                    ).fetchone()
                    if not other:
                        doomed_targets.append(tid)

            node_ids = file_node_ids + doomed_targets

            # 2. Delete edges touching those nodes, then delete the nodes themselves.
            for i in range(0, len(node_ids), 400):
                batch = node_ids[i : i + 400]
                ph = ",".join("?" for _ in batch)
                self.conn.execute(
                    f"DELETE FROM edges WHERE source_id IN ({ph}) OR target_id IN ({ph})",
                    batch + batch,
                )
                self.conn.execute(f"DELETE FROM nodes WHERE id IN ({ph})", batch)

            # Drop CONTAINS/HAS_FINDING edges from this repo's deleted/changed files to any shared legacy symbol.
            self.conn.execute(
                f"DELETE FROM edges WHERE source_id IN ({file_id_placeholders})",
                file_node_ids,
            )

    def insert_partial_graph(self, repo_id: str, touched_files: list, code_intelligence: Any, findings: list) -> None:
        """Insert nodes and edges for only the touched files during incremental updates."""
        node_rows = []
        edge_rows = []
        touched_paths = {getattr(f, "path", str(f)) for f in touched_files}

        # 1. Add File nodes
        for f in touched_files:
            file_path = getattr(f, "path", str(f))
            content_hash = getattr(f, "content_hash", "") or ""
            file_id = f"file:{repo_id}:{file_path}"
            node_rows.append((file_id, file_path, "File", file_path, "", content_hash))
            edge_rows.append((f"repo:{repo_id}", file_id, "HAS_FILE"))

        # 2. Add Symbol nodes + CONTAINS edges
        for sym in getattr(code_intelligence, "symbols", []):
            if sym.file_path not in touched_paths:
                continue
            q_sym_id = self._q_node(repo_id, sym.id)
            node_rows.append((
                q_sym_id,
                sym.name,
                sym.type.capitalize(),
                sym.file_path,
                sym.signature or "",
                "",
            ))
            file_id = f"file:{repo_id}:{sym.file_path}"
            edge_rows.append((file_id, q_sym_id, "CONTAINS"))

        # 3. Add Relation edges (CALLS, IMPORTS)
        for edge in getattr(code_intelligence, "edges", []):
            edge_rows.append((
                self._q_node(repo_id, edge.source),
                self._q_node(repo_id, edge.target),
                edge.type.upper(),
            ))

        # 4. Add Findings
        for f in findings:
            if f.file_path not in touched_paths:
                continue
            finding_id = f.id or f"finding:{repo_id}:{f.file_path}:{f.line_start}:{f.rule_id}"
            file_id = f"file:{repo_id}:{f.file_path}"
            node_rows.append((
                finding_id,
                f.rule_id,
                "Finding",
                f.file_path,
                f.message,
                f.severity,
            ))
            edge_rows.append((file_id, finding_id, "HAS_FINDING"))

        with self.conn:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO nodes (id, qualified_name, entity_type, file_path, source_code, structural_hash)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                node_rows,
            )
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO edges (source_id, target_id, edge_type)
                VALUES (?, ?, ?)
                """,
                edge_rows,
            )

    # ------------------------------------------------------------------ recursive CTE
    def trace_impact_radius(self, start_node: str, max_depth: int = 5) -> list[dict]:
        """Upstream Blast Radius: traces callers of callers using SQLite WITH RECURSIVE CTE.

        Uses comma-padded path tracking for cycle detection:
        instr(br.path, ',' || e.source_id || ',') = 0
        """
        query = """
        WITH RECURSIVE blast_radius(node_id, depth, path) AS (
            -- Anchor: nodes directly calling the start node (or symbol qualified_name)
            SELECT
                e.source_id AS node_id,
                1 AS depth,
                ',' || n.id || ',' || e.source_id || ',' AS path
            FROM edges e
            JOIN nodes n ON e.target_id = n.id
            WHERE (n.id = ? OR n.qualified_name = ?)
              AND e.edge_type = 'CALLS'

            UNION ALL

            -- Recursive step: nodes calling the nodes in blast_radius
            SELECT
                e.source_id AS node_id,
                br.depth + 1 AS depth,
                br.path || e.source_id || ',' AS path
            FROM edges e
            JOIN blast_radius br ON e.target_id = br.node_id
            WHERE e.edge_type = 'CALLS'
              AND instr(br.path, ',' || e.source_id || ',') = 0
              AND br.depth < ?
        )
        SELECT
            n.id AS node_id,
            n.qualified_name AS name,
            n.entity_type AS label,
            n.file_path,
            MIN(br.depth) AS path_length,
            COUNT(DISTINCT br.path) AS num_call_paths,
            CASE
                WHEN MIN(br.depth) = 1 THEN 'DIRECT'
                ELSE 'TRANSITIVE'
            END AS impact_type
        FROM blast_radius br
        JOIN nodes n ON br.node_id = n.id
        WHERE n.entity_type IN ('Function', 'Class', 'function', 'class')
        GROUP BY n.id
        ORDER BY path_length ASC, num_call_paths DESC;
        """
        cursor = self.conn.cursor()
        cursor.execute(query, (start_node, start_node, max_depth))
        results = []
        for row in cursor.fetchall():
            rec = dict(row)
            rec["relation"] = "impacted_by"
            rec["other"] = start_node
            results.append(rec)
        return results

    # ------------------------------------------------------------------ BaseGraphStore interface
    def build_graph(
        self,
        snapshot: RepositorySnapshot,
        code_intelligence: CodeIntelligence,
        findings: list[Finding],
    ) -> dict[str, Any]:
        """Atomically populate nodes and edges for a repository."""
        self.purge_repo(snapshot.repo_id)

        node_rows = []
        edge_rows = []

        # Repository Node
        node_rows.append((
            f"repo:{snapshot.repo_id}",
            snapshot.repo_id,
            "Repository",
            "",
            "",
            snapshot.commit_hash or "",
        ))

        # File Nodes
        for f in snapshot.files:
            file_id = f"file:{snapshot.repo_id}:{f.path}"
            node_rows.append((
                file_id,
                f.path,
                "File",
                f.path,
                "",
                f.content_hash or "",
            ))
            edge_rows.append((f"repo:{snapshot.repo_id}", file_id, "HAS_FILE"))

        # Symbol Nodes
        for sym in code_intelligence.symbols:
            q_sym_id = self._q_node(snapshot.repo_id, sym.id)
            node_rows.append((
                q_sym_id,
                sym.name,
                sym.type.capitalize(),
                sym.file_path,
                sym.signature or "",
                "",
            ))
            edge_rows.append((f"file:{snapshot.repo_id}:{sym.file_path}", q_sym_id, "CONTAINS"))

        # Relation Edges
        for edge in code_intelligence.edges:
            edge_rows.append((
                self._q_node(snapshot.repo_id, edge.source),
                self._q_node(snapshot.repo_id, edge.target),
                edge.type.upper(),
            ))

        # Findings
        for f in findings:
            finding_id = f.id or f"finding:{snapshot.repo_id}:{f.file_path}:{f.line_start}:{f.rule_id}"
            file_id = f"file:{snapshot.repo_id}:{f.file_path}"
            node_rows.append((
                finding_id,
                f.rule_id,
                "Finding",
                f.file_path,
                f.message,
                f.severity,
            ))
            edge_rows.append((file_id, finding_id, "HAS_FINDING"))

        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO nodes (id, qualified_name, entity_type, file_path, source_code, structural_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                node_rows,
            )
            self.conn.executemany(
                "INSERT OR IGNORE INTO edges (source_id, target_id, edge_type) "
                "VALUES (?, ?, ?)",
                edge_rows,
            )

        logger.info("sqlite_graph_store_built", extra={"extra_fields": {
            "nodes": len(node_rows), "edges": len(edge_rows),
        }})
        return {"backend": "sqlite_cte", "nodes": len(node_rows), "edges": len(edge_rows)}

    # ------------------------------------------------------------------ module map
    # FIX-UI-MAP: the dashboard's Map draws the repository without the user typing anything.
    # Folders / files / symbols at one level, with the CALLS + IMPORTS edges between them
    # aggregated to that level. Symbol ids are "sym:<repo>:<path>::<name>::<line>", so the file
    # of either end of an edge is read straight from the id (no join).
    def get_module_map(self, repo_id: str, path: str = "", max_nodes: int = 60) -> dict:
        path = path.strip().lstrip("/")
        sym_prefix, file_prefix = f"sym:{repo_id}:", f"file:{repo_id}:"
        cur = self.conn.cursor()
        cur.execute("SELECT file_path FROM nodes WHERE entity_type = 'File' AND substr(id, 1, ?) = ?",
                    (len(file_prefix), file_prefix))
        all_files = sorted({r[0] for r in cur.fetchall() if r[0]})
        if not all_files:
            return {"repo_id": repo_id, "path": path, "level": "empty", "nodes": [], "edges": [],
                    "cycles": [], "breadcrumb": []}
        # A path naming a file shows that file's symbols; anything else is a folder prefix.
        if path and path in set(all_files):
            return self._file_symbol_map(repo_id, path, sym_prefix)
        prefix = path.rstrip("/") + "/" if path else ""
        auto = []
        while True:  # descend through folders that hold a single sub-folder and nothing else
            kids = {f[len(prefix):].split("/", 1)[0] + ("/" if "/" in f[len(prefix):] else "")
                    for f in all_files if f.startswith(prefix)}
            if len(kids) == 1 and next(iter(kids)).endswith("/"):
                prefix += next(iter(kids))
                auto.append(prefix)
                continue
            break
        files = [f for f in all_files if f.startswith(prefix)]
        if not files:
            return {"repo_id": repo_id, "path": path, "level": "missing", "nodes": [], "edges": [],
                    "cycles": [], "breadcrumb": self._crumbs(prefix)}

        def key_of(fp: str) -> str:
            if fp.startswith(prefix):
                rest = fp[len(prefix):]
                return prefix + (rest.split("/", 1)[0] + "/" if "/" in rest else rest)
            # Outside the current folder: name the branch where it leaves our path.
            ours, theirs = prefix.rstrip("/").split("/"), fp.split("/")
            i = 0
            while i < min(len(ours), len(theirs) - 1) and ours[i] == theirs[i]:
                i += 1
            return "/".join(theirs[: i + 1]) + ("/" if i + 1 < len(theirs) else "")

        nodes: dict[str, dict] = {}
        for f in files:
            k = key_of(f)
            n = nodes.setdefault(k, {"id": k, "name": k[len(prefix):].rstrip("/"),
                                     "kind": "folder" if k.endswith("/") else "file",
                                     "files": 0, "symbols": 0, "findings": 0, "critical": 0})
            n["files"] += 1
        cur.execute(
            "SELECT source_id, count(*) FROM edges WHERE edge_type = 'CONTAINS' "
            "AND substr(source_id, 1, ?) = ? GROUP BY source_id", (len(file_prefix), file_prefix))
        for fid, cnt in cur.fetchall():
            fp = fid[len(file_prefix):]
            if fp.startswith(prefix):
                nodes[key_of(fp)]["symbols"] += cnt
        try:
            cur.execute("SELECT file_path, severity, count(*) FROM findings WHERE repo_id = ? "
                        "AND (status IS NULL OR status = 'open') GROUP BY file_path, severity", (repo_id,))
            for fp, sev, cnt in cur.fetchall():
                if fp and fp.startswith(prefix):
                    n = nodes[key_of(fp)] if key_of(fp) in nodes else None
                    if n:
                        n["findings"] += cnt
                        if str(sev).lower() in ("critical", "blocker"):
                            n["critical"] += cnt
        except sqlite3.Error:
            pass  # findings live elsewhere (another relational store): the map still works
        edges: dict[tuple, dict] = {}
        external: dict[str, dict] = {}
        cur.execute("SELECT source_id, target_id, edge_type FROM edges WHERE edge_type IN ('CALLS', 'IMPORTS') "
                    "AND substr(source_id, 1, ?) = ?", (len(sym_prefix), sym_prefix))
        for s, t, et in cur.fetchall():
            sf = s[len(sym_prefix):].split("::", 1)[0]
            tf = t[len(sym_prefix):].split("::", 1)[0] if t.startswith(sym_prefix) else ""
            if not tf or not (sf.startswith(prefix) or tf.startswith(prefix)):
                continue
            a, b = key_of(sf), key_of(tf)
            if a == b:
                continue
            for k in (a, b):
                if k not in nodes and k not in external:
                    external[k] = {"id": k, "name": k.rstrip("/"), "kind": "outside", "files": 0,
                                   "symbols": 0, "findings": 0, "critical": 0}
            e = edges.setdefault((a, b), {"source": a, "target": b, "calls": 0, "imports": 0})
            e["calls" if et == "CALLS" else "imports"] += 1
        # Entries with no parsed code (README, LICENSE, configs, docs folders) are listed beside the
        # picture rather than drawn as empty boxes; edges never touch them anyway.
        quiet = sorted((n for n in nodes.values() if n["symbols"] == 0 and n["kind"] != "outside"),
                       key=lambda n: (n["kind"] != "folder", n["name"].lower()))
        inner = sorted((n for n in nodes.values() if n["symbols"] > 0), key=lambda n: (-n["symbols"], n["name"]))
        grouped = None
        if len(inner) > max_nodes:  # keep the picture readable: fold the smallest into one box
            keep, rest = inner[: max_nodes - 1], inner[max_nodes - 1:]
            gid = prefix + "…"
            grouped = {"id": gid, "name": f"+{len(rest)} smaller", "kind": "group",
                       "files": sum(n["files"] for n in rest), "symbols": sum(n["symbols"] for n in rest),
                       "findings": sum(n["findings"] for n in rest), "critical": sum(n["critical"] for n in rest),
                       "members": [n["id"] for n in rest]}
            folded = {n["id"] for n in rest}
            merged: dict[tuple, dict] = {}
            for (a, b), e in edges.items():
                a2, b2 = (gid if a in folded else a), (gid if b in folded else b)
                if a2 == b2:
                    continue
                m = merged.setdefault((a2, b2), {"source": a2, "target": b2, "calls": 0, "imports": 0})
                m["calls"] += e["calls"]
                m["imports"] += e["imports"]
            edges, inner = merged, keep + [grouped]
        ids = {n["id"] for n in inner}
        outside = sorted((n for k, n in external.items() if any(k in (a, b) for a, b in edges)),
                         key=lambda n: n["name"])
        edge_list = [e for e in edges.values() if (e["source"] in ids or e["target"] in ids)]
        return {"repo_id": repo_id, "path": prefix, "level": "folder", "auto_descended": auto,
                "nodes": inner, "outside": outside, "edges": edge_list,
                "other": [{"id": n["id"], "name": n["name"], "kind": n["kind"], "files": n["files"]}
                          for n in quiet],
                "cycles": _cycles([n["id"] for n in inner],
                                  [(e["source"], e["target"]) for e in edge_list]),
                "breadcrumb": self._crumbs(prefix), "total_files": len(files)}

    def _file_symbol_map(self, repo_id: str, path: str, sym_prefix: str) -> dict:
        cur = self.conn.cursor()
        fid = f"file:{repo_id}:{path}"
        cur.execute(
            "SELECT n.id, n.qualified_name, n.entity_type FROM edges e JOIN nodes n ON n.id = e.target_id "
            "WHERE e.edge_type = 'CONTAINS' AND e.source_id = ?", (fid,))
        nodes = {}
        for nid, name, et in cur.fetchall():
            if et not in ("Function", "Class"):
                continue
            parts = nid[len(sym_prefix):].split("::")
            line = int(parts[-1]) if parts and parts[-1].isdigit() else None
            nodes[nid] = {"id": nid, "name": name, "kind": et.lower(), "line": line,
                          "callers_outside": 0, "callees_outside": 0}
        ids = set(nodes)
        edges, outside = [], {}
        if ids:
            q = ",".join("?" * len(ids))
            cur.execute(f"SELECT source_id, target_id, edge_type FROM edges WHERE edge_type IN ('CALLS','IMPORTS') "
                        f"AND (source_id IN ({q}) OR target_id IN ({q}))", (*ids, *ids))
            agg: dict[tuple, dict] = {}
            for s, t, et in cur.fetchall():
                if s in ids and t in ids:
                    if s != t and et == "CALLS":
                        edges.append({"source": s, "target": t, "calls": 1, "imports": 0})
                    continue
                inside, other = (s, t) if s in ids else (t, s)
                of = other[len(sym_prefix):].split("::", 1)[0] if other.startswith(sym_prefix) else "?"
                if of == path:
                    continue  # nested symbol of this same file (not CONTAINS-linked): not "outside"
                out = outside.setdefault(of, {"id": of, "name": of, "kind": "outside", "file": of})
                d = "callee" if s in ids else "caller"
                nodes[inside]["callees_outside" if d == "callee" else "callers_outside"] += 1
                k = (inside, of, d)
                agg.setdefault(k, {"source": inside if d == "callee" else of,
                                   "target": of if d == "callee" else inside, "calls": 0, "imports": 0})
                agg[k]["calls" if et == "CALLS" else "imports"] += 1
            edges += list(agg.values())
        return {"repo_id": repo_id, "path": path, "level": "file",
                "nodes": sorted(nodes.values(), key=lambda n: n["line"] or 0),
                "outside": sorted(outside.values(), key=lambda n: n["name"]), "edges": edges,
                "cycles": [], "breadcrumb": self._crumbs(path)}

    @staticmethod
    def _crumbs(path: str) -> list[dict]:
        out, acc = [], ""
        for seg in [s for s in path.split("/") if s]:
            acc += seg + "/"
            out.append({"name": seg, "path": acc})
        if out and not path.endswith("/"):
            out[-1]["path"] = out[-1]["path"].rstrip("/")
        return out

    # ------------------------------------------------------------------ repo scoping
    # FIX-UI-01: symbol ids ("path::name::line") are not repo-qualified, so
    # every graph query used to span ALL indexed repositories (a 12-file repo
    # reported 96 files and another repo's hub symbols). A repo's symbols are
    # exactly the targets of CONTAINS edges from its repo-qualified file nodes.
    def _repo_symbol_ids(self, repo_id: str) -> set[str]:
        prefix = f"file:{repo_id}:"
        cur = self.conn.cursor()
        cur.execute(
            "SELECT DISTINCT target_id FROM edges "
            "WHERE edge_type = 'CONTAINS' AND substr(source_id, 1, ?) = ?",
            (len(prefix), prefix),
        )
        return {r[0] for r in cur.fetchall()}

    def get_impact_analysis(self, repo_id: str, symbol_name: str, max_depth: int = 5,
                            scope: set[str] | None = None) -> list[dict]:
        """``scope``: the repo's symbol ids, when the caller already has them. FIX-UI-PRIO:
        rebuilding that set per symbol was 94% of the cost of ranking 4.5k findings."""
        rows = self.trace_impact_radius(symbol_name, max_depth=max_depth)
        if not repo_id:
            return rows
        if scope is None:
            scope = self._repo_symbol_ids(repo_id)
        return [r for r in rows if r.get("node_id") in scope] if scope else rows

    def get_architecture_summary(self, repo_id: str) -> dict:
        cursor = self.conn.cursor()
        prefix = f"file:{repo_id}:"
        scope_sql = (
            "SELECT DISTINCT target_id FROM edges "
            "WHERE edge_type = 'CONTAINS' AND substr(source_id, 1, ?) = ?"
        )
        cursor.execute(
            "SELECT count(*) FROM nodes WHERE entity_type = 'File' AND substr(id, 1, ?) = ?",
            (len(prefix), prefix),
        )
        files = cursor.fetchone()[0]
        cursor.execute(
            f"SELECT entity_type, count(*) FROM nodes WHERE id IN ({scope_sql}) GROUP BY entity_type",
            (len(prefix), prefix),
        )
        counts = {r[0]: r[1] for r in cursor.fetchall()}
        cursor.execute(
            f"SELECT count(*) FROM edges WHERE edge_type = 'CALLS' AND target_id IN ({scope_sql})",
            (len(prefix), prefix),
        )
        call_edges = cursor.fetchone()[0]
        cursor.execute(
            f"""
            SELECT n.qualified_name, count(e.source_id) AS in_degree
            FROM edges e
            JOIN nodes n ON e.target_id = n.id
            WHERE e.edge_type = 'CALLS' AND n.qualified_name != ''
              AND e.target_id IN ({scope_sql})
            GROUP BY n.qualified_name
            ORDER BY in_degree DESC, n.qualified_name
            LIMIT 10
            """,
            (len(prefix), prefix),
        )
        hub_symbols = cursor.fetchall()

        return {
            "backend": "sqlite_cte",
            "repo_id": repo_id,
            "code_files": files,
            "functions": counts.get("Function", 0),
            "classes": counts.get("Class", 0),
            "call_edges": call_edges,
            "top_hub_symbols": [[h[0], h[1]] for h in hub_symbols],
        }

    def graph_search(self, repo_id: str, intent: GraphIntent, depth: int = 3, top_k: int = 20) -> list[dict]:
        target = intent.target
        if not target:
            return []
        if intent.type == "impact":
            return self.get_impact_analysis(repo_id, target, max_depth=depth)[:top_k]
        if intent.type == "callers":
            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT n.id AS node_id, n.qualified_name AS name, n.entity_type AS label, n.file_path
                FROM edges e
                JOIN nodes target_n ON e.target_id = target_n.id
                JOIN nodes n ON e.source_id = n.id
                WHERE e.edge_type = 'CALLS' AND (target_n.qualified_name = ? OR target_n.id = ?)
                LIMIT ?
                """,
                (target, target, top_k * 10),  # over-fetch: filtered to this repo below
            )
            rows = [dict(r, relation="calls", other=target) for r in cursor.fetchall()]
            scope = self._repo_symbol_ids(repo_id) if repo_id else set()
            return ([r for r in rows if r["node_id"] in scope] if scope else rows)[:top_k]
        if intent.type == "symbol_lookup":
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT id AS node_id, qualified_name AS name, entity_type AS label, file_path FROM nodes WHERE qualified_name = ? OR id = ? LIMIT ?",
                (target, target, top_k),
            )
            return [dict(r, relation="definition") for r in cursor.fetchall()]
        return []

    def clear_repo(self, repo_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM nodes WHERE id LIKE ? OR id LIKE ?", (f"repo:{repo_id}%", f"file:{repo_id}%"))

    def purge_repo(self, repo_id: str) -> dict:
        """Remove a repository from the graph completely (FIX-UI-12).

        Symbol ids are not repo-qualified, so a symbol is deleted only when no
        OTHER repository's file still CONTAINS it (two checkouts of the same
        project share symbol ids). Edges touching deleted nodes go too;
        clear_repo() left them dangling.
        """
        prefix = f"file:{repo_id}:"
        fprefix = f"finding:{repo_id}:"
        sprefix = f"sym:{repo_id}:"
        cur = self.conn.cursor()
        cur.execute(
            "SELECT DISTINCT target_id FROM edges WHERE edge_type = 'CONTAINS' "
            "AND substr(source_id, 1, ?) = ?", (len(prefix), prefix))
        symbols = {r[0] for r in cur.fetchall()}
        shared: set[str] = set()
        if symbols:
            cur.execute(
                "SELECT DISTINCT target_id FROM edges WHERE edge_type = 'CONTAINS' "
                "AND source_id LIKE 'file:%' AND substr(source_id, 1, ?) != ?",
                (len(prefix), prefix))
            shared = {r[0] for r in cur.fetchall()} & symbols
        doomed_symbols = sorted(symbols - shared)
        with self.conn:
            cur.execute(
                "SELECT id FROM nodes WHERE id = ? OR substr(id, 1, ?) = ? OR substr(id, 1, ?) = ? OR substr(id, 1, ?) = ?",
                (f"repo:{repo_id}", len(prefix), prefix, len(fprefix), fprefix, len(sprefix), sprefix))
            own = [r[0] for r in cur.fetchall()] + doomed_symbols
            for i in range(0, len(own), 400):
                batch = own[i:i + 400]
                ph = ",".join("?" * len(batch))
                self.conn.execute(
                    f"DELETE FROM edges WHERE source_id IN ({ph}) OR target_id IN ({ph})", batch + batch)
                self.conn.execute(f"DELETE FROM nodes WHERE id IN ({ph})", batch)
            # CONTAINS edges from this repo's files to symbols another repo still owns
            self.conn.execute("DELETE FROM edges WHERE substr(source_id, 1, ?) = ?", (len(prefix), prefix))
        return {"nodes_deleted": len(own), "shared_symbols_kept": len(shared)}

    def stats(self) -> dict:
        cursor = self.conn.cursor()
        cursor.execute("SELECT count(*) FROM nodes")
        n = cursor.fetchone()[0]
        cursor.execute("SELECT count(*) FROM edges")
        e = cursor.fetchone()[0]
        return {"backend": "sqlite_cte", "total_nodes": n, "total_edges": e}

    def persist(self, path=None):
        pass

    @classmethod
    def load(cls, path):
        return cls(db_path=path)


# Backward compatibility alias
CodeGraphStore = SQLiteGraphStore

