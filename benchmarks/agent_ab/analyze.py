"""Summarise an A/B run: accuracy, real token usage, turns, time, and which tools the agent actually used.

    python analyze.py results/runs_<stamp>.jsonl  > results/summary_<stamp>.md
"""
from __future__ import annotations

import json
import statistics as st
import sys
from collections import Counter, defaultdict
from pathlib import Path

TRANSCRIPTS = Path.home() / ".claude" / "projects" / "C--claude-env-intel-ice-workspace"


def tool_calls(session_id: str | None) -> Counter:
    c: Counter = Counter()
    if not session_id:
        return c
    f = TRANSCRIPTS / f"{session_id}.jsonl"
    if not f.exists():
        return c
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = ev.get("message") or {}
        if ev.get("type") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        for part in msg["content"]:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                name = part.get("name", "?")
                c["mcp" if name.startswith("mcp__") else "builtin"] += 1
                c[name] += 1
    return c


def fmt(xs: list[float]) -> str:
    if not xs:
        return "-"
    return f"{st.mean(xs):,.0f} (median {st.median(xs):,.0f})"


def main(path: str) -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # "×" broke under the Windows console code page
    rows = [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    for r in rows:
        r["tools"] = tool_calls(r.get("session_id"))
    arms = [a for a in ("none", "repointel", "both", "guided") if any(r["arm"] == a for r in rows)]
    by = defaultdict(list)
    for r in rows:
        by[r["arm"]].append(r)

    print(f"# Agent A/B benchmark ({Path(path).name})\n")
    print(f"Model: {rows[0]['model']}. Runs: {len(rows)}. Each run is a fresh headless Claude Code session.\n")
    print("| Arm | Correct | Total input tokens / run | Output tokens / run | Turns / run | Time / run (s) | Tool calls / run (MCP) |")
    print("|---|---|---|---|---|---|---|")
    for a in arms:
        rs = by[a]
        ok = sum(r["correct"] for r in rs)
        calls = [sum(v for k, v in r["tools"].items() if k in ("mcp", "builtin")) for r in rs]
        mcp = [r["tools"].get("mcp", 0) for r in rs]
        print(f"| {a} | {ok}/{len(rs)} | {fmt([r['total_input_tokens'] for r in rs])} | "
              f"{fmt([r['output_tokens'] for r in rs])} | {st.mean([r['turns'] for r in rs]):.1f} | "
              f"{st.mean([r['duration_s'] for r in rs]):.0f} | {st.mean(calls):.1f} ({st.mean(mcp):.1f}) |")

    base = {(r["task"], r["rep"]): r for r in by.get("none", [])}
    print("\n## Paired with the no-MCP arm (same task, same repeat)\n")
    for a in arms:
        if a == "none":
            continue
        diffs = [r["total_input_tokens"] / base[(r["task"], r["rep"])]["total_input_tokens"] - 1
                 for r in by[a] if (r["task"], r["rep"]) in base and base[(r["task"], r["rep"])]["total_input_tokens"]]
        if diffs:
            fewer = sum(d < 0 for d in diffs)
            print(f"- **{a}**: total input tokens {st.mean(diffs):+.0%} on average vs none "
                  f"(median {st.median(diffs):+.0%}); fewer tokens in {fewer}/{len(diffs)} pairs.")

    print("\n## Per task (mean total input tokens; correct runs out of 2)\n")
    tasks = sorted({r["task"] for r in rows})
    print("| Task | " + " | ".join(arms) + " |")
    print("|---|" + "---|" * len(arms))
    for t in tasks:
        cells = []
        for a in arms:
            rs = [r for r in by[a] if r["task"] == t]
            if rs:
                cells.append(f"{st.mean([r['total_input_tokens'] for r in rs]):,.0f} ({sum(r['correct'] for r in rs)}/{len(rs)})")
            else:
                cells.append("-")
        print(f"| {t} | " + " | ".join(cells) + " |")

    print("\n## Which tools were used\n")
    for a in arms:
        c: Counter = Counter()
        for r in by[a]:
            c.update({k: v for k, v in r["tools"].items() if k not in ("mcp", "builtin")})
        print(f"- **{a}**: " + ", ".join(f"{k} ×{v}" for k, v in c.most_common()) )

    wrong = [r for r in rows if not r["correct"]]
    if wrong:
        print("\n## Wrong or incomplete answers\n")
        for r in wrong:
            print(f"- {r['task']} / {r['arm']} / rep {r['rep']}: keys {r['keys_hit']}/{r['keys_total']}"
                  f"{' (error)' if r['is_error'] else ''}: {r['answer'][:220].replace(chr(10), ' ')}")


if __name__ == "__main__":
    main(sys.argv[1])
