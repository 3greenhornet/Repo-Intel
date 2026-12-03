"""Regression tests for RepoIntel graph isolation, full-rebuild purge, and symbol resolution."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def test_identical_layout_repos_stay_isolated_across_remove_and_rebuild(tmp_path):
    from app.core.ingestion.file_walker import walk_repository
    from app.core.parsing.ast_extractor import extract_code_intelligence, parse_code_files
    from app.core.storage.sqlite_graph_store import SQLiteGraphStore

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    (repo_a / "src").mkdir(parents=True)
    (repo_b / "src").mkdir(parents=True)
    (repo_a / "src" / "main.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo_b / "src" / "main.py").write_text("def run():\n    return 2\n", encoding="utf-8")

    store = SQLiteGraphStore(tmp_path / "g.db")
    files_a = walk_repository(repo_a)
    ci_a = extract_code_intelligence(parse_code_files(repo_a, files_a))
    store.build_graph(SimpleNamespace(repo_id="repo_a", files=files_a, commit_hash="a1"), ci_a, [])

    files_b = walk_repository(repo_b)
    ci_b = extract_code_intelligence(parse_code_files(repo_b, files_b))
    store.build_graph(SimpleNamespace(repo_id="repo_b", files=files_b, commit_hash="b1"), ci_b, [])

    # Deleting src/main.py from repo_a must NOT delete repo_b's symbol node.
    store.remove_file_graph("repo_a", ["src/main.py"])
    assert len(store._repo_symbol_ids("repo_a")) == 0
    b_syms = store._repo_symbol_ids("repo_b")
    assert len(b_syms) == 1
    row = store.conn.execute("SELECT qualified_name FROM nodes WHERE id = ?", (next(iter(b_syms)),)).fetchone()
    assert row is not None and row[0] == "run"


def test_full_rebuild_purges_deleted_symbols_and_edges(tmp_path):
    from app.core.ingestion.file_walker import walk_repository
    from app.core.parsing.ast_extractor import extract_code_intelligence, parse_code_files
    from app.core.storage.sqlite_graph_store import SQLiteGraphStore

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def keep():\n    return old_fn()\n\ndef old_fn():\n    return 1\n", encoding="utf-8")

    store = SQLiteGraphStore(tmp_path / "g.db")
    files1 = walk_repository(repo)
    ci1 = extract_code_intelligence(parse_code_files(repo, files1))
    store.build_graph(SimpleNamespace(repo_id="r1", files=files1, commit_hash="c1"), ci1, [])
    assert store.conn.execute("SELECT COUNT(*) FROM nodes WHERE qualified_name = 'old_fn'").fetchone()[0] == 1

    # Remove old_fn and rebuild cleanly.
    (repo / "app.py").write_text("def keep():\n    return 2\n", encoding="utf-8")
    files2 = walk_repository(repo)
    ci2 = extract_code_intelligence(parse_code_files(repo, files2))
    store.build_graph(SimpleNamespace(repo_id="r1", files=files2, commit_hash="c2"), ci2, [])
    assert store.conn.execute("SELECT COUNT(*) FROM nodes WHERE qualified_name = 'old_fn'").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM edges WHERE edge_type = 'CALLS'").fetchone()[0] == 0


def test_cross_file_resolution_prefers_imported_module_and_leaves_ambiguous_unresolved(tmp_path):
    from app.core.ingestion.file_walker import walk_repository
    from app.core.parsing.ast_extractor import extract_code_intelligence, parse_code_files

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "payments.py").write_text("def process():\n    return 'pay'\n", encoding="utf-8")
    (repo / "auth.py").write_text("def process():\n    return 'auth'\n", encoding="utf-8")
    (repo / "checkout.py").write_text("from payments import process\n\ndef handle():\n    return process()\n", encoding="utf-8")
    (repo / "orphan.py").write_text("def run():\n    return process()\n", encoding="utf-8")

    files = walk_repository(repo)
    ci = extract_code_intelligence(parse_code_files(repo, files))
    call_edges = {(e.source, e.target) for e in ci.edges if e.type == "calls"}
    assert any("checkout.py::handle" in s and "payments.py::process" in t for s, t in call_edges)
    assert not any("orphan.py::run" in s for s, _t in call_edges)
