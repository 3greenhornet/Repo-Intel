"""Unit tests for synthesized F2F event ledger and ICE-goal-ranked findings."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.core.bridge.event_ledger import (
    latest_seq,
    ledger_enabled,
    read_events,
    record_event,
)
from app.core.bridge.goal_ranked_findings import (
    rank_findings_by_goals,
    sync_rank_for_case,
)


def test_event_ledger_cursor_and_toggle(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("REPOINTEL_EVENT_LEDGER", raising=False)
    assert ledger_enabled() is False
    monkeypatch.setenv("REPOINTEL_EVENT_LEDGER", "1")
    assert ledger_enabled() is True

    db_path = tmp_path / "ledger.db"
    s1 = record_event(db_path, "IndexCompleted", repo_id="r1", details={"files": 3})
    s2 = record_event(db_path, "FindingDetected", repo_id="r1", severity="CRITICAL")
    s3 = record_event(db_path, "IndexIncremental", repo_id="r2", details={"changes": 1})
    assert (s1, s2, s3) == (1, 2, 3)
    assert latest_seq(db_path) == 3
    assert latest_seq(db_path, "r1") == 2

    page1 = read_events(db_path, repo_id="r1", since=0, limit=1)
    assert page1["count"] == 1
    assert page1["has_more"] is True
    assert page1["next_cursor"] == 1
    assert page1["events"][0]["event_type"] == "IndexCompleted"

    page2 = read_events(db_path, repo_id="r1", since=page1["next_cursor"], limit=10)
    assert page2["count"] == 1
    assert page2["has_more"] is False
    assert page2["next_cursor"] == 2
    assert page2["events"][0]["event_type"] == "FindingDetected"


def test_goal_ranked_findings_file_bonus_and_tiebreak():
    goals = [{
        "goal_id": "g1",
        "statement": "Harden ice_client.py timeout handling",
        "kind": "reliability",
        "status": "active",
    }]
    findings = [
        {
            "id": "f_unrelated",
            "message": "Unused variable in helper",
            "file_path": "app/other.py",
            "line_start": 10,
            "severity": "critical",
            "rule_id": "r1",
            "finding_type": "bug",
        },
        {
            "id": "f_filepath_only",
            "message": "Unchecked return code",
            "file_path": "ice_client.py",
            "line_start": 5,
            "severity": "minor",
            "rule_id": "r2",
            "finding_type": "bug",
        },
    ]
    ranked = rank_findings_by_goals(findings, goals)
    # Exact file_path match scores 0.6 verbatim bonus even without prose overlap
    assert ranked[0]["id"] == "f_filepath_only"
    assert ranked[0]["matched_goal"]["goal_id"] == "g1"
    assert ranked[0]["goal_relevance"] == 0.6

    # Equal-score tie breaks in favor of HIGHER relevance, not lower
    tied = rank_findings_by_goals(
        [
            {"id": "low_rel", "message": "timeout", "file_path": "a.py", "line_start": 1, "severity": "critical"},
            {"id": "high_rel", "message": "Harden ice_client.py timeout handling", "file_path": "b.py", "line_start": 1, "severity": "info"},
        ],
        [{"goal_id": "g2", "statement": "Harden ice_client.py timeout handling", "status": "active"}],
    )
    assert tied[0]["id"] == "high_rel"


def test_sync_rank_detects_offline_fallback_and_triage():
    class _FakeOfflineIce:
        def sync_get_active_goals(self, case_id=None):
            return [{
                "goal_id": "fallback_1",
                "statement": "Develop and maintain secure, reliable architecture.",
                "status": "active",
                "source": "offline_fallback",
            }]

    class _FakeDb:
        def get_findings(self, repo_id, limit=500):
            return [
                {
                    "id": "f_dismissed",
                    "rule_id": "r1",
                    "file_path": "app/a.py",
                    "line_start": 10,
                    "severity": "critical",
                    "message": "Critical issue already dismissed",
                    "finding_type": "security",
                },
                {
                    "id": "f_open",
                    "rule_id": "r2",
                    "file_path": "app/b.py",
                    "line_start": 20,
                    "severity": "critical",
                    "message": "Critical open issue",
                    "finding_type": "security",
                },
            ]

        def get_triage(self, repo_id):
            return {"r1|app/a.py|10": {"status": "dismissed", "reason": "false alarm"}}

    res = sync_rank_for_case(_FakeDb(), _FakeOfflineIce(), "repo-1", "case_1")
    # Offline fallback goals must NOT claim goals_available=True
    assert res["goals_available"] is False
    assert res["ranked_by"] == "severity_only"
    assert res["active_goal_count"] == 0
    # Dismissed finding scores lower (triage_open=0.0) than open one
    assert res["findings"][0]["id"] == "f_open"
    assert res["findings"][1]["id"] == "f_dismissed"
    assert res["findings"][0]["goal_rank_score"] > res["findings"][1]["goal_rank_score"]
