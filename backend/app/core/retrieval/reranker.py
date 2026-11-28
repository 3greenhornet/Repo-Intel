"""Component 4E: Reranking — cross-encoder (§7.5).

Loads `cross-encoder/ms-marco-MiniLM-L-6-v2` (default, §2.4). Error handling
per §7.5.4: model not loadable → skip reranking and keep fused order;
long query/chunk → truncate to 512 tokens; OOM → batch.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from app.models.evidence import Evidence
from app.utils.logger import get_logger

logger = get_logger(__name__)

MAX_PAIR_TOKENS = 512  # §7.5.4 truncation

# FIX-UI-11: reranking cost is ~linear in passages x length. On a laptop CPU,
# MiniLM-L-12 took ~15 s for 20 passages of 2048 chars, once per retrieval
# round. These bounds keep it to a few seconds without changing the model.
# For ~60x faster reranking set FLASHRANK_MODEL=ms-marco-TinyBERT-L-2-v2.
FLASHRANK_MODEL = os.environ.get("FLASHRANK_MODEL", "ms-marco-MiniLM-L-12-v2")
RERANK_MAX_CHARS = int(os.environ.get("RERANK_MAX_CHARS", "1200"))
RERANK_MAX_CANDIDATES = int(os.environ.get("RERANK_MAX_CANDIDATES", "16"))
_RETRY_AFTER = float(os.environ.get("RERANK_RETRY_SECONDS", "600"))
_flashrank_failed_at = 0.0


def _flashrank_cache_dir(model_name: str) -> str:
    """FLASHRANK_CACHE_DIR, else the legacy '/tmp' if the model is already
    there, else <REPOINTEL_DATA_DIR or repo>/data/models/flashrank (inside the
    project instead of a system-wide /tmp)."""
    env = os.environ.get("FLASHRANK_CACHE_DIR")
    if env:
        return env
    legacy = Path("/tmp")
    if (legacy / model_name).is_dir():
        return str(legacy)
    data = os.environ.get("REPOINTEL_DATA_DIR") or str(Path(__file__).resolve().parents[4] / "data")
    target = Path(data) / "models" / "flashrank"
    target.mkdir(parents=True, exist_ok=True)
    return str(target)

# FIX-049: module-level lazy singleton — the cross-encoder (~80MB) is loaded
# once per process and shared by every Reranker instance, so a future
# per-request construction cannot regress into model-per-request.
_reranker_model = None
_reranker_model_name: str | None = None
_reranker_lock = threading.Lock()
_flashrank_model = None
_flashrank_lock = threading.Lock()

_answerai_models: dict[tuple[str, str], object] = {}
_answerai_failed_at: dict[tuple[str, str], float] = {}
_answerai_lock = threading.Lock()

_coderankllm_state: dict[str, object] = {}
_coderankllm_failed_at: dict[str, float] = {}
_coderankllm_lock = threading.Lock()


def _get_shared_reranker(model_name: str):
    global _reranker_model, _reranker_model_name
    if _reranker_model is None or _reranker_model_name != model_name:
        with _reranker_lock:
            if _reranker_model is None or _reranker_model_name != model_name:
                from sentence_transformers import CrossEncoder

                _reranker_model = CrossEncoder(model_name)
                _reranker_model_name = model_name
    return _reranker_model


def _get_shared_flashrank(model_name: str | None = None):
    """Shared FlashRank ranker. A failed load (no package, offline download) is
    remembered for RERANK_RETRY_SECONDS so it is not retried on every query."""
    global _flashrank_model, _flashrank_failed_at
    model_name = model_name or FLASHRANK_MODEL
    if _flashrank_model is None:
        if time.monotonic() - _flashrank_failed_at < _RETRY_AFTER and _flashrank_failed_at:
            raise RuntimeError("FlashRank unavailable (cached failure)")
        with _flashrank_lock:
            if _flashrank_model is None:
                try:
                    from flashrank import Ranker
                    _flashrank_model = Ranker(model_name=model_name,
                                              cache_dir=_flashrank_cache_dir(model_name))
                except Exception:
                    _flashrank_failed_at = time.monotonic()
                    raise
    return _flashrank_model


def _get_shared_answerai(model_name: str, model_type: str = "flashrank"):
    """Shared AnswerDotAI `rerankers` instance with negative-cache cooldown."""
    key = (model_name, model_type)
    failed_at = _answerai_failed_at.get(key, 0.0)
    if key not in _answerai_models:
        if failed_at and (time.monotonic() - failed_at < _RETRY_AFTER):
            raise RuntimeError("AnswerDotAI reranker unavailable (cached failure)")
        with _answerai_lock:
            if key not in _answerai_models:
                try:
                    from rerankers import Reranker as AnswerAIReranker

                    _answerai_models[key] = AnswerAIReranker(
                        model_name=model_name,
                        model_type=model_type,
                        verbose=0,
                    )
                except Exception:
                    _answerai_failed_at[key] = time.monotonic()
                    raise
    return _answerai_models[key]


def _get_shared_coderankllm(model_name: str):
    """Optional listwise CodeRankLLM loader (CUDA or explicit CPU opt-in only)."""
    if model_name in _coderankllm_state:
        return _coderankllm_state[model_name]
    failed_at = _coderankllm_failed_at.get(model_name, 0.0)
    if failed_at and (time.monotonic() - failed_at < _RETRY_AFTER):
        raise RuntimeError("CodeRankLLM unavailable (cached failure)")
    with _coderankllm_lock:
        if model_name in _coderankllm_state:
            return _coderankllm_state[model_name]
        try:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer

            allow_cpu = os.environ.get("CODERANKLLM_ALLOW_CPU", "0") in ("1", "true", "True")
            if not torch.cuda.is_available() and not allow_cpu:
                raise RuntimeError(
                    "CodeRankLLM skipped on CPU laptop (set CODERANKLLM_ALLOW_CPU=1 to override)"
                )
            tok = AutoTokenizer.from_pretrained(model_name)
            dtype = torch.bfloat16 if torch.cuda.is_available() else torch.float32
            mdl = AutoModelForCausalLM.from_pretrained(
                model_name,
                torch_dtype=dtype,
                device_map="auto" if torch.cuda.is_available() else None,
            )
            mdl.eval()
            _coderankllm_state[model_name] = (tok, mdl, torch)
        except Exception:
            _coderankllm_failed_at[model_name] = time.monotonic()
            raise
    return _coderankllm_state[model_name]


def _truncate_tokens(text: str, max_tokens: int) -> str:
    """Approximate token truncation (~4 chars/token)."""
    if not text:
        return text
    char_limit = max_tokens * 4
    if len(text) <= char_limit:
        return text
    return text[:char_limit]


class Reranker:
    """Multi-backend reranker: FlashRank ONNX, AnswerDotAI rerankers, optional CodeRankLLM & CrossEncoder."""

    def __init__(self, model_name: str | None = None, backend: str | None = None) -> None:
        from app.config import get_settings

        settings = get_settings()
        self.model_name = model_name or settings.reranker_model
        self.coderankllm_model = getattr(settings, "coderankllm_model", "nomic-ai/CodeRankLLM")
        self.preferred_backend = (backend or getattr(settings, "reranker_backend", "auto")).lower()
        self._model = None
        self._backend = "pending"

    def _load(self):
        if self._model is None:
            try:
                self._model = _get_shared_reranker(self.model_name)  # FIX-049
                self._backend = "cross-encoder"
            except Exception as exc:
                logger.warning(f"CrossEncoder unavailable ({exc}) — keeping fused order (§7.5.4)")
                self._model = False  # sentinel: tried and failed
                self._backend = "fused"
        return self._model or None

    @staticmethod
    def _stamp_evidence(
        candidates: list[Evidence],
        ranked_pairs: list[tuple[int, float]],
        backend_label: str,
        top_k: int,
    ) -> list[Evidence]:
        results: list[Evidence] = []
        for rank_idx, (orig_idx, score) in enumerate(ranked_pairs[:top_k], start=1):
            evidence = candidates[orig_idx]
            origin = evidence.chunk.metadata.setdefault("retrieval_origin", evidence.source)
            evidence.chunk.metadata["retrieval_origin"] = origin
            evidence.score = float(score)
            evidence.rank = rank_idx
            evidence.source = backend_label
            results.append(evidence)
        return results

    def _rerank_flashrank(self, query_trunc: str, candidates: list[Evidence], top_k: int) -> list[Evidence]:
        ranker = _get_shared_flashrank()
        from flashrank import RerankRequest

        passages = [
            {"id": str(i), "text": (e.chunk.content or "")[:RERANK_MAX_CHARS]}
            for i, e in enumerate(candidates)
        ]
        ranked_results = ranker.rerank(RerankRequest(query=query_trunc, passages=passages))
        pairs = [(int(res["id"]), float(res["score"])) for res in ranked_results]
        self._backend = "flashrank"
        return self._stamp_evidence(candidates, pairs, "flashrank", top_k)

    def _rerank_answerai(
        self,
        query_trunc: str,
        candidates: list[Evidence],
        top_k: int,
        model_type: str = "flashrank",
    ) -> list[Evidence]:
        model = self.model_name
        if model_type == "cross-encoder" and "/" not in model:
            model = f"cross-encoder/{model}"
        ranker = _get_shared_answerai(model, model_type=model_type)
        docs = [(e.chunk.content or "")[:RERANK_MAX_CHARS] for e in candidates]
        res = ranker.rank(query=query_trunc, docs=docs, doc_ids=list(range(len(candidates))))
        items = res.top_k(top_k) if hasattr(res, "top_k") else list(res.results)[:top_k]
        pairs = [(int(r.document.doc_id if hasattr(r, "document") else r.doc_id), float(r.score)) for r in items]
        self._backend = f"answerai:{model_type}"
        return self._stamp_evidence(candidates, pairs, "answerai", top_k)

    def _rerank_coderankllm(self, query_trunc: str, candidates: list[Evidence], top_k: int) -> list[Evidence]:
        import re as _re

        tok, mdl, torch = _get_shared_coderankllm(self.coderankllm_model)
        passages = "\n".join(
            f"[{i + 1}] {(e.chunk.content or '')[:500]}"
            for i, e in enumerate(candidates)
        )
        prompt = (
            "Rank the code/doc passages by relevance to the query. "
            "Output ONLY indices ordered most-to-least relevant like [2] > [1] > [3].\n"
            f"Query: {query_trunc}\n{passages}\nRanking:"
        )
        inputs = tok(prompt, return_tensors="pt", truncation=True, max_length=2048)
        if hasattr(mdl, "device"):
            inputs = {k: v.to(mdl.device) for k, v in inputs.items()}
        with torch.no_grad():
            out = mdl.generate(**inputs, max_new_tokens=64, do_sample=False)
        decoded = tok.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
        seen: set[int] = set()
        order: list[int] = []
        for tok_idx in _re.findall(r"\[(\d+)\]", decoded):
            idx0 = int(tok_idx) - 1
            if 0 <= idx0 < len(candidates) and idx0 not in seen:
                seen.add(idx0)
                order.append(idx0)
        for idx0 in range(len(candidates)):
            if idx0 not in seen:
                order.append(idx0)
        pairs = [(idx0, 1.0 - (pos / max(1, len(order)))) for pos, idx0 in enumerate(order)]
        self._backend = "coderankllm"
        return self._stamp_evidence(candidates, pairs, "coderankllm", top_k)

    def rerank(self, query: str, candidates: list[Evidence], top_k: int = 10) -> list[Evidence]:
        """Rerank candidates according to configured backend with deterministic fallbacks."""
        if not candidates:
            return []

        query_trunc = _truncate_tokens(query, MAX_PAIR_TOKENS)
        # Candidates arrive in fused order: rerank only the head, keep the tail.
        candidates = candidates[:max(top_k, RERANK_MAX_CANDIDATES)]

        attempts: list[tuple[str, object]] = []
        if self.preferred_backend == "coderankllm":
            attempts = [
                ("coderankllm", lambda: self._rerank_coderankllm(query_trunc, candidates, top_k)),
                ("flashrank", lambda: self._rerank_flashrank(query_trunc, candidates, top_k)),
            ]
        elif self.preferred_backend == "answerai":
            attempts = [
                ("answerai:flashrank", lambda: self._rerank_answerai(query_trunc, candidates, top_k, "flashrank")),
                ("answerai:cross-encoder", lambda: self._rerank_answerai(query_trunc, candidates, top_k, "cross-encoder")),
                ("flashrank", lambda: self._rerank_flashrank(query_trunc, candidates, top_k)),
            ]
        elif self.preferred_backend != "cross-encoder":
            attempts = [
                ("flashrank", lambda: self._rerank_flashrank(query_trunc, candidates, top_k)),
                ("answerai:flashrank", lambda: self._rerank_answerai(query_trunc, candidates, top_k, "flashrank")),
            ]

        for label, fn in attempts:
            try:
                return fn()
            except Exception as exc:
                logger.debug(f"Rerank tier {label} skipped ({exc})")

        # PyTorch CrossEncoder fallback
        model = self._load()
        if model is None:
            # skip reranking, use fused order (§7.5.4 first row)
            for i, e in enumerate(candidates[:top_k], start=1):
                e.rank = i
                e.source = "fused"
            self._backend = "fused"
            return candidates[:top_k]

        pairs = [(query_trunc, _truncate_tokens(e.chunk.content, MAX_PAIR_TOKENS))
                 for e in candidates]
        try:
            scores = model.predict(pairs, batch_size=8)  # §7.5.4 batch on OOM
        except Exception as exc:
            logger.warning(f"Rerank scoring failed ({exc}) — keeping fused order")
            self._backend = "fused"
            return candidates[:top_k]

        ranked_idx = sorted(range(len(candidates)), key=lambda idx: scores[idx], reverse=True)
        self._backend = "cross-encoder"
        return self._stamp_evidence(
            candidates,
            [(idx, float(scores[idx])) for idx in ranked_idx],
            "reranked",
            top_k,
        )
