"""app/core/bridge/goal_ranked_findings.py — ICE-goal-weighted findings.

The friend-to-friend contract's other half (ICE PLAN.md §5 A: "RepoIntel
uses ICE goals to rank findings"; intention 9: "RepoIntel uses ICE's
goals to decide which findings matter"). Today /findings ranks by
severity alone — the same five most-severe findings head every list
regardless of what the project is trying to do.

This module re-ranks findings against the case's ACTIVE goals:

  score = 0.55 × goal_relevance + 0.30 × severity_norm + 0.15 × triage_open

  goal_relevance — the max token-overlap between the finding's text
  (message + file path + rule) and any active goal statement (or 0.6 when
  the goal explicitly names the finding's file path). Findings unrelated
  to every goal score 0 there and sink; a minor finding that directly
  touches a stated goal floats above a critical one that does not.
  severity_norm  — blocker/critical=1.0, major=0.6, minor=0.3, else 0.2.
  triage_open    — 1.0 when the finding is not dismissed/accepted-risk
  (0.0 when triaged, reading finding_triage when pre-attached rows are absent).

Every ranked row carries its provenance: which goal matched (id +
statement + overlap) so the answer to "why is this first?" is auditable.
When ICE is unreachable (or returns only offline_fallback goals), the
ranking degrades honestly to severity order (`goals_available: false`,
`ranked_by: "severity_only"`) — never a silent fabrication of relevance.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

_SEVERITY_NORM = {"blocker": 1.0, "critical": 1.0, "high": 0.8,
                  "major": 0.6, "medium": 0.5, "minor": 0.3, "low": 0.2, "info": 0.2}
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
    overlap}, goal_rank_score. Sorts by score desc, relevance desc,
    severity desc, then file/line for determinism.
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
        # Verbatim file-path bonus runs even when token overlap was 0.0
        if best < 0.5:
            fpath = (f.get("file_path") or "").lower()
            if fpath and len(fpath) > 4:
                for g, _ in goal_tokens:
                    stmt = (g.get("statement") or "").lower()
                    if fpath in stmt:
                        best = max(best, 0.6)
                        matched = {
                            "goal_id": g.get("goal_id"),
                            "statement": (g.get("statement") or "")[:120],
                            "overlap": 0.6,
                            "kind": g.get("kind"),
                            "note": "goal names this file directly",
                        }
                        break
        sev = _SEVERITY_NORM.get(str(f.get("severity") or "").lower(), 0.2)
        triage = (f.get("triage") or {}).get("status") if isinstance(f.get("triage"), dict) else None
        triage_open = 0.0 if triage in ("dismissed", "accepted_risk") else 1.0
        score = 0.55 * min(1.0, best * 2.0) + 0.30 * sev + 0.15 * triage_open
        if f.get("low_priority"):
            score *= 0.5
        row = dict(f)
        row["goal_relevance"] = round(best, 3)
        row["matched_goal"] = matched
        row["goal_rank_score"] = round(score, 4)
        out.append(row)
    out.sort(key=lambda r: (-r["goal_rank_score"],
                            -r.get("goal_relevance", 0.0),
                            -_SEVERITY_NORM.get(str(r.get("severity") or "").lower(), 0.2),
                            str(r.get("file_path") or ""),
                            int(r.get("line_start") or 0)))
    return out


def _attach_db_triage(db, repo_id: str, findings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Populate triage metadata on raw DB rows when caller didn't pre-apply it."""
    if not hasattr(db, "get_triage") or not findings:
        return findings
    if all("triage" in f for f in findings):
        return findings
    triage = db.get_triage(repo_id) or {}
    if not triage:
        return findings
    out = []
    for r in findings:
        if "triage" in r:
            out.append(r)
            continue
        fp = f"{r.get('rule_id') or ''}|{r.get('file_path') or ''}|{r.get('line_start') or 0}"
        t = triage.get(fp)
        out.append({**r, "fingerprint": fp, "triage": t} if t is not None else r)
    return out


def sync_rank_for_case(
    db,
    ice_client,
    repo_id: str,
    case_id: Optional[str],
    limit: int = 50,
    prepared_findings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The route body: findings + ICE goals -> ranked, with provenance."""
    findings = (
        prepared_findings
        if prepared_findings is not None
        else _attach_db_triage(db, repo_id, db.get_findings(repo_id, limit=500))
    )
    goals: List[Dict[str, Any]] = []
    goals_available = False
    if ice_client is not None:
        try:
            raw_goals = ice_client.sync_get_active_goals(case_id or "case_default") or []
            # _fallback_goals carries source='offline_fallback' when ICE was down
            live_goals = [g for g in raw_goals if g.get("source") != "offline_fallback"]
            if live_goals or not raw_goals:
                goals = live_goals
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
