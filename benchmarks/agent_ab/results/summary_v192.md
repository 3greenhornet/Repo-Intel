# Agent A/B benchmark (runs_v192.jsonl)

Model: sonnet. Runs: 24. Each run is a fresh headless Claude Code session.

| Arm | Correct | Total input tokens / run | Output tokens / run | Turns / run | Time / run (s) | Tool calls / run (MCP) |
|---|---|---|---|---|---|---|
| none | 12/12 | 169,550 (median 156,702) | 1,039 (median 994) | 5.0 | 75 | 4.0 (0.0) |
| guided | 12/12 | 118,159 (median 120,680) | 787 (median 770) | 3.5 | 76 | 2.5 (2.5) |

## Paired with the no-MCP arm (same task, same repeat)

- **guided**: total input tokens -23% on average vs none (median -29%); fewer tokens in 7/12 pairs.

## Per task (mean total input tokens; correct runs out of 2)

| Task | none | guided |
|---|---|---|
| H1 | 157,504 (2/2) | 163,419 (2/2) |
| H2 | 117,738 (2/2) | 120,322 (2/2) |
| H3 | 231,408 (2/2) | 122,773 (2/2) |
| H4 | 138,567 (2/2) | 79,818 (2/2) |
| H5 | 234,648 (2/2) | 81,700 (2/2) |
| H6 | 137,436 (2/2) | 140,924 (2/2) |

## Which tools were used

- **none**: Grep ×30, Read ×18
- **guided**: mcp__repointel__grep_code ×13, mcp__repointel__search_code ×8, mcp__repointel__read_lines ×6, mcp__repointel__find_symbol_references ×3
