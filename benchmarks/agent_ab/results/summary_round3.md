# Agent A/B benchmark (runs_combined_round3.jsonl)

Model: sonnet. Runs: 36. Each run is a fresh headless Claude Code session.

| Arm | Correct | Total input tokens / run | Output tokens / run | Turns / run | Time / run (s) | Tool calls / run (MCP) |
|---|---|---|---|---|---|---|
| none | 12/12 | 169,550 (median 156,702) | 1,039 (median 994) | 5.0 | 75 | 4.0 (0.0) |
| repointel | 12/12 | 147,882 (median 158,634) | 995 (median 1,004) | 4.5 | 109 | 3.5 (0.0) |
| guided | 12/12 | 187,225 (median 160,994) | 1,024 (median 910) | 5.0 | 261 | 4.0 (1.6) |

## Paired with the no-MCP arm (same task, same repeat)

- **repointel**: total input tokens -9% on average vs none (median +0%); fewer tokens in 6/12 pairs.
- **guided**: total input tokens +19% on average vs none (median +1%); fewer tokens in 5/12 pairs.

## Per task (mean total input tokens; correct runs out of 2)

| Task | none | repointel | guided |
|---|---|---|---|
| H1 | 157,504 (2/2) | 158,634 (2/2) | 318,038 (2/2) |
| H2 | 117,738 (2/2) | 119,171 (2/2) | 162,164 (2/2) |
| H3 | 231,408 (2/2) | 167,270 (2/2) | 160,322 (2/2) |
| H4 | 138,567 (2/2) | 138,258 (2/2) | 140,302 (2/2) |
| H5 | 234,648 (2/2) | 163,587 (2/2) | 185,048 (2/2) |
| H6 | 137,436 (2/2) | 140,374 (2/2) | 157,476 (2/2) |

## Which tools were used

- **none**: Grep ×30, Read ×18
- **repointel**: Grep ×27, Read ×15
- **guided**: ToolSearch ×12, Grep ×11, mcp__repointel__grep_code ×10, mcp__repointel__read_lines ×6, Read ×6, mcp__repointel__search_code ×3
