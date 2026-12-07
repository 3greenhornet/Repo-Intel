"""FIX-050 — findings grouped into review / maintain / cleanup, legacy paths
ranked last, root-anchored exclude patterns, ruff S608 on trusted SQL."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.analysis.finding_tiers import annotate, finding_tier, health  # noqa: E402


def _f(rule, sev, ftype, path="ice/case_engine/x.py"):
    return {"rule_id": rule, "severity": sev, "finding_type": ftype, "file_path": path}


def test_tiers():
    assert finding_tier(_f("gap:missing-docstring", "minor", "doc_gap")) == "cleanup"
    assert finding_tier(_f("gap:unguarded-io", "major", "error_handling_gap")) == "cleanup"
    assert finding_tier(_f("repointel:smell/long-function", "minor", "code_smell")) == "cleanup"
    assert finding_tier(_f("ruff-F401", "minor", "code_smell")) == "cleanup"
    assert finding_tier(_f("repointel:smell/high-complexity", "major", "code_smell")) == "maintain"
    assert finding_tier(_f("gap:untested-module", "major", "test_gap")) == "maintain"
    assert finding_tier(_f("ruff-S110", "major", "vulnerability")) == "maintain"
    assert finding_tier(_f("ruff-F821", "major", "bug")) == "review"
    assert finding_tier(_f("repointel:security/sql-string-concat", "major", "vulnerability")) == "review"
    assert finding_tier(_f("gap:stub-not-implemented", "major", "incomplete_feature")) == "review"
    # anything critical or blocking is always reviewed, whatever its rule
    assert finding_tier(_f("gap:missing-docstring", "critical", "doc_gap")) == "review"


def test_low_priority_paths_and_focus():
    rows = annotate([_f("ruff-F821", "major", "bug", "ice/engine/old.py"),
                     _f("ruff-F821", "major", "bug", "ice/case_engine/new.py"),
                     _f("gap:missing-docstring", "minor", "doc_gap", "ice/case_engine/new.py")],
                    ["ice/engine/**"])
    assert [(r["tier"], r["low_priority"], r["focus"]) for r in rows] == [
        ("review", True, False), ("review", False, True), ("cleanup", False, False)]


def test_health_ignores_cleanup_and_discounts_legacy():
    rows = annotate([_f("ruff-F821", "major", "bug")] * 2
                    + [_f("ruff-F821", "major", "bug", "ice/engine/a.py")] * 4
                    + [_f("gap:untested-module", "major", "test_gap")] * 2
                    + [_f("gap:missing-docstring", "minor", "doc_gap")] * 1000, ["ice/engine/**"])
    h = health(rows, loc=1000)
    # 2 review x1 + 4 legacy x0.25 + 2 maintain x0.5 + 1000 cleanup x0
    assert h["penalty"] == 4.0 and h["health_score"] == 96.0
    assert h["by_tier"] == {"focus": 2, "maintain": 2, "low_priority": 4, "cleanup": 1000}
    assert h["total_findings"] == 1008 and h["focus_findings"] == 2


def test_root_anchored_exclude_pattern(tmp_path):
    from app.core.ingestion.file_walker import _is_excluded, walk_repository

    assert _is_excluded("scripts/action_tail.py", ["/scripts/**"])
    assert not _is_excluded("ice/scripts/apply_ice_migrations.py", ["/scripts/**"])
    assert _is_excluded("ice/scripts/x.py", ["scripts/**"])  # unanchored: any depth, as before
    for d in ("scripts", "ice/scripts"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "a.py").write_text("x = 1\n")
    assert {f.path for f in walk_repository(tmp_path, None, ["/scripts/**"])} == {"ice/scripts/a.py"}


def test_ruff_s608_dropped_only_for_trusted_sql(tmp_path, monkeypatch):
    import json
    import subprocess

    import app.core.analysis.external_tools as et

    (tmp_path / "db.py").write_text(
        "COLS = 'a, b'\n"
        "def ok(cur, x):\n"
        "    cur.execute(f'SELECT {COLS} FROM t WHERE a = ?', (x,))\n"
        "def bad(cur, name):\n"
        "    cur.execute(f\"SELECT a FROM t WHERE b = '{name}'\")\n")
    hits = [{"filename": str(tmp_path / "db.py"), "code": "S608", "message": "sql",
             "location": {"row": row}, "end_location": {"row": row}} for row in (3, 5)]
    monkeypatch.setattr(et, "_enabled", lambda name: True)
    monkeypatch.setattr(et, "_module_available", lambda name: True)
    monkeypatch.setattr(et, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(hits), ""))
    out = et.run_ruff(tmp_path)
    assert [(f.rule_id, f.line_start) for f in out] == [("ruff-S608", 5)]


def test_repo_patterns_endpoint_roundtrip(monkeypatch):
    import json
    import sqlite3

    from fastapi.testclient import TestClient

    import app.main as m

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE repositories (id TEXT PRIMARY KEY, config TEXT)")
    conn.execute("INSERT INTO repositories VALUES ('r1', ?)",
                 (json.dumps({"include_patterns": [], "exclude_patterns": ["*repomix*"]}),))

    class DB:
        def __init__(self):
            self.conn = conn

        def get_repository(self, rid):
            return {"id": rid} if rid == "r1" else None

    class P1:
        db = DB()

    monkeypatch.setattr(m, "get_pipelines", lambda: (P1(), None))
    c = TestClient(m.app)
    r = c.put("/api/v1/repos/r1/patterns", json={"low_priority_paths": ["ice/engine/**", " "]})
    assert r.status_code == 200, r.text
    assert r.json()["exclude_patterns"] == ["*repomix*"]  # left out = kept
    assert r.json()["low_priority_paths"] == ["ice/engine/**"]
    assert c.get("/api/v1/repos/nope/patterns").status_code == 404
