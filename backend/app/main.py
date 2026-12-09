"""FastAPI main application — documented REST API (§10.3.2) + dashboard.

Endpoints:
- POST /api/v1/query           — full pipeline Q&A
- POST /api/v1/query/stream    — SSE streaming variant (§23.8)
- POST /api/v1/ingest          — trigger Phase 1 ingestion
- POST /api/v1/ingest/update   — incremental update (§4.1.5)
- GET  /api/v1/findings/{repo} — findings browser
- GET  /api/v1/findings/{repo}/recommendations — §11.2 recommendations
- GET  /api/v1/repos           — indexed repositories
- GET  /api/v1/architecture/{repo} — graph summary (MCP get_architecture)
- GET  /api/v1/impact/{repo}   — impact analysis
- GET  /api/v1/health          — dependency-validating health (§24.5)
- GET  /metrics                — Prometheus metrics (§18.2)
- GET  / — web dashboard
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.api.security import create_token, get_rate_limiter, require_auth, verify_token
from app.core.knowledge.knowledge_service import Phase1Pipeline
from app.core.reasoning.output_generator import compute_priority
from app.core.reasoning.query_pipeline import Phase2Pipeline
from app.core.retrieval.graph_retriever import extract_symbol
from app.utils.logger import get_logger, set_request_id
from app.utils.time import utc_now_iso

logger = get_logger(__name__)

FRONTEND_DIR = Path(__file__).resolve().parents[1] / "app" / "static"

# --------------------------------------------------------------------- metrics (§18.2)
try:
    from prometheus_client import (Counter, Gauge, Histogram, generate_latest,
                                   CONTENT_TYPE_LATEST)

    queries_total = Counter("repointel_queries_total", "Total queries processed",
                            ["repo_id", "status"])
    query_latency = Histogram("repointel_query_latency_seconds", "Query latency",
                              buckets=[0.5, 1, 2, 5, 10, 30, 60, 120])
    findings_total = Gauge("repointel_findings_total", "Total findings stored")
    PROMETHEUS = True
except ImportError:  # pragma: no cover
    PROMETHEUS = False

# --------------------------------------------------------------------- tracing (OTel §Task 6)
try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    provider = TracerProvider()
    provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)
    tracer = trace.get_tracer("repointel")
    OTEL_AVAILABLE = True
except Exception:
    tracer = None
    OTEL_AVAILABLE = False

# ------------------------------------------------------------------------- app state
@asynccontextmanager
async def _lifespan(_app):
    _warm_models()  # defined below; resolved at startup
    # Scheduled self-audit (FIX-AUTO-01); SELF_AUDIT_INTERVAL_HOURS=0 disables it.
    from app.core.selfaudit import scheduler_loop

    task = asyncio.create_task(scheduler_loop(lambda: get_pipelines()[0]))
    yield
    task.cancel()


app = FastAPI(
    lifespan=_lifespan,
    title="RepoIntel AI",
    version="1.0.0",
    description="LLM-powered repository intelligence platform (implementation of the "
                "RepoIntel AI specification)",
)
_rate_limiter = None


def _warm_models() -> None:
    """FIX-UI-07: build the pipelines and load the NLI model in a background
    thread at startup, so the first user query does not pay the model load.
    Disable with REPOINTEL_WARMUP=0 (tests, CLI)."""
    if os.environ.get("REPOINTEL_WARMUP", "1") in ("0", "false", "False"):
        return

    def _warm() -> None:
        log = get_logger(__name__)
        t0 = time.monotonic()
        try:
            phase1, phase2 = get_pipelines()
        except Exception as exc:
            log.warning(f"warm-up: pipelines unavailable ({exc})")
            return
        # Each step is independent and best effort: LLM client (LiteLLM import
        # takes ~30 s cold), reranker (ONNX load), NLI model.
        steps = (
            ("llm", lambda: phase2.llm._get_provider()),
            ("reranker", lambda: __import__(
                "app.core.retrieval.reranker", fromlist=["_get_shared_flashrank"])._get_shared_flashrank()),
            ("nli", lambda: phase2.nli._load()),
        )
        for name, fn in steps:
            try:
                fn()
            except Exception as exc:
                log.warning(f"warm-up: {name} skipped ({exc})")
        log.info(f"warm-up complete in {time.monotonic() - t0:.1f}s")
        # FIX-UI-PRIO2: the first Priorities call after a restart computes impact for every
        # finding (~90 s on a large repo). Do it now for the most recently indexed repository,
        # so the page people open first is already cached. Best effort, one repo only.
        try:
            repos = [r for r in phase1.db.list_repositories() if r.get("status") == "ready"]
            repos.sort(key=lambda r: str(r.get("last_indexed_at") or ""), reverse=True)
            if repos:
                t1 = time.monotonic()
                recommendations(repos[0]["id"], limit=10)
                log.info(f"warm-up: priorities for {repos[0].get('name')} in {time.monotonic() - t1:.1f}s")
        except Exception as exc:
            log.warning(f"warm-up: priorities skipped ({exc})")

    threading.Thread(target=_warm, name="repointel-warmup", daemon=True).start()
# Trusted callers that skip the limiter, e.g. a co-located ICE instance
# (RATE_LIMIT_EXEMPT_IPS=127.0.0.1). Empty by default: everyone is limited.
_RATE_LIMIT_EXEMPT = {
    ip.strip() for ip in os.environ.get("RATE_LIMIT_EXEMPT_IPS", "").split(",") if ip.strip()
}


def _get_rate_limiter():
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = get_rate_limiter()
    return _rate_limiter


_phase1: Phase1Pipeline | None = None
_phase2: Phase2Pipeline | None = None
_pipeline_lock = threading.Lock()


def get_pipelines() -> tuple[Phase1Pipeline, Phase2Pipeline]:
    global _phase1, _phase2
    with _pipeline_lock:
        if _phase1 is None:
            _phase1 = Phase1Pipeline()
            _phase2 = Phase2Pipeline(_phase1)
        return _phase1, _phase2


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """§24.1 — skip health checks, bucket per API key or client IP."""
    if request.url.path in ("/api/v1/health", "/metrics", "/"):
        return await call_next(request)
    # FIX-ICE-05: bucket by client address only. The x-api-key header was used
    # as the bucket key without any validation, so a client could bypass the
    # limit by sending a fresh random value on every request.
    user = request.client.host if request.client else "anon"
    if user in _RATE_LIMIT_EXEMPT:
        return await call_next(request)
    limiter = _get_rate_limiter()
    if not limiter.is_allowed(user):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Try again later."},
            headers={"Retry-After": "1"},
        )
    # Opportunistic prune to prevent unbounded memory growth
    if hasattr(limiter, "_state") and len(limiter._state) > 10000:
        try:
            limiter.prune()
        except Exception:
            pass
    return await call_next(request)


@app.middleware("http")
async def static_revalidate_middleware(request: Request, call_next):
    """Dashboard assets: allow caching but always revalidate (ETag) so a new
    app.js/app.css is picked up on the next load."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """FIX-046: propagate a request id through every log line of a request.
    Must be registered after the rate limiter in file order so request_id runs as the outer middleware."""
    rid = request.headers.get("x-request-id") or str(uuid.uuid4())
    set_request_id(rid)
    response = await call_next(request)
    response.headers["x-request-id"] = rid
    return response


# ------------------------------------------------------------------ auth (FIX-030)
class TokenRequestDTO(BaseModel):
    username: str
    api_key: str


class RefreshRequestDTO(BaseModel):
    refresh_token: str


@app.post("/api/v1/auth/token")
async def issue_token(req: TokenRequestDTO):
    """FIX-030: exchange a shared API key for access/refresh JWTs.

    NOTE: `api_key_salt` is a demo-grade shared secret — swap for a proper
    user store (hashed per-user keys) in production.
    """
    from app.config import get_settings

    settings = get_settings()
    if req.api_key != settings.api_key_salt:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return {
        "access_token": create_token(req.username, token_type="access"),
        "refresh_token": create_token(req.username, token_type="refresh"),
        "token_type": "bearer",
    }


@app.post("/api/v1/auth/refresh")
async def refresh_token(req: RefreshRequestDTO):
    """FIX-030: exchange a valid refresh token for a new access token."""
    payload = verify_token(req.refresh_token, expected_type="refresh")
    return {"access_token": create_token(payload["sub"], token_type="access"),
            "token_type": "bearer"}


# ------------------------------------------------------- webhook (FIX-036)
@app.post("/api/v1/webhooks/github")
async def github_webhook(request: Request):
    """FIX-036: GitHub push webhook — verify HMAC-SHA256, trigger incremental.

    503 when GITHUB_WEBHOOK_SECRET is unset, 401 on bad/missing signature.
    """
    from app.config import get_settings
    from app.core.ingestion.github_client import resolve_repo_id

    settings = get_settings()
    secret = settings.github_webhook_secret
    if not secret:
        raise HTTPException(status_code=503, detail="GITHUB_WEBHOOK_SECRET not configured")

    signature = request.headers.get("x-hub-signature-256", "")
    if not signature.startswith("sha256="):
        raise HTTPException(status_code=401, detail="Missing signature")

    body = await request.body()
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=401, detail="Invalid signature")

    event = request.headers.get("x-github-event", "")
    payload = await request.json()

    if event == "push":
        repo_url = payload.get("repository", {}).get("clone_url", "")
        if not repo_url:
            return {"status": "ignored", "reason": "no repository.clone_url"}
        repo_id = resolve_repo_id(repo_url)
        phase1, _ = get_pipelines()
        try:
            result = await asyncio.to_thread(phase1.incremental_update, repo_id)
            return {"status": "accepted", "repo_id": repo_id, "delta": result}
        except ValueError as exc:
            # Repo not yet ingested — acknowledge but note the skip
            return {"status": "skipped", "reason": str(exc)}
    if event == "ping":
        return {"status": "pong"}
    return {"status": "ignored", "event": event}


# ---------------------------------------------------------------------- request DTOs
class QueryRequestDTO(BaseModel):
    repo_id: str = Field(..., description="Repository UUID")
    question: str = Field(..., max_length=1000)
    options: dict = Field(default_factory=dict)


class InvestigateRequestDTO(BaseModel):
    repo_id: str
    question: str = Field(..., max_length=1000)
    max_steps: int = 8
    max_time_seconds: float = 120.0


class IngestRequestDTO(BaseModel):
    repo_url: str = Field(..., description="GitHub URL or local path")
    branch: str = "main"
    include_patterns: list[str] = Field(default_factory=list)
    exclude_patterns: list[str] = Field(default_factory=list)
    fetch_github_data: bool = False
    # FIX-UI-15: run as a background job (202 + job id) instead of holding the
    # HTTP request open for the whole build.
    background: bool = False


# Background ingestion jobs (in-process; one build at a time).
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_build_lock = threading.Lock()


def _run_ingest_job(job_id: str, dto: "IngestRequestDTO") -> None:
    job = _jobs[job_id]
    with _build_lock:  # Phase 1 writes are not designed to run concurrently
        job.update(status="running", started_at=time.time())
        try:
            phase1, phase2 = get_pipelines()
            report = phase1.build_knowledge(
                dto.repo_url, dto.branch, dto.include_patterns or None,
                dto.exclude_patterns or None, dto.fetch_github_data)
            if hasattr(phase2, "invalidate_repo") and report.get("repo_id"):
                phase2.invalidate_repo(report["repo_id"])
            job.update(status="succeeded", repo_id=report.get("repo_id"), report=report)
        except Exception as exc:
            job.update(status="failed", error=str(exc)[:500])
        finally:
            job["finished_at"] = time.time()


# --------------------------------------------------------------------------- endpoints
@app.post("/api/v1/query")
async def query(dto: QueryRequestDTO, user: dict = Depends(require_auth)):
    """§10.3.2 POST /api/v1/query — full pipeline response."""
    from app.models.query import QueryOptions

    phase1, phase2 = get_pipelines()
    phase1.restore_knowledge(dto.repo_id)
    options = QueryOptions(
        max_iterations=dto.options.get("max_iterations", 5),
        top_k=dto.options.get("top_k", 10),
        include_provenance=dto.options.get("include_provenance", True),
        use_agentic=dto.options.get("use_agentic", True),
        use_nli=dto.options.get("use_nli", True),
    )
    started = time.monotonic()
    span = tracer.start_span("query_pipeline") if tracer else None
    if span:
        span.set_attribute("repo_id", dto.repo_id)
        span.set_attribute("question_length", len(dto.question))

    try:
        response = await asyncio.to_thread(
            phase2.execute_full_pipeline, dto.repo_id, dto.question, options)
        if PROMETHEUS:
            queries_total.labels(repo_id=dto.repo_id, status="ok").inc()
            query_latency.observe(time.monotonic() - started)
        return response.to_dict()
    except ValueError as exc:
        if span:
            span.record_exception(exc)
        if PROMETHEUS:
            queries_total.labels(repo_id=dto.repo_id, status="error").inc()
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        if span:
            span.record_exception(exc)
        logger.error("query_endpoint_failed", extra={"extra_fields": {"error": str(exc)[:300]}})
        if PROMETHEUS:
            queries_total.labels(repo_id=dto.repo_id, status="error").inc()
        raise HTTPException(status_code=500, detail=f"Query failed: {exc}")
    finally:
        if span:
            span.end()


@app.post("/api/v1/query/stream")
async def query_stream(dto: QueryRequestDTO, user: dict = Depends(require_auth)):
    """§23.8 SSE streaming variant — streams the LLM tokens.

    FIX-028: uses `LLMClient.astream` — real token streaming for
    OpenAI/Anthropic providers; sentence-chunk pseudo-streaming for the
    z-ai bridge (request/response subprocess). The final event carries
    citations, contradictions (FIX-029) and iteration count.
    """
    phase1, phase2 = get_pipelines()
    phase1.restore_knowledge(dto.repo_id)

    async def event_generator():
        import json as _json

        try:
            # Step 1: retrieval + context (non-streaming, §23.8)
            yield f"data: {_json.dumps({'stage': 'retrieval', 'status': 'started'})}\n\n"
            from app.core.evidence.context_builder import (
                assemble_context, select_evidence,
            )
            from app.core.reasoning.prompt_templates import (
                SECURITY_SUFFIX, SYSTEM_PROMPT, build_user_prompt, validate_input_length,
            )
            validate_input_length(dto.question)
            step4 = await asyncio.to_thread(
                phase2._run_step4, dto.repo_id, dto.question, 10)
            exploration = await asyncio.to_thread(
                phase2.explorer.explore, dto.repo_id, dto.question, step4.evidence)
            selected = select_evidence(exploration.evidence)
            selected = await asyncio.to_thread(
                phase2._attach_provenance, dto.repo_id, selected)
            yield f"data: {_json.dumps({'stage': 'retrieval', 'status': 'done', 'evidence': len(selected)})}\n\n"

            # Step 2: NLI verification stage
            yield f"data: {_json.dumps({'stage': 'nli', 'status': 'started'})}\n\n"
            nli_relations = await asyncio.to_thread(phase2.nli.score_nli, selected)
            yield f"data: {_json.dumps({'stage': 'nli', 'status': 'done', 'relations': len(nli_relations)})}\n\n"

            context = assemble_context(selected, nli_relations)

            # Step 3: stream LLM output (FIX-028: real tokens when supported)
            yield f"data: {_json.dumps({'stage': 'answer', 'status': 'started'})}\n\n"
            prompt = build_user_prompt(dto.question, context)
            answer_buffer: list[str] = []
            async for token in phase2.llm.astream(prompt, SYSTEM_PROMPT + SECURITY_SUFFIX):
                answer_buffer.append(token)
                yield f"data: {_json.dumps({'token': token})}\n\n"
            answer = "".join(answer_buffer)

            # Step 3: final metadata (citations per §10.3.2 + contradictions FIX-029)
            from app.core.reasoning.output_generator import extract_citations

            from app.core.reasoning.query_pipeline import _describe_contradictions

            citations = extract_citations(answer, selected)
            contradictions = _describe_contradictions(
                [r for r in nli_relations if r.relation == "contradiction"], selected)
            yield "data: " + _json.dumps({
                "done": True, "citations": [
                    {"evidence_id": c.evidence_id, "evidence_number": c.evidence_number,
                     "source_file": c.source_file, "line_start": c.line_start,
                     "line_end": c.line_end, "snippet": c.snippet, "chunk_type": c.chunk_type}
                    for c in citations],
                "evidence_count": len(selected),
                "iterations": exploration.iterations,
                "contradictions": contradictions,
            }) + "\n\n"
        except Exception as exc:
            yield f"data: {_json.dumps({'error': str(exc)[:200]})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/api/v1/query/investigate")
async def query_investigate(dto: InvestigateRequestDTO, user: dict = Depends(require_auth)):
    """ReAct Investigator — exposes the full thought → action → observation trace."""
    from app.core.agent.investigator import Investigator

    phase1, phase2 = get_pipelines()
    phase1.restore_knowledge(dto.repo_id)

    investigator = Investigator(
        phase1, phase2, phase2.llm,
        max_steps=dto.max_steps,
        max_time_seconds=dto.max_time_seconds,
    )

    try:
        result = await asyncio.to_thread(investigator.run, dto.repo_id, dto.question)
        return result
    except Exception as exc:
        logger.error("investigate_failed", extra={"extra_fields": {"error": str(exc)[:300]}})
        raise HTTPException(status_code=500, detail=f"Investigation failed: {exc}")


@app.post("/api/v1/ingest")
async def ingest(dto: IngestRequestDTO, user: dict = Depends(require_auth)):
    """Trigger Phase 1 ingestion (§4). Runs in a worker thread."""
    if dto.background:
        job_id = uuid.uuid4().hex[:12]
        with _jobs_lock:
            # keep the registry bounded
            for old in sorted(_jobs, key=lambda k: _jobs[k]["created_at"])[:-50]:
                _jobs.pop(old, None)
            _jobs[job_id] = {"job_id": job_id, "kind": "ingest", "repo_url": dto.repo_url,
                             "status": "queued", "created_at": time.time()}
        threading.Thread(target=_run_ingest_job, args=(job_id, dto), daemon=True,
                         name=f"ingest-{job_id}").start()
        return JSONResponse(status_code=202, content=_jobs[job_id])
    phase1, _ = get_pipelines()
    try:
        report = await asyncio.to_thread(
            phase1.build_knowledge, dto.repo_url, dto.branch,
            dto.include_patterns or None, dto.exclude_patterns or None,
            dto.fetch_github_data)
        if PROMETHEUS:
            findings_total.set(report["phases"]["analysis"]["findings"])
        return report
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ingestion failed: {exc}")


@app.get("/api/v1/jobs")
async def list_jobs():
    """Recent background jobs, newest first."""
    with _jobs_lock:
        jobs = sorted(_jobs.values(), key=lambda j: -j["created_at"])
    return {"jobs": [{k: v for k, v in j.items() if k != "report"} for j in jobs]}


@app.get("/api/v1/jobs/{job_id}")
async def get_job(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    out = dict(job)
    if out.get("started_at"):
        out["elapsed_seconds"] = round((out.get("finished_at") or time.time()) - out["started_at"], 1)
    return out


@app.post("/api/v1/ingest/update/{repo_id}")
async def ingest_update(repo_id: str, user: dict = Depends(require_auth)):
    """§4.1.5 incremental update."""
    phase1, _ = get_pipelines()
    try:
        return await asyncio.to_thread(phase1.incremental_update, repo_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Update failed: {exc}")


_SEVERITY_RANK = {"blocker": 5, "critical": 4, "major": 3, "minor": 2, "info": 1}


def _normalize_finding(row: dict) -> dict:
    """Read-side cleanup for rows stored before FIX-UI-03 (path-prefixed
    Semgrep rule ids)."""
    if row.get("tool") == "semgrep":
        from app.core.analysis.semgrep_runner import normalize_semgrep_rule_id
        row = {**row, "rule_id": normalize_semgrep_rule_id(row.get("rule_id"))}
    return row


def finding_fingerprint(row: dict) -> str:
    """Stable identity for triage across re-indexing: rule + file + line."""
    from app.core.analysis.semgrep_runner import normalize_semgrep_rule_id

    rule = row.get("rule_id") or ""
    if row.get("tool") == "semgrep":
        rule = normalize_semgrep_rule_id(rule)
    return f"{rule}|{row.get('file_path') or ''}|{row.get('line_start') or 0}"


def _apply_triage(phase1, repo_id: str, rows: list[dict], include_dismissed: bool) -> list[dict]:
    triage = phase1.db.get_triage(repo_id) if hasattr(phase1.db, "get_triage") else {}
    out = []
    for r in rows:
        fps = [finding_fingerprint(r)] + [finding_fingerprint({**r, **s}) for s in r.get("reported_by", [])]
        t = next((triage[fp] for fp in fps if fp in triage), None)
        r = {**r, "fingerprint": fps[0], "triage": t}
        if t and t["status"] != "open" and not include_dismissed:
            continue
        out.append(r)
    return out


def _dedupe_findings(rows: list[dict]) -> list[dict]:
    """FIX-UI-04: Semgrep and the built-in analyzer often report the same
    issue (same file, line and finding type). Collapse them into one row that
    keeps the highest severity and lists every tool/rule in `reported_by`."""
    groups: dict[tuple, dict] = {}
    order: list[tuple] = []
    for r in rows:
        key = (r.get("file_path"), r.get("line_start"), r.get("finding_type"))
        cur = groups.get(key)
        src = {"tool": r.get("tool"), "rule_id": r.get("rule_id"), "id": r.get("id")}
        if cur is not None and any(s["tool"] == src["tool"] for s in cur["reported_by"]):
            # Same analyzer, different rule at the same spot: a distinct finding.
            key = key + (src["tool"], src["rule_id"])
            cur = groups.get(key)
        if cur is None:
            groups[key] = {**r, "reported_by": [src]}
            order.append(key)
            continue
        cur["reported_by"].append(src)
        if _SEVERITY_RANK.get(r.get("severity") or "info", 0) > _SEVERITY_RANK.get(cur.get("severity") or "info", 0):
            keep = cur["reported_by"]
            groups[key] = {**r, "reported_by": keep}
    return [groups[k] for k in order]


def _repo_config(phase1, repo_id: str) -> dict:
    """Stored per-repository settings (patterns, FIX-050 low_priority_paths)."""
    try:
        row = phase1.db.conn.execute("SELECT config FROM repositories WHERE id = ?", (repo_id,)).fetchone()
        cfg = json.loads(row[0]) if row and row[0] else {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _annotate_tiers(phase1, repo_id: str, rows: list[dict]) -> list[dict]:
    from app.core.analysis.finding_tiers import annotate

    return annotate(rows, _repo_config(phase1, repo_id).get("low_priority_paths") or [])


@app.get("/api/v1/findings/{repo_id}")
def findings(repo_id: str, severity: str | None = None,
             finding_type: str | None = None, limit: int = 200, dedupe: bool = False,
             include_dismissed: bool = True, view: str = "all"):
    """§10.3.2 GET /api/v1/findings/{repo_id}.

    dedupe=true merges cross-tool duplicates (see _dedupe_findings). Every row
    carries `fingerprint` and `triage` (null, or {status, reason}); pass
    include_dismissed=false to hide dismissed / accepted-risk findings.

    FIX-050: every row also carries `tier` (review / maintain / cleanup),
    `low_priority` and `focus`. view=focus|maintain|cleanup narrows the list;
    the default view=all returns everything, as before."""
    phase1, _ = get_pipelines()
    rows = phase1.db.get_findings(repo_id, severity=severity,
                                  finding_type=finding_type, limit=max(1, min(limit, 5000)))
    rows = [_normalize_finding(r) for r in rows]
    if dedupe:
        rows = _dedupe_findings(rows)
    rows = _annotate_tiers(phase1, repo_id, _apply_triage(phase1, repo_id, rows, include_dismissed))
    counts = {"focus": sum(1 for r in rows if r["focus"]),
              "maintain": sum(1 for r in rows if r["tier"] == "maintain" and not r["low_priority"]),
              "low_priority": sum(1 for r in rows if r["low_priority"] and r["tier"] != "cleanup"),
              "cleanup": sum(1 for r in rows if r["tier"] == "cleanup")}
    if view == "focus":
        rows = [r for r in rows if r["focus"]]
    elif view in ("maintain", "cleanup"):
        rows = [r for r in rows if r["tier"] == view and (view == "cleanup" or not r["low_priority"])]
    return {"findings": rows, "total": len(rows), "tiers": counts}


@app.get("/api/v1/events")
def integration_events(repo_id: str | None = None, since: int = 0, limit: int = 100):
    """F2F contract v1: versioned pull integration event feed (cursor-based)."""
    from app.core.bridge.event_ledger import read_events
    phase1, _ = get_pipelines()
    return read_events(phase1.db.db_path, repo_id=repo_id, since=since, limit=limit)


@app.get("/api/v1/events/head")
def integration_events_head(repo_id: str | None = None):
    """Current head seq of the integration event feed (resume cursor)."""
    from app.core.bridge.event_ledger import latest_seq
    phase1, _ = get_pipelines()
    return {"repo_id": repo_id, "latest_seq": latest_seq(phase1.db.db_path, repo_id)}


@app.get("/api/v1/findings/{repo_id}/ranked")
def findings_ranked_by_goals(
    repo_id: str,
    case_id: str | None = None,
    limit: int = 50,
    include_dismissed: bool = False,
):
    """F2F: findings deduped, triage- & tier-annotated, and ranked against active ICE goals."""
    from app.core.bridge.goal_ranked_findings import sync_rank_for_case
    from app.core.bridge.ice_client import get_ice_client
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    raw = [_normalize_finding(r) for r in phase1.db.get_findings(repo_id, limit=5000)]
    prepared = _annotate_tiers(
        phase1, repo_id,
        _apply_triage(phase1, repo_id, _dedupe_findings(raw), include_dismissed=include_dismissed),
    )
    try:
        ice_client = get_ice_client()
    except Exception:
        ice_client = None
    return sync_rank_for_case(
        phase1.db, ice_client, repo_id, case_id,
        limit=limit, prepared_findings=prepared,
    )


class RepoPatternsRequest(BaseModel):
    include_patterns: list[str] | None = Field(None, max_length=200)
    exclude_patterns: list[str] | None = Field(None, max_length=200)
    low_priority_paths: list[str] | None = Field(None, max_length=200)


@app.get("/api/v1/repos/{repo_id}/patterns")
def get_repo_patterns(repo_id: str):
    """FIX-050: the repository's stored include/exclude patterns (applied on
    every re-index, incremental update and self-audit) and low_priority_paths
    (findings there rank last and weigh a quarter in the health score)."""
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    cfg = _repo_config(phase1, repo_id)
    return {"repo_id": repo_id, **{k: list(cfg.get(k) or []) for k in
                                   ("include_patterns", "exclude_patterns", "low_priority_paths")}}


@app.put("/api/v1/repos/{repo_id}/patterns")
def set_repo_patterns(repo_id: str, req: RepoPatternsRequest, user: dict = Depends(require_auth)):
    """FIX-050: update stored patterns; fields left out keep their value. New
    excludes take effect on the next re-index or incremental update."""
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    cfg = _repo_config(phase1, repo_id)
    for k in ("include_patterns", "exclude_patterns", "low_priority_paths"):
        v = getattr(req, k)
        if v is not None:
            cfg[k] = [p.strip() for p in v if p and p.strip() and len(p) <= 300]
    phase1.db.conn.execute("UPDATE repositories SET config = ? WHERE id = ?", (json.dumps(cfg), repo_id))
    phase1.db.conn.commit()
    return get_repo_patterns(repo_id)


class TriageRequest(BaseModel):
    fingerprint: str = Field(..., min_length=1, max_length=1000)
    status: str = Field(..., pattern="^(dismissed|accepted_risk|open)$")
    reason: str = Field("", max_length=500)


@app.put("/api/v1/repos/{repo_id}/triage")
async def set_finding_triage(repo_id: str, req: TriageRequest, user: dict = Depends(require_auth)):
    """Dismiss a false positive, accept a risk, or re-open a finding. Persists
    across re-indexing; dismissed/accepted findings leave the health score."""
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    if not hasattr(phase1.db, "set_triage"):
        raise HTTPException(status_code=501, detail="Not supported by this relational store")
    return await asyncio.to_thread(phase1.db.set_triage, repo_id, req.fingerprint, req.status, req.reason)


_IMPACT_CACHE: dict[tuple, dict[str, list]] = {}


@app.get("/api/v1/findings/{repo_id}/recommendations")
def recommendations(repo_id: str, limit: int = 10):
    """§11.2 explainable recommendations for top findings."""
    phase1, phase2 = get_pipelines()
    phase1.restore_knowledge(repo_id)
    # FIX-UI-05: rank ALL (deduplicated) findings by priority, then cut to
    # `limit`; previously only the first `limit` rows in DB order were ranked.
    rows = _annotate_tiers(phase1, repo_id, _apply_triage(phase1, repo_id, _dedupe_findings(
        [_normalize_finding(r) for r in phase1.db.get_findings(repo_id, limit=5000)]), include_dismissed=False))
    # FIX-050: recommend from the focus set; fall back to the rest when it is empty.
    rows = ([r for r in rows if r["focus"]] or [r for r in rows if r["tier"] == "maintain" and not r["low_priority"]]
            or [r for r in rows if r["tier"] != "cleanup"] or rows)
    if not rows:
        return {"recommendations": []}

    from app.models.finding import Finding

    graph = phase1.graph_store
    recs = []
    # FIX-UI-PRIO: impact per symbol depends only on the index, not on triage, so it is cached per
    # index version; the repo scope is built once instead of once per symbol. Before: ~14 min for
    # ICE-improved (4.5k findings, 1.6k symbols), which also starved every other request.
    # FIX-UI-PRIO2: the cold computation (~60-90 s) runs in a background thread, once per index
    # version; until it finishes this answers at once, ranked by severity plus whatever impact is
    # already known, and says so ("ranking": "partial"). No request waits on it any more.
    record = phase1.db.get_repository(repo_id) or {}
    stamp = (repo_id, str(record.get("last_indexed_at") or ""), str(record.get("last_indexed_commit") or ""))
    symbols = sorted({extract_symbol(r["message"]) or "" for r in rows} - {""})
    impact_cache = _start_impact_job(graph, repo_id, stamp, symbols)
    done = stamp in _IMPACT_DONE
    for r in rows:
        finding = Finding(
            id=r["id"], tool=r["tool"], rule_id=r["rule_id"] or "",
            message=r["message"], severity=r["severity"] or "info",
            finding_type=r["finding_type"], file_path=r["file_path"],
            line_start=r["line_start"] or 0, line_end=r["line_end"] or 0)
        symbol_name = extract_symbol(r["message"]) or ""
        impact = impact_cache.get(symbol_name, []) if symbol_name else []
        impact_list = [i.get("node_id", "") for i in impact][:10] or [r["file_path"]]
        recs.append({
            "finding_id": finding.id, "severity": finding.severity,
            "rule": finding.rule_id, "file": finding.file_path,
            "lines": f"{finding.line_start}-{finding.line_end}",
            "impact": impact_list, "priority": compute_priority(finding, impact_list),
            "message": finding.message, "finding_type": finding.finding_type,
            "reported_by": [s.get("tool") for s in r.get("reported_by", [])],
        })
    recs.sort(key=lambda x: (-x["priority"], x["file"] or "", x["lines"]))
    return {"recommendations": recs[:max(1, limit)], "total": len(recs),
            "ranking": "complete" if done else "partial",
            "impact_progress": [len(impact_cache), len(symbols)]}


_IMPACT_DONE: set = set()
_IMPACT_RUNNING: set = set()
_IMPACT_LOCK = threading.Lock()


def _start_impact_job(graph, repo_id: str, stamp: tuple, symbols: list[str]) -> dict:
    """Return the (possibly still filling) impact cache for this index version, starting the one
    background computation for it if none is running. Never blocks the caller."""
    with _IMPACT_LOCK:
        cache = _IMPACT_CACHE.get(stamp)
        if cache is None:
            for k in [k for k in _IMPACT_CACHE if k[0] == repo_id]:
                _IMPACT_CACHE.pop(k, None)
                _IMPACT_DONE.discard(k)
            cache = _IMPACT_CACHE[stamp] = {}
        if stamp in _IMPACT_DONE or stamp in _IMPACT_RUNNING:
            return cache
        _IMPACT_RUNNING.add(stamp)

    def _job() -> None:
        log = get_logger(__name__)
        t0 = time.monotonic()
        try:
            scope = graph._repo_symbol_ids(repo_id) if hasattr(graph, "_repo_symbol_ids") else None
            for name in symbols:
                if name in cache:
                    continue
                cache[name] = (graph.get_impact_analysis(repo_id, name, scope=scope)
                               if scope is not None else graph.get_impact_analysis(repo_id, name))
                time.sleep(0.001)  # let request threads in between symbols (GIL convoy)
            _IMPACT_DONE.add(stamp)
            log.info(f"priorities: impact for {len(symbols)} symbols of {repo_id} in {time.monotonic() - t0:.1f}s")
        except Exception as exc:
            log.warning(f"priorities: impact computation failed ({exc})")
        finally:
            _IMPACT_RUNNING.discard(stamp)

    threading.Thread(target=_job, name=f"impact-{repo_id[:8]}", daemon=True).start()
    return cache



@app.get("/api/v1/findings/{repo_id}/predictions/explain")
def explain_quality_prediction(repo_id: str, file_path: str):
    """XAI (§Task 4 & Etch Detail 4): explain defect/smell prediction using TreeSHAP."""
    phase1, _ = get_pipelines()
    phase1.restore_knowledge(repo_id)

    from app.core.analysis.quality_predictor import QualityPredictor
    from app.models.repository import FileRecord
    from app.utils.time import utc_now

    try:
        pred_rows = phase1.db.get_quality_predictions(repo_id, file_path)
    except Exception:
        pred_rows = []
    features = {}
    for p in pred_rows:
        if p.get("file_path") == file_path:
            try:
                import json as _json
                features = _json.loads(p.get("features") or "{}")
            except Exception:
                pass
            break

    if not features:
        repo_path = phase1._repo_paths.get(repo_id)
        if repo_path and (Path(repo_path) / file_path).is_file():
            content = (Path(repo_path) / file_path).read_text(encoding="utf-8", errors="ignore")
            file_rec = FileRecord(path=file_path, language="python", category="code", size_bytes=len(content), content_hash="", last_modified=utc_now())
            features = QualityPredictor.extract_features(file_rec, content, [], [], [])

    predictor = QualityPredictor()
    explanation = predictor.explain_prediction(features)
    return {"file_path": file_path, "repo_id": repo_id, "explanation": explanation}



@app.get("/api/v1/repos")
async def list_repos():
    """Indexed repositories with stats."""
    phase1, _ = get_pipelines()
    from app.db.sqlite_store import repo_display_name

    repos = phase1.db.list_repositories()
    for repo in repos:
        repo.pop("stats", None)
        # Rows indexed before FIX-UI-02 stored the full Windows path as name.
        repo["name"] = repo_display_name(repo.get("name") or repo.get("url") or "", repo.get("id", ""))
    return {"repositories": repos, "total": len(repos)}


@app.get("/api/v1/repos/{repo_id}")
async def repo_detail(repo_id: str):
    phase1, _ = get_pipelines()
    repo = phase1.db.get_repository(repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    from app.db.sqlite_store import repo_display_name
    repo["name"] = repo_display_name(repo.get("name") or repo.get("url") or "", repo_id)
    stats = {}
    import json as _json

    try:
        stats = _json.loads(repo.get("stats") or "{}")
    except _json.JSONDecodeError:
        pass
    findings_rows = phase1.db.get_findings(repo_id, limit=1000)
    by_severity: dict[str, int] = {}
    for f in findings_rows:
        by_severity[f["severity"] or "info"] = by_severity.get(f["severity"] or "info", 0) + 1
    
    # Backward compatibility enrichment for existing indexed repos
    if "ingestion" not in stats and "files" in stats:
        stats["ingestion"] = {"files": stats.get("files", 0)}
    if "findings" not in stats:
        stats["findings"] = len(findings_rows)

    qstats = phase1.db.query_stats()
    return {**repo, "stats": stats, "findings_by_severity": by_severity,
            "queries": qstats}


@app.delete("/api/v1/repos/{repo_id}")
async def delete_repo(repo_id: str, delete_files: bool = False, user: dict = Depends(require_auth)):
    """Remove an indexed repository and all derived data (findings, graph,
    vectors, query history). delete_files=true also removes a clone under
    data/repos when nothing else uses it; local folders are never deleted."""
    phase1, phase2 = get_pipelines()
    try:
        report = await asyncio.to_thread(phase1.delete_repository, repo_id, delete_files)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if hasattr(phase2, "invalidate_repo"):
        phase2.invalidate_repo(repo_id)
    return report


@app.get("/api/v1/repos/{repo_id}/gaps")
async def get_gaps(repo_id: str):
    """Return all gap findings (test/doc/incomplete/error handling)."""
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    gap_types = ["test_gap", "doc_gap", "incomplete_feature", "error_handling_gap"]
    all_gaps = []
    for gt in gap_types:
        rows = phase1.db.get_findings(repo_id, finding_type=gt, limit=200)
        all_gaps.extend(rows)
    by_type: dict[str, int] = {}
    for g in all_gaps:
        ft = g.get("finding_type") or "unknown"
        by_type[ft] = by_type.get(ft, 0) + 1
    return {
        "repo_id": repo_id,
        "total_gaps": len(all_gaps),
        "by_type": by_type,
        "findings": all_gaps,
    }


@app.get("/api/v1/repos/{repo_id}/audit")
async def get_repo_audit(repo_id: str):
    """Run structural standards, lifecycle, UI-API contract, auth, and stub audit."""
    phase1, _ = get_pipelines()
    rec = phase1.db.get_repository(repo_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    repo_path = phase1._repo_paths.get(repo_id) or phase1.ingestion.repo_path_for(repo_id)
    if (repo_path is None or not Path(repo_path).exists()) and rec.get("url"):
        cand = Path(rec["url"]).resolve()
        if cand.exists():
            repo_path = cand
    if repo_path is None or not Path(repo_path).exists():
        raise HTTPException(status_code=404, detail="Repository working tree is not available locally")
    from app.core.analysis.audit_analyzer import run_audit_analysis

    report = await asyncio.to_thread(run_audit_analysis, repo_path)
    return {"repo_id": repo_id, **report.to_dict()}


@app.get("/api/v1/repos/{repo_id}/health-score")
async def get_health_score(repo_id: str):
    """Aggregate codebase health score from findings."""
    phase1, _ = get_pipelines()
    repo = phase1.db.get_repository(repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    findings = _annotate_tiers(phase1, repo_id, _apply_triage(phase1, repo_id, _dedupe_findings(
        [_normalize_finding(r) for r in phase1.db.get_findings(repo_id, limit=10000)]), include_dismissed=False))
    from app.core.analysis.finding_tiers import health

    # FIX-UI-17: penalty per 1,000 lines of code. FIX-050: cleanup findings
    # (docstrings, unguarded I/O, minor smells) cost nothing; review findings
    # in the repo's low-priority (legacy) paths count a quarter.
    loc = phase1.db.code_loc(repo_id) if hasattr(phase1.db, "code_loc") else 0
    return {"repo_id": repo_id, **health(findings, loc)}


@app.get("/api/v1/search/{repo_id}")
async def search_repo(repo_id: str, q: str, k: int = 10, chunk_type: str | None = None):
    """Hybrid retrieval only (BM25 + dense + graph -> RRF -> rerank), no LLM.

    Cheap enough for other tools (e.g. ICE's goal-maturity check) to call on
    demand instead of running a full /query answer."""
    if not q or len(q) > 500:
        raise HTTPException(status_code=422, detail="q must be 1-500 characters")
    phase1, phase2 = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    phase1.restore_knowledge(repo_id)
    k = max(1, min(k, 50))
    step4 = await asyncio.to_thread(phase2._run_step4, repo_id, q, k)
    hits = []
    for e in step4.evidence:
        ch = e.chunk
        if chunk_type and ch.chunk_type != chunk_type:
            continue
        hits.append({
            "file_path": ch.file_path, "start_line": ch.start_line, "end_line": ch.end_line,
            "chunk_type": ch.chunk_type, "symbol_id": ch.symbol_id, "symbol_name": ch.symbol_name,
            "score": round(float(e.score or 0.0), 4), "source": e.source,
            "snippet": " ".join((ch.content or "").split())[:240],
        })
    return {"repo_id": repo_id, "query": q, "results": hits, "total": len(hits)}


# --------------------------------------------------------------------- Improvement Lab
_lab = None


def _get_lab():
    global _lab
    if os.environ.get("LAB_ENABLED", "1") in ("0", "false", "False"):
        raise HTTPException(status_code=403, detail="Improvement Lab is disabled (LAB_ENABLED=0)")
    if _lab is None:
        from app.config import get_settings
        from app.core.lab.lab import ImprovementLab

        _lab = ImprovementLab(get_settings().data_dir)
    return _lab


def _lab_call(fn, *args, **kw):
    from app.core.lab.lab import LabError

    try:
        return fn(*args, **kw)
    except LabError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


class LabProposalRequest(BaseModel):
    repo_id: str
    instruction: str = Field(..., min_length=10, max_length=4000)
    files: list[str] = Field(default_factory=list, max_length=8)
    engine: str = "litellm"
    test_command: str | None = Field(None, max_length=500)
    test_cwd: str | None = Field(None, max_length=200)
    context: str = Field("", max_length=4000)
    max_removed_ratio: float = Field(0.35, ge=0.05, le=1.0)
    allow_new_files: bool = False


def _enforce_lab_local_safety(request: Request) -> None:
    """Block remote Lab mutations when REQUIRE_AUTH=0."""
    from app.config import get_settings

    if get_settings().require_auth:
        return
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient", ""):
        raise HTTPException(
            status_code=403,
            detail="Improvement Lab writes require REQUIRE_AUTH=1 when called from non-loopback hosts",
        )


@app.post("/api/v1/self-audit/run")
async def self_audit_run(request: Request, user: dict = Depends(require_auth)):
    """Run the self-audit now: incremental re-index of every local repository,
    new/resolved findings since the last run, ICE goal re-checks, report."""
    from app.core.selfaudit import run_self_audit

    _enforce_lab_local_safety(request)
    phase1, _ = get_pipelines()
    return await asyncio.to_thread(run_self_audit, phase1)


@app.get("/api/v1/self-audit/latest")
async def self_audit_latest():
    from app.core.selfaudit import latest_report

    return latest_report() or {"status": "never_run",
                               "detail": "runs every SELF_AUDIT_INTERVAL_HOURS (default 24) or on demand"}


@app.get("/api/v1/lab/status")
async def lab_status():
    """Engines available to the lab and the folder it may write to."""
    from app.core.lab import engines
    from app.core.lab.lab import allowed_root

    _get_lab()
    try:
        chain = engines._chain()
    except Exception as exc:
        chain = [f"unavailable: {exc}"]
    return {"enabled": True, "allowed_root": str(allowed_root()),
            "engines": {"litellm": {"models": chain}, "aider": {"path": engines.aider_bin()}}}


@app.get("/api/v1/lab/proposals")
async def lab_list():
    return {"proposals": await asyncio.to_thread(_get_lab().list)}


@app.post("/api/v1/lab/proposals", status_code=202)
async def lab_create(req: LabProposalRequest, request: Request, user: dict = Depends(require_auth)):
    """Start a proposal: snapshot -> baseline tests -> LLM edit -> guards + tests.
    Nothing in the repository changes until /apply is called."""
    _enforce_lab_local_safety(request)
    phase1, _ = get_pipelines()
    rec = phase1.db.get_repository(req.repo_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    url = rec.get("url") or ""
    path = None
    for cand in (Path(url), phase1.settings.data_dir.parent / url, phase1.settings.data_dir / url):
        try:
            if url and cand.is_dir():
                path = cand.resolve()
                break
        except OSError:
            continue
    if path is None:
        raise HTTPException(status_code=409, detail="the repository has no local folder (index a local path)")
    lab = _get_lab()
    return _lab_call(lab.create, req.repo_id, str(path), req.instruction, req.files, req.engine,
                     req.test_command, req.test_cwd, req.context, req.max_removed_ratio, req.allow_new_files)


@app.get("/api/v1/lab/proposals/{pid}")
async def lab_get(pid: str):
    return _lab_call(_get_lab().load, pid)


def _post_lab_repo_sync(repo_id: str) -> dict:
    """After Lab apply/revert: incrementally re-index and re-check open ICE goals."""
    sync_info: dict = {"reindexed": False, "ice_goals_synced": 0}
    try:
        if _phase1 is not None and _phase1.db.get_repository(repo_id) is not None:
            sync_info["reindex"] = _phase1.incremental_update(repo_id)
            sync_info["reindexed"] = True
            name = _repo_name(_phase1, repo_id)
            from app.core.bridge.ice_client import get_ice_client

            client = get_ice_client()
            cid = client.repo_case(name, False)
            if cid:
                goals = client.list_goals_with_maturity(cid)
                synced = 0
                for g in goals[:5]:
                    gid = g.get("goal_id")
                    if gid and g.get("status", "active") == "active":
                        try:
                            client.sync_goal_maturity(gid, repo_id)
                            synced += 1
                        except Exception:
                            pass
                sync_info["ice_goals_synced"] = synced
                sync_info["case_id"] = cid
    except Exception as exc:
        sync_info["sync_error"] = str(exc)[:200]
    return sync_info


@app.post("/api/v1/lab/proposals/{pid}/apply")
async def lab_apply(pid: str, request: Request, force: bool = False, acknowledge: bool = False,
                    user: dict = Depends(require_auth)):
    """Write the proposal into the repository (originals backed up).
    'review' proposals need acknowledge=true; 'rejected' ones need force=true."""
    _enforce_lab_local_safety(request)
    res = await asyncio.to_thread(_lab_call, _get_lab().apply, pid, force, acknowledge)
    if res.get("status") == "applied" and res.get("repo_id"):
        res["post_apply"] = await asyncio.to_thread(_post_lab_repo_sync, res["repo_id"])
    return res


@app.post("/api/v1/lab/proposals/{pid}/revert")
async def lab_revert(pid: str, request: Request, user: dict = Depends(require_auth)):
    """Restore the files exactly as they were before apply."""
    _enforce_lab_local_safety(request)
    res = await asyncio.to_thread(_lab_call, _get_lab().revert, pid)
    if res.get("status") == "reverted" and res.get("repo_id"):
        res["post_revert"] = await asyncio.to_thread(_post_lab_repo_sync, res["repo_id"])
    return res


@app.delete("/api/v1/lab/proposals/{pid}")
async def lab_discard(pid: str, request: Request, user: dict = Depends(require_auth)):
    _enforce_lab_local_safety(request)
    return await asyncio.to_thread(_lab_call, _get_lab().discard, pid)


@app.get("/api/v1/repos/{repo_id}/risk")
async def get_risk(repo_id: str, limit: int = 20):
    """Files ranked by predicted defect / tech-debt risk, with model features."""
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    if not hasattr(phase1.db, "risk_overview"):
        raise HTTPException(status_code=501, detail="Not supported by this relational store")
    files = await asyncio.to_thread(phase1.db.risk_overview, repo_id, limit)
    return {"repo_id": repo_id, "files": files, "total": len(files)}


@app.get("/api/v1/repos/{repo_id}/queries")
async def get_recent_queries(repo_id: str, limit: int = 20):
    """Most recent questions asked about this repository."""
    phase1, _ = get_pipelines()
    if not hasattr(phase1.db, "recent_queries"):
        raise HTTPException(status_code=501, detail="Not supported by this relational store")
    rows = await asyncio.to_thread(phase1.db.recent_queries, repo_id, limit)
    return {"repo_id": repo_id, "queries": rows, "total": len(rows)}


@app.get("/api/v1/repos/{repo_id}/intent")
async def get_intent(repo_id: str):
    """Return intent violations (if architecture.yml exists)."""
    phase1, _ = get_pipelines()
    if phase1.db.get_repository(repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    violations = phase1.db.get_findings(repo_id, finding_type="architecture_violation", limit=200)
    return {
        "repo_id": repo_id,
        "has_intent": len(violations) > 0 or True,
        "violations": violations,
        "total": len(violations),
    }


@app.get("/api/v1/repos/{repo_id}/freshness")
def repo_freshness(repo_id: str):
    """FIX-UI-FRESH: is the index current? Compares the indexed commit with the local checkout's
    HEAD (read-only git commands, 4 s timeout). Remote-only repositories report 'unknown'."""
    import re as _re
    import subprocess as _sp
    from pathlib import Path

    phase1, _ = get_pipelines()
    record = phase1.db.get_repository(repo_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    indexed = (record.get("last_indexed_commit") or "").strip()
    out = {"repo_id": repo_id, "indexed_commit": indexed or None, "last_indexed_at": record.get("last_indexed_at"),
           "state": "unknown", "head": None, "commits_behind": None, "uncommitted_files": None}
    base = None
    for cand in (phase1._repo_paths.get(repo_id), record.get("url")):
        if cand and Path(cand).is_dir() and (Path(cand) / ".git").exists():
            base = Path(cand).resolve()
            break
    if base is None:
        out["reason"] = "no local git checkout"
        return out

    def git(*args: str) -> str | None:
        try:
            r = _sp.run(["git", "-C", str(base), *args], capture_output=True, text=True, timeout=4)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, _sp.SubprocessError):
            return None

    head = git("rev-parse", "HEAD")
    out["head"] = head
    status = git("status", "--porcelain", "--untracked-files=no")
    out["uncommitted_files"] = len(status.splitlines()) if status is not None else None
    if head and indexed and _re.fullmatch(r"[0-9a-f]{7,40}", indexed):
        behind = git("rev-list", "--count", f"{indexed}..HEAD")
        out["commits_behind"] = int(behind) if behind and behind.isdigit() else None
        out["state"] = ("current" if head.startswith(indexed) or out["commits_behind"] == 0 else "behind")
        if out["state"] == "current" and out["uncommitted_files"]:
            out["state"] = "local_changes"
    return out


@app.get("/api/v1/repos/{repo_id}/file")
def get_file_content(
    repo_id: str,
    path: str,
    start: int | None = None,
    end: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    context: int = 3,
):
    """Return file content around a specific line range with strict path traversal guard."""
    phase1, _ = get_pipelines()
    phase1.restore_knowledge(repo_id)

    record = phase1.db.get_repository(repo_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Repository not found")

    # Resolve repository base directory on disk
    base_candidates = [
        phase1._repo_paths.get(repo_id),
        Path("data/repos") / repo_id,
        Path("data/repos") / (record.get("name") or ""),
        Path(record.get("url") or ""),
    ]
    base: Path | None = None
    for cand in base_candidates:
        if cand:
            p = Path(cand).resolve()
            if p.is_dir():
                base = p
                break

    if base is None:
        raise HTTPException(status_code=404, detail="Repository files directory not found on disk")

    # Strict Path Traversal Guard:
    # Resolve against base and ensure target_file is strictly inside base
    try:
        clean_path = path.replace("\\", "/").lstrip("/")
        target_file = (base / clean_path).resolve()
        target_file.relative_to(base)
    except (ValueError, Exception):
        raise HTTPException(status_code=400, detail="Path traversal forbidden")

    if not target_file.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {path}")

    try:
        lines = target_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        raise HTTPException(500, f"Cannot read file: {exc}")

    effective_start = start if start is not None else (start_line if start_line is not None else 1)
    effective_end = end if end is not None else (end_line if end_line is not None else len(lines))

    ctx_start = max(1, effective_start - context)
    ctx_end = min(len(lines), effective_end + context)

    return {
        "path": path,
        "absolute_path": str(target_file),
        "start": effective_start,
        "end": effective_end,
        "start_line": effective_start,
        "end_line": effective_end,
        "context_start": ctx_start,
        "context_end": ctx_end,
        "total_lines": len(lines),
        "content": "\n".join(lines[effective_start - 1 : effective_end]),
        "lines": [
            {"n": i, "text": lines[i - 1]}
            for i in range(ctx_start, ctx_end + 1)
        ],
        "language": target_file.suffix.lstrip("."),
    }


class ExplainRequest(BaseModel):
    kind: str = Field("text", max_length=20)
    title: str = Field("", max_length=500)
    text: str = Field("", max_length=4000)
    rule: str = Field("", max_length=200)
    file_path: str = Field("", max_length=500)
    line: int | None = None
    context: str = Field("", max_length=300)
    level: str = Field("new", max_length=10)
    repo_id: str | None = Field(None, max_length=200)


@app.post("/api/v1/explain")
async def explain_item(req: ExplainRequest):
    """FIX-UI-LEARN: explain a finding, idea, case item or phrase at the reader's level
    (new / some / expert), with the basics they need first. Secret files are never sent to a model."""
    from app.core.learn.explain import explain, is_secret_path

    if not (req.title.strip() or req.text.strip()):
        raise HTTPException(status_code=400, detail="Nothing to explain")
    item = req.model_dump()
    code = ""
    if req.repo_id and req.file_path and req.line and not is_secret_path(req.file_path):
        try:
            d = await asyncio.to_thread(get_file_content, req.repo_id, req.file_path,
                                        max(1, req.line), req.line, None, None, 8)
            code = "\n".join(f"{ln['n']:>5}  {ln['text']}" for ln in d.get("lines", []))
        except HTTPException:
            code = ""
    _, phase2 = get_pipelines()
    return await asyncio.to_thread(
        explain, item, req.level,
        lambda prompt, system: phase2.llm.invoke(prompt, system_prompt=system, max_tokens=900), code)


# --------------------------------------------------------------------- ICE cognitive bridge
class ICEAdviseRequest(BaseModel):
    statement: str
    clarity_level: int = 2
    case_id: str = "case_default"


class ICEIngestFindingRequest(BaseModel):
    finding: dict
    case_id: str = "case_default"
    repo_id: str | None = None  # placeholder case_id + repo_id -> ICE case "RepoIntel: <repo_id>"


class ICEEventRequest(BaseModel):
    event_type: str
    repo_id: str = "default"
    file_path: str | None = None
    symbol: str | None = None
    finding_id: str | None = None
    severity: str | None = None
    details: dict = Field(default_factory=dict)
    case_id: str | None = None  # real ICE case id -> ICE persists HIGH/CRITICAL as evidence


class ICELearnHarnessImportRequest(BaseModel):
    data_dir: str | None = None
    max_sessions: int = 5


@app.get("/api/v1/ice/status")
async def ice_status():
    """Check connectivity to ICE and its cognitive capabilities."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.get_status()


@app.get("/api/v1/ice/goals")
async def ice_goals(case_id: str = "case_default", kind: str | None = None):
    """Retrieve active project goals, intent kinds, and clarity levels from ICE."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.get_active_goals(case_id=case_id, kind=kind)


@app.get("/api/v1/ice/intent")
async def ice_intent(case_id: str = "case_default"):
    """Retrieve the 8-slot project intent profile from ICE."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.get_intent_profile(case_id=case_id)


@app.get("/api/v1/ice/hypotheses")
async def ice_hypotheses(case_id: str = "case_default", status: str | None = None):
    """Retrieve active competing hypotheses from ICE."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.get_hypotheses(case_id=case_id, status=status)


@app.post("/api/v1/ice/advise")
@app.post("/api/v1/repointel/advise")
async def ice_advise(req: ICEAdviseRequest, user: dict = Depends(require_auth)):
    """Ask ICE for recommended next steps combining goal clarity and codebase maturity."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.advise_next_step(
        statement=req.statement,
        clarity_level=req.clarity_level,
        case_id=req.case_id,
    )


@app.post("/api/v1/ice/ingest-finding")
async def ice_ingest_finding_endpoint(req: ICEIngestFindingRequest, user: dict = Depends(require_auth)):
    """Push a RepoIntel security/bug/smell finding into ICE's investigation graph.

    status: ingested | queued_offline (durable outbox) | rejected (ICE 4xx).
    """
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.ingest_finding(finding=req.finding, case_id=req.case_id, repo_id=req.repo_id)


@app.post("/api/v1/ice/event")
async def ice_event_endpoint(req: ICEEventRequest, user: dict = Depends(require_auth)):
    """Forward code event (RepositoryFilesChanged, FindingDetected, etc.) to ICE event webhook."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    return await client.emit_repointel_event(
        req.event_type,
        repo_id=req.repo_id,
        file_path=req.file_path,
        symbol=req.symbol,
        finding_id=req.finding_id,
        severity=req.severity,
        details=req.details,
        case_id=req.case_id,
    )


@app.post("/api/v1/ice/import-learnharness")
async def ice_import_learnharness_endpoint(req: ICELearnHarnessImportRequest,
                                           user: dict = Depends(require_auth)):
    """Import external LearnHarness educational sessions and knowledge graph into ICE."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    # May fall back to a local subprocess: keep it off the event loop.
    return await asyncio.to_thread(
        client.sync_import_learnharness, data_dir=req.data_dir, max_sessions=req.max_sessions)


@app.get("/api/v1/ice/context")
async def ice_context(case_id: str = "case_default"):
    """Summary, hypotheses, contradictions, gaps and suggestions for an ICE case (one call)."""
    from app.core.bridge.ice_client import get_ice_client
    return await get_ice_client().get_investigation_context(case_id)


def _repo_name(phase1, repo_id: str) -> str:
    from app.db.sqlite_store import repo_display_name

    rec = phase1.db.get_repository(repo_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    return repo_display_name(rec.get("name") or rec.get("url") or "", repo_id)


def _ice_call(fn, *args):
    try:
        return fn(*args)
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/v1/ice/repo/{repo_id}/goals")
async def ice_repo_goals(repo_id: str):
    """Goals of this repository's ICE case ("RepoIntel: <repo>"), with the latest
    maturity for each. case_id is null when no case exists yet."""
    from app.core.bridge.ice_client import get_ice_client

    phase1, _ = get_pipelines()
    name = _repo_name(phase1, repo_id)
    client = get_ice_client()
    cid = await asyncio.to_thread(client.repo_case, name, False)
    if not cid:
        return {"repo": name, "case_id": None, "goals": []}
    goals = await asyncio.to_thread(_ice_call, client.list_goals_with_maturity, cid)
    return {"repo": name, "case_id": cid, "goals": goals}


class ICEGoalRequest(BaseModel):
    statement: str = Field(..., min_length=3, max_length=2000)
    kind: str = "goal"
    clarity_level: int = Field(2, ge=1, le=4)
    priority: int | None = Field(None, ge=1, le=5)
    success_criteria: str | None = Field(None, max_length=2000)
    tags: list[str] = Field(default_factory=list)
    target_date: str | None = None


@app.post("/api/v1/ice/repo/{repo_id}/goals")
async def ice_repo_create_goal(repo_id: str, req: ICEGoalRequest, user: dict = Depends(require_auth)):
    """Record a goal for this repository (creates its ICE case on first use)."""
    from app.core.bridge.ice_client import get_ice_client

    phase1, _ = get_pipelines()
    name = _repo_name(phase1, repo_id)
    client = get_ice_client()
    cid = await asyncio.to_thread(client.repo_case, name, True)
    if not cid:
        raise HTTPException(status_code=503, detail="ICE is unreachable or has no database")
    payload = {k: v for k, v in req.model_dump().items() if v not in (None, [], "")}
    return await asyncio.to_thread(_ice_call, client.create_goal, cid, payload)


class ICEGoalStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(satisfied|abandoned|active|exploring)$")
    note: str = Field("", max_length=500)


@app.post("/api/v1/ice/repo/{repo_id}/goals/{goal_id}/status")
async def ice_repo_goal_status(repo_id: str, goal_id: str, req: ICEGoalStatusRequest,
                               user: dict = Depends(require_auth)):
    """Mark a goal done or archive it (FIX-AUDIT-02: goals could be created and
    listed from RepoIntel but never removed). ICE keeps the history."""
    from app.core.bridge.ice_client import get_ice_client

    return await asyncio.to_thread(_ice_call, get_ice_client().set_goal_status, goal_id, req.status, req.note)


@app.post("/api/v1/ice/repo/{repo_id}/goals/{goal_id}/sync-maturity")
async def ice_repo_sync_maturity(repo_id: str, goal_id: str, user: dict = Depends(require_auth)):
    """Have ICE check this goal against this repository's code graph."""
    from app.core.bridge.ice_client import get_ice_client

    phase1, _ = get_pipelines()
    return await asyncio.to_thread(_ice_call, get_ice_client().sync_goal_maturity, goal_id, repo_id)


class ICEResearchRequest(BaseModel):
    query: str = Field(..., min_length=3, max_length=300)
    include_github: bool = True
    max_results: int = Field(3, ge=1, le=8)


@app.post("/api/v1/ice/repo/{repo_id}/research")
async def ice_repo_research(repo_id: str, req: ICEResearchRequest, user: dict = Depends(require_auth)):
    """Web + GitHub research through ICE, stored as evidence in this repo's case."""
    from app.core.bridge.ice_client import get_ice_client

    phase1, _ = get_pipelines()
    name = _repo_name(phase1, repo_id)
    client = get_ice_client()
    cid = await asyncio.to_thread(client.repo_case, name, True)
    if not cid:
        raise HTTPException(status_code=503, detail="ICE is unreachable or has no database")
    return await asyncio.to_thread(_ice_call, client.web_research, cid, req.query,
                                   req.include_github, req.max_results)


@app.get("/api/v1/ice/outbox")
async def ice_outbox_status():
    """Writes queued while ICE was unreachable."""
    from app.core.bridge.ice_client import get_ice_client
    return await asyncio.to_thread(get_ice_client().outbox_status)


@app.post("/api/v1/ice/outbox/flush")
async def ice_outbox_flush(limit: int = 500, user: dict = Depends(require_auth)):
    """Replay queued findings/events to ICE (stops at the first transport failure)."""
    from app.core.bridge.ice_client import get_ice_client
    client = get_ice_client()
    client.reset_breaker()  # an operator asked explicitly: try now
    return await asyncio.to_thread(client.flush_outbox, max(1, min(limit, 5000)))


@app.get("/api/v1/architecture/{repo_id}")
def architecture(repo_id: str):
    """MCP tool get_architecture (§10.3.1) exposed over REST."""
    phase1, _ = get_pipelines()
    phase1.restore_knowledge(repo_id)
    return phase1.graph_store.get_architecture_summary(repo_id)


@app.get("/api/v1/map/{repo_id}")
def module_map(repo_id: str, path: str = ""):
    """FIX-UI-MAP: one level of the repository map (folders, files or a file's symbols) with the
    calls and imports between them aggregated to that level, plus dependency cycles."""
    # No restore_knowledge(): the map reads only the persistent SQLite graph, and restoring the
    # search indexes took ~50 s on a cold server for a repository that was already on disk.
    phase1, _ = get_pipelines()
    store = phase1.graph_store
    if not hasattr(store, "get_module_map"):
        raise HTTPException(501, "The map needs GRAPH_STORE=sqlite (the default).")
    if len(path) > 500 or ".." in path.split("/"):
        raise HTTPException(400, "Invalid path")
    return store.get_module_map(repo_id, path)


# FIX-UI-PROXY: the dashboard reads ICE (and makes a few explicit writes) through RepoIntel, so the
# browser talks to one origin and the breaker still applies. IceClient allow-lists every path.
@app.get("/api/v1/ice/x/{ice_path:path}")
async def ice_proxy_get(ice_path: str, request: Request):
    from app.core.bridge.ice_client import get_ice_client
    return await _ice_proxy(get_ice_client(), "GET", ice_path, dict(request.query_params), None)


@app.post("/api/v1/ice/x/{ice_path:path}")
async def ice_proxy_post(ice_path: str, request: Request, user: dict = Depends(require_auth)):
    from app.core.bridge.ice_client import get_ice_client
    try:
        body = await request.json() if (await request.body()) else None
    except ValueError:
        raise HTTPException(400, "Body must be JSON")
    return await _ice_proxy(get_ice_client(), "POST", ice_path, dict(request.query_params), body)


async def _ice_proxy(client, method: str, ice_path: str, params: dict, body):
    path = "/" + ice_path.strip("/")
    if not client.proxy_allowed(method, path):
        raise HTTPException(403, f"{method} {path} is not exposed to the dashboard")
    status, data = await client.aproxy(method, path, params=params, json_body=body)
    if status is None:
        return JSONResponse(status_code=503, content={
            "detail": "ICE is not reachable right now; nothing was sent." if method == "POST"
            else "ICE is not reachable right now.",
            "source": "offline_fallback", "breaker_open": client.breaker_open})
    return JSONResponse(status_code=status, content=data)


@app.get("/api/v1/controls/repointel")
async def get_repointel_controls():
    """Return live RepoIntel runtime toggles (for the Controls & Guide workbench)."""
    from app.core.bridge.event_ledger import ledger_enabled
    return {
        "REPOINTEL_EVENT_LEDGER": ledger_enabled(),
    }


@app.post("/api/v1/controls/repointel")
async def set_repointel_controls(request: Request, user: dict = Depends(require_auth)):
    """Toggle RepoIntel runtime flags live in this process."""
    try:
        body = await request.json() if (await request.body()) else {}
    except ValueError:
        raise HTTPException(400, "Body must be JSON")
    if isinstance(body, dict) and "REPOINTEL_EVENT_LEDGER" in body:
        os.environ["REPOINTEL_EVENT_LEDGER"] = "1" if body["REPOINTEL_EVENT_LEDGER"] else "0"
    from app.core.bridge.event_ledger import ledger_enabled
    return {
        "REPOINTEL_EVENT_LEDGER": ledger_enabled(),
    }


@app.get("/api/v1/impact/{repo_id}")
def impact(repo_id: str, symbol: str):
    """Impact analysis for a symbol (§7.3 impact query)."""
    phase1, _ = get_pipelines()
    phase1.restore_knowledge(repo_id)
    results = phase1.graph_store.get_impact_analysis(repo_id, symbol)
    return {"symbol": symbol, "impacted": results, "total": len(results)}


@app.get("/api/v1/health")
async def health():
    """§24.5 — dependency-validating health check."""
    components: dict[str, str] = {}
    overall = "healthy"
    phase1, phase2 = get_pipelines()

    try:
        phase1.db.conn.execute("SELECT 1")
        components["database"] = "ok"
    except Exception as exc:
        components["database"] = f"error: {exc}"
        overall = "degraded"

    repos = phase1.db.list_repositories()
    components["knowledge_base"] = "ok" if repos else "empty (no repositories ingested)"

    components["vector_index"] = phase1.vector_indexer.stats()["backend"]
    components["graph_store"] = type(phase1.graph_store).__name__
    components["llm_provider"] = phase2.llm.provider_name
    components["nli_model"] = phase2.nli.model_name
    try:
        if phase2.nli._model is not None:
            components["nli_status"] = "ok" if phase2.nli._model else "degraded"
        else:
            import importlib.util
            has_torch = importlib.util.find_spec("torch") is not None
            has_trans = importlib.util.find_spec("transformers") is not None
            if has_torch and has_trans:
                components["nli_status"] = "ready"
            else:
                phase2.nli._model = False
                components["nli_status"] = "degraded (lite mode)"
                overall = "degraded"
    except Exception as exc:
        components["nli_status"] = f"degraded: {exc}"
        overall = "degraded"
    if phase2.nli._model is False:
        overall = "degraded"

    # Return 200 so monitoring / health probes succeed while reporting component health
    status_code = 200

    return JSONResponse(
        status_code=status_code,
        content={
            "status": overall,
            "version": app.version,
            "components": components,
            "repositories": len(repos),
            "timestamp": utc_now_iso(),
        },
    )


if PROMETHEUS:

    @app.get("/metrics")
    async def metrics():
        return generate_latest(), {"content-type": CONTENT_TYPE_LATEST}


# ----------------------------------------------------------------------- dashboard UI
@app.get("/")
async def dashboard():
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        # Revalidate on every load so UI updates are never hidden by the cache.
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return {"name": "RepoIntel AI API", "docs": "/docs", "health": "/api/v1/health"}


if (FRONTEND_DIR / "index.html").exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
