"""FIX-AUTO-01: scheduled self-audit (new/resolved findings, triage, reports)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core import selfaudit  # noqa: E402


class FakeDB:
    def __init__(self, repo_path, rows):
        self.repo_path, self.rows, self.triage = repo_path, rows, {}

    def list_repositories(self):
        return [{"id": "r1", "name": "demo", "url": str(self.repo_path), "status": "ready"},
                {"id": "r2", "name": "remote", "url": "https://github.com/x/y", "status": "ready"}]

    def get_findings(self, repo_id, limit=500):
        return list(self.rows)

    def get_triage(self, repo_id):
        return self.triage


def _row(rule, f, line, sev="major", msg=None):
    return {"rule_id": rule, "file_path": f, "line_start": line, "severity": sev, "tool": "ruff",
            "message": msg or f"{rule} in {f}"}


def test_baseline_then_new_resolved_and_triage(tmp_path, monkeypatch):
    monkeypatch.setattr(selfaudit, "_data_dir", lambda: tmp_path / "reports")
    repo = tmp_path / "repo"
    repo.mkdir()
    db = FakeDB(repo, [_row("ruff-S608", "a.py", 3), _row("ruff-F401", "b.py", 1, "minor")])
    reindexed = []
    phase1 = SimpleNamespace(db=db, incremental_update=lambda rid: reindexed.append(rid) or {"status": "ok"})

    first = selfaudit.run_self_audit(phase1, sync_goals=False)
    r1 = next(r for r in first["repos"] if r["repo_id"] == "r1")
    assert r1["baseline_run"] and r1["new_count"] == 0 and r1["open_findings"] == 2
    assert next(r for r in first["repos"] if r["repo_id"] == "r2")["skipped"]   # not on local disk
    assert reindexed == ["r1"]

    # next run: one finding fixed, one new (a line shift of an old one is NOT new)
    db.rows = [_row("ruff-S608", "a.py", 9), _row("audit-lifecycle-no-remove", "main.py", 5,
                                                  msg="'goal' records can be created and listed")]
    second = selfaudit.run_self_audit(phase1, sync_goals=False)
    r1 = next(r for r in second["repos"] if r["repo_id"] == "r1")
    assert r1["new_count"] == 1 and r1["resolved_count"] == 1
    assert r1["new"][0]["rule_id"] == "audit-lifecycle-no-remove"
    assert r1["lifecycle_and_auth"]

    # dismissed in triage -> neither open nor new
    db.triage = {"audit-lifecycle-no-remove|main.py|5": {"status": "dismissed"}}
    third = selfaudit.run_self_audit(phase1, sync_goals=False)
    r1 = next(r for r in third["repos"] if r["repo_id"] == "r1")
    assert r1["open_findings"] == 1 and r1["new_count"] == 0

    reports = sorted((tmp_path / "reports").glob("self_audit_*.md"))
    assert reports and "self-audit" in reports[-1].read_text(encoding="utf-8")
    assert json.loads((tmp_path / "reports" / "latest.json").read_text())["repos"]
    assert selfaudit.latest_report()["status"] if "status" in selfaudit.latest_report() else True


def test_only_one_run_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(selfaudit, "_data_dir", lambda: tmp_path)
    assert selfaudit._RUN_LOCK.acquire(blocking=False)
    try:
        assert selfaudit.run_self_audit(SimpleNamespace(db=None))["status"] == "already_running"
    finally:
        selfaudit._RUN_LOCK.release()


def test_routes_registered():
    from app.main import app

    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/api/v1/self-audit/run", "/api/v1/self-audit/latest"} <= paths
