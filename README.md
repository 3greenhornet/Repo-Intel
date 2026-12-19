# RepoIntel

**Ask questions about a codebase and get answers that cite the exact files and lines.**

RepoIntel indexes a repository (code, call graph, git history, static-analysis findings) and answers
questions with evidence: every claim in an answer links back to a file, a line range and, where it
applies, a commit or a finding. It also gives coding agents (Claude Code, Cursor, …) cheap, precise
code-lookup tools over MCP, and runs alongside its sibling project
[ICE](https://github.com/3greenhornet/ICE-Investigation-Continuity-Engine), which keeps long-running
investigations and project goals.

![Python](https://img.shields.io/badge/python-3.12%E2%80%933.14-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-REST-009688)
![Tests](https://img.shields.io/badge/tests-188%20passing-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)

---

## What it does

### Understand a codebase
| Feature | Where | |
|---|---|---|
| **Hybrid search** | `core/retrieval/` | Keyword search (BM25, code-aware tokenizer) + meaning search (embeddings) + call-graph search, merged with Reciprocal Rank Fusion and reordered by a cross-encoder reranker. An exact-symbol fast path answers "where is `foo` defined" instantly. |
| **Code graph** | `core/parsing/`, `core/storage/` | tree-sitter parsing (Python, JavaScript, TypeScript) into a SQLite graph of files, classes, functions, `CONTAINS` and `calls` edges. |
| **Impact analysis** | `GET /impact/{repo}` | "What breaks if I change this?": walks callers backwards through the graph. |
| **Architecture view** | `GET /architecture/{repo}` | Module structure and dependencies. |
| **Architecture rules** | `analysis/intent_checker.py` | Declare rules in `.repointel/architecture.yml` ("UI must not import the DB layer") and check them against the real call graph. Opt-in: `ENABLE_INTENT_LAYER=1`. |
| **Git history and GitHub** | `ingestion/git_parser.py`, `github_client.py`, `issue_fetcher.py`, `analysis/history_intelligence.py` | Commits, authors, change hotspots, issues and pull requests become part of the knowledge base. A GitHub webhook triggers updates. |
| **Incremental indexing** | `ingestion/incremental.py` | AST fingerprints: comment or formatting changes don't trigger re-indexing; only files whose syntax structure changed are re-parsed, re-analysed and re-embedded, while calls are re-resolved across the whole repo. Include/exclude patterns are stored per repo and reapplied on every update. See [How indexing works](#how-indexing-works). |

### Answer questions with evidence
| Feature | Where | |
|---|---|---|
| **Grounded answers (RAG)** | `core/reasoning/`, `core/evidence/` | The LLM answers only from retrieved evidence, with citations (file, lines, commit, finding). An NLI model flags evidence that contradicts the answer. Abstains when evidence is insufficient. |
| **Agentic exploration** | `core/agent/explorer.py` | When the first retrieval isn't enough, it detects the gap, reformulates the query and searches again, within budgets. |
| **Investigator agent** | `agent/investigator.py`, `planner.py` | A tool-using agent (`POST /query/investigate`) that can break a complex question into steps. Planner opt-in: `ENABLE_GOAL_DECOMPOSITION=1`. |
| **Streaming** | `POST /query/stream` | Answers stream token by token (Server-Sent Events). |
| **Memory of past questions** | `GET /repos/{id}/queries` | Every query is stored; later questions can use earlier investigations as background. |
| **LLM fallback chain** | `reasoning/llm_client.py` | LiteLLM across several free-tier providers in turn, with a local Ollama model last, so a single provider's outage or quota doesn't stop answers. |

### Find problems
| Feature | Where | |
|---|---|---|
| **Static analysis** | `core/analysis/` | Built-in analyzer (SQL injection, `eval`, hard-coded secrets, weak hashes, bare `except`, …) plus ruff (incl. Bandit-derived rules), vulture (dead code), radon (complexity), gitleaks (secrets, values redacted), pip-audit (vulnerable dependencies) and Semgrep. SonarQube and CodeQL runners are included for when those servers exist. Findings are de-duplicated across analyzers. |
| **Lifecycle auditor** | `analysis/audit_analyzer.py` | Finds design gaps that linters can't: entities that can be created but never removed, APIs with no authentication at all. |
| **Gap analysis** | `analysis/gap_analyzer.py` | Untested modules, missing docstrings, stubs, unguarded I/O. Opt-in: `ENABLE_GAP_ANALYSIS=1`. |
| **Risk prediction** | `analysis/quality_predictor.py`, `model_trainer.py` | scikit-learn models score which files are likely to be defect-prone, with a SHAP explanation of the factors (`/predictions/explain`). Train once with `scripts/train_quality_models.py`. |
| **Health score** | `GET /repos/{id}/health-score` | A 0–100 score and A–F grade from findings by severity. |
| **Recommendations and triage** | `/findings/{repo}/recommendations`, `PUT /repos/{id}/triage` | Prioritised fixes; mark findings open, dismissed or accepted risk. |
| **Self-audit** | `core/selfaudit.py` | Scheduled re-index of local repos (`SELF_AUDIT_INTERVAL_HOURS`) that reports new and resolved findings and writes a report. |

### Fix problems (beta)
| Feature | Where | |
|---|---|---|
| **Improvement Lab** | `core/lab/` | Proposes a patch for a finding (built-in engines or aider), checks it against guards, and applies or reverts it **only on an explicit user action**. Revert refuses if files changed after apply. The Lab cannot edit its own guards, rules or benchmarks. |

### Use it
| Surface | |
|---|---|
| **Dashboard** at `/` | Overview, Ask, Findings, Recommendations, Risk, Architecture, Health, Repositories, Lab and ICE pages. No build step, no CDN. |
| **REST API** | 56 routes; interactive docs at `/docs`. |
| **MCP server** | 22 tools for Claude Code, Cursor and similar. `search_code`, `file_outline`, `read_lines` and `grep_code` make **no LLM call** and return compact results; others cover findings, impact, architecture, health and ICE. |
| **CLI scripts** | `scripts/`: build, ask, evaluate, train, run the agent, verify setup. |
| **Evaluation framework** | `core/evaluation/`: four baselines (vector-only, graph-only, hybrid, full pipeline) with Recall@K, MRR, nDCG, groundedness and citation correctness (`scripts/run_eval.py`). |
| **Operations** | JWT auth on write routes (`REQUIRE_AUTH`), per-IP rate limiting, log redaction, Prometheus `/metrics`, background ingestion jobs (`/jobs`). |

## How a question is answered

```
question
   │
   ├─► exact symbol? ──yes──► direct answer from the graph
   │
   ▼
BM25 (keywords)   dense (embeddings)   graph (callers / callees)
        └──────────────┬───────────────────────┘
                       ▼
        Reciprocal Rank Fusion  (score = Σ 1 / (60 + rank))
                       ▼
        cross-encoder reranker (top candidates only)
                       ▼
        evidence selection + NLI contradiction check
                       ▼
        LLM answer with citations  (file : lines · commit · finding)
```

The code for each box lives in `backend/app/core/retrieval/` (`lexical.py`, `dense.py`,
`graph_retriever.py`, `fusion.py`, `reranker.py`, `retrieval_service.py`), `core/evidence/` and
`core/reasoning/`.

### Why three retrievers

Each kind of search fails differently on code:
- **Keyword (BM25)** finds exact names such as `ICE_BREAKER_COOLDOWN`, but misses synonyms ("stop
  calling a dead server" doesn't match `circuit_breaker`). The tokenizer (`lexical.tokenize_code`)
  splits camelCase, snake_case and kebab-case, so `flushOutbox` and `flush_outbox` both match
  "flush outbox".
- **Dense (embeddings)** finds meaning, but is weak on rare exact identifiers. Chunks are embedded
  with `all-MiniLM-L6-v2` (384 numbers per chunk) in `.env.example` and searched exactly by cosine
  (`NumpyFlatIndex`; FAISS is optional for large repos).
- **Graph** finds structure neither text method sees: `extract_symbol` pulls a likely symbol out of
  the question (backticks, then CamelCase, then snake_case), and the graph store walks its callers,
  callees and contents.

### Step by step (`retrieval_service.py::RetrievalComponent.execute_step_4`)

1. `fusion.hybrid_retrieve` runs the three retrievers **in parallel threads**
   (`ThreadPoolExecutor(max_workers=3)`), 50 results each, so latency is roughly the slowest one.
2. Each retriever is wrapped in `_safe()`: if one throws, it contributes nothing and the others still
   fuse.
3. **Reciprocal Rank Fusion** (`RRF_K = 60`): for every list and rank r (from 1),
   `score[chunk] += 1 / (60 + r)`. RRF uses ranks only, so BM25 scores (unbounded) and cosine scores
   (−1..1) never need normalising, and a result that several retrievers agree on beats one that is
   first in only one list. The top `top_k × 2` are kept for the reranker.
   *Example:* A is 1st in BM25 and 3rd in dense: 1/61 + 1/63 = 0.0323. B is 2nd in BM25, 1st in
   dense and 1st in graph: 1/62 + 1/61 + 1/61 = 0.0489. B wins.
4. **Exact-symbol fast path:** if the question names a symbol and fusion already ranks exactly that
   symbol first with a clear lead (≥ 1.15× the second score), the reranker is skipped.
5. **Rerank** (`reranker.py`) only the head: at most `RERANK_MAX_CANDIDATES` (16) passages, each cut
   to `RERANK_MAX_CHARS` (1200). Fallback ladder: FlashRank (`ms-marco-MiniLM-L-12-v2` by default) →
   AnswerAI → the PyTorch cross-encoder `ms-marco-MiniLM-L-6-v2` → **keep the fused order** if no
   model loads. A failed FlashRank load is not retried for 600 s. The caps exist because reranking
   20 passages of 2048 characters took about 15 s on this laptop (FIX-UI-11).
6. Evidence is selected within a token budget, checked by an NLI model for passages that contradict
   the answer, and passed to the LLM with instructions to cite file and lines and to abstain when
   evidence is insufficient (`query_pipeline.is_abstention`).

## How indexing works

`Phase1Pipeline` in `core/knowledge/knowledge_service.py` (`build_knowledge`, `incremental_update`)
turns a path or GitHub URL into a knowledge base.

**Full build:**
1. **Walk files** (`ingestion/file_walker.py`), applying include/exclude patterns and recording each
   file's SHA-256 and size. The repository is marked `indexing` before any other write, and `ready`
   or `failed` at the end; questions are refused until it is `ready`.
2. **Parse** with tree-sitter (`parsing/tree_sitter_parser.py`) and **extract symbols**
   (`symbol_extractor.py`): files, classes, functions and methods with line ranges. tree-sitter gives
   one API for many languages and still produces a tree for code with syntax errors.
3. **Build the graph** (`graph_builder.py` → `storage/sqlite_graph_store.py`): table
   `nodes(id, qualified_name, entity_type, file_path, source_code, structural_hash)` and table
   `edges(source_id, target_id, edge_type)`, with `CONTAINS` (file → symbol) and `CALLS` edges,
   indexed in both directions. Symbol ids are repo-qualified (`<repo_prefix>::…`), so two
   repositories with a function of the same name don't collide.
4. **Chunk** code for search (`knowledge/vector_indexer.py`): one chunk per symbol where possible,
   falling back to sections or fixed-size pieces (500 tokens). Cutting a function in half would make
   both halves worse for search.
5. **Embed** chunks and build the BM25 index (persisted per repository).
6. **Analyse:** the built-in analyzer and the external tools; findings are normalised and
   de-duplicated across analyzers.
7. Optionally: git history and GitHub issues, quality prediction, gap analysis.

**Incremental update** (`incremental_update` → `_apply_delta`):
1. Find added, modified and deleted files (from git, or by comparing stored hash and size).
2. Skip modified files whose **AST fingerprint** (`ingestion/incremental.py`) is unchanged, i.e. only
   comments or formatting changed.
3. Re-parse, re-analyse and re-embed only the touched files, and **merge** their chunks with the
   surviving ones (the index is never wiped; FIX-012).
4. Patch the graph (`remove_file_graph`, then `insert_partial_graph`), and **re-resolve CALLS/IMPORTS
   edges across the whole repository**. Before this fix (FIX-GRAPH-01), calls *into* a changed file
   from unchanged files were lost: the live graphs had lost about 45% of their CALLS edges, and impact
   analysis on one function found 1 caller module out of 16.

**Impact analysis** (`SQLiteGraphStore.trace_impact_radius`) is one recursive SQL query
(`WITH RECURSIVE`): the callers of X, then their callers, up to a maximum depth, tracking the path to
avoid cycles. Every graph query is scoped to one repository through
`SQLiteGraphStore._repo_symbol_ids(repo_id)`; nothing counts over the whole `nodes` table.

**Where the data lives** (`data/`, or `REPOINTEL_DATA_DIR`): `repointel.db` (SQLite: `repositories`,
`nodes`, `edges`, `findings`, query history, …), the vector index and BM25 files per repository,
`ice_outbox.jsonl`, Lab state under `lab/`, and self-audit reports under `reports/`. ICE opens
`repointel.db` read-only, so the table and column names are a contract with ICE.

## Measured results

All numbers below were measured on a laptop CPU, with no GPU.

| What | Result | Source |
|---|---|---|
| **Real coding agent** (headless Claude Code, Sonnet, default settings) with RepoIntel's MCP tools vs Read/Grep/Glob only: 6 questions that describe behaviour without naming the code, 2 runs each | Correct 12/12 vs 12/12. **30% fewer mean input tokens per run (118k vs 170k)** in the arm whose prompt asks the agent to use RepoIntel's tools first; per matched pair −23% mean, −29% median, fewer tokens in 7 of 12 pairs. 24% fewer output tokens, 3.5 vs 5.0 turns, same time (76 s vs 75 s). Biggest wins on meaning questions (−50% to −74%, e.g. "what stops a duplicate article counting five times"); roughly break-even where the identifier is easy to grep | `benchmarks/agent_ab/results/summary_v192.md` |
| MCP tools vs grep-and-read, **simulated** (6 code-location questions; scripted baseline greps and reads the 3 top files in full; tokens estimated as characters ÷ 4) | 17k vs 218k estimated context tokens; right file in context 5/6 vs 3/6. A naive baseline: this is an upper bound, not a real-agent measurement | `backend/scripts/measure_mcp_savings.py` |
| Reranker benchmark (FlashRank, CPU) | MRR 1.0, nDCG@4 1.0, ~104 ms warm | CHANGELOG |
| Cross-service load test with ICE (2000 mixed requests, concurrency 40) | 0 errors, p50 258 ms, p95 896 ms, ~111 req/s | `scripts/integration_smoke.py` (workspace) |
| ICE unreachable | 1000 of 1000 writes queued to the durable outbox, nothing lost; bridge calls ~5 ms once the circuit breaker is open | same |
| Test suite | 188 unit + integration tests passing | `backend/tests/` |

**Honest limits.**
- The evaluation question sets are small (single digits per benchmark), so treat the quality numbers
  as evidence the pipeline works, not as a leaderboard result.
- One uvicorn worker on Windows handles about 40–50 req/s; the rate limiter and the ICE outbox are
  per process.
- The AST fingerprint hashes the syntax tree's node *types* and structure, not identifier names or
  literal values. An edit such as `timeout = 30` → `timeout = 60` may therefore look "unchanged" and
  be skipped by an incremental update (not yet confirmed by a test). A full rebuild always picks it
  up. The fix is to include leaf token text in the hash.
- The call graph comes from name resolution, not type inference: dynamic calls (`getattr`,
  callbacks, dependency injection) are missed, as in any static call graph.
- Graph hits enter RRF under their own ids (`graph::…`), so they add structural candidates rather
  than boosting the matching BM25/dense chunk.
- "TinyBERT is ~60× faster" (below) is documented in code comments, not a benchmark in this repo.

## Quick start

Requires Python 3.12–3.14.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -r backend/requirements.txt
cp .env.example .env                  # add at least one LLM key (Groq, Gemini, OpenRouter or Mistral)

# build a small demo repository and index it (~15 s)
python scripts/create_demo_repo.py data/repos/demo-web-shop
python scripts/build_knowledge.py data/repos/demo-web-shop --no-github

# ask a question from the command line
python scripts/ask.py data/repos/demo-web-shop "Why is login slow?"

# or start the API + dashboard
cd backend && python -m uvicorn app.main:app --port 8000     # open http://127.0.0.1:8000
```

With `make`: `make demo`, `make ask REPO=... Q="..."`, `make api`, `make test`, `make mcp`.

Index any other repository from the dashboard's Repositories page, or:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/ingest \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "https://github.com/owner/repo", "background": true}'
```

### Use it from Claude Code or Cursor (MCP)

Copy `mcp.example.json` into your client's MCP config and fix the paths. The server speaks MCP over
stdio (`python -m app.core.mcp.server` from `backend/`) and logs to stderr only (`LOG_STREAM=stderr`
is set at the top of the server), because stdout carries the protocol.

The 22 tools (`backend/app/core/mcp/server.py`):

| Group | Tools | LLM call? |
|---|---|---|
| **Core lookup** (loaded up front) | `search_code` (the full hybrid retrieval above, `top_k` ≤ 15), `grep_code` (regex/literal, grouped by file), `read_lines` (≤ 400 lines per call), `file_outline` (signatures without bodies), `find_symbol_references` (callers grouped by file), `get_impact` (direct and indirect callers, depth ≤ 3) | no |
| **Answers** | `query_repository` (full RAG answer with citations) | yes |
| **Quality and structure** | `find_findings`, `explain_finding`, `run_sast_scan`, `list_gaps`, `get_health_score`, `get_architecture` | no |
| **ICE** (through `IceClient`) | `ice_get_goals`, `ice_get_intent_profile`, `ice_get_hypotheses`, `ice_ingest_finding`, `ice_advise_next_step`, `invoke_ice_tool`, `get_investigation_context`, `ice_guide_import_learnharness`, `ice_guide_walkthrough` | only if the ICE route uses one |

Why the core tools are built this way (CHANGELOG 1.9.1–1.9.2):
- **Compact results.** `find_symbol_references` used to return raw storage rows: 42,433 characters for
  one function. It now returns callers grouped by file: 1,602 characters for the same 19 files.
- **No index load for file tools.** `grep_code`, `read_lines` and `file_outline` skip loading the
  vector index; the first `grep_code` of a session went from 312 s to 0.6 s.
- **Fast start-up.** Heavy pipelines are imported lazily, so `initialize` answers in about 0.6 s
  instead of 6–25 s (clients were timing out).
- **Loaded up front.** The six core tools carry `_meta: {"anthropic/alwaysLoad": true}`, so Claude
  Code doesn't spend an extra tool-search turn before using them.
- **Path safety.** Every path is resolved and must stay inside the repository root, so
  `../../.env`-style requests are refused.

### Run the tests

```bash
cd backend
python -m pytest tests/unit tests/integration -q
```

## Configuration

Everything is set through environment variables; `.env.example` lists all of them with comments.
The ones you are most likely to touch:

| Variable | In `.env.example` | What it does |
|---|---|---|
| `LLM_PROVIDER`, `LLM_MODEL` | `litellm` | LiteLLM with a provider fallback chain; a local Ollama model is tried last if it answers |
| `LLM_TEMPERATURE`, `LLM_MAX_TOKENS` | `0`, `1200` | Answer generation settings |
| `EMBEDDING_MODEL_CODE`, `EMBEDDING_MODEL_DOC`, `EMBEDDING_DIMENSION` | `all-MiniLM-L6-v2`, 384 | Embedding models for code and docs. Changing the model means rebuilding the index |
| `RERANKER_BACKEND`, `FLASHRANK_MODEL` | `auto`, `ms-marco-MiniLM-L-12-v2` | FlashRank on CPU; `ms-marco-TinyBERT-L-2-v2` is documented as ~60× faster, slightly less precise |
| `RERANK_MAX_CANDIDATES`, `RERANK_MAX_CHARS` | 16, 1200 | How much the reranker reads per query |
| `REPOINTEL_WARMUP` | `1` | Load models at start-up instead of on the first query |
| `GRAPH_STORE`, `VECTOR_STORE` | `sqlite`, `numpy` | Embedded stores; FAISS optional for large repos |
| `REPOINTEL_DATA_DIR` | `data/` | Where the knowledge base, indexes, outbox and reports live |
| `ICE_URL` | `http://localhost:8001` | Where ICE runs (prefer `127.0.0.1` on Windows). RepoIntel keeps working when ICE is down |
| `ICE_BREAKER_COOLDOWN`, `ICE_CONNECT_TIMEOUT`, `ICE_TIMEOUT` | 5 s, 1 s, 8 s | Circuit breaker and timeouts for calls to ICE |
| `ICE_OUTBOX_MAX` | 10000 | Maximum queued offline writes; the oldest are dropped with a warning |
| `ICE_DEFAULT_CASE_ID`, `ICE_DEFAULT_CASE_TITLE` | empty, `RepoIntel workspace` | Which ICE case placeholder ids map to |
| `AUTO_INGEST_TO_ICE`, `ICE_AUTO_INGEST_MAX` | `0`, 10 | Push critical/blocker findings into the repo's ICE case after indexing |
| `REQUIRE_AUTH` | `0` | JWT auth on write and query routes |
| `RATE_LIMIT_CAPACITY`, `RATE_LIMIT_REFILL`, `RATE_LIMIT_EXEMPT_IPS` | 100, 2/s, empty | Per-IP token-bucket limiter, and trusted callers that skip it |
| `LOG_STREAM`, `LOG_FORMAT` | `stdout`, `json` | Logging; the MCP server forces stderr |
| `SELF_AUDIT_INTERVAL_HOURS` | `24` | Scheduled self-audit |
| `ENABLE_GAP_ANALYSIS`, `ENABLE_INTENT_LAYER`, `ENABLE_GOAL_DECOMPOSITION` | `0` | Opt-in analyses and the investigator's planner |

## Working with ICE

RepoIntel talks to ICE through one client, `backend/app/core/bridge/ice_client.py`, built so that
**RepoIntel never fails because ICE is unavailable**:

- **Circuit breaker:** a transport error (connection refused, timeout) opens the breaker for
  `ICE_BREAKER_COOLDOWN` (5 s). While open, calls return a labelled fallback in about 5 ms instead of
  waiting on a dead server. After the cooldown, a non-blocking lock lets **exactly one probe**
  through (connect timeout `ICE_CONNECT_TIMEOUT`, 1 s) while concurrent callers keep short-circuiting,
  so a recovering ICE isn't hit by a thundering herd. It trips on the first transport error, which
  suits a local sibling service; an HTTP error response means ICE is up and never trips it.
- **Durable outbox** (`<REPOINTEL_DATA_DIR>/ice_outbox.jsonl`, one JSON object per line): writes that
  fail with a transport error, 5xx or 429 are appended and reported as `status: queued_offline`. A
  4xx means the request itself is wrong: it is returned as `status: rejected` and never queued.
  - Bounded by `ICE_OUTBOX_MAX` (10,000); the oldest items are dropped with a logged warning.
  - Appends are single-line writes under a lock; a damaged line is skipped with a warning when the
    file is read. Rewrites (after trimming or flushing) are atomic: temp file, then `os.replace`.
  - `flush_outbox()` (`POST /api/v1/ice/outbox/flush`, or automatically after auto-ingest) takes a
    snapshot of up to 500 items, releases the lock, replays them in order, and **stops at the first
    transport failure**. A 4xx on replay drops the item. It then re-reads the file and removes only
    finished items, so writes appended during the flush are kept.
  - The outbox is per process: with several uvicorn workers, replay a given file from one process.
- **Case resolution:** ICE ids look like `case_<12 hex>`. The placeholders `case_default`, `default`,
  `""` and `None` map to `ICE_DEFAULT_CASE_ID`, then to a case titled `ICE_DEFAULT_CASE_TITLE`, which is
  created on the first *write*, never on a read. With a `repo_id`, the target is the case
  "RepoIntel: <repo_id>". Hits are cached; read misses are cached for 30 s (`ICE_CASE_MISS_TTL`).
- **No invented state:** fallbacks never return fake ids, `created: true` or made-up confidence; they
  are tagged `"source": "offline_fallback"`. `IceClient` never raises into a pipeline.
- **Contract test:** `tests/unit/test_ice_bridge_contract.py` loads ICE's FastAPI app in a subprocess
  and fails if RepoIntel calls a `(method, path)` that isn't in ICE's OpenAPI spec. Run it after
  changing routes on either side.

All HTTP to ICE goes through this one client (`get_ice_client()`); `mcp/ice_bridge.py` and
`bridge/ice_adapter.py` are thin layers on top. RepoIntel's own routes for ICE are
`GET /api/v1/ice/{status,goals,intent,hypotheses,context,outbox}` and
`POST /api/v1/ice/{advise,ingest-finding,event,import-learnharness,outbox/flush}`.

ICE reads RepoIntel's SQLite knowledge base read-only, so it can use code facts even when RepoIntel's
server is stopped.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| A question returns "repository not ready" | Indexing is still running or failed. Check `/jobs` or the Repositories page, then re-run the build |
| Answers are vague or abstain | No LLM key reached the process, or retrieval found little. Check `.env` (the process environment wins over it) and try `search_code` to see what retrieval returns |
| The first query takes many seconds | Models load lazily. Keep `REPOINTEL_WARMUP=1`, or on a slow CPU set `FLASHRANK_MODEL=ms-marco-TinyBERT-L-2-v2` |
| Load tests get HTTP 429 | The per-IP rate limiter is working. Add trusted callers to `RATE_LIMIT_EXEMPT_IPS` |
| ICE calls take 6–8 s on Windows | `localhost` tries IPv6 first. Use `ICE_URL=http://127.0.0.1:8001` |
| ICE writes show `queued_offline` | ICE was unreachable. Start it, then `POST /api/v1/ice/outbox/flush` |
| MCP client says the server failed to connect | Something printed to stdout, or the paths in the MCP config are wrong. Logs must go to stderr |
| An edit isn't reflected after an incremental update | See the fingerprint limit under Measured results; run a full rebuild with `scripts/build_knowledge.py` |

## Verified vs. Experimental Status (2026-12-08)

| Category | Scope | Latest Measured Result | Source / Command |
|---|---|---|---|
| **Backend unit suite** | Core indexing, graph, analyzers, reasoning, F2F ledger & goal ranking | **`232 passed`** (`test_f2f_event_ledger_and_ranking.py` + `test_ice_bridge_contract.py`: **`33 passed`**) | `pytest tests/unit -q` |
| **OpenAPI bridge & stdio MCP** | RepoIntel <-> ICE contract + MCP tool discovery | **`30 passed`**, `RepoIntel=22 tools, ICE(compact)=9 tools` | `scripts/fast_check.ps1` |
| **Live cross-service smoke** | `:8000` + `:8001` (600 concurrent reqs + 4 writes) | **`26/26` checks passed**, `0/600` errors, overall p95 **`1130.4 ms`** (`41.7 rps`), `FindingDetected` + ICE evidence writes OK | `scripts/integration_smoke.py` |
| **Coding-agent MCP A/B** | RepoIntel MCP vs plain agent | **`-30%` tokens**, `12/12` correct | `benchmarks/agent_ab/results/summary_v192.md` |

**Opt-in / Experimental & Not Yet Proven:**
- **`REPOINTEL_EVENT_LEDGER`** (pipeline emission to SQLite event ledger) defaults to `"0"` in production runs while keeping `GET /api/v1/events`, `GET /api/v1/events/head`, and `GET /api/v1/findings/{repo_id}/ranked` active and contract-tested.
- Live multi-week usefulness of goal-ranked finding prioritization in day-to-day coding workflows is not yet benchmarked beyond unit, contract, and live smoke verification.

## Project layout

```
backend/
  app/
    main.py              FastAPI app, REST routes, dashboard
    config.py            settings (env vars)
    core/
      ingestion/         clone, walk files, git history, incremental (Merkle) updates
      parsing/           tree-sitter parser, symbol and reference extraction
      analysis/          built-in analyzer, external tools, SAST, health score
      knowledge/         code graph (SQLite), vector index, knowledge service
      retrieval/         BM25, dense, graph, RRF fusion, reranker
      agent/             agentic exploration (sufficiency, gaps, query reformulation)
      evidence/          evidence selection, NLI, provenance
      reasoning/         LLM providers, prompts, answer generation
      bridge/            ICE client (breaker, outbox, case resolution)
      mcp/               MCP server and tools
      lab/               Improvement Lab (proposals, guards, apply/revert)
      selfaudit.py       scheduled self-audit
    static/              dashboard (index.html, app.css, app.js)
  tests/                 unit and integration tests
scripts/                 demo repo, build, ask, evaluation, setup checks
config/semgrep/          Semgrep rules
infra/                   docker-compose and deployment examples
```

**Learn how it works from zero:** a step-by-step course (BM25 by hand, embeddings, RRF, parsing,
Merkle-tree indexing, circuit breakers) lives in ICE's repository:
[docs/learn](https://github.com/3greenhornet/ICE-Investigation-Continuity-Engine/tree/main/docs/learn).

More detail: [ARCHITECTURE_2026.md](ARCHITECTURE_2026.md) (design),
[SETUP.md](SETUP.md) (installation), [CHANGELOG.md](CHANGELOG.md) (every change and fix),
[SECURITY.md](SECURITY.md).

## Security notes

- Ingested repositories are never executed. Running a repo's tests requires `AGENT_RUN_TESTS=1` and
  happens in a scrubbed sandbox copy.
- Repository text is treated as untrusted input to the LLM (prompt-injection sanitizer).
- Secrets found by gitleaks are reported by location, never echoed back in answers.
- The Improvement Lab cannot edit its own guard, rule or benchmark files.

## License

MIT, see [LICENSE](LICENSE).
