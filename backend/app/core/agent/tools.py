"""Tool registry + executor for the RepoIntel Investigator agent.
Each tool wraps an existing RepoIntel function. The registry exports:
TOOL_SCHEMAS — list of {name, description, params} for the planner prompt
ToolExecutor — class with .execute(name, args, repo_id) -> dict
"""
from __future__ import annotations

import logging
from typing import Any

from app.models.evidence import Evidence, GraphIntent

logger = logging.getLogger(__name__)

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "search_code",
        "description": "Search the repository for code chunks matching a query. "
        "Returns chunks with file path, line range, content, and score.",
        "params": {"query": "string", "top_k": "integer (default 5)"},
    },
    {
        "name": "get_findings",
        "description": "List static-analysis findings (bugs, vulnerabilities, smells). "
        "Optionally filter by severity: blocker, critical, major, minor, info.",
        "params": {"severity": "string | null"},
    },
    {
        "name": "get_callers",
        "description": "Find functions that call the given symbol.",
        "params": {"symbol": "string"},
    },
    {
        "name": "get_impact",
        "description": "Find everything that breaks if the given symbol changes "
        "(transitive callers).",
        "params": {"symbol": "string"},
    },
    {
        "name": "get_architecture",
        "description": "Get a repository structure summary: file count, function count, "
        "class count, call-edge count, top hub symbols.",
        "params": {},
    },
    {
        "name": "check_relations",
        "description": "Check entailment/contradiction between evidence chunks from "
        "previous search_code calls. Pass the evidence IDs.",
        "params": {"evidence_ids": "array of string"},
    },
    {
        "name": "get_project_goals",
        "description": "Query active project goals, intent kinds, and clarity levels (1-4) from ICE "
        "to understand developer intent and prevent false alarms on early code.",
        "params": {"case_id": "string (optional)"},
    },
    {
        "name": "query_ice_hypotheses",
        "description": "Query competing explanations, hypotheses, and contradictions from ICE "
        "for this investigation.",
        "params": {"case_id": "string (optional)"},
    },
    {
        "name": "report_finding_to_ice",
        "description": "Push a confirmed finding, bug, or vulnerability into ICE's investigation "
        "graph as evidence.",
        "params": {"rule_id": "string", "message": "string", "file_path": "string", "severity": "string"},
    },
    {
        "name": "ask_ice_advice",
        "description": "Ask ICE for recommended next steps based on goal clarity level and "
        "codebase maturity.",
        "params": {"goal": "string", "clarity_level": "integer (1-4)"},
    },
    {
        "name": "consult_learn_harness",
        "description": "Query educational LearnHarness insights, architectural lessons, and invariants imported in ICE.",
        "params": {"data_dir": "string (optional)", "max_sessions": "integer (optional)"},
    },
    {
        "name": "get_socratic_guidance",
        "description": "Ask ICE's CodeUnderstandingEngine for progressive Socratic hints and architectural walkthrough for a codebase topic.",
        "params": {"topic": "string", "case_id": "string (optional)"},
    },
    {
        "name": "read_file_lines",
        "description": "Read a specific 1-indexed line window from a repository file without loading the entire file.",
        "params": {"file_path": "string", "start_line": "integer (default 1)", "end_line": "integer (default 120)"},
    },
    {
        "name": "search_exact",
        "description": "Fast regex or literal grep across indexed repository files, returning file, line number, and line text.",
        "params": {"pattern": "string", "path_prefix": "string (optional)", "max_matches": "integer (default 30)"},
    },
    {
        "name": "get_file_outline",
        "description": "Return functions, classes, and symbol signatures inside one file from the code graph or AST parser.",
        "params": {"file_path": "string"},
    },
    {
        "name": "run_targeted_tests",
        "description": "Run pytest on a bounded test file or keyword inside the repository.",
        "params": {"test_path": "string (optional)", "keyword": "string (optional)", "timeout": "integer (default 30)"},
    },
    {
        "name": "finish",
        "description": "Stop investigating and emit the final report. "
        "The report must cite file:line for every claim.",
        "params": {"report": "string"},
    },
]


def agent_tests_enabled() -> bool:
    """run_targeted_tests executes the repository's own code (conftest.py,
    imports, fixtures). Off unless AGENT_RUN_TESTS=1 (FIX-SEC-01)."""
    import os

    return os.getenv("AGENT_RUN_TESTS", "0").strip().lower() in ("1", "true", "yes")


def render_tool_list() -> str:
    lines = []
    for t in TOOL_SCHEMAS:
        if t["name"] == "run_targeted_tests" and not agent_tests_enabled():
            continue
        params = ", ".join(f"{k}: {v}" for k, v in t["params"].items()) or "none"
        lines.append(f"- {t['name']}({params}): {t['description']}")
    return "\n".join(lines)


class ToolExecutor:
    """Executes one tool call against the loaded RepoIntel pipelines."""

    def __init__(self, phase1, phase2) -> None:
        self.phase1 = phase1
        self.phase2 = phase2
        self.evidence_cache: dict[str, Evidence] = {}

    def execute(self, name: str, args: dict[str, Any], repo_id: str) -> dict[str, Any]:
        if name == "search_code":
            return self._search_code(repo_id, str(args.get("query", "")), int(args.get("top_k", 5)))
        if name == "get_findings":
            return self._get_findings(repo_id, args.get("severity"))
        if name == "get_callers":
            return self._get_callers(repo_id, str(args.get("symbol", "")))
        if name == "get_impact":
            return self._get_impact(repo_id, str(args.get("symbol", "")))
        if name == "get_architecture":
            return self._get_architecture(repo_id)
        if name == "check_relations":
            return self._check_relations(args.get("evidence_ids", []))
        if name == "get_project_goals":
            from app.core.bridge.ice_client import get_ice_client
            client = get_ice_client()
            return {"goals": client.sync_get_active_goals(case_id=args.get("case_id", "case_default"))}
        if name == "query_ice_hypotheses":
            from app.core.bridge.ice_client import get_ice_client
            client = get_ice_client()
            return {"hypotheses": client.sync_get_hypotheses(case_id=args.get("case_id", "case_default"))}
        if name == "report_finding_to_ice":
            from app.core.bridge.ice_client import get_ice_client
            client = get_ice_client()
            return client.sync_ingest_finding(
                finding=args, case_id=args.get("case_id", "case_default"), repo_id=repo_id)
        if name == "ask_ice_advice":
            from app.core.bridge.ice_client import get_ice_client
            client = get_ice_client()
            return client.sync_advise_next_step(
                statement=args.get("goal", ""),
                clarity_level=int(args.get("clarity_level", 2)),
                case_id=args.get("case_id", "case_default"),
            )
        if name == "consult_learn_harness":
            from app.core.bridge.ice_client import get_ice_client
            client = get_ice_client()
            return client.sync_import_learnharness(
                data_dir=args.get("data_dir"),
                max_sessions=int(args.get("max_sessions", 5)),
            )
        if name == "get_socratic_guidance":
            from app.core.bridge.ice_client import get_ice_client
            client = get_ice_client()
            return client.sync_get_socratic_walkthrough(
                topic=str(args.get("topic", "")),
                case_id=str(args.get("case_id", "case_default")),
            )
        if name == "read_file_lines":
            return self._read_file_lines(
                repo_id,
                str(args.get("file_path", "")),
                int(args.get("start_line", 1)),
                int(args.get("end_line", 120)),
            )
        if name == "search_exact":
            return self._search_exact(
                repo_id,
                str(args.get("pattern", "")),
                str(args.get("path_prefix", "")),
                int(args.get("max_matches", 30)),
            )
        if name == "get_file_outline":
            return self._get_file_outline(repo_id, str(args.get("file_path", "")))
        if name == "run_targeted_tests":
            return self._run_targeted_tests(
                repo_id,
                str(args.get("test_path", "")),
                str(args.get("keyword", "")),
                int(args.get("timeout", 30)),
            )
        if name == "finish":
            return {"report": str(args.get("report", ""))}
        raise ValueError(f"Unknown tool: {name}")

    def _search_code(self, repo_id: str, query: str, top_k: int) -> dict[str, Any]:
        try:
            step4 = self.phase2.retrieval.execute_step_4(repo_id, query, top_k=top_k)
        except Exception as exc:
            logger.warning("search_code failed: %s", exc)
            return {"evidence": [], "error": str(exc)[:200]}
        out = []
        for ev in step4.evidence:
            self.evidence_cache[ev.chunk.id] = ev
            out.append({
                "id": ev.chunk.id,
                "file": ev.chunk.file_path,
                "lines": f"{ev.chunk.start_line}-{ev.chunk.end_line}",
                "content": ev.chunk.content[:600],
                "score": round(float(ev.score), 3),
            })
        return {"evidence": out}

    def _get_findings(self, repo_id: str, severity: str | None) -> dict[str, Any]:
        try:
            rows = self.phase1.db.get_findings(repo_id, severity=severity, limit=20)
        except Exception as exc:
            logger.warning("get_findings failed: %s", exc)
            return {"findings": [], "error": str(exc)[:200]}
        return {
            "findings": [
                {
                    "id": r["id"],
                    "severity": r["severity"],
                    "rule": r["rule_id"],
                    "file": r["file_path"],
                    "line": r["line_start"],
                    "message": (r["message"] or "")[:200],
                    "type": r["finding_type"],
                }
                for r in rows
            ]
        }

    def _get_callers(self, repo_id: str, symbol: str) -> dict[str, Any]:
        try:
            intent = GraphIntent(type="callers", target=symbol)
            records = self.phase1.graph_store.graph_search(repo_id, intent, depth=3, top_k=10)
        except Exception as exc:
            logger.warning("get_callers failed: %s", exc)
            return {"callers": [], "error": str(exc)[:200]}

        if records:
            return {"callers": records}

        # Disambiguate "symbol exists but has no callers" from "symbol not found"
        try:
            lookup = self.phase1.graph_store.graph_search(
                repo_id, GraphIntent(type="symbol_lookup", target=symbol), top_k=5)
        except Exception:
            lookup = []

        if lookup:
            label = (lookup[0].get("label") or lookup[0].get("entity_type") or "symbol").lower()
            return {
                "callers": [],
                "note": (
                    f"'{symbol}' exists in the code graph as a {label} but has no "
                    f"CALLS edges. It is likely a variable, constant, or entry-point "
                    f"function. Try search_code to find its usages instead."
                ),
            }
        return {
            "callers": [],
            "note": (
                f"'{symbol}' was not found in the code graph. Check the spelling, "
                f"or try search_code with a keyword description of what it does."
            ),
        }

    def _get_impact(self, repo_id: str, symbol: str) -> dict[str, Any]:
        try:
            records = self.phase1.graph_store.get_impact_analysis(repo_id, symbol)
        except Exception as exc:
            logger.warning("get_impact failed: %s", exc)
            return {"impacted": [], "error": str(exc)[:200]}

        if records:
            return {"impacted": records[:20]}

        try:
            lookup = self.phase1.graph_store.graph_search(
                repo_id, GraphIntent(type="symbol_lookup", target=symbol), top_k=5)
        except Exception:
            lookup = []

        if lookup:
            label = (lookup[0].get("label") or lookup[0].get("entity_type") or "symbol").lower()
            return {
                "impacted": [],
                "note": (
                    f"'{symbol}' exists as a {label} but has no upstream CALLS paths. "
                    f"It may be a leaf function or a variable. Try get_callers "
                    f"or search_code to find its relationships."
                ),
            }
        return {
            "impacted": [],
            "note": (
                f"'{symbol}' not found in the code graph. Verify the name or use "
                f"search_code to locate it first."
            ),
        }

    def _get_architecture(self, repo_id: str) -> dict[str, Any]:
        try:
            return self.phase1.graph_store.get_architecture_summary(repo_id)
        except Exception as exc:
            logger.warning("get_architecture failed: %s", exc)
            return {"error": str(exc)[:200]}

    def _check_relations(self, evidence_ids: list[str]) -> dict[str, Any]:
        evidence = [self.evidence_cache[eid] for eid in evidence_ids if eid in self.evidence_cache]
        if len(evidence) < 2:
            return {
                "relations": [],
                "note": "need at least 2 valid evidence IDs from search_code",
            }
        try:
            relations = self.phase2.nli.score_nli(evidence)
        except Exception as exc:
            logger.warning("check_relations failed: %s", exc)
            return {"relations": [], "error": str(exc)[:200]}
        return {
            "relations": [
                {
                    "a": r.evidence_a,
                    "b": r.evidence_b,
                    "relation": r.relation,
                    "confidence": round(float(r.confidence), 3),
                }
                for r in relations
            ]
        }

    def _resolve_repo_root(self, repo_id: str):
        from pathlib import Path

        root = None
        if hasattr(self.phase1, "_repo_paths"):
            root = self.phase1._repo_paths.get(repo_id)
        if root is None and hasattr(self.phase1, "ingestion"):
            root = self.phase1.ingestion.repo_path_for(repo_id)
        if root is None and hasattr(self.phase1, "db"):
            rec = self.phase1.db.get_repository(repo_id)
            if rec and rec.get("url"):
                p = Path(rec["url"])
                if p.exists():
                    root = p
        return Path(root).resolve() if root and Path(root).exists() else None

    def _safe_repo_file(self, repo_id: str, rel_path: str):
        from pathlib import Path

        root = self._resolve_repo_root(repo_id)
        if root is None:
            return None, "Repository root not available on local disk"
        clean = (rel_path or "").strip().lstrip("/\\")
        if not clean:
            return None, "file_path is required"
        candidate = (root / Path(clean)).resolve()
        if not candidate.is_relative_to(root):
            return None, "Access denied: path escapes repository root"
        if not candidate.is_file():
            return None, f"File not found: {clean}"
        return candidate, None

    def _read_file_lines(self, repo_id: str, file_path: str, start_line: int, end_line: int) -> dict[str, Any]:
        target, err = self._safe_repo_file(repo_id, file_path)
        if err:
            return {"error": err}
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        start = max(1, min(int(start_line), max(1, total)))
        end = max(start, min(int(end_line), start + 249, total)) if total else 0
        window = [
            {"line": idx, "text": lines[idx - 1]}
            for idx in range(start, end + 1)
        ] if total else []
        return {
            "file": file_path,
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "lines": window,
        }

    def _search_exact(self, repo_id: str, pattern: str, path_prefix: str = "", max_matches: int = 30) -> dict[str, Any]:
        import re as _re

        root = self._resolve_repo_root(repo_id)
        if root is None:
            return {"matches": [], "error": "Repository root not available on local disk"}
        if not (pattern or "").strip():
            return {"matches": [], "error": "pattern is required"}
        cap = max(1, min(int(max_matches), 100))
        try:
            rx = _re.compile(pattern)
        except _re.error:
            rx = _re.compile(_re.escape(pattern))

        prefix = (path_prefix or "").replace("\\", "/").lstrip("/")
        # FIX-MCP-03: search the INDEXED files (the tool's contract) from the files table instead of
        # re-walking and re-hashing the whole tree on every call (~10 s for 470 files on this laptop).
        # Falls back to a walk when the repo has no file index.
        indexed: dict = {}
        try:
            indexed = self.phase1.db.get_indexed_file_hashes(repo_id) or {}
        except Exception:
            indexed = {}
        if indexed:
            listing = sorted((p, size) for p, (_h, size) in indexed.items())
        else:
            from app.core.ingestion.file_walker import walk_repository

            listing = [(r.path, r.size_bytes) for r in walk_repository(root)]
        matches: list[dict[str, Any]] = []
        for path, size in listing:
            rel = path.replace("\\", "/")
            if prefix and not rel.startswith(prefix):
                continue
            fpath = root / rel
            if size > 512_000 or not fpath.is_file():
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for line_no, line in enumerate(content.splitlines(), start=1):
                if rx.search(line):
                    matches.append({"file": rel, "line": line_no, "text": line[:240]})
                    if len(matches) >= cap:
                        return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}

    def _get_file_outline(self, repo_id: str, file_path: str) -> dict[str, Any]:
        target, err = self._safe_repo_file(repo_id, file_path)
        if err:
            return {"symbols": [], "error": err}
        rel = file_path.replace("\\", "/").lstrip("/")
        # 1. Try existing graph_store symbols first
        try:
            gs = self.phase1.graph_store
            if hasattr(gs, "conn"):
                rows = gs.conn.execute(
                    "SELECT id, qualified_name, entity_type, file_path FROM nodes "
                    "WHERE file_path = ? ORDER BY id",
                    (rel,),
                ).fetchall()
                if rows:
                    repo_sym_ids = (
                        gs._repo_symbol_ids(repo_id)
                        if hasattr(gs, "_repo_symbol_ids") else None
                    )
                    out = []
                    for r in rows:
                        if repo_sym_ids is not None and r["id"] not in repo_sym_ids:
                            continue
                        parts = str(r["id"]).split("::")
                        line = int(parts[-1]) if len(parts) >= 3 and parts[-1].isdigit() else None
                        out.append({
                            "name": r["qualified_name"],
                            "type": r["entity_type"],
                            "line": line,
                        })
                    if out:
                        return {"file": rel, "symbols": out, "source": "graph_store"}
        except Exception:
            pass
        # 2. Fallback: parse on demand via AST extractor
        try:
            from app.core.parsing.ast_extractor import (
                extract_code_intelligence,
                parse_code_files,
            )
            from app.core.ingestion.file_walker import detect_language
            from app.models.repository import FileRecord
            from app.utils.time import utc_now

            root = self._resolve_repo_root(repo_id)
            lang = detect_language(target)
            rec = FileRecord(
                path=rel, category="code", language=lang,
                size_bytes=target.stat().st_size, content_hash="", last_modified=utc_now(),
            )
            asts = parse_code_files(root, [rec])
            intel = extract_code_intelligence(asts)
            if intel.symbols:
                return {
                    "file": rel,
                    "symbols": [
                        {
                            "name": s.name,
                            "type": s.type,
                            "line": s.location.start_line,
                            "end_line": s.location.end_line,
                            "signature": s.signature,
                        }
                        for s in intel.symbols
                    ],
                    "source": "ast",
                }
        except Exception as exc:
            logger.debug("AST extractor outline failed for %s: %s", rel, exc)
        # 3. Lightweight Python ast fallback for self-contained outlines
        if rel.lower().endswith(".py"):
            try:
                import ast as _ast

                tree = _ast.parse(target.read_text(encoding="utf-8", errors="ignore"))
                syms = []
                for node in _ast.iter_child_nodes(tree):
                    if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
                        syms.append({
                            "name": node.name,
                            "type": "class" if isinstance(node, _ast.ClassDef) else "function",
                            "line": node.lineno,
                            "end_line": getattr(node, "end_lineno", node.lineno),
                        })
                return {"file": rel, "symbols": syms, "source": "python-ast"}
            except Exception as exc:
                return {"file": rel, "symbols": [], "error": str(exc)[:200]}
        return {"file": rel, "symbols": [], "source": "ast"}

    def _run_targeted_tests(
        self,
        repo_id: str,
        test_path: str = "",
        keyword: str = "",
        timeout: int = 30,
    ) -> dict[str, Any]:
        import subprocess
        import sys
        from pathlib import Path

        import os
        import shutil
        import tempfile

        if not agent_tests_enabled():
            return {"passed": False, "error": "run_targeted_tests is disabled (set AGENT_RUN_TESTS=1 to allow "
                    "the agent to execute this repository's tests)"}
        root = self._resolve_repo_root(repo_id)
        if root is None:
            return {"passed": False, "error": "Repository root not available on local disk"}
        rec = self.phase1.db.get_repository(repo_id) if hasattr(self.phase1, "db") else None
        url = str((rec or {}).get("url") or "")
        if url.lower().startswith(("http://", "https://", "git@")) and os.getenv(
                "AGENT_RUN_TESTS_REMOTE", "0").strip().lower() not in ("1", "true", "yes"):
            return {"passed": False, "error": "refusing to execute code from a repository cloned from a remote URL "
                    "(set AGENT_RUN_TESTS_REMOTE=1 if you trust it)"}
        cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
        if test_path.strip():
            clean = test_path.strip().lstrip("/\\")
            cand = (root / Path(clean)).resolve()
            if not cand.is_relative_to(root):
                return {"passed": False, "error": "Access denied: test_path escapes repository root"}
            if not cand.exists():
                return {"passed": False, "error": f"Test path not found: {clean}"}
            cmd.append(str(cand))
        if keyword.strip():
            cmd.extend(["-k", keyword.strip()[:120]])
        # Run in a throw-away copy with a scrubbed environment: the tests cannot
        # modify the repository and never see API keys or tokens.
        keep = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
                "HOME", "USERPROFILE", "LANG", "LC_ALL", "PYTHONIOENCODING")
        env = {k: v for k, v in os.environ.items() if k.upper() in keep}
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1"})
        skip = shutil.ignore_patterns(".git", ".venv", "venv", "node_modules", "__pycache__", ".tox",
                                      ".mypy_cache", ".ruff_cache", "data", "*.db", ".env", ".env.*")
        work = tempfile.mkdtemp(prefix="ri-agent-tests-")
        try:
            sandbox = Path(work) / "repo"
            shutil.copytree(root, sandbox, ignore=skip)
            cmd = [str(sandbox / Path(c).relative_to(root)) if c.startswith(str(root)) else c for c in cmd]
            proc = subprocess.run(
                cmd,
                cwd=str(sandbox),
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=max(5, min(int(timeout), 120)),
            )
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            return {
                "passed": proc.returncode == 0,
                "returncode": proc.returncode,
                "output": out[-2500:],
            }
        except subprocess.TimeoutExpired:
            return {"passed": False, "error": f"pytest timed out after {timeout}s"}
        except Exception as exc:
            return {"passed": False, "error": str(exc)[:200]}
        finally:
            shutil.rmtree(work, ignore_errors=True)
