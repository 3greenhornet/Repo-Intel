"""FIX-MCP-01: compact, LLM-free MCP tools for coding agents."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.mcp import server  # noqa: E402


def test_tools_listed_with_schemas():
    names = {t["name"]: t for t in server.TOOLS}
    for n in ("search_code", "file_outline", "read_lines", "grep_code"):
        assert n in names and names[n]["inputSchema"]["required"][0] == "repo_id"


def test_compact_rows_drop_storage_fields():
    row = {"id": "x" * 32, "severity": "major", "tool": "ruff", "rule_id": "ruff-S608", "file_path": "a.py",
           "line_start": 3, "message": "m" * 500, "metadata": {"big": "y" * 1000}, "created_at": "2026"}
    out = server._compact([row], 10)[0]
    assert set(out) == set(server._COMPACT_KEYS) and len(out["message"]) == 240
    assert len(json.dumps(out)) < len(json.dumps(row)) / 4


def test_read_lines_window_is_capped(monkeypatch):
    seen = {}

    def fake_agent_tool(phase1, phase2, tool, args, repo_id, **_kw):
        seen.update(tool=tool, **args)
        return {"content": [{"type": "text", "text": "{}"}]}

    monkeypatch.setattr(server, "_pipelines", lambda: (SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(server, "_agent_tool", fake_agent_tool)
    server.handle_tool("read_lines", {"repo_id": "r", "file_path": "a.py", "start_line": 10, "end_line": 99999})
    assert seen["tool"] == "read_file_lines" and seen["end_line"] - seen["start_line"] == 399
    server.handle_tool("search_code", {"repo_id": "r", "query": "q", "top_k": 500})
    assert seen["tool"] == "search_code" and seen["top_k"] == 15


def test_read_lines_accepts_argument_aliases_and_explains_missing_path(monkeypatch):
    """FIX-MCP-05: agents send start/end/path; they must not silently get line 1, or a KeyError."""
    from app.core.mcp import server

    seen = {}

    def fake_agent_tool(_p1, _p2, tool, args, repo_id, **_kw):
        seen.update(tool=tool, **args)
        return {"content": []}

    monkeypatch.setattr(server, "_pipelines", lambda: (None, None))
    monkeypatch.setattr(server, "_agent_tool", fake_agent_tool)
    server.handle_tool("read_lines", {"repo_id": "r", "path": "a.py", "start": "569", "end": "600"})
    assert (seen["file_path"], seen["start_line"], seen["end_line"]) == ("a.py", 569, 600)

    out = server.handle_tool("read_lines", {"repo_id": "r", "start_line": 1, "end_line": 5})
    assert "needs file_path" in out["content"][0]["text"]


def test_file_only_tools_do_not_load_the_vector_index(monkeypatch):
    """FIX-MCP-03: grep_code / read_lines / file_outline must not restore embeddings (minutes per session)."""
    from app.core.mcp import server

    flags = []
    monkeypatch.setattr(server, "_pipelines", lambda: (None, None))
    monkeypatch.setattr(server, "_agent_tool",
                        lambda *_a, needs_index=True, **_k: flags.append(needs_index) or {"content": []})
    server.handle_tool("grep_code", {"repo_id": "r", "pattern": "x"})
    server.handle_tool("read_lines", {"repo_id": "r", "file_path": "a.py", "start_line": 1, "end_line": 2})
    server.handle_tool("file_outline", {"repo_id": "r", "file_path": "a.py"})
    server.handle_tool("search_code", {"repo_id": "r", "query": "q"})
    assert flags == [False, False, False, True]


def test_server_module_imports_without_the_pipelines():
    """FIX-MCP-04: `initialize` must not wait for networkx/models to import."""
    import subprocess
    import sys
    from pathlib import Path

    code = ("import sys; import app.core.mcp.server; "
            "print('app.core.knowledge.knowledge_service' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                         capture_output=True, text=True, timeout=120)
    assert out.stdout.strip().endswith("False"), out.stdout + out.stderr


def _graph_store(tmp_path):
    from app.core.storage.sqlite_graph_store import SQLiteGraphStore
    store = SQLiteGraphStore(tmp_path / "g.db")
    c = store.conn
    nodes = [("f::emit::1", "emit", "Function", "a.py"), ("f::helper::9", "helper", "Function", "a.py")]
    nodes += [(f"f::caller{i}::1", f"caller{i}", "Function", f"m{i % 4}.py") for i in range(30)]
    nodes += [("f::top::1", "top", "Function", "z.py")]
    for nid, qn, et, fp in nodes:
        c.execute("INSERT INTO nodes (id, qualified_name, entity_type, file_path) VALUES (?,?,?,?)",
                  (nid, qn, et, fp))
    edges = [(f"f::caller{i}::1", "f::emit::1") for i in range(30)]
    edges += [("f::top::1", "f::caller0::1"), ("f::emit::1", "f::helper::9")]
    for s, t in edges:
        c.execute("INSERT INTO edges (source_id, target_id, edge_type) VALUES (?,?,'CALLS')", (s, t))
    c.commit()
    return store


def test_graph_tools_are_compact_and_skip_the_vector_restore(tmp_path, monkeypatch):
    """FIX-MCP-06: grouped by file, names only, no vector-index restore for the SQLite graph."""
    store = _graph_store(tmp_path)
    p1 = SimpleNamespace(graph_store=store,
                         restore_knowledge=lambda *_: (_ for _ in ()).throw(AssertionError("restored")))
    monkeypatch.setattr(store, "get_impact_analysis", lambda _r, s: store.trace_impact_radius(s))
    monkeypatch.setattr(server, "_pipelines", lambda: (p1, SimpleNamespace()))

    refs = json.loads(server.handle_tool("find_symbol_references", {"repo_id": "r", "symbol": "emit"})
                      ["content"][0]["text"])
    assert refs["direct_count"] == 30 and refs["direct_files"] == 4
    assert sorted(refs["direct_callers"]["m0.py"])[:2] == ["caller0", "caller12"]
    assert refs["calls"] == ["helper"] and "indirect_callers" not in refs

    imp = json.loads(server.handle_tool("get_impact", {"repo_id": "r", "symbol": "emit"})
                     ["content"][0]["text"])
    assert imp["indirect_callers"] == {"z.py": ["top"]} and imp["direct_count"] == 30
    raw = json.dumps(store.trace_impact_radius("emit"))
    assert len(json.dumps(imp)) < len(raw) / 4


def test_graph_summary_caps_and_reports_omitted():
    rows = [{"name": f"f{i}", "file_path": "a.py", "path_length": 1} for i in range(10)]
    out = server._graph_summary(rows, max_depth=1, cap=3)
    assert out["direct_callers"] == {"a.py": ["f0", "f1", "f2"]} and out["omitted"] == 7


def test_grep_results_are_grouped_by_file():
    rows = [{"file": "pkg/very/long/path/module.py", "line": i, "text": "        call_it(x)"} for i in range(40)]
    raw = {"content": [{"type": "text", "text": json.dumps({"matches": rows, "truncated": False})}]}
    out = json.loads(server._group_grep(raw)["content"][0]["text"])
    assert out["truncated"] is False and out["matches"]["pkg/very/long/path/module.py"][0] == "0: call_it(x)"
    assert len(json.dumps(out)) < len(raw["content"][0]["text"]) * 0.6
    err = {"content": [{"type": "text", "text": json.dumps({"matches": [], "error": "pattern is required"})}]}
    assert json.loads(server._group_grep(err)["content"][0]["text"])["error"] == "pattern is required"


def test_core_tools_ask_to_be_loaded_up_front():
    """FIX-MCP-07: only the compact core tools skip the client's ToolSearch turn; their schemas stay small."""
    marked = [t for t in server.TOOLS if (t.get("_meta") or {}).get("anthropic/alwaysLoad")]
    assert {t["name"] for t in marked} == set(server.CORE_TOOLS)
    assert len(json.dumps(marked)) < 6000   # ~1.5k tokens per turn, vs ~38k for the extra turn it saves
