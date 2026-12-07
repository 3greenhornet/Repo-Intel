"""MCP server (§10.3.1) — Model Context Protocol tools over stdio.

2026-07-28 protocol revision (FIX-045 + 2026 correction): the MCP core is
now STATELESS. The protocol-level session and the `Mcp-Session-Id` header
have been removed; the `initialize`/`initialized` handshake is no longer the
correct flow. Every JSON-RPC request is self-contained, and discovery uses
the now-mandatory `server/discover` method.

Back-compat: `initialize` is still answered (as a no-op carrying server
info) so older clients do not break, but no session state is created.

Implements the five documented tools:
- query_repository(repo_id, question)
- find_findings(repo_id, severity?)
- explain_finding(finding_id)
- get_architecture(repo_id)
- get_impact(repo_id, symbol_id)

SECURITY MODEL (FIX-045):
- This server communicates over stdio (stdin/stdout) with the process that
  spawned it. There is no network listener.
- The trust boundary is the operating system's process model. If a client
  process can spawn this server, that client already has equivalent access
  to the filesystem and the knowledge base.
- Do NOT expose this server over a network socket without adding TLS and
  authentication. For remote access, wrap the stdio server in an
  authenticated reverse proxy or use an MCP gateway that provides auth.
- The server inherits environment variables (including LLM API keys) from
  the parent process. Do not spawn it from untrusted processes.

Speaks the MCP JSON-RPC framing over stdio without external SDK
dependencies; compatible with Claude Code / Pi style registration:
    { "mcpServers": { "repointel": { "command": "python",
      "args": ["-m", "app.core.mcp.server"] } } }
"""
from __future__ import annotations

import os as _os

# stdio MCP: stdout is the protocol channel; every log line must go to stderr.
# Set before any app module creates its logger.
_os.environ.setdefault("LOG_STREAM", "stderr")

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

# FIX-MCP-04: the pipelines (networkx, models, …) are imported lazily in _pipelines(). Importing them
# here took ~6 s before `initialize` could be answered, 9–25 s under load, and a benchmark run saw
# Claude Code give up on the server ("MCP servers failed to connect").
from typing import TYPE_CHECKING  # noqa: E402

if TYPE_CHECKING:  # pragma: no cover
    from app.core.knowledge.knowledge_service import Phase1Pipeline
    from app.core.reasoning.query_pipeline import Phase2Pipeline
from app.utils.logger import get_logger  # noqa: E402

logger = get_logger("repointel.mcp")

PROTOCOL_VERSION = "2026-07-28"  # stateless core revision

# Version negotiation (MCP lifecycle): answer with the client's requested
# version when we support it, else the latest stable one. Always replying
# "2026-07-28" made current clients (MCP SDK 2.x speaks 2025-11-25) reject
# the server at initialize.
SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def negotiate_protocol(request: dict) -> str:
    asked = str(((request.get("params") or {}).get("protocolVersion")) or "")
    return asked if asked in SUPPORTED_PROTOCOL_VERSIONS else "2025-11-25"


TOOLS = [
    {"name": "query_repository", "description": "Ask an evidence-grounded question about a repository.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"}, "question": {"type": "string"}},
         "required": ["repo_id", "question"]}},
    # Compact, LLM-free tools (FIX-MCP-01): built for coding agents such as
    # Claude Code / Antigravity that already reason themselves and only need
    # precise, small context. No RepoIntel LLM call is made.
    {"name": "search_code", "description": "Hybrid code search (BM25 + embeddings + graph, reranked) WITHOUT an LLM. "
     "Returns the top matching snippets with file:line. Use this instead of reading whole files.",
     "inputSchema": {"type": "object", "properties": {"repo_id": {"type": "string"}, "query": {"type": "string"},
                                                      "top_k": {"type": "integer", "default": 5}},
                     "required": ["repo_id", "query"]}},
    {"name": "file_outline", "description": "Functions, classes and signatures of one file (no file body).",
     "inputSchema": {"type": "object", "properties": {"repo_id": {"type": "string"}, "file_path": {"type": "string"}},
                     "required": ["repo_id", "file_path"]}},
    {"name": "read_lines", "description": "Read an exact 1-indexed line range of a repository file (max 400 lines). Arguments: file_path, start_line, end_line.",
     "inputSchema": {"type": "object", "properties": {"repo_id": {"type": "string"}, "file_path": {"type": "string"},
                                                      "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
                     "required": ["repo_id", "file_path", "start_line", "end_line"]}},
    {"name": "grep_code", "description": "Regex/literal search over indexed files: file, line, text (max 50 matches).",
     "inputSchema": {"type": "object", "properties": {"repo_id": {"type": "string"}, "pattern": {"type": "string"},
                                                      "path_prefix": {"type": "string"}},
                     "required": ["repo_id", "pattern"]}},
    {"name": "find_findings", "description": "Get security/bug/code smell findings for a repository (compact rows).",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"}, "severity": {"type": "string"}}}},
    {"name": "explain_finding", "description": "Explain a specific finding with rule detail.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"}, "finding_id": {"type": "string"}}}},
    {"name": "get_architecture", "description": "Get repository architecture overview (files, hubs, call edges).",
     "inputSchema": {"type": "object", "properties": {"repo_id": {"type": "string"}}}},
    {"name": "get_impact", "description": "What breaks if a symbol changes: direct AND indirect callers (callers of callers) with file paths, from the code graph. Use for impact / refactoring / signature-change questions.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"}, "symbol": {"type": "string"}},
         "required": ["repo_id", "symbol"]}},
    {"name": "run_sast_scan", "description": "Execute or retrieve SAST static analysis findings by category.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"},
         "category": {"type": "string", "enum": ["vulnerability", "bug", "code_smell", "all"]}},
         "required": ["repo_id"]}},
    {"name": "find_symbol_references", "description": "WHO CALLS a function/class (and what it calls), across all files, from the code graph: one call returns every caller with file and function. Use this instead of grepping for call sites.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"}, "symbol": {"type": "string"}},
         "required": ["repo_id", "symbol"]}},
    {"name": "list_gaps",
     "description": "List codebase gaps: untested modules, missing docstrings, incomplete features, and unguarded I/O.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"},
         "gap_type": {"type": "string", "enum": ["all", "test_gap", "doc_gap", "incomplete_feature", "error_handling_gap"]}},
         "required": ["repo_id"]}},
    {"name": "get_health_score",
     "description": "Get the aggregate codebase health score and grade.",
     "inputSchema": {"type": "object", "properties": {
         "repo_id": {"type": "string"}},
         "required": ["repo_id"]}},
    {"name": "ice_get_goals",
     "description": "Query active project goals, intent kinds, and clarity levels (1-4) from ICE.",
     "inputSchema": {"type": "object", "properties": {
         "case_id": {"type": "string", "default": "case_default"}}}},
    {"name": "ice_get_intent_profile",
     "description": "Get project 8-slot intent profile (problem, users, outcomes, constraints) from ICE.",
     "inputSchema": {"type": "object", "properties": {
         "case_id": {"type": "string", "default": "case_default"}}}},
    {"name": "ice_get_hypotheses",
     "description": "Query competing explanations, hypotheses, and contradictions from ICE.",
     "inputSchema": {"type": "object", "properties": {
         "case_id": {"type": "string", "default": "case_default"}}}},
    {"name": "ice_ingest_finding",
     "description": "Push a RepoIntel security/bug finding into ICE as evidence.",
     "inputSchema": {"type": "object", "properties": {
         "finding": {"type": "object"}, "case_id": {"type": "string", "default": "case_default"}},
         "required": ["finding"]}},
    {"name": "ice_advise_next_step",
     "description": "Ask ICE for actionable next steps combining goal clarity level with codebase maturity.",
     "inputSchema": {"type": "object", "properties": {
         "statement": {"type": "string"}, "clarity_level": {"type": "integer", "default": 2},
         "case_id": {"type": "string", "default": "case_default"}},
         "required": ["statement"]}},
    {"name": "invoke_ice_tool",
     "description": "Call any ICE (Investigation Continuity Engine) tool by name. ICE manages investigation cases, hypotheses, contradictions, evidence, and reasoning across sessions.",
     "inputSchema": {"type": "object", "properties": {
         "tool_name": {"type": "string", "description": "ICE tool name (e.g., create_case, list_hypotheses, build_ach_matrix, search_evidence, get_suggestions)"},
         "arguments": {"type": "object", "description": "Tool arguments as a JSON object"}},
         "required": ["tool_name", "arguments"]}},
    {"name": "get_investigation_context",
     "description": "Get the current investigation context from ICE for a codebase question. Returns active hypotheses, contradictions, suggestions, and related evidence.",
     "inputSchema": {"type": "object", "properties": {
         "case_id": {"type": "string", "description": "ICE case ID", "default": "case_default"}},
         "required": ["case_id"]}},
    {"name": "ice_guide_import_learnharness",
     "description": "Import and synchronize existing LearnHarness sessions, architectural lessons, and invariants from local disk into ICE.",
     "inputSchema": {"type": "object", "properties": {
         "data_dir": {"type": "string", "description": "Path to LearnHarness data directory (optional)"},
         "max_sessions": {"type": "integer", "description": "Max sessions to import", "default": 5}}}},
    {"name": "ice_guide_walkthrough",
     "description": "Get progressive Socratic walkthrough, architectural lessons, and hints for a codebase topic.",
     "inputSchema": {"type": "object", "properties": {
         "topic": {"type": "string", "description": "Topic or module to walk through"},
         "case_id": {"type": "string", "description": "ICE case ID", "default": "case_default"}},
         "required": ["topic"]}},
]

# FIX-MCP-07: Claude Code hides MCP tools behind a ToolSearch call by default. Loading them first cost one
# whole turn per question in the agent benchmark (~38k tokens: the full context is re-sent every turn), to
# fetch ~1k tokens of schemas. These compact, LLM-free core tools ask to be loaded up front; the rest of
# the list (and other servers' tools) stays deferred. Clients that don't know the key ignore `_meta`.
CORE_TOOLS = ("search_code", "grep_code", "read_lines", "file_outline", "find_symbol_references", "get_impact")
for _t in TOOLS:
    if _t["name"] in CORE_TOOLS:
        _t["_meta"] = {"anthropic/alwaysLoad": True}

DISCOVERY = {
    "protocolVersion": PROTOCOL_VERSION,
    "serverInfo": {"name": "repointel-ai", "version": "1.1.0"},
    "stateless": True,
    "capabilities": {"tools": {"list": True, "call": True}},
    "methods": ["server/discover", "tools/list", "tools/call", "ping"],
    # deprecated-but-answered for pre-2026 clients:
    "deprecated": ["initialize"],
}

_phase1: "Phase1Pipeline | None" = None
_phase2: "Phase2Pipeline | None" = None


def _pipelines() -> "tuple[Phase1Pipeline, Phase2Pipeline]":
    global _phase1, _phase2
    if _phase1 is None:
        from app.core.knowledge.knowledge_service import Phase1Pipeline
        from app.core.reasoning.query_pipeline import Phase2Pipeline

        _phase1 = Phase1Pipeline()
        _phase2 = Phase2Pipeline(_phase1)
    return _phase1, _phase2


_COMPACT_KEYS = ("severity", "tool", "rule_id", "file_path", "line_start", "message")


def _compact(rows: list[dict], limit: int) -> list[dict]:
    """Finding rows without ids, hashes, timestamps and metadata (an agent
    needs where and what, not the storage record) -- ~4x fewer tokens."""
    return [{k: (str(r.get(k))[:240] if k == "message" else r.get(k)) for k in _COMPACT_KEYS} for r in rows[:limit]]


def _ensure_graph(phase1, repo_id: str) -> None:
    """FIX-MCP-06: the SQLite graph store is always on disk; restoring the vector index and models just
    to answer a graph question cost seconds to minutes per fresh session. Only in-memory stores
    (networkx, loaded from a pickle) need the restore."""
    if getattr(phase1.graph_store, "conn", None) is None:
        phase1.restore_knowledge(repo_id)


def _by_file(rows: list[dict], cap: int) -> tuple[dict[str, list[str]], int]:
    """Callers grouped by file, names only: {file: [fn, ...]}. Returns (groups, names left out)."""
    groups: dict[str, list[str]] = {}
    kept = left = 0
    for r in rows:
        name = r.get("name") or str(r.get("node_id", ""))
        names = groups.setdefault(r.get("file_path") or "?", [])
        if name in names:
            continue
        if kept >= cap:
            left += 1
            continue
        names.append(name)
        kept += 1
    return {f: n for f, n in groups.items() if n}, left


def _graph_summary(rows: list[dict], *, max_depth: int, cap: int) -> dict:
    """FIX-MCP-06: the raw impact rows (ids, paths, counts, relation, other) were ~12k tokens for one
    hub function in the agent benchmark. An agent needs which functions in which files, nothing else."""
    direct = [r for r in rows if r.get("path_length", 1) == 1]
    indirect = [r for r in rows if 1 < r.get("path_length", 1) <= max_depth]
    d, d_left = _by_file(direct, cap)
    out: dict = {"direct_callers": d, "direct_count": len(direct),
                 "direct_files": len({r.get("file_path") for r in direct})}
    if max_depth > 1:
        i, i_left = _by_file(indirect, cap)
        out.update(indirect_callers=i, indirect_count=len(indirect))
        d_left += i_left
    if d_left:
        out["omitted"] = d_left
    return out


def _callees(graph_store, symbol: str, limit: int = 30) -> list[str]:
    conn = getattr(graph_store, "conn", None)
    if conn is None:
        return []
    rows = conn.execute(
        "SELECT DISTINCT t.qualified_name FROM edges e JOIN nodes s ON e.source_id = s.id "
        "JOIN nodes t ON e.target_id = t.id WHERE e.edge_type = 'CALLS' "
        "AND (s.id = ? OR s.qualified_name = ?) AND t.qualified_name != '' LIMIT ?",
        (symbol, symbol, limit)).fetchall()
    return [r[0] for r in rows]


def _group_grep(res: dict) -> dict:
    """FIX-MCP-06: grep matches as {file: ["line: text", ...]} -- the path and three JSON keys were repeated
    on every match (~45% of a 50-match result). Leading indentation is dropped too."""
    try:
        data = json.loads(res["content"][0]["text"])
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        return res
    if not isinstance(data, dict) or not isinstance(data.get("matches"), list):
        return res
    groups: dict[str, list[str]] = {}
    for m in data["matches"]:
        groups.setdefault(m.get("file", "?"), []).append(f"{m.get('line')}: {str(m.get('text', '')).strip()}")
    out = {k: v for k, v in data.items() if k != "matches"}
    out["matches"] = groups
    return {"content": [{"type": "text", "text": json.dumps(out, default=str)}]}


def _agent_tool(phase1, phase2, tool: str, args: dict, repo_id: str, *, needs_index: bool = True) -> dict:
    from app.core.agent.tools import ToolExecutor

    # FIX-MCP-03: grep_code, read_lines and file_outline only read files on disk (root from the DB) and the
    # SQLite graph. Restoring the vector index + models for them made the first call of every fresh
    # agent session take minutes (grep_code measured 312 s); only search_code needs the index.
    if needs_index:
        phase1.restore_knowledge(repo_id)
    out = ToolExecutor(phase1, phase2).execute(tool, args, repo_id)
    return {"content": [{"type": "text", "text": json.dumps(out, default=str)}]}


def handle_tool(name: str, arguments: dict) -> dict:
    phase1, phase2 = _pipelines()
    repo_id = arguments.get("repo_id", "")

    if name == "search_code":
        return _agent_tool(phase1, phase2, "search_code",
                           {"query": arguments["query"], "top_k": min(int(arguments.get("top_k", 5)), 15)}, repo_id)
    if name == "file_outline":
        return _agent_tool(phase1, phase2, "get_file_outline", {"file_path": arguments["file_path"]}, repo_id,
                           needs_index=False)
    if name == "read_lines":
        # FIX-MCP-05: agents send start/end/path; ignoring them returned the file from line 1 (8.9k chars
        # of the wrong lines in the benchmark) and a missing file_path crashed with a bare KeyError.
        fp = arguments.get("file_path") or arguments.get("path") or arguments.get("file")
        if not fp:
            return {"content": [{"type": "text", "text": "read_lines needs file_path, start_line, end_line"}]}
        arguments = {**arguments, "file_path": fp}
        start = max(1, int(arguments.get("start_line", arguments.get("start", 1))))
        end = min(int(arguments.get("end_line", arguments.get("end", start + 120))), start + 399)
        return _agent_tool(phase1, phase2, "read_file_lines",
                           {"file_path": arguments["file_path"], "start_line": start, "end_line": end}, repo_id,
                           needs_index=False)
    if name == "grep_code":
        res = _agent_tool(phase1, phase2, "search_exact",
                          {"pattern": arguments["pattern"], "path_prefix": arguments.get("path_prefix", ""),
                           "max_matches": 50}, repo_id, needs_index=False)
        return _group_grep(res)

    if name == "query_repository":
        phase1.restore_knowledge(repo_id)
        response = phase2.execute_full_pipeline(repo_id, arguments["question"])
        return {"content": [{"type": "text", "text": response.answer}],
                "citations": [c.__dict__ for c in response.citations][:10]}

    if name == "find_findings":
        findings = phase1.db.get_findings(repo_id, severity=arguments.get("severity"))
        return {"content": [{"type": "text", "text": json.dumps(
            {"total": len(findings), "findings": _compact(findings, 50)}, default=str)}]}

    if name == "explain_finding":
        rows = phase1.db.get_findings(repo_id)
        finding = next((f for f in rows if f["id"] == arguments["finding_id"]), None)
        if finding is None:
            return {"content": [{"type": "text", "text": "Finding not found."}]}
        text = (f"[{finding['severity']}] {finding['rule_id']} in "
                f"{finding['file_path']}:{finding['line_start']}\n{finding['message']}")
        return {"content": [{"type": "text", "text": text}]}

    if name == "get_architecture":
        phase1.restore_knowledge(repo_id)
        return {"content": [{"type": "text", "text": json.dumps(
            phase1.graph_store.get_architecture_summary(repo_id))}]}

    if name == "get_impact":
        _ensure_graph(phase1, repo_id)
        symbol = arguments["symbol"]
        rows = phase1.graph_store.get_impact_analysis(repo_id, symbol)
        return {"content": [{"type": "text", "text": json.dumps(
            {"symbol": symbol, **_graph_summary(rows, max_depth=3, cap=80)}, default=str)}]}

    if name == "run_sast_scan":
        cat = arguments.get("category", "all")
        finding_type = None if cat == "all" else cat
        findings = phase1.db.get_findings(repo_id, finding_type=finding_type)
        return {
            "content": [{"type": "text", "text": json.dumps({
                "repo_id": repo_id,
                "category": cat,
                "total_findings": len(findings),
                "findings": _compact(findings, 100),
            }, default=str)}]
        }

    if name == "find_symbol_references":
        _ensure_graph(phase1, repo_id)
        symbol = arguments["symbol"]
        rows = phase1.graph_store.get_impact_analysis(repo_id, symbol)
        out = {"symbol": symbol, **_graph_summary(rows, max_depth=1, cap=120),
               "calls": _callees(phase1.graph_store, symbol)}
        if not rows and not out["calls"]:
            out["note"] = "no CALLS edges for this name; check the exact function name with grep_code"
        return {"content": [{"type": "text", "text": json.dumps(out, default=str)}]}

    if name == "list_gaps":
        gap_type = arguments.get("gap_type", "all")
        types = (
            ["test_gap", "doc_gap", "incomplete_feature", "error_handling_gap"]
            if gap_type == "all" else [gap_type]
        )
        all_gaps = []
        for gt in types:
            all_gaps.extend(phase1.db.get_findings(repo_id, finding_type=gt, limit=200))
        by_type: dict[str, int] = {}
        for g in all_gaps:
            ft = g.get("finding_type") or "unknown"
            by_type[ft] = by_type.get(ft, 0) + 1
        return {"content": [{"type": "text", "text": json.dumps({
            "repo_id": repo_id, "gap_type": gap_type,
            "total": len(all_gaps), "by_type": by_type,
            "findings": _compact(all_gaps, 50),  # FIX-MCP-06: raw rows were ~4x larger
        }, default=str)}]}

    if name == "get_health_score":
        # FIX-050: same scoring as the REST endpoint (cleanup findings cost
        # nothing, low-priority paths weigh a quarter).
        from app.core.analysis.finding_tiers import annotate, health

        try:
            row = phase1.db.conn.execute("SELECT config FROM repositories WHERE id = ?", (repo_id,)).fetchone()
            cfg = json.loads(row[0]) if row and row[0] else {}
        except Exception:
            cfg = {}
        rows = annotate(phase1.db.get_findings(repo_id, limit=10000), (cfg or {}).get("low_priority_paths") or [])
        loc = phase1.db.code_loc(repo_id) if hasattr(phase1.db, "code_loc") else 0
        h = health(rows, loc)
        return {"content": [{"type": "text", "text": json.dumps({
            "repo_id": repo_id, **{k: h[k] for k in ("health_score", "grade", "by_severity", "by_tier",
                                                    "total_findings", "focus_findings")},
        }, default=str)}]}

    if name == "ice_get_goals":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_get_active_goals(case_id=arguments.get("case_id", "case_default"))
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    if name == "ice_get_intent_profile":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_get_intent_profile(case_id=arguments.get("case_id", "case_default"))
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    if name == "ice_get_hypotheses":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_get_hypotheses(case_id=arguments.get("case_id", "case_default"))
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    if name == "ice_ingest_finding":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_ingest_finding(
            finding=arguments.get("finding", {}),
            case_id=arguments.get("case_id", "case_default"),
            repo_id=arguments.get("repo_id"),
        )
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    if name == "ice_advise_next_step":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_advise_next_step(
            statement=arguments.get("statement", ""),
            clarity_level=arguments.get("clarity_level", 2),
            case_id=arguments.get("case_id", "case_default"),
        )
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    if name == "invoke_ice_tool":
        from app.core.mcp.ice_bridge import call_ice
        try:
            result = asyncio.run(call_ice(arguments["tool_name"], arguments.get("arguments", {})))
            return {"content": [{"type": "text", "text": json.dumps(result, default=str)}]}
        except Exception as exc:
            return {"content": [{"type": "text", "text": f"ICE tool failed: {exc}"}]}

    if name == "get_investigation_context":
        from app.core.bridge.ice_client import get_ice_client
        case_id = arguments.get("case_id", "case_default")
        try:
            # One event loop, five concurrent ICE reads (summary, hypotheses,
            # contradictions, gaps, suggestions) instead of three serial runs.
            ctx = asyncio.run(get_ice_client().get_investigation_context(case_id))
            return {"content": [{"type": "text", "text": json.dumps(ctx, default=str)}]}
        except Exception as exc:
            return {"content": [{"type": "text", "text": f"Failed to get investigation context: {exc}"}]}

    if name == "ice_guide_import_learnharness":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_import_learnharness(
            data_dir=arguments.get("data_dir"),
            max_sessions=int(arguments.get("max_sessions", 5)),
        )
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    if name == "ice_guide_walkthrough":
        from app.core.bridge.ice_client import get_ice_client
        client = get_ice_client()
        res = client.sync_get_socratic_walkthrough(
            topic=arguments.get("topic", ""),
            case_id=arguments.get("case_id", "case_default"),
        )
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]}

    return {"content": [{"type": "text", "text": f"Unknown tool {name}"}]}


def _preflight() -> None:
    """FIX-045: refuse dangerous network exposure flags."""
    if os.environ.get("MCP_ALLOW_NETWORK", "0") == "1":
        raise RuntimeError(
            "MCP_ALLOW_NETWORK is not supported in this release. "
            "See the server module docstring for the security model.")


def dispatch(request: dict) -> dict | None:
    """Stateless request dispatcher (2026-07-28 protocol).

    Returns the JSON-RPC response dict, or None for notifications.
    No session state is created or referenced anywhere.
    """
    method = request.get("method", "")
    req_id = request.get("id")

    if method == "server/discover":
        # Mandatory in the 2026-07-28 revision — replaces initialize.
        return {"jsonrpc": "2.0", "id": req_id, "result": DISCOVERY}

    if method == "initialize":
        # Back-compat no-op: answer with server info, no session created.
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": negotiate_protocol(request),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "repointel-ai", "version": "1.1.0"},
            "deprecated": True,
            "note": "stateless core — use server/discover (2026-07-28 spec)"}}

    if method == "notifications/initialized":
        return None  # notification — no response, no state

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        try:
            result = handle_tool(request["params"]["name"],
                                 request["params"].get("arguments", {}))
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {
                "code": -32000, "message": str(exc)[:300]}}

    return {"jsonrpc": "2.0", "id": req_id, "result": {}}


def main() -> None:
    """Stateless JSON-RPC loop over stdio."""
    _preflight()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = dispatch(request)
        if response is None:
            continue
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
