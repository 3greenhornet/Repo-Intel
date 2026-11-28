"""Estimate the context-token cost of answering code-location questions with
and without RepoIntel's compact MCP tools (FIX-MCP-01).

Baseline ("agent alone"): grep the question's distinctive words over the
repository, then read the 3 files with the most hits in full -- what a coding
agent without an index typically does.
MCP: search_code(top_k=5) + read_lines(+-40 lines around the top hit).

Tokens are estimated as characters / 4 (good enough for a ratio). "found"
says whether the strategy's context contains the file that answers the
question, so savings are never bought with a wrong answer.

    python scripts/measure_mcp_savings.py [--repo repointel-ai-2]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

QUESTIONS = [
    ("where is the circuit breaker half-open probe handled", "backend/app/core/bridge/ice_client.py"),
    ("how are improvement lab proposals reverted", "backend/app/core/lab/lab.py"),
    ("which code redacts secrets found by gitleaks", "backend/app/core/analysis/external_tools.py"),
    ("how does the reranker choose its backend", "backend/app/core/retrieval/reranker.py"),
    ("where are findings from different analyzers deduplicated", "backend/app/main.py"),
    ("how is a repository deleted with its graph and vectors", "backend/app/db/sqlite_store.py"),
]
_STOP = set("where is the how are which code does its from with and a of by to in its".split())


def tokens(text: str) -> int:
    return len(text) // 4


def baseline(root: Path, files: list[str], question: str) -> tuple[int, list[str]]:
    words = [w for w in re.findall(r"[a-z]{4,}", question.lower()) if w not in _STOP]
    hits: Counter = Counter()
    grep_out = []
    for rel in files:
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            if any(w in low for w in words):
                hits[rel] += 1
                if len(grep_out) < 200:
                    grep_out.append(f"{rel}:{i}:{line.strip()[:160]}")
    top = [f for f, _ in hits.most_common(3)]
    read = "".join((root / f).read_text(encoding="utf-8", errors="replace") for f in top)
    return tokens("\n".join(grep_out) + read), top


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="repointel-ai-2")
    args = ap.parse_args()
    from app.core.mcp.server import _pipelines, handle_tool
    from app.db.sqlite_store import repo_display_name

    phase1, _ = _pipelines()
    rec = next(r for r in phase1.db.list_repositories()
               if repo_display_name(r.get("name") or r.get("url") or "", r["id"]) == args.repo)
    root = Path(rec["url"])
    files = [r["path"] for r in phase1.db.conn.execute(
        "SELECT path FROM files WHERE repo_id = ?", (rec["id"],)).fetchall()]
    rows = []
    for q, expected in QUESTIONS:
        b_tok, b_files = baseline(root, files, q)
        res = handle_tool("search_code", {"repo_id": rec["id"], "query": q, "top_k": 5})
        text = res["content"][0]["text"]
        ev = json.loads(text).get("evidence", [])
        m_files = [e.get("file") or e.get("file_path") for e in ev]
        extra = ""
        if ev:
            top = ev[0]
            line = int(str(top.get("lines") or "1").split("-")[0] or 1)
            extra = handle_tool("read_lines", {"repo_id": rec["id"], "file_path": m_files[0],
                                               "start_line": max(1, line - 40), "end_line": line + 40})["content"][0]["text"]
        m_tok = tokens(text + extra)
        rows.append({"question": q, "expected": expected,
                     "baseline_tokens": b_tok, "baseline_found": expected in b_files,
                     "mcp_tokens": m_tok, "mcp_found": expected in m_files, "mcp_files": m_files[:5]})
        print(json.dumps(rows[-1]), flush=True)
    bt = sum(r["baseline_tokens"] for r in rows)
    mt = sum(r["mcp_tokens"] for r in rows)
    print(json.dumps({"baseline_tokens": bt, "mcp_tokens": mt, "saving": round(1 - mt / bt, 3) if bt else None,
                      "baseline_found": sum(r["baseline_found"] for r in rows),
                      "mcp_found": sum(r["mcp_found"] for r in rows), "questions": len(rows)}, indent=1))


if __name__ == "__main__":
    main()
