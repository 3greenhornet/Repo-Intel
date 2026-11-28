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

    def fake_agent_tool(phase1, phase2, tool, args, repo_id):
        seen.update(tool=tool, **args)
        return {"content": [{"type": "text", "text": "{}"}]}

    monkeypatch.setattr(server, "_pipelines", lambda: (SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(server, "_agent_tool", fake_agent_tool)
    server.handle_tool("read_lines", {"repo_id": "r", "file_path": "a.py", "start_line": 10, "end_line": 99999})
    assert seen["tool"] == "read_file_lines" and seen["end_line"] - seen["start_line"] == 399
    server.handle_tool("search_code", {"repo_id": "r", "query": "q", "top_k": 500})
    assert seen["tool"] == "search_code" and seen["top_k"] == 15
