"""A/B benchmark: does a real coding agent (Claude Code, headless) use fewer tokens and answer
better with RepoIntel's / ICE's MCP tools than with its own Read/Grep/Glob tools alone?

Each run is a fresh `claude -p` process (no shared context). Arms:
  none       Read, Grep, Glob only (no MCP servers: --strict-mcp-config with an empty config)
  repointel  same + RepoIntel MCP tools
  both       same + RepoIntel and ICE MCP tools (measures the cost of ICE's many tool schemas)
  guided     RepoIntel tools, and the prompt asks the agent to use them first
Edits, Bash, web and sub-agents are disabled in every arm, so the arms differ only in the MCP tools.

Usage is read from Claude Code's own JSON result (real API token counts, not estimates).
Answers are graded against keys verified in the code (tasks.json).

    python run_ab.py [--arms none,repointel,both] [--reps 2] [--model sonnet] [--jobs 4] [--tasks T1,T2]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[2]
CLAUDE = WORKSPACE / ".cache" / "tools" / "claude-code" / "node_modules" / ".bin" / "claude.cmd"
RESULTS = HERE / "results"

REPO_IDS = {
    "repointel": ("repointel-ai-2", "209c838c-6b85-5d3c-a8ad-64a454fc1aa5"),
    "ice": ("ICE-improved", "d364e987-d31b-534e-a3ff-4b6e340a8a0d"),
}
BASE_TOOLS = ["Read", "Grep", "Glob"]
DENY = ["Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell", "WebFetch", "WebSearch",
        "Task", "Agent"]


def mcp_config(arm: str) -> Path:
    servers = json.loads((WORKSPACE / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    keep = {"none": [], "repointel": ["repointel"], "both": ["repointel", "ice"], "guided": ["repointel"]}[arm]
    path = RESULTS / f"mcp_{arm}.json"
    path.write_text(json.dumps({"mcpServers": {k: servers[k] for k in keep}}, indent=1), encoding="utf-8")
    return path


def prompt_for(task: dict, arm: str = "none") -> str:
    folder, rid = REPO_IDS[task["repo"]]
    return (f"{task['q']}\n\n"
            f"Context: the repository is the folder ./{folder} (RepoIntel repo_id, if you have RepoIntel "
            f"tools: {rid}). Find the answer in the code, then reply in at most 6 lines naming exact "
            f"file paths and identifiers. Do not modify anything."
            + (" Use the RepoIntel MCP tools (search_code, grep_code, file_outline, read_lines, "
               "find_symbol_references, get_impact) first; fall back to Read/Grep only if they don't answer it."
               if arm == "guided" else ""))


def grade(answer: str, keys: list) -> tuple[bool, int, int]:
    low = answer.lower()
    hit = 0
    for k in keys:
        if isinstance(k, dict):
            ok = sum(any(a.lower() in low for a in alts) for alts in k["of"]) >= k["min"]
        else:
            ok = any(a.lower() in low for a in k)
        hit += ok
    return hit == len(keys), hit, len(keys)


def run_one(task: dict, arm: str, rep: int, model: str, cfg: Path, tool_search: str = "") -> dict:
    allowed = BASE_TOOLS + ({"none": [], "repointel": ["mcp__repointel"],
                             "both": ["mcp__repointel", "mcp__ice"], "guided": ["mcp__repointel"]}[arm])
    cmd = [str(CLAUDE), "-p", "--output-format", "json", "--model", model,
           "--strict-mcp-config", "--mcp-config", str(cfg),
           "--allowedTools", ",".join(allowed), "--disallowedTools", ",".join(DENY),
           "--max-turns", "30"]  # prompt goes via stdin: newlines in a .cmd argument cut the command line
    env = dict(os.environ)
    if tool_search:  # e.g. auto:5 loads a small tool list up front instead of spending a ToolSearch turn
        env["ENABLE_TOOL_SEARCH"] = tool_search
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=WORKSPACE, env=env, input=prompt_for(task, arm), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=900)
    wall = time.monotonic() - t0
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        out = {"is_error": True, "result": (proc.stdout + proc.stderr)[-2000:]}
    u = out.get("usage") or {}
    answer = out.get("result") or ""
    ok, hit, total = grade(answer, task["keys"])
    row = {
        "task": task["id"], "arm": arm, "rep": rep, "model": model,
        "correct": ok and not out.get("is_error"), "keys_hit": hit, "keys_total": total,
        "input_tokens": u.get("input_tokens", 0),
        "cache_creation_tokens": u.get("cache_creation_input_tokens", 0),
        "cache_read_tokens": u.get("cache_read_input_tokens", 0),
        "output_tokens": u.get("output_tokens", 0),
        "cost_usd": out.get("total_cost_usd", 0.0),
        "turns": out.get("num_turns", 0),
        "duration_s": round(wall, 1),
        "is_error": bool(out.get("is_error")),
        "answer": answer,
        "session_id": out.get("session_id"),
        "tool_search": tool_search or "default",
    }
    row["total_input_tokens"] = row["input_tokens"] + row["cache_creation_tokens"] + row["cache_read_tokens"]
    return row


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default="none,repointel,both")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--tasks", default="")
    ap.add_argument("--task-file", default="tasks.json")
    ap.add_argument("--tool-search", default="", help="ENABLE_TOOL_SEARCH for the agent. auto:5 measured +33%% tokens (CHANGELOG 1.9.2): leave unset")
    a = ap.parse_args()
    RESULTS.mkdir(exist_ok=True)
    tasks = json.loads((HERE / a.task_file).read_text(encoding="utf-8"))
    if a.tasks:
        tasks = [t for t in tasks if t["id"] in a.tasks.split(",")]
    arms = a.arms.split(",")
    cfgs = {arm: mcp_config(arm) for arm in arms}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    out_path = RESULTS / f"runs_{stamp}.jsonl"
    jobs = [(t, arm, r) for r in range(a.reps) for t in tasks for arm in arms]
    with cf.ThreadPoolExecutor(a.jobs) as ex, out_path.open("w", encoding="utf-8") as fh:
        futs = {ex.submit(run_one, t, arm, r, a.model, cfgs[arm], a.tool_search): (t["id"], arm, r) for t, arm, r in jobs}
        for f in cf.as_completed(futs):
            row = f.result()
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"{row['task']} {row['arm']:9} rep{row['rep']} correct={row['correct']} "
                  f"in={row['total_input_tokens']} out={row['output_tokens']} turns={row['turns']} "
                  f"${row['cost_usd']:.4f} {row['duration_s']}s err={row['is_error']}", flush=True)
    print("results:", out_path)


if __name__ == "__main__":
    main()
