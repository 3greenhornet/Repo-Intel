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

    def get_impact_analysis(self, repo_id: str, symbol_name: str, max_depth: int = 5) -> list[dict]:
        rows = self.trace_impact_radius(symbol_name, max_depth=max_depth)
        if not repo_id:
            return rows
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

