# Agent A/B benchmark (runs_20261201T165431.jsonl)

Model: sonnet. Runs: 48. Each run is a fresh headless Claude Code session.

| Arm | Correct | Total input tokens / run | Output tokens / run | Turns / run | Time / run (s) | Tool calls / run (MCP) |
|---|---|---|---|---|---|---|
| none | 16/16 | 110,065 (median 117,536) | 600 (median 653) | 2.8 | 68 | 1.8 (0.0) |
| repointel | 16/16 | 115,252 (median 118,384) | 660 (median 694) | 3.0 | 105 | 2.0 (0.0) |
| both | 16/16 | 123,298 (median 123,542) | 668 (median 666) | 3.1 | 105 | 2.1 (0.0) |

## Paired with the no-MCP arm (same task, same repeat)

- **repointel**: total input tokens +7% on average vs none (median +1%); fewer tokens in 4/16 pairs.
- **both**: total input tokens +15% on average vs none (median +5%); fewer tokens in 1/16 pairs.

## Per task (mean total input tokens; correct runs out of 2)

| Task | none | repointel | both |
|---|---|---|---|
| T1 | 118,102 (2/2) | 118,536 (2/2) | 123,906 (2/2) |
| T2 | 97,039 (2/2) | 77,146 (2/2) | 123,263 (2/2) |
| T3 | 116,905 (2/2) | 117,930 (2/2) | 122,444 (2/2) |
| T4 | 95,491 (2/2) | 155,536 (2/2) | 121,484 (2/2) |
| T5 | 117,815 (2/2) | 139,503 (2/2) | 145,542 (2/2) |
| T6 | 75,541 (2/2) | 76,122 (2/2) | 79,108 (2/2) |
| T7 | 118,721 (2/2) | 119,688 (2/2) | 123,878 (2/2) |
| T8 | 140,905 (2/2) | 117,557 (2/2) | 146,762 (2/2) |

## Which tools were used

- **none**: Grep ×17, Read ×12
- **repointel**: Grep ×22, Read ×10
- **both**: Grep ×19, Read ×14
