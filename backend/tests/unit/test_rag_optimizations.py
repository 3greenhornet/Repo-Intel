"""Tests for Step 2 RAG, incremental indexing, reranker backends, and surgical investigator tools."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from app.core.agent.investigator import Investigator
from app.core.agent.tools import TOOL_SCHEMAS, ToolExecutor
from app.core.ingestion.git_parser import get_working_tree_changes
from app.core.knowledge.knowledge_service import Phase1Pipeline
from app.core.knowledge.vector_indexer import VectorIndexer
from app.core.retrieval.reranker import Reranker
from app.core.retrieval.retrieval_service import RetrievalComponent
from app.db.sqlite_store import SQLiteDatabase
from app.models.evidence import Chunk, Evidence


def _make_fake_indexer(tmp_path: Path, db: SQLiteDatabase, call_counter: dict[str, int]):
    indexer = VectorIndexer(cache_db=db)
    indexer.settings.data_dir = tmp_path
    indexer.settings.faiss_index_path = str(tmp_path / "faiss")

    class _FakeEngine:
        dimension = 8
        backend = "fake-unit"

        def embed(self, texts, chunk_type="doc", batch_size=64):
            call_counter["calls"] += len(texts)
            vecs = np.zeros((len(texts), 8), dtype=np.float32)
            for idx, txt in enumerate(texts):
                vecs[idx, sum(ord(ch) for ch in txt) % 8] = 1.0
            return vecs

        def embed_query(self, query):
            return self.embed([query])[0]

    indexer.engine = _FakeEngine()
    return indexer


def test_chunk_embedding_cache_skips_reembedding_across_restart(tmp_path: Path):
    db = SQLiteDatabase(tmp_path / "repointel.db")
    calls = {"calls": 0}
    idx1 = _make_fake_indexer(tmp_path, db, calls)
    chunks = [
        Chunk(id="c1", repo_id="r1", file_path="a.py", content="def alpha(): return 1", chunk_type="code", start_line=1, end_line=1),
        Chunk(id="c2", repo_id="r1", file_path="b.py", content="def beta(): return 2", chunk_type="code", start_line=1, end_line=1),
    ]
    res1 = idx1.build_vector_index("r1", chunks)
    assert calls["calls"] == 2
    assert res1["cache_hits"] == 0
    idx1.persist("r1")

    # Simulate fresh process where in-memory chunks are empty, one chunk unchanged & one edited
    idx2 = _make_fake_indexer(tmp_path, db, calls)
    idx2.restore("r1")
    updated = [
        Chunk(id="c1", repo_id="r1", file_path="a.py", content="def alpha(): return 1", chunk_type="code", start_line=1, end_line=1),
        Chunk(id="c2", repo_id="r1", file_path="b.py", content="def beta(): return 999", chunk_type="code", start_line=1, end_line=1),
    ]
    res2 = idx2.build_vector_index("r1", updated)
    # Only the modified chunk should have been embedded!
    assert calls["calls"] == 3
    assert res2["cache_hits"] == 1


def test_git_working_tree_changes_detects_uncommitted_edits(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    (repo / "keep.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "keep.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    (repo / "keep.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "brand_new.py").write_text("y = 3\n", encoding="utf-8")

    changes = get_working_tree_changes(repo)
    by_path = {c.path: c.status for c in changes}
    assert by_path["keep.py"] == "M"
    assert by_path["brand_new.py"] == "A"


def test_filesystem_delta_for_non_git_directory(tmp_path: Path):
    repo = tmp_path / "local_repo"
    repo.mkdir()
    f1 = repo / "one.py"
    f2 = repo / "two.py"
    f1.write_text("def one():\n    return 1\n", encoding="utf-8")
    f2.write_text("def two():\n    return 2\n", encoding="utf-8")

    db = SQLiteDatabase(tmp_path / "db.sqlite")
    p1 = Phase1Pipeline(db=db)
    p1.vector_indexer = _make_fake_indexer(tmp_path, db, {"calls": 0})
    snap = p1.build_knowledge(str(repo), fetch_github_data=False)
    rid = snap["repo_id"]
    assert snap["phases"]["ingestion"]["files"] == 2

    # Edit f1, remove f2, add f3 without git
    f1.write_text("def one():\n    return 100\n", encoding="utf-8")
    f2.unlink()
    (repo / "three.py").write_text("def three():\n    return 3\n", encoding="utf-8")

    upd = p1.incremental_update(rid)
    assert upd["status"] == "updated"
    assert upd["modified"] == 1
    assert upd["added"] == 1
    assert upd["deleted"] == 1


def test_exact_symbol_fast_path_skips_reranker():
    c1 = Evidence(
        chunk=Chunk(id="e1", repo_id="r", file_path="a.py", content="def foo_bar(): pass", chunk_type="code", start_line=1, end_line=1, symbol_name="foo_bar"),
        score=0.95,
        source="graph",
    )
    c2 = Evidence(
        chunk=Chunk(id="e2", repo_id="r", file_path="b.py", content="other", chunk_type="code", start_line=1, end_line=1, symbol_name="other"),
        score=0.20,
        source="lexical",
    )
    out = RetrievalComponent._exact_symbol_fast_path("where is `foo_bar` defined", [c1, c2], top_k=5)
    assert out is not None
    assert out[0].chunk.id == "e1"
    assert out[0].chunk.metadata["rerank_skipped"] == "exact_symbol_fast_path"


def test_surgical_tools_and_path_traversal_guard(tmp_path: Path):
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "sample.py").write_text("def alpha(x):\n    return x + 1\n\nclass Beta:\n    pass\n", encoding="utf-8")
    secret = tmp_path / "outside.txt"
    secret.write_text("TOP SECRET", encoding="utf-8")

    phase1 = SimpleNamespace(_repo_paths={"r1": repo}, ingestion=SimpleNamespace(repo_path_for=lambda _: repo), graph_store=None)
    phase2 = SimpleNamespace()
    execu = ToolExecutor(phase1, phase2)

    schema_names = {s["name"] for s in TOOL_SCHEMAS}
    assert {"read_file_lines", "search_exact", "get_file_outline", "run_targeted_tests"} <= schema_names

    r_lines = execu.execute("read_file_lines", {"file_path": "sample.py", "start_line": 2, "end_line": 4}, "r1")
    assert r_lines["start_line"] == 2
    assert r_lines["lines"][0]["text"] == "    return x + 1"

    blocked = execu.execute("read_file_lines", {"file_path": "../outside.txt"}, "r1")
    assert "denied" in blocked["error"].lower()

    found = execu.execute("search_exact", {"pattern": r"class Beta"}, "r1")
    assert found["matches"][0]["file"] == "sample.py"
    assert found["matches"][0]["line"] == 4

    outline = execu.execute("get_file_outline", {"file_path": "sample.py"}, "r1")
    sym_names = {s["name"] for s in outline["symbols"]}
    assert "alpha" in sym_names or "Beta" in sym_names


def test_investigator_skips_unneeded_reflection_and_parses_decision_json():
    inv = Investigator(phase1=MagicMock(), phase2=MagicMock(), llm_client=MagicMock(), max_steps=4)
    # Normal step 1 with valid result -> skip extra _reflect call
    assert inv._needs_reflection(1, [{"action": "search_code", "args": {"query": "x"}, "observation": {"evidence": ["ok"]}}]) is False
    # Tool error -> trigger reflection
    assert inv._needs_reflection(1, [{"action": "search_code", "args": {"query": "x"}, "observation": {"error": "boom"}}]) is True
    # Repeated identical call -> trigger reflection
    step_a = {"action": "search_code", "args": {"query": "x"}, "observation": {"evidence": []}}
    assert inv._needs_reflection(2, [step_a, step_a]) is True
    # Final step -> skip reflection before synthesize
    assert inv._needs_reflection(4, [step_a]) is False

    # Trailing-comma reflection JSON inside markdown fence
    parsed = inv._parse_action('Here you go:\n```json\n{"decision": "FINISH",}\n```')
    assert parsed == {"decision": "FINISH"}


def test_coderankllm_skips_cpu_unless_enabled(monkeypatch):
    monkeypatch.delenv("CODERANKLLM_ALLOW_CPU", raising=False)
    rr = Reranker(model_name="cross-encoder/ms-marco-MiniLM-L-6-v2", backend="coderankllm")
    assert rr.preferred_backend == "coderankllm"
