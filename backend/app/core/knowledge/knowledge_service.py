"""Phase 1 orchestrator — Build & Maintain Repository Knowledge (§4).

Runs the full Phase 1 flow:
STEP 1 ingestion → STEP 2 analysis (5 components) → STEP 3 knowledge base
(4 stores). Also exposes incremental updates for changed files only.

Transaction semantics (FIX-013): the repo row is marked 'indexing' before
any write, all DB writes for a full build happen inside one transaction that
flips the status to 'ready' at commit, and failures mark the repo 'failed'
so the next attempt re-runs. Incremental updates merge chunk sets instead
of replacing them (FIX-012) and invalidate Phase 2 caches (FIX-014).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable

from app.core.analysis.builtin_analyzer import run_builtin_analysis
from app.core.analysis.codeql_runner import run_codeql
from app.core.analysis.history_intelligence import analyze_history
from app.core.analysis.quality_predictor import run_quality_prediction
from app.core.analysis.sast_orchestrator import SASTOrchestrator
from app.core.analysis.semgrep_runner import run_semgrep_scan
from app.core.analysis.sonarqube_runner import run_sonarqube
from app.core.ingestion.file_walker import read_file_content, walk_repository
from app.core.ingestion.ingestion_service import IngestionComponent
from app.core.knowledge.graph_builder import get_graph_store
from app.core.storage.sqlite_graph_store import SQLiteGraphStore
from app.core.knowledge.vector_indexer import (
    VectorIndexer, chunk_file, chunk_finding, chunk_issue,
)
from app.core.parsing.ast_extractor import extract_code_intelligence, parse_code_files
from app.db.sqlite_store import SQLiteDatabase
from app.models.evidence import Chunk
from app.models.repository import DeltaSnapshot, RepositorySnapshot
from app.utils.logger import get_logger

logger = get_logger(__name__)


class Phase1Pipeline:
    """Ingest + analyze + index a repository (the §4 Phase 1 flow)."""

    def __init__(self, db: SQLiteDatabase | None = None) -> None:
        from app.config import get_settings

        self.settings = get_settings()
        self.ingestion = IngestionComponent()
        self.graph_store = get_graph_store()
        self.db = db or SQLiteDatabase()
        self.vector_indexer = VectorIndexer(cache_db=self.db)
        self._repo_paths: dict[str, Path] = {}
        # FIX-014: cross-cutting cache invalidation listeners
        self._invalidation_listeners: list[Callable[[str], None]] = []

    # ------------------------------------------------------------- listeners
    def register_invalidation_listener(self, listener: Callable[[str], None]) -> None:
        """FIX-014: subscribe to repo-mutation events (e.g. Phase 2 caches)."""
        self._invalidation_listeners.append(listener)

    def _emit_invalidation(self, repo_id: str) -> None:
        for listener in self._invalidation_listeners:
            try:
                listener(repo_id)
            except Exception as exc:
                logger.warning(f"Invalidation listener raised: {exc}")

    # ---------------------------------------------------------------- full run
    def build_knowledge(
        self,
        repo_url: str,
        branch: str = "main",
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        fetch_github_data: bool = True,
    ) -> dict:
        """Full Phase 1 pipeline run. Returns a summary report.

        FIX-013: either completes fully or leaves a 'failed' marker — partial
        state is never indistinguishable from complete ingestion.
        """
        started = time.monotonic()
        report: dict = {"repo_url": repo_url, "branch": branch, "phases": {}}
        snapshot = None

        if include_patterns is None and exclude_patterns is None:
            # FIX-050: a plain re-index keeps the repository's stored patterns
            # instead of silently wiping them.
            try:
                from app.core.ingestion.github_client import resolve_repo_id

                stored_inc, stored_exc = self._patterns(resolve_repo_id(repo_url))
                include_patterns, exclude_patterns = stored_inc or None, stored_exc or None
            except Exception as exc:  # bookkeeping only; build with defaults
                logger.debug(f"stored patterns unavailable for {repo_url}: {exc}")

        try:
            # ---- STEP 1: ingestion ------------------------------------------------
            t0 = time.monotonic()
            snapshot = self.ingestion.ingest(
                repo_url, branch, include_patterns, exclude_patterns, fetch_github_data)
            repo_path = self.ingestion.repo_path_for(snapshot.repo_id)
            self._repo_paths[snapshot.repo_id] = repo_path
            report["phases"]["ingestion"] = {**snapshot.stats(), "seconds": round(time.monotonic() - t0, 2)}

            # Mark indexing BEFORE any other DB write (FIX-013)
            self.db.upsert_repository(snapshot, report["phases"]["ingestion"],
                                      status="indexing")
            # FIX-INC-01: remember include/exclude patterns so incremental
            # updates (and the scheduled self-audit) apply the same filter.
            self._save_patterns(snapshot.repo_id, include_patterns, exclude_patterns)

            # ---- STEP 2: analysis (5 components) ------------------------------------
            t0 = time.monotonic()
            asts = parse_code_files(repo_path, snapshot.files)
            code_intelligence = extract_code_intelligence(asts)
            report["phases"]["parsing"] = {**code_intelligence.stats(), "seconds": round(time.monotonic() - t0, 2)}

            t0 = time.monotonic()
            findings = SASTOrchestrator(self.db).run_sast_pipeline(
                repo_path, snapshot.files, code_intelligence=code_intelligence, persist_to_db=False)
            findings += run_sonarqube(repo_path, snapshot.repo_id)
            findings += run_codeql(repo_path, snapshot.repo_id)
            # Maintained analyzers (ruff, vulture, radon, gitleaks, pip-audit) —
            # FIX-TOOLS-01; each is optional and never breaks the build.
            try:
                from app.core.analysis.external_tools import run_external_analyzers

                ext_findings, ext_stats = run_external_analyzers(repo_path, snapshot.files)
                findings += ext_findings
                report["phases"]["external_tools"] = ext_stats
            except Exception as exc:
                logger.warning(f"External analyzers skipped ({exc})")
            if __import__("os").environ.get("ENABLE_AUDIT_ANALYSIS", "1") != "0":
                try:
                    from app.core.analysis.audit_analyzer import run_audit_analysis

                    findings += run_audit_analysis(repo_path, snapshot.files).findings
                except Exception as exc:
                    logger.debug(f"Audit analysis skipped ({exc})")

            # Gap analysis (gated — default off)
            if os.environ.get("ENABLE_GAP_ANALYSIS", "0") == "1":
                from app.core.analysis.gap_analyzer import analyze_gaps
                gap_findings = analyze_gaps(repo_path, snapshot.files, code_intelligence)
                findings += gap_findings
                report.setdefault("phases", {})["gap_analysis"] = {
                    "findings": len(gap_findings),
                    "by_type": _count_findings_by(gap_findings, "finding_type"),
                }

            report["phases"]["analysis"] = {
                "findings": len(findings),
                "tools": sorted({f.tool for f in findings}),
                "seconds": round(time.monotonic() - t0, 2),
            }

            t0 = time.monotonic()
            predictions = run_quality_prediction(
                repo_path, snapshot.files, code_intelligence, snapshot.commits, findings)
            report["phases"]["quality_prediction"] = {"files": len(predictions), "seconds": round(time.monotonic() - t0, 2)}

            t0 = time.monotonic()
            history = analyze_history(snapshot.commits, [f.path for f in snapshot.files], findings)
            report["phases"]["history"] = {**history.stats(), "seconds": round(time.monotonic() - t0, 2)}

            # ---- STEP 3: knowledge base (4 stores) -----------------------------------
            t0 = time.monotonic()
            graph_stats = self.graph_store.build_graph(snapshot, code_intelligence, findings)

            # Intent check — MUST run after graph is built, with repo_id scoping (gated — default off)
            if os.environ.get("ENABLE_INTENT_LAYER", "0") == "1":
                from app.core.analysis.intent_checker import load_intent, check_intent
                intent = load_intent(repo_path)
                if intent:
                    intent_findings = check_intent(
                        repo_path, self.graph_store, intent, repo_id=snapshot.repo_id
                    )
                    findings += intent_findings
                    report.setdefault("phases", {})["intent_check"] = {"findings": len(intent_findings)}
                else:
                    report.setdefault("phases", {})["intent_check"] = {
                        "findings": 0,
                        "status": "no architecture.yml — intent layer not checked",
                    }

            chunks = self._build_chunks(snapshot, code_intelligence, findings)
            vector_stats = self.vector_indexer.build_vector_index(snapshot.repo_id, chunks)

            # All DB writes in a single transaction (FIX-013 + FIX-005)
            try:
                self.db.store_files(snapshot.repo_id, snapshot.files)
                self.db.delete_findings_for_repo(snapshot.repo_id)  # FIX-005
                self.db.insert_findings_batch(snapshot.repo_id, findings)
                self.db.delete_quality_predictions_for_repo(snapshot.repo_id)  # FIX-005
                self.db.store_quality_predictions(snapshot.repo_id, predictions)
                self.db.store_commits(snapshot.repo_id, snapshot.commits)
                self.db.store_issues(snapshot.repo_id, snapshot.issues)
                self.db.store_pull_requests(snapshot.repo_id, snapshot.pull_requests)
                self.db.store_documents(snapshot.repo_id, snapshot.documentation)
                full_stats = {
                    "ingestion": report["phases"].get("ingestion", {}),
                    "parsing": report["phases"].get("parsing", {}),
                    "analysis": report["phases"].get("analysis", {}),
                    "quality_prediction": report["phases"].get("quality_prediction", {}),
                    "history": report["phases"].get("history", {}),
                    "knowledge_base": {
                        "graph": graph_stats,
                        "vector": vector_stats,
                    },
                    "findings": len(findings),
                }
                self.db.conn.execute(
                    "UPDATE repositories SET status = 'ready', stats = ? WHERE id = ?",
                    (json.dumps(full_stats), snapshot.repo_id),
                )
                self.db.conn.commit()

                # F2F contract v1: versioned pull ledger (opt-in via REPOINTEL_EVENT_LEDGER=1)
                try:
                    from app.core.bridge.event_ledger import ledger_enabled, record_event

                    if ledger_enabled():
                        _ledger_db = self.db.db_path
                        record_event(
                            _ledger_db, "IndexCompleted", repo_id=snapshot.repo_id,
                            details={"files_count": len(snapshot.files),
                                     "findings_count": len(findings),
                                     "graph": graph_stats},
                        )
                        record_event(
                            _ledger_db, "RepositoryFilesChanged", repo_id=snapshot.repo_id,
                            details={"files_count": len(snapshot.files),
                                     "findings_count": len(findings)},
                        )
                        record_event(
                            _ledger_db, "SymbolGraphChanged", repo_id=snapshot.repo_id,
                            details={"nodes": (graph_stats or {}).get("nodes"),
                                     "edges": (graph_stats or {}).get("edges")},
                        )
                except Exception as exc:
                    logger.debug("event ledger record failed: %s", exc)

                # Event hook: Auto-notify ICE of critical findings if autonomy dial >= 6 or AUTO_INGEST_TO_ICE=1
                if int(os.environ.get("AUTONOMY_LEVEL", "0")) >= 6 or os.environ.get("AUTO_INGEST_TO_ICE", "0") in ("1", "true", "True"):
                    try:
                        from app.core.bridge.ice_client import get_ice_client
                        ice_client = get_ice_client()
                        critical_findings = [
                            f for f in findings
                            if str(getattr(f, "severity", "")).lower() in ("critical", "blocker")
                        ]
                        max_push = int(os.environ.get("ICE_AUTO_INGEST_MAX", "10"))
                        # FIX-ICE-04: findings land in the repo's own ICE case
                        # ("RepoIntel: <repo_id>", created on first write) instead
                        # of the non-existent id f"case_{repo_id}" (always 404).
                        # Events carry no case_id, so ICE does not persist the
                        # same finding a second time.
                        for cf in critical_findings[:max_push]:
                            finding_dict = dict(cf.__dict__) if hasattr(cf, "__dict__") else dict(cf)
                            finding_dict.setdefault("repo_id", snapshot.repo_id)
                            ice_client.sync_ingest_finding(
                                finding=finding_dict, case_id=None, repo_id=snapshot.repo_id)
                            _ev_details = {"message": getattr(cf, "message", ""), "rule_id": getattr(cf, "rule_id", "")}
                            ice_client.sync_emit_repointel_event(
                                event_type="FindingDetected",
                                repo_id=snapshot.repo_id,
                                file_path=getattr(cf, "file_path", None),
                                finding_id=getattr(cf, "id", None) or getattr(cf, "rule_id", None),
                                severity=getattr(cf, "severity", "CRITICAL").upper(),
                                details=_ev_details,
                            )
                            try:
                                from app.core.bridge.event_ledger import ledger_enabled as _le, record_event as _re
                                if _le():
                                    _re(
                                        self.db.db_path, "FindingDetected", repo_id=snapshot.repo_id,
                                        file_path=getattr(cf, "file_path", None),
                                        finding_id=getattr(cf, "id", None) or getattr(cf, "rule_id", None),
                                        severity=getattr(cf, "severity", "CRITICAL").upper(),
                                        details=_ev_details,
                                    )
                            except Exception:
                                pass
                        ice_client.sync_emit_repointel_event(
                            event_type="RepositoryFilesChanged",
                            repo_id=snapshot.repo_id,
                            details={"files_count": len(snapshot.files), "findings_count": len(findings)},
                        )
                        # Replay anything queued while ICE was down (bounded).
                        if not ice_client.breaker_open and ice_client.outbox.size():
                            ice_client.flush_outbox(limit=200)
                    except Exception as exc:
                        logger.debug("Auto-ingest critical findings to ICE deferred: %s", exc)
            except Exception:
                try:
                    self.db.conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

            report["phases"]["knowledge_base"] = {
                "graph": graph_stats, "vector": vector_stats,
                "persisted": "sqlite", "seconds": round(time.monotonic() - t0, 2),
            }
            # persist vector index for cross-process restore (§4.3.2 'Save index')
            self.vector_indexer.persist(snapshot.repo_id)
            self._persist_graph(snapshot.repo_id)
            for record in self.db.list_repositories():
                if record["id"] == snapshot.repo_id and Path(record.get("url") or "").exists():
                    self._repo_paths[snapshot.repo_id] = Path(record["url"]).resolve()

            # FIX-014: notify listeners that this repo's data changed
            self._emit_invalidation(snapshot.repo_id)

            report["repo_id"] = snapshot.repo_id
            report["commit_hash"] = snapshot.commit_hash
            report["total_seconds"] = round(time.monotonic() - started, 2)
            report["status"] = "ready"
            logger.info("phase1_complete", extra={"extra_fields": {
                "repo_id": snapshot.repo_id, "total_seconds": report["total_seconds"],
                "chunks": vector_stats.get("chunks", 0), "findings": len(findings),
            }})
            return report

        except Exception as exc:
            # Best-effort mark as failed (FIX-013)
            repo_id = snapshot.repo_id if snapshot is not None else None
            if repo_id:
                try:
                    self.db.conn.execute(
                        "UPDATE repositories SET status = 'failed' WHERE id = ?", (repo_id,))
                    self.db.conn.commit()
                except Exception:
                    pass
            logger.error("phase1_failed", extra={"extra_fields": {
                "repo_url": repo_url, "error": str(exc)[:300]}})
            raise

    # ------------------------------------------------------------- incremental
    def incremental_update(self, repo_id: str) -> dict:
        """§4.1.5: re-process only changed files since last indexed commit."""
        repo = self.db.get_repository(repo_id)
        if repo is None:
            raise ValueError(f"Unknown repo_id {repo_id} — run build_knowledge first")
        last_commit = repo["last_indexed_commit"]
        repo_url = repo.get("url") or ""
        delta = self.ingestion.incremental_update(repo_id, last_commit, repo_url=repo_url)
        if delta.total_changes == 0 and repo_url:
            candidate_path = self._repo_paths.get(repo_id) or Path(repo_url).resolve()
            if candidate_path.exists() and not (candidate_path / ".git").exists():
                delta = self._filesystem_delta(repo_id, candidate_path, last_commit)
        delta = self._filter_delta(repo_id, delta)
        try:
            from app.core.bridge.event_ledger import ledger_enabled, record_event
            if ledger_enabled():
                record_event(
                    self.db.db_path, "IndexIncremental", repo_id=repo_id,
                    details={"changes": int(delta.total_changes),
                             "last_commit": last_commit},
                )
        except Exception as exc:
            logger.debug("event ledger incremental record failed: %s", exc)
        if delta.total_changes == 0:
            return {"repo_id": repo_id, "changes": 0, "status": "up-to-date"}
        self._apply_delta(repo_id, delta)
        return {
            "repo_id": repo_id, "changes": delta.total_changes,
            "added": len(delta.added), "modified": len(delta.modified),
            "deleted": len(delta.deleted), "renamed": len(delta.renamed),
            "status": "updated",
        }

    # ------------------------------------------------------------- patterns
    def _save_patterns(self, repo_id: str, include: list[str] | None, exclude: list[str] | None) -> None:
        import json as _json

        try:
            row = self.db.conn.execute("SELECT config FROM repositories WHERE id = ?", (repo_id,)).fetchone()
            cfg = _json.loads(row[0]) if row and row[0] else {}
            cfg.update({"include_patterns": list(include or []), "exclude_patterns": list(exclude or [])})
            self.db.conn.execute("UPDATE repositories SET config = ? WHERE id = ?", (_json.dumps(cfg), repo_id))
            self.db.conn.commit()
        except Exception as exc:  # never fail a build over bookkeeping
            logger.warning(f"could not store patterns for {repo_id}: {exc}")

    def _patterns(self, repo_id: str) -> tuple[list[str], list[str]]:
        import json as _json

        try:
            row = self.db.conn.execute("SELECT config FROM repositories WHERE id = ?", (repo_id,)).fetchone()
            cfg = _json.loads(row[0]) if row and row[0] else {}
        except Exception:
            cfg = {}
        return list(cfg.get("include_patterns") or []), list(cfg.get("exclude_patterns") or [])

    def _filter_delta(self, repo_id: str, delta: DeltaSnapshot) -> DeltaSnapshot:
        """Drop changes the repository's patterns exclude, and turn already-
        indexed files that are now excluded into deletions (so a generated
        dump that slipped in is removed on the next update)."""
        from fnmatch import fnmatch

        from app.core.ingestion.file_walker import DEFAULT_EXCLUDES, _is_excluded

        include, exclude = self._patterns(repo_id)
        excludes = list(DEFAULT_EXCLUDES) + exclude

        def keep(path: str) -> bool:
            p = path.replace("\\", "/")
            if _is_excluded(p, excludes):
                return False
            return not include or any(fnmatch(p, pat) for pat in include)

        from app.models.repository import FileChange

        stale: list[FileChange] = []
        if hasattr(self.db, "get_indexed_file_hashes"):
            for path in self.db.get_indexed_file_hashes(repo_id):
                if not keep(path):
                    stale.append(FileChange(path=path, status="D"))
        deleted = {c.path for c in delta.deleted}
        return DeltaSnapshot(
            repo_id=delta.repo_id,
            added=[c for c in delta.added if keep(c.path)],
            modified=[c for c in delta.modified if keep(c.path)],
            deleted=list(delta.deleted) + [c for c in stale if c.path not in deleted],
            renamed=[c for c in delta.renamed if keep(c.path)],
            from_commit=delta.from_commit, to_commit=delta.to_commit,
        )

    def _filesystem_delta(self, repo_id: str, repo_path: Path, last_commit: str) -> DeltaSnapshot:
        """Fallback incremental change detection for non-git local directories."""
        from app.models.repository import FileChange

        if not hasattr(self.db, "get_indexed_file_hashes"):
            return DeltaSnapshot(repo_id=repo_id, from_commit=last_commit, to_commit=last_commit)
        stored = self.db.get_indexed_file_hashes(repo_id)
        current_files = walk_repository(repo_path)
        current_by_path = {f.path: f for f in current_files}
        added: list[FileChange] = []
        modified: list[FileChange] = []
        deleted: list[FileChange] = []
        for path, rec in current_by_path.items():
            if path not in stored:
                added.append(FileChange(path=path, status="A"))
            else:
                old_hash, old_size = stored[path]
                hash_changed = bool(old_hash) and not old_hash.startswith("ast:") and old_hash != rec.content_hash
                if int(old_size) != int(rec.size_bytes) or hash_changed:
                    modified.append(FileChange(path=path, status="M"))
        for old_path in stored:
            if old_path not in current_by_path:
                deleted.append(FileChange(path=old_path, status="D"))
        return DeltaSnapshot(
            repo_id=repo_id,
            added=added,
            modified=modified,
            deleted=deleted,
            from_commit=last_commit,
            to_commit=last_commit,
        )

    def _apply_delta(self, repo_id: str, delta: DeltaSnapshot) -> None:
        """Merge-delta semantics (FIX-012): keep existing chunks, replace
        changed files' chunks, drop deleted files' chunks — never wipe the
        whole index with only the delta's files."""
        repo_path = self._repo_paths.get(repo_id) or self.ingestion.repo_path_for(repo_id)
        if repo_path is None:
            raise RuntimeError(f"Cannot apply delta for {repo_id}: repo path unknown")

        if repo_id not in self.vector_indexer.chunks_by_repo:
            self.restore_knowledge(repo_id)

        # Step 1: which file paths are touched / deleted by the delta
        # Etch Detail 3: filter out files whose AST fingerprint has not changed
        from app.core.ingestion.incremental import filter_structurally_modified_files
        structurally_modified = filter_structurally_modified_files(repo_path, delta.modified, self.db, repo_id)
        touched_paths: set[str] = set()
        deleted_paths: set[str] = set()
        for change in (delta.added + structurally_modified):
            touched_paths.add(change.path)
        for change in delta.deleted:
            deleted_paths.add(change.path)
        for change in delta.renamed:
            touched_paths.add(change.path)          # new path
            if getattr(change, "old_path", None):
                deleted_paths.add(change.old_path)  # old path is gone

        # Step 2: walk the working tree for FileRecords of touched files
        all_files = walk_repository(repo_path) if repo_path.exists() else []
        touched_files = [f for f in all_files if f.path in touched_paths]

        # Step 3: reparse + reanalyze only touched files
        asts = parse_code_files(repo_path, touched_files)
        code_intelligence = extract_code_intelligence(asts)
        findings = run_builtin_analysis(repo_path, touched_files, code_intelligence)
        findings += run_semgrep_scan(repo_path, files=sorted(touched_paths))
        # External analyzers scoped to the touched files (FIX-TOOLS-01): their
        # rows are replaced below together with the other touched-file rows.
        try:
            from app.core.analysis.external_tools import run_external_analyzers

            findings += run_external_analyzers(repo_path, touched_files)[0]
        except Exception as exc:
            logger.warning(f"External analyzers skipped in incremental update ({exc})")

        # Step 4: MERGE with existing chunks — do not replace the index
        existing_chunks = list(self.vector_indexer.chunks_by_repo.get(repo_id, []))
        removed = 0
        surviving: list[Chunk] = []
        for c in existing_chunks:
            if c.file_path in deleted_paths or c.file_path in touched_paths:
                removed += 1
                continue
            surviving.append(c)

        new_chunks = self._chunks_for_files(
            repo_id, repo_path, touched_files, code_intelligence, findings)
        merged = surviving + new_chunks

        # Step 4.5: Update the Graph Store incrementally
        all_affected_paths = sorted(touched_paths | deleted_paths)
        if hasattr(self.graph_store, "remove_file_graph") and hasattr(self.graph_store, "insert_partial_graph"):
            self.graph_store.remove_file_graph(repo_id, all_affected_paths)
            if touched_files or deleted_paths:
                # FIX-GRAPH-01: resolve CALLS/IMPORTS edges against the WHOLE repository.
                # remove_file_graph drops every edge touching the changed files' old nodes,
                # including calls INTO them from unchanged files, and symbol ids carry line
                # numbers, so they change whenever a file shifts. Resolving only the touched
                # files lost those inbound edges (and calls from touched files into unchanged
                # ones): impact analysis on ICE's _emit_event found 1 caller module of 16.
                # Parsing is cheap next to analysis and embedding, which stay touched-only.
                graph_ci = code_intelligence
                if len(all_files) > len(touched_files):
                    try:
                        graph_ci = extract_code_intelligence(parse_code_files(repo_path, all_files))
                    except Exception as exc:  # degrade to the touched-only graph, never fail the update
                        logger.warning(f"Whole-repo call resolution skipped ({exc})")
                self.graph_store.insert_partial_graph(repo_id, touched_files, graph_ci, findings)
            logger.info("incremental_graph_updated", extra={"extra_fields": {
                "touched": len(touched_paths), "deleted": len(deleted_paths)
            }})
        else:
            logger.warning("Graph store does not support incremental updates; skipping graph sync.")

        # Step 5: rebuild the vector index over the merged set
        if merged:
            self.vector_indexer.build_vector_index(repo_id, merged)
        else:
            self.vector_indexer.indexes.pop(repo_id, None)
            self.vector_indexer.chunks_by_repo[repo_id] = []

        # Step 6: findings + file index — delete only rows for touched/deleted files
        self.db.delete_findings_by_files(repo_id, sorted(touched_paths | deleted_paths))
        self.db.insert_findings_batch(repo_id, findings)
        if deleted_paths and hasattr(self.db, "delete_files_by_paths"):
            self.db.delete_files_by_paths(repo_id, sorted(deleted_paths))
        if touched_files and hasattr(self.db, "upsert_files"):
            self.db.upsert_files(repo_id, touched_files)

        # Step 7: update the last indexed commit
        self.db.conn.execute(
            "UPDATE repositories SET last_indexed_commit = ?, status='ready' WHERE id = ?",
            (delta.to_commit, repo_id))
        self.db.conn.commit()

        # Step 8: persist the merged index + graph
        self.vector_indexer.persist(repo_id)
        self._persist_graph(repo_id)

        # FIX-014: notify listeners (Phase 2 caches must drop stale data)
        self._emit_invalidation(repo_id)

        logger.info("incremental_delta_applied", extra={"extra_fields": {
            "repo_id": repo_id,
            "chunks_surviving": len(surviving),
            "chunks_new": len(new_chunks),
            "chunks_removed": removed,
            "files_touched": len(touched_paths),
            "files_deleted": len(deleted_paths),
        }})

    # ---------------------------------------------------------------- internals
    def _persist_graph(self, repo_id: str) -> None:
        """Persist the embedded graph so a fresh process can restore it."""
        if hasattr(self.graph_store, "persist"):
            path = self.settings.data_dir / f"{repo_id}.graph.pkl"
            try:
                self.graph_store.persist(path)
            except Exception:
                pass

    def delete_repository(self, repo_id: str, delete_files: bool = False) -> dict:
        """Remove a repository and everything derived from it (FIX-UI-12):
        relational rows, graph nodes/edges, vector index, graph snapshot and
        in-memory caches. With delete_files=True the checked-out source is
        removed too, but ONLY when it is a clone under <data_dir>/repos and no
        other registered repository points at the same folder. A user's own
        local folder is never deleted."""
        import shutil

        record = self.db.get_repository(repo_id)
        if record is None:
            raise ValueError(f"Repository {repo_id} not found")
        report: dict = {"repo_id": repo_id, "name": record.get("name")}

        def _resolve(url: str):
            if not url:
                return None
            for cand in (Path(url), self.settings.data_dir.parent / url, self.settings.data_dir / url):
                try:
                    if cand.exists():
                        return cand.resolve()
                except OSError:
                    continue
            return None

        src = _resolve(record.get("url") or "")  # before the row disappears

        if hasattr(self.graph_store, "purge_repo"):
            report["graph"] = self.graph_store.purge_repo(repo_id)
        elif hasattr(self.graph_store, "clear_repo"):
            self.graph_store.clear_repo(repo_id)
        report["rows"] = self.db.delete_repository(repo_id)

        removed_files = []
        self.vector_indexer.indexes.pop(repo_id, None)
        faiss_dir = self.settings.faiss_dir
        for name in (f"{repo_id}.index.npy", f"{repo_id}_chunks.json",
                     f"{repo_id}_manifest.json", f"{repo_id}.faiss"):
            p = faiss_dir / name
            if p.exists():
                p.unlink()
                removed_files.append(str(p))
        snap = self.settings.data_dir / f"{repo_id}.graph.pkl"
        if snap.exists():
            snap.unlink()
            removed_files.append(str(snap))
        report["index_files_removed"] = removed_files
        self._repo_paths.pop(repo_id, None)

        report["source_deleted"] = False
        if delete_files and src is not None:
            clones = (self.settings.data_dir / "repos").resolve()
            shared = any(_resolve(r.get("url") or "") == src
                         for r in self.db.list_repositories() if r.get("id") != repo_id)
            if src.is_relative_to(clones) and src != clones and not shared:
                shutil.rmtree(src, ignore_errors=True)
                report["source_deleted"] = True
            else:
                report["source_kept_reason"] = (
                    "shared with another registered repository" if shared
                    else "not a clone under data/repos (your own folders are never deleted)")
        return report

    def restore_knowledge(self, repo_id: str) -> bool:
        """Reload persisted knowledge base (vector + graph) for a repo."""
        if repo_id in self.vector_indexer.indexes:
            return True  # already loaded
        ok = self.vector_indexer.restore(repo_id)
        if ok and hasattr(self.graph_store, "load"):
            graph_path = self.settings.data_dir / f"{repo_id}.graph.pkl"
            if graph_path.exists():
                try:
                    restored = self.graph_store.load(graph_path)
                    if hasattr(restored, "graph"):
                        self.graph_store.graph = restored.graph
                        if hasattr(self.graph_store, "_rebuild_indexes"):
                            self.graph_store._rebuild_indexes()
                except Exception:
                    pass
        if ok:
            record = self.db.get_repository(repo_id)
            if record:
                url = record.get("url") or ""
                p = Path(url)
                if p.exists():
                    self._repo_paths[repo_id] = p.resolve()
                elif (self.settings.data_dir.parent / url).exists():
                    self._repo_paths[repo_id] = (self.settings.data_dir.parent / url).resolve()
                elif (self.settings.data_dir / url).exists():
                    self._repo_paths[repo_id] = (self.settings.data_dir / url).resolve()
                elif (self.settings.repos_dir / p.name).exists():
                    self._repo_paths[repo_id] = (self.settings.repos_dir / p.name).resolve()
                else:
                    clone = self.settings.repos_dir / repo_id
                    if (clone / ".git").exists():
                        self._repo_paths[repo_id] = clone
        return ok

    # ------------------------------------------------------------------ chunks
    def _build_chunks(self, snapshot: RepositorySnapshot, code_intelligence, findings) -> list[Chunk]:
        """Chunk all sources: code (by symbol), docs, issues, PRs, findings."""
        repo_path = self._repo_paths.get(snapshot.repo_id)
        symbols = code_intelligence.symbols
        chunks: list[Chunk] = []

        for file in snapshot.files:
            if file.category in ("binary", "vendored", "data"):
                continue
            content, ok = read_file_content(repo_path, file.path)
            if not ok or not content.strip():
                continue
            chunks.extend(chunk_file(snapshot.repo_id, file, content, symbols))

        for issue in snapshot.issues:
            chunks.append(chunk_issue(snapshot.repo_id, issue))
        for pr in snapshot.pull_requests:
            chunks.append(chunk_issue(snapshot.repo_id, pr))
        for finding in findings:
            chunks.append(chunk_finding(snapshot.repo_id, finding, repo_path=repo_path))

        return chunks

    def _build_chunks_for(self, repo_id, files, code_intelligence, findings):
        return self._chunks_for_files(repo_id, self._repo_paths.get(repo_id), files,
                                      code_intelligence, findings)

    def _chunks_for_files(self, repo_id, repo_path, files, code_intelligence, findings):
        symbols = code_intelligence.symbols
        chunks: list[Chunk] = []
        for file in files:
            if file.category in ("binary", "vendored", "data"):
                continue
            content, ok = read_file_content(repo_path, file.path) if repo_path else ("", False)
            if not ok or not content.strip():
                continue
            chunks.extend(chunk_file(repo_id, file, content, symbols))
        for finding in findings:
            chunks.append(chunk_finding(repo_id, finding, repo_path=repo_path))
        return chunks

    # -------------------------------------------------------------- health info
    def health(self) -> dict:
        return {
            "graph_store": type(self.graph_store).__name__,
            "vector_index": self.vector_indexer.stats(),
            "repositories": self.db.list_repositories(),
        }


def _count_findings_by(findings: list, attr: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in findings:
        k = getattr(f, attr, "unknown") or "unknown"
        out[k] = out.get(k, 0) + 1
    return out
