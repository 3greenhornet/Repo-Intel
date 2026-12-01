# Agent A/B benchmark (runs_20261201T171609.jsonl)

Model: sonnet. Runs: 36. Each run is a fresh headless Claude Code session.

| Arm | Correct | Total input tokens / run | Output tokens / run | Turns / run | Time / run (s) | Tool calls / run (MCP) |
|---|---|---|---|---|---|---|
| none | 12/12 | 169,550 (median 156,702) | 1,039 (median 994) | 5.0 | 75 | 4.0 (0.0) |
| repointel | 12/12 | 147,616 (median 158,098) | 957 (median 1,008) | 4.5 | 89 | 3.5 (0.0) |
| guided | 12/12 | 175,346 (median 158,835) | 964 (median 932) | 5.0 | 271 | 4.0 (2.8) |

## Paired with the no-MCP arm (same task, same repeat)

- **repointel**: total input tokens -7% on average vs none (median -0%); fewer tokens in 6/12 pairs.
- **guided**: total input tokens +14% on average vs none (median +2%); fewer tokens in 5/12 pairs.

## Per task (mean total input tokens; correct runs out of 2)

| Task | none | repointel | guided |
|---|---|---|---|
| H1 | 157,504 (2/2) | 157,714 (2/2) | 291,550 (2/2) |
| H2 | 117,738 (2/2) | 118,536 (2/2) | 181,662 (2/2) |
| H3 | 231,408 (2/2) | 167,760 (2/2) | 161,114 (2/2) |
| H4 | 138,567 (2/2) | 139,436 (2/2) | 118,236 (2/2) |
| H5 | 234,648 (2/2) | 142,921 (2/2) | 141,748 (2/2) |
| H6 | 137,436 (2/2) | 159,330 (2/2) | 157,764 (2/2) |

## Which tools were used

- **none**: Grep ×30, Read ×18
- **repointel**: Grep ×27, Read ×14, ToolSearch ×1
- **guided**: mcp__repointel__grep_code ×15, ToolSearch ×12, mcp__repointel__read_lines ×10, mcp__repointel__search_code ×7, mcp__repointel__file_outline ×2, Grep ×1, Read ×1
