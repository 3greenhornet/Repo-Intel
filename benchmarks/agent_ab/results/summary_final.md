# Agent A/B benchmark (runs_final.jsonl)

Model: sonnet. Runs: 24. Each run is a fresh headless Claude Code session.

| Arm | Correct | Total input tokens / run | Output tokens / run | Turns / run | Time / run (s) | Tool calls / run (MCP) |
|---|---|---|---|---|---|---|
| none | 12/12 | 169,550 (median 156,702) | 1,039 (median 994) | 5.0 | 75 | 4.0 (0.0) |
| guided | 12/12 | 143,135 (median 156,863) | 789 (median 818) | 3.9 | 103 | 2.9 (1.9) |

## Paired with the no-MCP arm (same task, same repeat)

- **guided**: total input tokens -8% on average vs none (median -3%); fewer tokens in 7/12 pairs.

## Per task (mean total input tokens; correct runs out of 2)

| Task | none | guided |
|---|---|---|
| H1 | 157,504 (2/2) | 170,559 (2/2) |
| H2 | 117,738 (2/2) | 135,888 (2/2) |
| H3 | 231,408 (2/2) | 160,208 (2/2) |
| H4 | 138,567 (2/2) | 116,846 (2/2) |
| H5 | 234,648 (2/2) | 118,198 (2/2) |
| H6 | 137,436 (2/2) | 157,112 (2/2) |

## Which tools were used

- **none**: Grep ×30, Read ×18
- **guided**: ToolSearch ×12, mcp__repointel__grep_code ×9, mcp__repointel__search_code ×8, mcp__repointel__read_lines ×5, mcp__repointel__find_symbol_references ×1
