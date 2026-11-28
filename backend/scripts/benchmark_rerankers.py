"""Benchmark configured RepoIntel reranker backends (FlashRank, AnswerDotAI, CrossEncoder, CodeRankLLM).

Usage:
    python scripts/benchmark_rerankers.py [--backends fused flashrank answerai cross-encoder coderankllm]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.evaluation.metrics import mrr, ndcg_at_k, recall_at_k
from app.core.retrieval.reranker import Reranker
from app.models.evidence import Chunk, Evidence


_EVAL_QUERIES = [
    {
        "query": "where is incremental_update implemented with delta chunk merging",
        "relevant_ids": {"c_ks_inc"},
        "candidates": [
            ("c_readme", "docs", "README overview explaining installation steps and ports."),
            ("c_lex", "code", "def tokenize_code(text): return re.findall(r'[A-Za-z0-9_]+', text)"),
            ("c_ks_inc", "code", "def incremental_update(self, repo_id): delta = self.ingestion.incremental_update(repo_id); self._apply_delta(repo_id, delta)"),
            ("c_health", "code", "async def health(): return {'status': 'healthy'}"),
        ],
    },
    {
        "query": "how are Lab guards checking mass deletion and syntax errors",
        "relevant_ids": {"c_guards"},
        "candidates": [
            ("c_ui", "code", "function renderFindingsTable(rows) { return rows.map(r => r.rule_id); }"),
            ("c_sql", "code", "def store_commits(self, repo_id, commits): self.conn.executemany(...)"),
            ("c_guards", "code", "def evaluate_changes(changes, allowed, workdir, max_removed_ratio=0.35): checks removed_symbols, syntax, and mass deletions."),
            ("c_ping", "code", "def ice_status(): return get_ice_client().get_status()"),
        ],
    },
    {
        "query": "prevent SQL injection in sqlite findings query",
        "relevant_ids": {"c_sqli"},
        "candidates": [
            ("c_vec", "code", "class NumpyFlatIndex: def search(self, vec, k): return scores[:k]"),
            ("c_sqli", "code", "def get_findings(self, repo_id, severity=None): parameterized SQL query with ? placeholders avoids dynamic concatenation"),
            ("c_cfg", "config", "FLASHRANK_MODEL=ms-marco-MiniLM-L-12-v2"),
            ("c_git", "code", "def get_branches(repo_path): return _run_git(repo_path, ['branch']).splitlines()"),
        ],
    },
]


def _make_evidence(cid: str, ctype: str, content: str, base_score: float, rank: int) -> Evidence:
    return Evidence(
        chunk=Chunk(id=cid, repo_id="bench", file_path=f"{cid}.py", content=content, chunk_type=ctype, start_line=1, end_line=10),
        score=base_score,
        source="fused",
        rank=rank,
    )


def benchmark_backend(backend: str, model_name: str | None = None) -> dict:
    reranker = Reranker(model_name=model_name, backend=backend)
    recalls: list[float] = []
    mrrs: list[float] = []
    ndcgs: list[float] = []
    latencies_ms: list[float] = []
    observed_backend = "unknown"

    for case in _EVAL_QUERIES:
        cands = [
            _make_evidence(cid, ctype, content, 1.0 - idx * 0.1, idx + 1)
            for idx, (cid, ctype, content) in enumerate(case["candidates"])
        ]
        if backend == "fused":
            t0 = time.perf_counter()
            out = cands[:5]
            dt = (time.perf_counter() - t0) * 1000.0
            observed_backend = "fused"
        else:
            t0 = time.perf_counter()
            out = reranker.rerank(case["query"], cands, top_k=4)
            dt = (time.perf_counter() - t0) * 1000.0
            observed_backend = reranker._backend

        retrieved = [e.chunk.id for e in out]
        rel = case["relevant_ids"]
        recalls.append(recall_at_k(retrieved, rel, k=3))
        mrrs.append(mrr(retrieved, rel))
        ndcgs.append(ndcg_at_k(retrieved, rel, k=4))
        latencies_ms.append(dt)

    n = len(_EVAL_QUERIES)
    return {
        "requested_backend": backend,
        "observed_backend": observed_backend,
        "recall_at_3": round(sum(recalls) / n, 4),
        "mrr": round(sum(mrrs) / n, 4),
        "ndcg_at_4": round(sum(ndcgs) / n, 4),
        "avg_ms": round(sum(latencies_ms) / n, 2),
        "warm_ms": round(sum(latencies_ms[1:]) / max(1, n - 1), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark RepoIntel reranker backends.")
    parser.add_argument(
        "--backends",
        nargs="+",
        default=["fused", "flashrank", "answerai", "cross-encoder"],
    )
    parser.add_argument("--model", default="cross-encoder/ms-marco-MiniLM-L-6-v2")
    args = parser.parse_args()

    rows = []
    for backend in args.backends:
        rows.append(benchmark_backend(backend, model_name=args.model))
    print(json.dumps({"results": rows}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
