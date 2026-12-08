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
| **Incremental indexing** | `ingestion/incremental.py` | AST Merkle fingerprints: comment or formatting changes don't trigger re-indexing; only functions whose structure changed are re-embedded. Include/exclude patterns are stored per repo and reapplied on every update. |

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

## Measured results

All numbers below were measured on a laptop CPU, with no GPU.

| What | Result | Source |
|---|---|---|
| **Real coding agent** (headless Claude Code, Sonnet, default settings) with RepoIntel's MCP tools vs Read/Grep/Glob only: 6 questions that describe behaviour without naming the code, 2 runs each | Correct 12/12 vs 12/12. **30% fewer input tokens per question (118k vs 170k), 24% fewer output tokens, 3.5 vs 5.0 turns, same time (76 s vs 75 s).** Biggest wins on meaning questions: −50% to −74% ("what stops a duplicate article counting five times") | `benchmarks/agent_ab/results/summary_v192.md` |
| MCP tools vs grep-and-read, **simulated** (6 code-location questions; scripted baseline greps and reads the 3 top files in full; tokens estimated as characters ÷ 4) | 17k vs 218k estimated context tokens; right file in context 5/6 vs 3/6. A naive baseline: this is an upper bound, not a real-agent measurement | `backend/scripts/measure_mcp_savings.py` |
| Reranker benchmark (FlashRank, CPU) | MRR 1.0, nDCG@4 1.0, ~104 ms warm | CHANGELOG |
| Cross-service load test with ICE (2000 mixed requests, concurrency 40) | 0 errors, p50 258 ms, p95 896 ms, ~111 req/s | `scripts/integration_smoke.py` (workspace) |
| ICE unreachable | 1000 of 1000 writes queued to the durable outbox, nothing lost; bridge calls ~5 ms once the circuit breaker is open | same |
| Test suite | 188 unit + integration tests passing | `backend/tests/` |

**Honest limits.** The evaluation question sets are small (single digits per benchmark), so treat the
quality numbers as evidence the pipeline works, not as a leaderboard result. One uvicorn worker on
Windows handles about 40–50 req/s; the rate limiter and the ICE outbox are per process.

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
stdio (`python -m app.core.mcp.server` from `backend/`) and logs to stderr only.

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
| `EMBEDDING_MODEL_CODE` | `all-MiniLM-L6-v2` (384-d) | Embedding model for code chunks |
| `RERANKER_BACKEND`, `FLASHRANK_MODEL` | `auto` | FlashRank on CPU; `ms-marco-TinyBERT-L-2-v2` is ~60× faster on slow machines |
| `GRAPH_STORE`, `VECTOR_STORE` | `sqlite`, `numpy` | Embedded stores; FAISS optional for large repos |
| `ICE_URL` | `http://127.0.0.1:8001` | Where ICE runs. RepoIntel keeps working when ICE is down |
| `REQUIRE_AUTH`, `RATE_LIMIT_*` | | JWT auth on write routes, per-IP token-bucket limiter |
| `SELF_AUDIT_INTERVAL_HOURS` | `24` | Scheduled self-audit |

## Working with ICE

RepoIntel talks to ICE through one client, `backend/app/core/bridge/ice_client.py`, built so that
**RepoIntel never fails because ICE is unavailable**:

- **Circuit breaker:** after a connection failure, calls short-circuit for a cooldown; then exactly
  one probe request tests whether ICE is back.
- **Durable outbox:** writes that fail with a network error, 5xx or 429 are appended to a JSONL file
  and replayed later. A 4xx rejection is never queued. Nothing is reported as done when it wasn't.
- **Contract test:** `tests/unit/test_ice_bridge_contract.py` loads ICE's OpenAPI spec and fails if
  RepoIntel calls a route ICE doesn't have.

ICE reads RepoIntel's SQLite knowledge base read-only, so it can use code facts even when RepoIntel's
server is stopped.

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
