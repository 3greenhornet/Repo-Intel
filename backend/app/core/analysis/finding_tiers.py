"""FIX-050 — sort findings into what a person should look at first.

A large repository produces thousands of findings, most of them cleanup
(missing docstrings, I/O without a try, minor style and size smells). Shown
all at once they bury the few that matter. Nothing here deletes or hides a
finding from the API: every row is labelled, and the dashboard and the health
score use the labels.

- ``tier``:
  - ``"review"``: bugs, vulnerabilities, unfinished code, anything critical or
    blocking — what can break or be exploited;
  - ``"maintain"``: big complexity, untested modules, swallowed exceptions,
    debt markers — worth planning, not urgent;
  - ``"cleanup"``: missing docstrings, I/O without a try, minor smells.
- ``low_priority``: the file matches one of the repository's stored
  ``low_priority_paths`` (legacy folders a person chose to look at last).
- ``focus``: review tier and not low priority — the default first view.
"""
from __future__ import annotations

from app.core.ingestion.file_walker import _is_excluded

CLEANUP_RULES = frozenset({
    "gap:missing-docstring",
    "gap:unguarded-io",
})
# Minor findings of these types are cleanup; a major or critical one is not.
CLEANUP_MINOR_TYPES = frozenset({"code_smell", "doc_gap", "error_handling_gap", "style"})
_MINOR = frozenset({"minor", "info", ""})
REVIEW_TYPES = frozenset({"bug", "vulnerability", "incomplete_feature", "security"})
# Security-flavoured rules that are usually about robustness, not attack:
# try/except/pass, try/except/continue, `random` for non-crypto use.
MAINTAIN_RULES = frozenset({"ruff-S110", "ruff-S112", "ruff-S311"})

# Health-score penalty weights. Cleanup costs nothing, maintenance half;
# anything in low-priority (legacy) paths a quarter of that.
SEVERITY_PENALTY = {"blocker": 10.0, "critical": 5.0, "major": 1.0, "minor": 0.1, "info": 0.0}
TIER_WEIGHT = {"review": 1.0, "maintain": 0.5, "cleanup": 0.0}
LOW_PRIORITY_WEIGHT = 0.25


def finding_tier(row: dict) -> str:
    rule = row.get("rule_id") or ""
    sev = (row.get("severity") or "").lower()
    if sev in ("blocker", "critical"):
        return "review"
    if rule in CLEANUP_RULES:
        return "cleanup"
    ftype = row.get("finding_type") or ""
    if sev in _MINOR and ftype in CLEANUP_MINOR_TYPES:
        return "cleanup"
    if rule in MAINTAIN_RULES or ftype not in REVIEW_TYPES:
        return "maintain"
    return "review"


def is_low_priority(path: str | None, patterns: list[str] | None) -> bool:
    if not path or not patterns:
        return False
    return _is_excluded(path.replace("\\", "/"), list(patterns))


def annotate(rows: list[dict], low_priority_paths: list[str] | None = None) -> list[dict]:
    """Return copies of `rows` with `tier`, `low_priority` and `focus` set."""
    out = []
    for r in rows:
        tier = finding_tier(r)
        low = is_low_priority(r.get("file_path"), low_priority_paths)
        out.append({**r, "tier": tier, "low_priority": low, "focus": tier == "review" and not low})
    return out


def health(rows: list[dict], loc: int = 0) -> dict:
    """Health score from annotated rows (see `annotate`). Penalty per 1,000
    lines (FIX-UI-17); cleanup findings are reported but cost nothing."""
    by_sev: dict[str, int] = {}
    by_type: dict[str, int] = {}
    by_tier = {"focus": 0, "maintain": 0, "low_priority": 0, "cleanup": 0}
    penalty = 0.0
    for f in rows:
        sev = f.get("severity") or "info"
        ft = f.get("finding_type") or "unknown"
        by_sev[sev] = by_sev.get(sev, 0) + 1
        by_type[ft] = by_type.get(ft, 0) + 1
        tier = f.get("tier") or "review"
        low = bool(f.get("low_priority"))
        by_tier["cleanup" if tier == "cleanup" else "low_priority" if low
                else "focus" if tier == "review" else "maintain"] += 1
        w = TIER_WEIGHT.get(tier, 1.0) * (LOW_PRIORITY_WEIGHT if low else 1.0)
        penalty += SEVERITY_PENALTY.get(sev, 0.0) * w
    kloc = max(1.0, (loc or 0) / 1000.0)
    density = penalty / kloc
    score = max(0, round(100 - density, 1))
    return {
        "health_score": score,
        "penalty": round(penalty, 1),
        "lines_of_code": loc or 0,
        "penalty_per_kloc": round(density, 2),
        "grade": ("A" if score >= 90 else "B" if score >= 75 else "C" if score >= 60
                  else "D" if score >= 40 else "F"),
        "by_severity": by_sev,
        "by_type": by_type,
        "by_tier": by_tier,
        "total_findings": len(rows),
        "focus_findings": by_tier["focus"],
    }
