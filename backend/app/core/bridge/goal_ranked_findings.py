"""app/core/bridge/goal_ranked_findings.py — ICE-goal-weighted findings.

The friend-to-friend contract's other half (ICE PLAN.md §5 A: "RepoIntel
uses ICE goals to rank findings"; intention 9: "RepoIntel uses ICE's
goals to decide which findings matter"). Today /findings ranks by
severity alone — the same five most-severe findings head every list
regardless of what the project is trying to do.

This module re-ranks findings against the case's ACTIVE goals:

  score = 0.55 × goal_relevance + 0.30 × severity_norm + 0.15 × triage_open

  goal_relevance — the max token-overlap between the finding's text
  (message + file path + rule) and any active goal statement. Findings
  unrelated to every goal score 0 there and sink; a minor finding that
  directly touches a stated goal floats above a critical one that does
  not (that is the point: relevance to intent, not raw severity).
  severity_norm    — blocker/critical=1.0, major=0.6, minor=0.3, else 0.2.
  triage_open     — 1.0 when the finding is not dismissed/accepted-risk.

Every ranked row carries its provenance: which goal matched (id +
statement + overlap) so the answer to "why is this first?" is auditable.
When ICE is unreachable the ranking degrades to the severity order and
says so in the response (`goals_available: false`) — never a silent
fabrication of relevance.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

_SEVERITY_NORM = {"blocker": 1.0, "critical": 1.0, "major": 0.6,
                  "minor": 0.3, "info": 0.2}
_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for",
         "with", "is", "are", "be", "it", "this", "that", "we", "our",
         "should", "must", "will", "when", "what", "which", "all", "any"}


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_]{3,}", (text or "").lower())
            if t not in _STOP}


def rank_findings_by_goals(
    findings: List[Dict[str, Any]],
    goals: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Re-rank findings against active goals (pure function).

    Adds to every row: goal_relevance, matched_goal {goal_id, statement,
    overlap}, goal_rank_score. Sorts by score desc, then severity, then
    file/line for determinism.
    """
    goal_tokens = [
        (g, _tokens(f"{g.get('statement', '')} {g.get('rationale') or ''}"))
        for g in goals
        if g.get("statement")
    ]
    out: List[Dict[str, Any]] = []
    for f in findings:
        ftext = " ".join(str(f.get(k) or "") for k in
                         ("message", "file_path", "rule_id", "finding_type", "title"))
        ftoks = _tokens(ftext)
        best = 0.0
        matched = None
        for g, gtoks in goal_tokens:
            if not gtoks or not ftoks:
                continue
            overlap = len(ftoks & gtoks) / max(1, len(gtoks))
            if overlap > best:
                best = overlap
                matched = {
                    "goal_id": g.get("goal_id"),
                    "statement": (g.get("statement") or "")[:120],
                    "overlap": round(overlap, 3),
                    "kind": g.get("kind"),
                }
        # small-file-path bonus: a finding in a file the goal names
        # verbatim is a direct hit even under tokenization noise
        if matched and best < 0.5:
            for g, _ in goal_tokens:
                stmt = (g.get("statement") or "").lower()
                fpath = (f.get("file_path") or "").lower()
                if fpath and len(fpath) > 4 and fpath in stmt:
                    best = max(best, 0.6)
                    matched = {"goal_id": g.get("goal_id"),
                               "statement": stmt[:120],
                               "overlap": 0.6, "kind": g.get("kind"),
                               "note": "goal names this file directly"}
                    break
        sev = _SEVERITY_NORM.get(str(f.get("severity") or "").lower(), 0.2)
        triage = (f.get("triage") or {}).get("status") if isinstance(f.get("triage"), dict) else None
        triage_open = 0.0 if triage in ("dismissed", "accepted_risk") else 1.0
        score = 0.55 * min(1.0, best * 2.0) + 0.30 * sev + 0.15 * triage_open
        row = dict(f)
        row["goal_relevance"] = round(best, 3)
        row["matched_goal"] = matched
        row["goal_rank_score"] = round(score, 4)
        out.append(row)
    out.sort(key=lambda r: (-r["goal_rank_score"],
                            r.get("goal_relevance", 0.0),
                            str(r.get("file_path") or ""),
                            int(r.get("line_start") or 0)))
    return out


def sync_rank_for_case(
    db,
    ice_client,
    repo_id: str,
    case_id: Optional[str],
    limit: int = 50,
) -> Dict[str, Any]:
    """The route body: findings + ICE goals -> ranked, with provenance."""
    findings = db.get_findings(repo_id, limit=500)
    goals: List[Dict[str, Any]] = []
    goals_available = False
    if ice_client is not None:
        try:
            goals = ice_client.sync_get_active_goals(case_id or "case_default") or []
            goals_available = True
        except Exception as exc:
            logger.debug(f"goal fetch failed for ranking: {exc}")
    active = [g for g in goals if g.get("status") in (None, "active", "exploring")]
    ranked = rank_findings_by_goals(findings, active)[: max(1, min(limit, 200))]
    return {
        "repo_id": repo_id,
        "case_id": case_id,
        "goals_available": goals_available,
        "active_goal_count": len(active),
        "ranked_by": "ice_goals" if (goals_available and active) else "severity_only",
        "findings": ranked,
        "total": len(ranked),
    }
