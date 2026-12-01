"""FIX-GRAPH-01: an incremental update must keep calls INTO a changed file from unchanged files.

Found by the agent A/B benchmark (benchmarks/agent_ab): impact analysis on ICE's `_emit_event`
returned 1 caller module of 16, because symbol ids carry line numbers and the incremental update
deleted every edge touching the changed file's old nodes, then re-resolved calls from the changed
files only.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.models.repository import DeltaSnapshot, FileChange  # noqa: E402

A_V1 = "def emit(x):\n    return x\n"
# Two new lines above `emit` shift its line number, so its symbol id changes.
A_V2 = "import os\n\n\ndef emit(x):\n    return os.sep + str(x)\n"
B = "from a import emit\n\n\ndef caller():\n    return emit(1)\n"


class _Vec:
    def __init__(self):
        self.chunks_by_repo = {"r": []}
        self.indexes = {}

    def build_vector_index(self, repo_id, chunks):
        self.chunks_by_repo[repo_id] = chunks

    def persist(self, repo_id):
        pass


class _DB:
    conn = SimpleNamespace(execute=lambda *a, **k: None, commit=lambda: None)

    def __getattr__(self, name):  # delete_findings_by_files, insert_findings_batch, upsert_files, ...
        return lambda *a, **k: None


def _callers_of_emit(store) -> set[str]:
    rows = store.conn.execute(
        "SELECT e.source_id FROM edges e JOIN nodes n ON n.id = e.target_id "
        "WHERE e.edge_type = 'CALLS' AND n.qualified_name = 'emit'").fetchall()
    return {r[0] for r in rows}


def test_calls_from_unchanged_files_survive_an_incremental_update(tmp_path, monkeypatch):
    from app.core.ingestion.file_walker import walk_repository
    from app.core.knowledge import knowledge_service as ks
    from app.core.parsing.ast_extractor import extract_code_intelligence, parse_code_files
    from app.core.storage.sqlite_graph_store import SQLiteGraphStore

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text(A_V1, encoding="utf-8")
    (repo / "b.py").write_text(B, encoding="utf-8")

    store = SQLiteGraphStore(tmp_path / "g.db")
    files = walk_repository(repo)
    ci = extract_code_intelligence(parse_code_files(repo, files))
    store.build_graph(SimpleNamespace(repo_id="r", files=files, commit_hash="c1"), ci, [])
    before = _callers_of_emit(store)
    assert any("b.py" in s for s in before), before   # the full build sees b.caller -> a.emit

    # Change only a.py (b.py is untouched), then run the real incremental merge.
    (repo / "a.py").write_text(A_V2, encoding="utf-8")
    monkeypatch.setattr(ks, "run_builtin_analysis", lambda *a, **k: [])
    monkeypatch.setattr(ks, "run_semgrep_scan", lambda *a, **k: [])
    import app.core.analysis.external_tools as ext
    monkeypatch.setattr(ext, "run_external_analyzers", lambda *a, **k: ([], {}))
    import app.core.ingestion.incremental as inc
    monkeypatch.setattr(inc, "filter_structurally_modified_files", lambda _p, modified, *_a: modified)

    svc = ks.Phase1Pipeline.__new__(ks.Phase1Pipeline)
    svc._repo_paths = {"r": repo}
    svc.vector_indexer = _Vec()
    svc.graph_store = store
    svc.db = _DB()
    svc._persist_graph = lambda *_a: None
    svc._emit_invalidation = lambda *_a: None
    svc._apply_delta("r", DeltaSnapshot(repo_id="r", modified=[FileChange("a.py", "M")], to_commit="c2"))

    after = _callers_of_emit(store)
    assert any("b.py" in s for s in after), f"inbound call from unchanged b.py was lost: {after}"
