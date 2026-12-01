# Agent A/B benchmark: does a real coding agent do better with RepoIntel's MCP tools?

`measure_mcp_savings.py` (in `backend/scripts/`) *simulates* an agent. This folder measures a real one:
headless Claude Code, a fresh session per run, the same model in every arm, and token counts taken from
Claude Code's own usage report.

## Arms
| Arm | Tools |
|---|---|
| `none` | Read, Grep, Glob (no MCP servers) |
| `repointel` | the same + RepoIntel's MCP tools (the agent decides whether to use them) |
| `both` | the same + RepoIntel's and ICE's MCP tools (measures the cost of ICE's tool list) |
| `guided` | RepoIntel's tools, and the prompt asks the agent to use them first |

Edits, shell, web and sub-agents are disabled in every arm, so the arms differ only in the MCP tools.

## Tasks
- `tasks.json`: 8 questions that name the identifier you would grep for (easy for grep).
- `tasks_hard.json`: 6 questions that describe behaviour without the identifier ("where is the same article
  counted only once?", "what breaks if the history-log function changes?").

Each task has answer keys checked against the code; `run_ab.py` grades every answer automatically.

## Run
```powershell
# once: the CLI inside the workspace, then sign in
npm install --prefix ..\..\..\.cache\tools\claude-code @anthropic-ai/claude-code
..\..\..\.cache\tools\claude-code\node_modules\.bin\claude.cmd /login

python run_ab.py --task-file tasks_hard.json --arms none,repointel,guided --reps 2 --jobs 2
python analyze.py results\runs_<stamp>.jsonl
```

## Reading the results honestly
- Every run carries a large fixed context (system prompt, the workspace `CLAUDE.md`), so a question's own
  cost is a small part of the total, and run-to-run noise is about ±10%: differences smaller than that mean
  nothing.
- Dollar cost depends on prompt caching (whichever run comes first pays to write the cache), so compare
  tokens and turns, not dollars.
- Many parallel jobs make every run start its own RepoIntel server and load models at the same time; the
  CPU saturates and MCP-arm times inflate. Use `--jobs 2` or less when time matters.
- `analyze.py` also counts which tools each run actually called. An arm with MCP tools available but zero
  MCP calls measures nothing about the tools.

## What it found (2026-12-01)
See `results/summary_*.md`. Among other things, it found five RepoIntel bugs, all fixed in CHANGELOG 1.9.1:
- the incremental update eroded the call graph;
- the file-only tools loaded the vector index;
- the server started slowly;
- `read_lines` ignored common argument names;
- the graph tools had unclear descriptions.

## Second pass: tokens (2026-12-02, CHANGELOG 1.9.2)
Each turn re-sends the whole context (~38k tokens here), so turns cost far more than tool output. Reading the
transcripts turn by turn showed one wasted turn per question: Claude Code loading RepoIntel's tools through
`ToolSearch`. The core tools now ask to be loaded up front (`_meta anthropic/alwaysLoad`), and the graph and
grep tools return compact, file-grouped results.

| | none | guided, 1.9.1 | guided, 1.9.2 |
|---|---|---|---|
| Correct | 12/12 | 12/12 | 12/12 |
| Input tokens / question | 169,550 | 143,135 | **118,159** |
| Turns | 5.0 | 3.9 | 3.5 |
| Time (s) | 75 | 103 | 76 |

Measured and rejected: `ENABLE_TOOL_SEARCH=auto:5` (it loads all of Claude Code's deferred tools too; +33%).
Output trimming alone changed totals by −1% (noise): fewer turns is the lever.
