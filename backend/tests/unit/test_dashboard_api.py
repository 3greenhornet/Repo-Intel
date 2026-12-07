"""Dashboard data fixes (FIX-UI-*): finding dedupe/normalisation, repo names, scoped graph."""
import os
import sys
from pathlib import Path

os.environ.setdefault("REPOINTEL_WARMUP", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.analysis.semgrep_runner import normalize_semgrep_rule_id  # noqa: E402
from app.db.sqlite_store import repo_display_name  # noqa: E402
from app.main import _dedupe_findings, _normalize_finding  # noqa: E402


def _f(tool, rule, line=10, sev="minor", ftype="vulnerability", fid=None):
    return {"id": fid or f"{tool}-{rule}-{line}", "tool": tool, "rule_id": rule, "severity": sev,
            "finding_type": ftype, "file_path": "a.py", "line_start": line, "message": rule}


def test_cross_tool_duplicates_merge_and_keep_highest_severity():
    rows = [_f("repointel", "weak-hash", sev="major"), _f("semgrep", "semgrep/insecure-hash", sev="critical")]
    out = _dedupe_findings(rows)
    assert len(out) == 1
    assert out[0]["severity"] == "critical"
    assert {s["tool"] for s in out[0]["reported_by"]} == {"repointel", "semgrep"}


def test_same_tool_different_rules_stay_separate():
    rows = [_f("repointel", "high-complexity", ftype="code_smell"),
            _f("repointel", "deep-nesting", ftype="code_smell")]
    assert len(_dedupe_findings(rows)) == 2


def test_different_lines_or_types_stay_separate():
    rows = [_f("a", "r", line=1), _f("b", "r", line=2), _f("c", "r", line=1, ftype="bug")]
    assert len(_dedupe_findings(rows)) == 3


def test_semgrep_rule_ids_lose_local_paths():
    assert normalize_semgrep_rule_id(
        "C.claude.env.intel-ice-workspace.repointel-ai-2.config.semgrep.security-hardcoded-secret"
    ) == "semgrep/security-hardcoded-secret"
    assert normalize_semgrep_rule_id("config.semgrep.x") == "semgrep/x"
    assert normalize_semgrep_rule_id("semgrep/already") == "semgrep/already"
    assert normalize_semgrep_rule_id(None) == "semgrep/finding"
    row = _normalize_finding({"tool": "semgrep", "rule_id": "a.b.c"})
    assert row["rule_id"] == "semgrep/c"
    assert _normalize_finding({"tool": "repointel", "rule_id": "x.y"})["rule_id"] == "x.y"


def test_repo_display_name_handles_windows_paths():
    assert repo_display_name(r"C:\work\repos\demo-web-shop", "id") == "demo-web-shop"
    assert repo_display_name(r"C:\work\repos\demo-web-shop" + "\\", "id") == "demo-web-shop"
    assert repo_display_name("https://github.com/o/r.git", "id") == "r"
    assert repo_display_name("", "abcdef1234") == "abcdef12"


def test_architecture_summary_is_scoped_to_repo(tmp_path):
    from app.core.storage.sqlite_graph_store import SQLiteGraphStore

    g = SQLiteGraphStore(tmp_path / "g.db")
    with g.conn:
        g.conn.executemany(
            "INSERT INTO nodes (id, qualified_name, entity_type, file_path) VALUES (?,?,?,?)",
            [("file:A:x.py", "x.py", "File", "x.py"), ("x.py::f::1", "f", "Function", "x.py"),
             ("x.py::g::5", "g", "Function", "x.py"),
             ("file:B:y.py", "y.py", "File", "y.py"), ("y.py::h::1", "h", "Function", "y.py")])
        g.conn.executemany(
            "INSERT INTO edges (source_id, target_id, edge_type) VALUES (?,?,?)",
            [("file:A:x.py", "x.py::f::1", "CONTAINS"), ("file:A:x.py", "x.py::g::5", "CONTAINS"),
             ("x.py::g::5", "x.py::f::1", "CALLS"),
             ("file:B:y.py", "y.py::h::1", "CONTAINS"), ("y.py::h::1", "x.py::f::1", "CALLS")])
    a = g.get_architecture_summary("A")
    assert (a["code_files"], a["functions"]) == (1, 2)
    assert a["call_edges"] == 2  # both calls land on A's symbol f
    b = g.get_architecture_summary("B")
    assert (b["code_files"], b["functions"], b["call_edges"]) == (1, 1, 0)
    # impact of f, scoped: B's caller h is excluded from A's view and vice versa
    assert {r["node_id"] for r in g.get_impact_analysis("A", "f")} == {"x.py::g::5"}
    assert {r["node_id"] for r in g.get_impact_analysis("B", "f")} == {"y.py::h::1"}


def test_graph_purge_keeps_symbols_shared_with_another_repo(tmp_path):
    from app.core.storage.sqlite_graph_store import SQLiteGraphStore

    g = SQLiteGraphStore(tmp_path / "g.db")
    with g.conn:
        g.conn.executemany(
            "INSERT INTO nodes (id, qualified_name, entity_type, file_path) VALUES (?,?,?,?)",
            [("repo:A", "A", "Repository", ""), ("file:A:x.py", "x.py", "File", "x.py"),
             ("file:B:x.py", "x.py", "File", "x.py"), ("x.py::f::1", "f", "Function", "x.py"),
             ("file:A:only.py", "only.py", "File", "only.py"), ("only.py::g::1", "g", "Function", "only.py")])
        g.conn.executemany(
            "INSERT INTO edges (source_id, target_id, edge_type) VALUES (?,?,?)",
            [("repo:A", "file:A:x.py", "HAS_FILE"), ("file:A:x.py", "x.py::f::1", "CONTAINS"),
             ("file:B:x.py", "x.py::f::1", "CONTAINS"), ("file:A:only.py", "only.py::g::1", "CONTAINS"),
             ("only.py::g::1", "x.py::f::1", "CALLS")])
    rep = g.purge_repo("A")
    nodes = {r[0] for r in g.conn.execute("SELECT id FROM nodes")}
    edges = {tuple(r) for r in g.conn.execute("SELECT source_id, target_id, edge_type FROM edges")}
    assert nodes == {"file:B:x.py", "x.py::f::1"}              # shared symbol survives
    assert edges == {("file:B:x.py", "x.py::f::1", "CONTAINS")}  # no dangling edges
    assert rep == {"nodes_deleted": 4, "shared_symbols_kept": 1}
    assert g.get_architecture_summary("B")["functions"] == 1


def test_sqlite_delete_repository_removes_all_rows(tmp_path):
    from app.db.sqlite_store import SQLiteDatabase

    db = SQLiteDatabase(tmp_path / "r.db")
    with db.conn:
        db.conn.execute("INSERT INTO repositories (id, url, name, branch, status) VALUES ('R','u','n','main','ready')")
        db.conn.execute("INSERT INTO repositories (id, url, name, branch, status) VALUES ('S','u2','m','main','ready')")
        for rid in ("R", "S"):
            db.conn.execute(
                "INSERT INTO findings (id, repo_id, tool, rule_id, finding_type, severity, message, file_path, line_start, line_end) "
                "VALUES (?, ?, 't', 'r', 'bug', 'minor', 'm', 'a.py', 1, 1)", (f"f{rid}", rid))
            db.conn.execute("INSERT INTO query_logs (id, repo_id, query) VALUES (?, ?, 'q')", (f"q{rid}", rid))
    counts = db.delete_repository("R")
    assert counts["repositories"] == 1 and counts["findings"] == 1 and counts["query_logs"] == 1
    assert [r[0] for r in db.conn.execute("SELECT id FROM repositories")] == ["S"]
    assert [r[0] for r in db.conn.execute("SELECT id FROM findings")] == ["fS"]


def test_sql_rule_flags_dynamic_sql_but_not_parameterised_queries():
    from types import SimpleNamespace

    from app.core.analysis.builtin_analyzer import python_sql_injection_findings

    src = (
        "async def ok(conn, cid):\n"
        "    await conn.fetch('SELECT * FROM decisions WHERE case_id = $1', cid)\n"
        "    await conn.fetchrow(\"SELECT * FROM t WHERE id = $1 \" \"ORDER BY x\", cid)\n"
        "    cur.execute('SELECT * FROM users WHERE id = %s', (cid,))\n"
        "async def bad(conn, name, table):\n"
        "    await conn.fetch(f\"SELECT * FROM users WHERE name = '{name}'\")\n"
        "    q = 'DELETE FROM ' + table + ' WHERE id = 1'\n"
        "    cur.execute(q)\n"
        "    cur.execute('SELECT * FROM t WHERE a = %s' % name)\n"
        "    cur.execute('UPDATE t SET a = {}'.format(name))\n"
        "    log.info(f'SELECT happened FROM {name}')\n"
    )
    out = python_sql_injection_findings(SimpleNamespace(path="x.py"), src, "repointel")
    assert sorted(f.line_start for f in out) == [6, 8, 9, 10]
    assert all(f.severity == "major" for f in out)


def test_non_python_sql_regex_requires_real_concatenation():
    from app.core.analysis.builtin_analyzer import SECURITY_RULES

    rx = next(r[1] for r in SECURITY_RULES if r[0] == "repointel:security/sql-string-concat")
    assert not rx.search("db.query('SELECT * FROM users WHERE id = ?', [id])")
    assert rx.search("db.query('SELECT * FROM users WHERE id = ' + id)")
    assert rx.search("db.query(`SELECT * FROM users WHERE id = ${id}`)")


def test_walker_keeps_default_excludes_and_prunes_nested_dirs(tmp_path):
    from app.core.ingestion.file_walker import walk_repository

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    for d in ("web/node_modules/pkg", ".git/objects", "pkg/.venv/lib"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "junk.py").write_text("y = 2\n")
    (tmp_path / "notes-repomix.md").write_text("dump")
    paths = {f.path for f in walk_repository(tmp_path, None, ["*repomix*"])}
    assert paths == {"src/a.py"}  # user exclude added, defaults still apply, nested junk pruned


def test_background_ingest_job_lifecycle(monkeypatch):
    import time as _time

    from fastapi.testclient import TestClient

    import app.main as m

    class FakePhase1:
        def build_knowledge(self, url, branch, inc, exc, gh):
            _time.sleep(0.2)
            return {"repo_id": "repo-xyz", "phases": {}}

    class FakePhase2:
        def invalidate_repo(self, rid):
            pass

    monkeypatch.setattr(m, "get_pipelines", lambda: (FakePhase1(), FakePhase2()))
    c = TestClient(m.app)
    r = c.post("/api/v1/ingest", json={"repo_url": "x", "background": True})
    assert r.status_code == 202 and r.json()["status"] in ("queued", "running")
    jid = r.json()["job_id"]
    for _ in range(50):
        j = c.get(f"/api/v1/jobs/{jid}").json()
        if j["status"] == "succeeded":
            break
        _time.sleep(0.05)
    assert j["status"] == "succeeded" and j["repo_id"] == "repo-xyz"
    assert any(x["job_id"] == jid for x in c.get("/api/v1/jobs").json()["jobs"])
    assert c.get("/api/v1/jobs/nope").status_code == 404


def test_sql_rule_ignores_constant_identifiers_and_placeholder_indices():
    """FIX-050 — the four ICE patterns measured on 2026-12-07 (evidence.py:342,
    action.py:696, case.py:314, routes/replay.py:49) interpolate only fixed column
    lists or `$n` indices; values go as parameters. Tainted variants still fire."""
    from types import SimpleNamespace

    from app.core.analysis.builtin_analyzer import python_sql_injection_findings

    src = (
        "_SOURCE_COLUMNS = 'source_id, case_id, source_type'\n"
        "async def evidence(conn, source_id):\n"                                   # 2
        "    await conn.fetchrow(f'SELECT {_SOURCE_COLUMNS} FROM sources WHERE source_id = $1', source_id)\n"
        "async def action(conn, action_id, risk, cost):\n"                         # 4
        "    updates = []\n"
        "    params = []\n"
        "    if risk is not None:\n"
        "        params.append(risk)\n"
        "        updates.append(f'risk = ${len(params)}')\n"
        "    if cost is not None:\n"
        "        params.append(cost)\n"
        "        updates.append(f'cost_estimate = ${len(params)}')\n"
        "    params.append(action_id)\n"
        "    await conn.execute(f\"UPDATE actions SET {', '.join(updates)} WHERE action_id = ${len(params)}\", *params)\n"
        "async def cases(conn, status, limit):\n"                                  # 15
        "    clauses: list[str] = []\n"
        "    params: list = []\n"
        "    if status is not None:\n"
        "        params.append(status)\n"
        "        clauses.append(f'status = ${len(params)}')\n"
        "    where = f\"WHERE {' AND '.join(clauses)}\" if clauses else ''\n"
        "    params.append(limit)\n"
        "    rows = await conn.fetch(f'SELECT * FROM cases {where} ORDER BY updated_at DESC LIMIT ${len(params)}', *params)\n"
        "async def events(conn, case_id, after_seq):\n"                            # 24
        "    cols = 'event_id, case_id, event_type, event_seq'\n"
        "    rows = await conn.fetch(f'SELECT {cols} FROM case_events WHERE case_id = $1 AND event_seq > $2 '\n"
        "                            'ORDER BY event_seq ASC LIMIT $3', case_id, after_seq, 100)\n"
        "async def tainted(conn, col, name, rows):\n"                              # 28
        "    clauses = []\n"
        "    clauses.append(f'{col} = $1')\n"
        "    await conn.fetch(f\"SELECT * FROM t WHERE {' AND '.join(clauses)}\", name)\n"   # 31
        "    cols = 'a, b'\n"
        "    for cols in rows:\n"
        "        pass\n"
        "    await conn.fetch(f'SELECT {cols} FROM t')\n"                             # 35
    )
    out = python_sql_injection_findings(SimpleNamespace(path="x.py"), src, "repointel")
    assert sorted(f.line_start for f in out) == [31, 35]


def test_sql_rule_pairs_tuple_unpacked_condition_lists():
    """FIX-050 — ICE predictions.py: `conditions, params = ["TRUE"], []`."""
    from types import SimpleNamespace

    from app.core.analysis.builtin_analyzer import python_sql_injection_findings

    src = (
        "async def preds(conn, case_id, col):\n"
        "    conditions, params = ['TRUE'], []\n"
        "    if case_id:\n"
        "        params.append(case_id)\n"
        "        conditions.append(f'case_id = ${len(params)}')\n"
        "    await conn.fetch(f\"SELECT * FROM p WHERE {' AND '.join(conditions)}\", *params)\n"
        "    bad, other = [col], []\n"
        "    await conn.fetch(f\"SELECT * FROM p WHERE {' AND '.join(bad)}\")\n"
    )
    out = python_sql_injection_findings(SimpleNamespace(path="x.py"), src, "repointel")
    assert [f.line_start for f in out] == [8]
