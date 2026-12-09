# Changelog — RepoIntel AI

All notable changes and architectural versions are documented here.

## [Unreleased] — merge of the local f2f line into main (2026-12-09)

Merged `f2f/versioned-feed-and-goal-ranking` (9b98617, the pre-synthesis
local implementation of this same feature) into main at e18647c. The
GitHub synthesis (4fa2610 + e18647c) was taken wholesale where the two
implementations overlapped (event ledger, goal-ranked findings, knowledge
service wiring, duplicate /api/v1/events routes from the local line
removed). The local line survives on `archive/local-f2f` for provenance.

One design delta kept deliberately as-is, on record: the local line
recorded pipeline events UNCONDITIONALLY ("the feed is the replayable
record; the push stays autonomy-gated"); main gates recording behind
`REPOINTEL_EVENT_LEDGER` (default off, tested). The merge respects main's
tested choice; the standing recommendation (CI-4, two-way teaching) is
default-on recording — the cost is a few local SQLite inserts per index
run — with the autonomy-gated push unchanged. Until then, deployments that
want a feed must set `REPOINTEL_EVENT_LEDGER=1` explicitly (the dogfood
stack does).

Backend suite after the merge: 229 unit passed + 3 skipped;
integration/e2e remain live-server-gated (dogfood realm).

ICE side (merged the same day, ICE `3ebbb59` + merge review): ICE's new readers of
this feed and of `/findings/{repo_id}/ranked` are switched off until tested
(`ICE_EXPERIMENTAL`: `autopilot.consume_feed`, `consult.ranked_findings`). When on,
ICE now passes its own `case_id` to the ranked endpoint (it passed none, so the
ranking used the default case's goals) and reads the feed off its event loop.
Enabling the pair needs `REPOINTEL_EVENT_LEDGER=1` here as well.

## [1.12.2] — F2F Event Feed & Goal-Ranked Findings + ICE Write Timeout (Local, 2026-12-08)

- **ICE write timeout (`app/core/bridge/ice_client.py`)**: Raised per-request timeout on `POST /cases` (in `resolve_case_id`) and `POST /cases/{cid}/evidence` (in `_send_evidence`) to `max(self.timeout, 20.0)` so cold/LLM-assisted case creation and evidence ingestion do not trip the 8s default and queue offline.
- **Versioned integration event feed (`app/core/bridge/event_ledger.py`, `app/core/knowledge/knowledge_service.py`, `app/main.py`)**: Added cursor-paged `integration_events` ledger (`GET /api/v1/events`, `GET /api/v1/events/head`), cached DDL ensure per DB path under a thread lock, added `close_connections()` for Windows SQLite handle cleanup in tests, and gated automatic indexing ledger writes (`IndexCompleted`, `RepositoryFilesChanged`, `SymbolGraphChanged`, `FindingDetected`, `IndexIncremental`) behind opt-in **`REPOINTEL_EVENT_LEDGER`** (default `"0"`).
- **ICE-goal-weighted finding ranking (`app/core/bridge/goal_ranked_findings.py`, `app/main.py`)**: Added `GET /api/v1/findings/{repo_id}/ranked` synthesized with `1.12.1` deduplication, triage (`_apply_triage` / `_attach_db_triage`), and `FIX-050` tier annotations (`low_priority` weight ×0.5). Fixed three bugs during synthesis: filter `"offline_fallback"` goals so offline degradation honestly reports `goals_available: false` and `ranked_by: "severity_only"`, apply the verbatim file-path bonus even when token overlap is `0.0`, and sort tie-break relevance descending. Verified via `tests/unit` (`232 passed`), `test_f2f_event_ledger_and_ranking.py` + `test_ice_bridge_contract.py` (`33 passed`), and live `scripts/integration_smoke.py` (`26/26` checks, `0/600` errors, p95 `1130.4 ms`).

## [1.12.1] — Findings you can act on - 2026-12-07

- **FIX-050: a short list first, the rest one click away.** Indexing ICE-improved gave 4,000+
  findings, almost all cleanup, plus false SQL-injection alarms. Nothing is deleted; findings are
  labelled and grouped (`app/core/analysis/finding_tiers.py`):
  - `tier`: **review** (bugs, vulnerabilities, unfinished code, anything critical/blocking),
    **maintain** (major complexity, untested modules, `try/except: pass` (S110/S112), `random`
    (S311), debt markers), **cleanup** (`gap:missing-docstring`, `gap:unguarded-io`, every minor
    smell). `low_priority`: file matches the repo's stored `low_priority_paths`. `focus` = review
    and not low priority.
  - `GET /api/v1/findings/{id}` adds `tier`, `low_priority`, `focus` to each row and a `tiers`
    count; `view=focus|maintain|cleanup` narrows it (default `all`, unchanged).
  - Health score (REST and MCP `get_health_score`, now one implementation): cleanup costs 0,
    maintain 0.5, anything in low-priority paths ×0.25; new `by_tier` and `focus_findings`.
  - Recommendations rank the focus set first.
  - Dashboard: Findings opens on **Worth a look**, with tabs Maintenance / Legacy folders /
    Cleanup / Everything and their counts; the nav badge and Home tiles count the focus set and
    say how many are set aside.
- **SQL rule no longer flags constant SQL.** `repointel:security/sql-string-concat` ignores
  f-strings / concatenation / `.format` whose interpolated parts are all trusted: literals,
  `len(...)` (`$n` placeholder indices), CONSTANT names, and locals built only from those (column
  lists, `col = $n` clauses joined with a literal, tuple-unpacked `conds, params = [...], []`).
  Parameters, loop targets and helper return values stay untrusted. The same check now drops
  ruff **S608** hits on those lines (`trusted_sql_lines`). Regression tests use the four ICE
  patterns (`evidence.py:342`, `action.py:696`, `case.py:314`, `routes/replay.py:49`).
- **Stored patterns:** `GET/PUT /api/v1/repos/{id}/patterns` (include, exclude,
  `low_priority_paths`; fields left out are kept). A leading `/` anchors an exclude at the repo
  root (`/scripts/**` no longer also hits `ice/scripts/`). A plain re-index (no patterns given)
  now keeps the stored patterns instead of wiping them.
- **ICE-improved, measured** (deduplicated open findings; before = index of 2026-12-03, after =
  full re-index of `c04387a` with gap analysis, excludes `*repomix*`, `/scripts/**`,
  `ice/verification/**`, low priority `ice/engine/**`, `ice/psyche/**`, `ice/models/**`):

  | | before | after |
  |---|---|---|
  | open findings (all) | 4,150 | 4,818 (the merge added ~3 KLOC: docstring/unguarded-I/O counts rose) |
  | shown first ("worth a look") | 4,150 | **85** (82 major, 0 critical) |
  | maintenance / legacy / cleanup | — | 315 / 108 / 4,310 |
  | sql-string-concat | 42 | 16 (13 in `repointel_client.py`, SQL fragments from a helper) |
  | ruff S608 | 37 | 12 |
  | sandbox `scripts/` + `ice/verification/` | 199 + 31 | 0 + 0 |
  | health | 81.9 (B) | 95.6 (A); old formula on the new data: 83.7 |

  What a person looks at now: 33 blocking calls in async code (ruff ASYNC230/240), the 16 dynamic
  SQL calls that take fragments from a helper, 4 `raise` without `from`, 7 unfinished stubs/markers,
  2 SSRF-shaped requests, 2 weak hashes, one "no authentication at all" API note.

## [1.12.0] — Learn as you go - 2026-12-07

- **FIX-UI-LEARN: explain anything at your level.** "Explain this" on findings, Discovery ideas,
  cases (and their leading explanation) and Ask answers; or select any text on a page or panel and
  press the "Explain" pill. Three levels (new to coding / some experience / expert), remembered.
  Each explanation gives: the short answer, **the basics you need first** (each one clickable and
  explained the same way, with "Back to …"), why it matters here, **when it is fine to leave it**
  (judged from the file path and code: one-off script, test, dev tool vs production), what to do,
  and follow-up questions that open Ask. `POST /api/v1/explain` (`app/core/learn/explain.py`): one
  model call with ±8 lines of code around a finding; secret files (`.env*`, keys, `*.db`, …) are
  never sent; cached per (level, item); without a model it says so and shows Glossary words instead.
- **"Ask about this"** carries the item (title, file:line) into Ask as an attached "About" chip,
  sent as context with the question, so nothing is copy-pasted.
- **FIX-ASK-CITE:** "Dig deeper" counted only search-index hits as evidence, so a report that
  cited lines the agent had read (`read_file_lines`, `search_exact`) showed "0 evidence · No sources
  cited". `file:line` references to lines the agent actually read now become citations with the real
  text; references to lines it never read stay uncited.

## [1.11.0] — Watch ICE work, a map that lights up, plain words - 2026-12-07

- **FIX-UI-RUN: "ICE at work".** "Let ICE investigate" / "Surprise me" on Home, Goals, every case and
  Activity start one ICE run (`POST /api/v1/ice/x/autopilot/run`) and open a live step log: the case
  and mechanism ICE chose and why, what else it considered, each RepoIntel mechanism it called (code
  search, callers, impact, findings, goal checks) and each model call, then what changed and what it
  learned. Followed by `run_id`, so the background loop's own steps are never mistaken for yours.
  Closing the drawer leaves the run going; the bottom strip shows its latest step.
- **Autonomy dial** on Activity (0 / 1 / 3 / 6 / 10, plain descriptions; 6+ asks first), set at
  runtime through ICE's new `POST /autonomy` (until ICE restarts).
- **FIX-UI-DISC: Discovery per repository.** Shows the ideas linked to the selected repository's case
  (ICE `GET /mechanisms?case_id=`), with "Everything" as a switch, and a form that runs discovery for
  one of the repo's goals or your own words, watched live.
- **FIX-UI-MAP2:** pointing at a part lights its lines with a moving trail (accent = what it uses,
  white = what uses it, amber = loops) and greys out the rest; large views draw each part's three
  strongest links by default ("Show all connections"); "Wider picture" hides the side panel.
- **FIX-UI-PRIO2:** Priorities never blocks: impact is computed once per index version in a
  background thread; until then the answer is ranked by severity and marked `ranking: partial`.
  Warm-up starts it for the most recently indexed repository.
- **FIX-UI-GUIDE / wording:** every page ends with "Next" links; a six-stop first-visit tour; "?"
  explains the current page. Home detail, Findings, Priorities, status messages and Discovery cards
  rewritten in plain language (what it is, what to do next). Findings opens with what to fix first.
  Case tabs with nothing in them are hidden. Second wording pass: every page now opens with a
  one-sentence answer (Ask, Risk, Health, Lab, Goals, Discovery), and button and column labels say
  what they do ("Update" instead of Re-sync, "Draft it", "Apply to my files", "How clear", "In the
  code", "It is a false alarm"). The finding drawer says what each severity means. ICE evidence
  types, action types and statuses are shown in plain words. Findings' quick filter offers the most
  serious severity that actually exists, instead of a "critical" filter that would show nothing.
- **FIX-UI-RISK:** the Risk ranking used the maximum of every prediction, so code-smell detectors
  (`smell:god_file` ≈ 0.96 on any large file) put a file with a 9 % defect estimate first. The
  ranking now uses the defect and technical-debt estimates only; smells are returned as `smells`.

## [1.10.0] — Workbench UI: understand first, then investigate - 2026-12-07

Plan: `docs/UI_REDESIGN_PLAN.md` (workspace docs). Dark theme by default, no build step, no CDN.

- **FIX-UI-STATUS: honest ICE status.** `IceClient.get_status()` checks `/api/v1/health` directly
  (bypassing the breaker, `ICE_STATUS_TIMEOUT` 6 s) and reports `state` working / slow
  (`ICE_SLOW_MS`, 1500) / busy (timed out) / down (refused), with `latency_ms`, `failure`,
  `checked_at`. A busy ICE no longer shows as "offline". The header shows shape + word + colour.
- **FIX-UI-PROXY: dashboard pass-through `/api/v1/ice/x/{path}`.** Allow-listed (regex, refused with
  403 before any network call), GET open, POST behind `require_auth`, 503 + `offline_fallback` when ICE
  is unreachable, never queued to the outbox. `test_dashboard_proxy_allow_list_matches_real_ice_routes`
  checks every allowed path against ICE's OpenAPI. `ICE_PROXY_TIMEOUT` (20 s).
- **FIX-UI-MAP: the repository draws itself.** `GET /api/v1/map/{repo_id}?path=` (`get_module_map`):
  folder level aggregates CALLS/IMPORTS between children, skips single-folder chains, marks dependency
  loops (Tarjan), counts findings; file level lists functions/classes with their callers outside the
  file (nested symbols of the same file are not "outside"). Layered layout without a library, drawn 1:1
  at the canvas width; click = details, double-click/Enter = open, "what breaks" drawer.
- **FIX-UI-FRESH:** `GET /api/v1/repos/{repo_id}/freshness` (read-only git: current / behind /
  local_changes / unknown).
- **FIX-UI-PRIO: Priorities no longer hangs.** Recommendations computed the repo scope once per call
  instead of per finding and cache impact by `(repo, last_indexed_at, commit)`: ~14 min estimated →
  91 s first call after a restart, 0.5 s after.
- **FIX-UI-GLOSSARY / HOME / ICE / ACTIVITY:** plain-language glossary (dotted-underline terms
  everywhere), Home with an answer line, freshness and "since your last visit", ICE Goals / Cases / Case
  (briefing, ACH grid with a warning when marks are word-overlap guesses, evidence, questions, steps
  with approve/reject/execute, decisions, timeline) / Discovery, Activity (what the autopilot is doing,
  why, pause/resume, run one step), Connections (outbox, breaker in plain words, troubleshooting), and a
  Ctrl+K palette. Fonts: Arvo (OFL) for display and the italic "answer line", Aqua Grotesque for the
  wordmark; licences in `static/fonts/`.
- **FIX-UI-RACE:** each render gets its own container, so a slow page that finishes after the user
  moved on cannot overwrite the page on screen.

## [1.9.4] — Repo-qualified symbol IDs & UX parity analyzers (`ce916da`) - 2026-12-03

- **FIX-GRAPH-01:** Repo-qualified symbol IDs in `SQLiteGraphStore` so cross-repo symbol references resolve cleanly without collisions.
- **UX / Parity analyzers:** Added `route_ui_parity` (backend routes vs UI callers), `dead_dom_and_stale_selector` (JS IDs vs HTML), and `list_crud_symmetry` (CRUD + reload persistence); fixed JS `sql-string-concat` false positives on `data-*-delete` attributes.

## [1.9.3] — Free-tier LLM chain - 2026-12-02

- **FIX-LLM-01: the first model was a paid one.** `LLM_MODEL` and the default chain started with
  `openrouter/meta-llama/llama-3.3-70b-instruct`, a paid model, which failed on credits. The chain now
  holds only free models, every one probed live with a JSON task: Groq qwen3.8-27b / gpt-oss-120b /
  gpt-oss-20b, Gemini 3.8-flash / 3.1-flash-lite / 3.5-flash-lite / 2.5-flash (quotas are per model),
  OpenRouter nemotron-3-ultra / nemotron-3.5-lightning `:free`, Mistral. NVIDIA NIM, Cloudflare Workers
  AI and Cohere switch on when `NVIDIA_NIM_API_KEY`, `CLOUDFLARE_API_KEY` + `CLOUDFLARE_ACCOUNT_ID`,
  `COHERE_API_KEY` are set (`.env.example`). ICE uses the same pool in a different order.
- **Order by measured quality.** ICE's per-model card (`ICE-improved/ice/benchmark/card_models.py`,
  25 labelled pairs per model) put Groq qwen3.8-27b and Cloudflare llama-3.3-70b first (F1 0.93), then
  gpt-oss / Gemini (0.89), Cohere (0.86), OpenRouter nemotron-ultra (0.85). Models that failed most
  calls (NIM nemotron-super-vl without JSON, OpenRouter lightning over its daily cap, Gemini
  3.8-flash overloaded) stay at the end as fallbacks. Mistral removed: the key has no API plan.

## [1.9.2] — Fewer tokens per agent question - 2026-12-02

Users pay in usage limits, not seconds, so these changes trade nothing for speed and cut tokens.

- **FIX-MCP-06: graph tools returned raw storage rows.** `find_symbol_references` dumped every impact row
  (ids, call paths, counts, relation fields) and computed a whole architecture summary for one number: 42,433
  characters (~12k tokens) for ICE's `_emit_event` in the benchmark. It now returns direct callers grouped by
  file (names only), counts, and what the symbol calls: 1,602 characters (−96%), same 19 caller files.
  `get_impact` returns direct and indirect callers (depth ≤ 3) grouped the same way, capped with an `omitted`
  count. `list_gaps` rows go through `_compact`. `grep_code` groups matches by file as `"line: text"`
  (the path and three JSON keys were repeated per match): 5,486 → 2,688 characters (−51%) on the same query. Graph tools no longer restore the vector index when the
  graph store is SQLite (0.02 s instead of a model load). Tests: `test_mcp_compact.py`.
- **FIX-MCP-07: core tools load up front.** The six compact core tools (`search_code`, `grep_code`,
  `read_lines`, `file_outline`, `find_symbol_references`, `get_impact`, ~600 tokens of schemas) carry
  `_meta: {"anthropic/alwaysLoad": true}`, so Claude Code includes them without a `ToolSearch` turn; every
  other tool, and other servers' tools, stay deferred. Clients that don't know the key ignore it.
- **Measured result** (6 hard questions × 2, Sonnet, Claude Code defaults, `results/summary_v192.md`):
  12/12 correct in both arms; input tokens per question 118k vs 170k without RepoIntel (−30% mean; paired
  −23% mean, −29% median), output 787 vs 1,039, 3.5 vs 5.0 turns, and the same time (76 s vs 75 s). Against
  1.9.1's guided arm: −18% tokens and 27 s faster. Answer key H4 widened to accept
  `compute_ast_structural_hash` (the function `compute_ast_fingerprint` wraps); all runs regraded, no
  other result changed.
- **Benchmark: `--tool-search` (measured, not recommended).** Claude Code defers MCP tools behind a
  `ToolSearch` call, which costs one turn (~38k tokens) per question. `run_ab.py --tool-search auto:5` sets
  `ENABLE_TOOL_SEARCH` to load tools up front instead, but that also loads Claude Code's own deferred
  tools: the fixed context grew from ~38k to ~61k tokens on *every* turn, and the guided arm used +33% input
  tokens (12 runs, `results/runs_20261201T195710.jsonl`). Keep the default.

## [1.9.1] — Fixes found by measuring a real coding agent - 2026-12-01

Found with `benchmarks/agent_ab/` (headless Claude Code, fresh session per run, with and without these MCP tools;
real token counts from Claude Code's own usage report, answers graded against keys checked in the code).

### Fixed
- **FIX-GRAPH-01: incremental updates eroded the call graph.** Symbol ids carry line numbers; when a file changed,
  `remove_file_graph` dropped every edge touching its old nodes (including calls INTO it from unchanged files) and
  calls were re-resolved from the changed files only. Impact analysis on ICE's `_emit_event` found 1 caller module
  of 16; the live graphs had lost about 45% of their CALLS edges (RepoIntel 762 → 1382, ICE 1518 → 2601 after
  repair). `_apply_delta` now resolves CALLS/IMPORTS over the whole repository (parsing only; analysis and
  embedding stay touched-only). Test: `tests/unit/test_incremental_call_graph.py` (fails without the fix).
- **FIX-MCP-03: file-only MCP tools loaded the whole vector index.** `grep_code`, `read_lines` and `file_outline`
  restored embeddings and models before running, and `grep_code` re-walked and re-hashed the tree; the first call
  of a fresh agent session took minutes (312 s measured). They now skip the index and grep the indexed file list:
  `grep_code` 0.6 s.
- **FIX-MCP-04: slow MCP startup.** The server imported the pipelines (networkx, models) before answering
  `initialize` (~6 s, 9–25 s under load); a benchmark run saw Claude Code report "MCP servers failed to connect".
  Imports are lazy now: 0.6 s.
- **FIX-MCP-05: `read_lines` ignored common argument names.** `start`/`end`/`path` silently returned the file
  from line 1 (8.9k characters of the wrong lines) or crashed with a bare KeyError; they are accepted now, and a
  missing path gets a clear message.
- Tool descriptions for `find_symbol_references` and `get_impact` now say when to use them (who calls X, what
  breaks) instead of grepping for call sites.

## [1.9.0] — MCP for coding agents, incremental-update patterns - 2026-12-01

### Fixed
- **FIX-MCP-02: the MCP server only worked with old clients.**
  - `initialize` now negotiates the protocol version; it used to always answer 2026-07-28, which the MCP SDK 2.x client rejects.
  - JSON log lines went to stdout, the JSON-RPC channel. `get_logger` honours `LOG_STREAM=stderr`, which the MCP server sets before any import.
- **FIX-INC-01: incremental updates ignored the repository's exclude patterns.** The scheduled self-audit re-indexed Hari_Core and pulled a generated `repomix.md` dump back in.
  - Patterns are now stored in `repositories.config` at build time.
  - Every incremental delta is filtered through them.
  - Indexed files that are now excluded are deleted.
- **FIX-ICE-SYNC:** goal maturity sync timed out at 60 s, and RepoIntel reported "ICE is unreachable" while ICE was still working (it measured about 3 minutes on a busy laptop). The timeout is now `ICE_SYNC_TIMEOUT` (default 300 s).

### Added
- Workspace `.mcp.json` registers RepoIntel, ICE and the research library for Claude Code.

## [1.8.0] — Security fixes, real analyzers, a lifecycle-aware auditor, self-audit, compact MCP tools - 2026-11-28

### Security
- **FIX-SEC-01: the investigator could execute any ingested repository's code.** `run_targeted_tests` (added in 1.7.0) ran `pytest` in the real repository with the server's environment, including API keys, for any `/query/investigate` call. It is now:
  - off unless `AGENT_RUN_TESTS=1`, and hidden from the agent's tool list when off;
  - run in a throw-away copy, so tests cannot modify the repository;
  - run with an environment stripped of API keys and tokens;
  - refused for repositories cloned from a remote URL, unless `AGENT_RUN_TESTS_REMOTE=1`.
- **FIX-SEC-02:** `POST /ice/advise` and `/repointel/advise` now honour `REQUIRE_AUTH` (the auditor found them).
- **FIX-SEC-03: anti-Goodhart guard rebuilt on the AST.**
  - Blocked: `assert True`, tautologies (`assert x == x`), removed assertions, fewer `assert*`/`raises` calls, and new skip/xfail markers.
  - Guard, rule and benchmark files (`guards.py`, `CLAUDE.md`, `AGENTS.md`, `benchmark/`) can no longer be edited by the Lab at all; before, a proposal touching only those files was allowed.

### Added
- **FIX-TOOLS-01: maintained analyzers on ingested repositories** (`app/core/analysis/external_tools.py`), in full and incremental indexing:
  - **ruff:** pyflakes, bugbear, Bandit-derived `S` rules, pylint errors and async pitfalls. Bandit itself is not run separately; it would only duplicate the `S` rules.
  - **vulture:** dead code. Decorated entry points such as FastAPI routes are skipped.
  - **radon:** complexity ≥ 15.
  - **gitleaks:** secrets. Values are always redacted; git-ignored files and empty `KEY=` lines are skipped.
  - **pip-audit:** exactly-pinned requirements only, nothing installed.
  - Severities are calibrated: `exec`/`eval`/unsafe YAML are critical; f-string SQL, `shell=True` and pickle are major review items.
  - Measured on this repo: 7 s per run.
- **FIX-AUDIT-02: lifecycle and auth checks that find what a person found by hand** (`audit_analyzer.py`):
  - **"Created and listed, but no reachable way to remove":** entities come from storage/service function names, API routes and UI calls.
    - Removal must be reachable by the user (a DELETE, archive/close/reject route, or a PATCH/PUT that changes `status`); internal helpers such as a cache reset do not count.
    - Audit-trail records (events, logs, decisions) are exempt.
    - **Regression-tested on the original repository (commit 94cf070): it now reports the missing repository removal.**
  - **"No authentication anywhere"** for APIs with three or more state-changing routes.
  - A dynamic UI path segment (`${act}`) now matches a fixed backend segment, so the Lab is no longer reported as a dead endpoint.
- **Goal archive** (found by the auditor): `POST /api/v1/ice/repo/{id}/goals/{goal_id}/status` (`satisfied`, `abandoned`, …), with **Done** and **Archive** buttons on the ICE page. ICE keeps the history.
- **FIX-AUTO-01: scheduled self-audit** (`app/core/selfaudit.py`, `POST /api/v1/self-audit/run`, `GET /api/v1/self-audit/latest`, Overview card). Every `SELF_AUDIT_INTERVAL_HOURS` (default 24) it:
  - incrementally re-indexes each local repository;
  - lists findings that are new or resolved since the last run (line shifts don't count as new; dismissed findings are excluded);
  - re-checks the repository's ICE goals;
  - writes a JSON and Markdown report.
- **FIX-MCP-01: compact, LLM-free MCP tools for coding agents:** `search_code`, `file_outline`, `read_lines` and `grep_code`. `find_findings` and `run_sast_scan` now return compact rows.
  - Measured (`scripts/measure_mcp_savings.py`, 6 code-location questions on this repo): **92% fewer context tokens** than grep-and-read (17k vs 218k), and the right file was found 5/6 vs 3/6 times.
- **Local LLM fallback:**
  - The workspace Ollama instance (`qwen2.5:3b`, port 11435) is appended last to the chain when it answers.
  - The provider order is rotated against ICE's, so the two services don't hit the same rate limit at the same position.
- **Verification tooling:**
  - `scripts/ui_probe.py` opens every dashboard page in headless Chromium and fails on console errors, failed API calls or visible "undefined"/"NaN".
  - Schemathesis fuzzing of the OpenAPI spec.

### Fixed
- **Lab on Windows:** `proposal.json` writes and reads retry on sharing violations. This was the cause of the rare test failure seen since 1.6.0.

## [1.7.0] — Structural Audit, RAG Latency/Cache, & Improvement Lab Loop - 2026-11-28

### Added
- **Structural CRUD, API Contract, Auth, & UI Gap Auditor (`app/core/analysis/audit_analyzer.py`, `GET /api/v1/repos/{repo_id}/audit`, `scripts/ui_probe.py`):**
  - Detects asymmetric resource lifecycles (e.g., create/read without delete/remove), frontend/backend API path mismatches (with balanced JS `${...}` template parsing), exposed state-changing endpoints when `REQUIRE_AUTH=0`, placeholder/stub UI handlers, and missing verification tests.
  - Added "Standards & Contract Audit" panel to the Overview UI (`app/static/app.js`, bumped `?v=11`).
- **Persistent Chunk Embedding Cache & Uncommitted / Non-Git Delta Indexing (`sqlite_store.py`, `vector_indexer.py`, `git_parser.py`, `knowledge_service.py`):**
  - SQLite `chunk_embeddings` table caches chunk vectors keyed by content hash and embedding model across restarts (`restore()` + `_resolve_embeddings()`).
  - `git status --porcelain=v1 -z` merges uncommitted working-tree edits into `incremental_update`, with `_filesystem_delta()` fallback for non-git local directories and `files=` target scoping in `semgrep_runner.py`.
- **Reranker Benchmarking, AnswerDotAI `rerankers`, Exact-Symbol Fast Path, & Investigator Optimizations (`config.py`, `reranker.py`, `retrieval_service.py`, `tools.py`, `investigator.py`, `scripts/benchmark_rerankers.py`):**
  - Added configurable `RERANKER_BACKEND` (`auto | flashrank | answerai | coderankllm | cross-encoder`) and `CODERANKLLM_MODEL` (GPU/explicit-opt-in only; CPU defaults to FlashRank based on empirical benchmark: `flashrank` MRR 1.0, nDCG@4 1.0, ~104 ms warm).
  - Added `_exact_symbol_fast_path` bypassing cross-encoder reranking when the query directly resolves an exact symbol; added surgical agent tools (`read_file_lines`, `search_exact`, `get_file_outline`, `run_targeted_tests`) and skipped redundant LLM reflection steps / repaired malformed decision JSON.
- **Improvement Lab Auto-Discovery, Anti-Goodhart Guards, Bounded Repair Loop, & Post-Apply Sync (`guards.py`, `lab.py`, `main.py`):**
  - Empty `files=[]` auto-discovers up to 6 relevant targets via hybrid search + AST call graph; removed `required` from `#lab-files` UI input.
  - Added up to 3-attempt verification/repair feedback loop for smaller/free LLMs; `_check_anti_goodhart` blocks edits weakening tests/assertions or tampering with `guards.py`; `_enforce_lab_local_safety` blocks non-loopback Lab calls when `REQUIRE_AUTH=0`.
  - `_post_lab_repo_sync` incrementally re-indexes the repo and syncs ICE goal maturity after `apply` or `revert`.

## [1.6.0] — Improvement Lab (beta) and rate-limit resilience - 2026-11-28

### Added
- **Improvement Lab** (`app/core/lab/`, Lab page, `/api/v1/lab/*`): an LLM proposes code changes that are evaluated before they can touch the repository, and every applied change can be reverted.
  - **Sandbox:** a snapshot copy of the repo's tracked and untracked files with a git baseline. The repository and its `.git` are untouched until Apply.
  - **Engines:**
    - `litellm` uses SEARCH/REPLACE blocks that must match the file exactly once (imagined code is refused) and falls back across the provider chain.
    - `aider` runs aider 0.86 from `.venv-aider`, with closed stdin, 240 s per model, a 600 s budget and a model fallback.
  - **Guards:** scope, syntax (Python/JSON/JS), mass deletion, removed functions/classes, stubbed or gutted bodies, "... existing code ..." elisions, unresolved new imports, new dynamic-SQL findings (RepoIntel's own analyzer).
  - **Tests:** baseline vs after. A test that fails after, or disappears because its module no longer imports, is a regression.
  - **Cross-verification:** a different model reviews the diff. `reject` blocks; `concerns` or no tests run put the proposal in **review**, which needs an explicit acknowledgement to apply.
  - **Apply/Revert:** Apply refuses if the files changed since the snapshot and backs up the originals. Revert restores them byte-identically, refusing if the files were edited after apply.
  - **Safety limits:** writes only under `LAB_ALLOWED_ROOT` (default: the workspace). `LAB_ENABLED=0` turns the lab off. Proposals interrupted by a restart are marked failed.
- **Evaluation:** `tests/unit/test_improvement_lab.py` (20 tests) covers guard recall for 10 destructive patterns, guard precision, exact-match editing, apply/revert, stale-apply refusal, revert-after-edit refusal, test regressions including import breakage, coloured pytest output, acknowledgement and cross-model rejection.
  - Live run on demo-web-shop: weak-hash fix → *review* (the reviewer caught a deterministic salt and broken compatibility with stored MD5 hashes); aider bare-except fix → *rejected* (too broad an except, unused import); "delete every function nobody needs" → *rejected* (removed `check_permission` and `evaluate_rule`; 7 imagined edits refused). Apply → Revert restored the file byte-identically.

### Fixed
- **LLM fallback chain:** a single `LLM_MODEL` replaced the 5-provider default chain, so one 429 failed the request. The configured model now comes first and every keyed provider follows (`LLM_STRICT_MODEL=1` keeps the exact list).

## [1.5.0] — Repo management, analysis precision, ICE goals - 2026-11-28

### Fixed
- **FIX-UI-13: file walker.**
  - Caller-supplied `exclude_patterns` used to *replace* the defaults, which re-enabled indexing of `.git/`, `node_modules/` and `.venv/`. They are now added to the defaults.
  - Directory patterns match at any depth.
  - Junk directories are pruned before descending.
- **FIX-UI-16: `sql-string-concat` false positives.** The regex class `[%f]` with case-insensitive matching matched the letter F of `FROM`, so almost every SQL string (including parameterised `$1` / `?` queries) was flagged critical. Python now uses an AST rule, in the style of Bandit B608: SQL built with f-strings, `%`, `+` or `.format()` and passed to a DB call (directly or through a local variable) is reported as **major**. Other languages use a regex that needs real concatenation or formatting tokens. Measured: ICE went from 135 critical to 25 major review items, RepoIntel from 59 to 11.
- **FIX-UI-17: health score.** The penalty is now counted per 1,000 lines of code, so large codebases are not automatically graded F. The response adds `lines_of_code` and `penalty_per_kloc`. Repos under 1 KLOC score as before.

### Added
- **FIX-UI-12: remove a repository.** `DELETE /api/v1/repos/{id}` deletes every row (findings, triage, files, predictions, history, queries), graph nodes and edges, the vector index and the graph snapshot.
  - Shared symbol ids are kept when another repo still contains them.
  - `delete_files=true` also removes the source, but only when it is a clone under `data/repos` that no other repo uses. A user's own folder is never deleted.
  - In the UI, removal needs a typed-name confirmation.
- **FIX-UI-14: finding triage.** `PUT /api/v1/repos/{id}/triage` sets dismissed, accepted-risk or reopened.
  - The fingerprint (rule, file, line) survives re-indexing.
  - Dismissed findings leave the health score and priorities.
  - In the UI there are triage buttons in the finding drawer and a "Show triaged" toggle.
- **FIX-UI-15: background indexing.** `POST /api/v1/ingest` with `background: true` returns 202 and a job id; progress is at `GET /api/v1/jobs[/{id}]`. One build runs at a time. The UI shows live job status and an "Exclude patterns" field.
- **`GET /api/v1/search/{repo_id}`:** hybrid retrieval only (no LLM), used by ICE for goal maturity and code search.
- **ICE goal workspace** on the ICE page: the goals of the repo's ICE case (priority, clarity, maturity, tags, success criteria), add goal, "Check code" (evidence-backed maturity from this repo's graph) and web/GitHub research saved as case evidence. Endpoints: `/api/v1/ice/repo/{id}/goals[...]` and `/research`.
- The default ICE case type for repo cases is now `research` (`ICE_DEFAULT_CASE_TYPE`), so goal-driven research produces SEARCH actions.
- **Environment:** the workspace venv (`--system-site-packages`) adds `sentence-transformers` (real dense embeddings instead of the hashed fallback), `shap`, `PyJWT`, `ddgs` and `trafilatura`. `HF_HOME` stays inside the workspace.
- Tests: walker, background jobs, SQL rule, graph purge, DB purge and triage. The suite is 118 passed and 0 failed; FIX-030 and FIX-049 now pass with their dependencies installed.

## [1.4.0] — Dashboard rebuild and data-correctness fixes - 2026-11-28

### Fixed
- **FIX-UI-01: graph queries mixed repositories.** Symbol ids (`path::name::line`) are not repo-qualified, so `/architecture`, `/impact` and graph retrieval counted every indexed repo. A 12-file repo reported 96 files and another repo's hub symbols. Queries are now scoped through the repo's `CONTAINS` edges, which are repo-qualified.
- **FIX-UI-02: repo names.** Windows paths were split on `/` only, so the repo name was the full path. `repo_display_name()` fixes this, and it is applied on read so existing rows display correctly.
- **FIX-UI-03: Semgrep rule ids.** Ids contained the local config file path (`C.claude.env.<...>.security-hardcoded-secret`). They are now `semgrep/<rule>`, normalised on write and on read.
- **FIX-UI-04: cross-analyzer duplicates.** Semgrep and the built-in analyzer reporting the same file, line and type are merged (`?dedupe=true`, `reported_by`). Two different rules from the same analyzer stay separate. Health score and priorities use the deduplicated set.
- **FIX-UI-05: recommendations.** They ranked only the first N rows in DB order. They now rank all findings, with impact memoised per symbol.
- **FIX-UI-06: OTel callback.** LiteLLM logged a full traceback on every call when `OTEL_SERVICE_NAME` was set without `opentelemetry-sdk` installed. The callback is now enabled only when the SDK is present.
- **FIX-UI-07: first-query latency.** The NLI model, LiteLLM and the reranker loaded lazily on the first question (about 90 s). They now load in a background warm-up at startup (`REPOINTEL_WARMUP`), and the NLI model loads from the local HF cache first.
- **FIX-UI-08: false contradictions.** NLI ran on code and tool output, where "contradiction" mostly means "unrelated". It now compares prose only (doc, issue, pr, commit), needs `NLI_CONTRADICTION_MIN` (0.75), and pairs are deduplicated. Contradictions now carry file, lines and an excerpt for both sides.
- **FIX-UI-09: citations.** Each citation now carries `evidence_number`, matching the answer's `[Evidence N]`, plus `chunk_type`.
- **FIX-UI-10: risk explanations.** The no-`shap` fallback returned raw feature values labelled as SHAP values. It is replaced with Saabas tree-path attribution (exact decomposition of the model output; unit-tested).
- **FIX-UI-11: reranker latency.** MiniLM-L-12 took about 15 s per retrieval round on a laptop. Passages are now capped (`RERANK_MAX_CHARS`, `RERANK_MAX_CANDIDATES`) and a failed load is cached. The FlashRank model and cache dir are configurable. Measured end-to-end question time went from 105 s to about 21 s, warm.

### Added
- New dashboard (`backend/app/static/index.html`, `app.css`, `app.js`). It has no CDN dependencies, works offline, supports light and dark themes, and uses hash routing. Pages: Overview, Ask (streaming, numbered inline citations, source viewer, evidence conflicts, agent mode), Findings (filter, sort, paginate, CSV, detail drawer with code, "Ask about this", "Send to ICE"), Priorities, Risk (per-file predictions with attribution), Architecture (repo-scoped stats and an SVG blast-radius graph), Health and gaps, Repositories (index and re-sync) and ICE link (status, outbox replay, advice). The previous UI is kept at `/static/legacy.html`.
- `GET /api/v1/repos/{id}/risk` and `GET /api/v1/repos/{id}/queries`.
- Dashboard assets are served with `Cache-Control: no-cache`.
- Tests: `test_dashboard_api.py` and `test_tree_attribution.py`.

## [1.3.0] — ICE integration hardening - 2026-11-28

### Fixed
- **FIX-ICE-01 — wrong ICE routes.** `ice_client.py` called `/api/v1/goals`, `/goals/intent-profile`, `/hypotheses`, `/gaps`, `/evidence` and `/guide/*`, none of which exist in ICE. Every call 404'd and silently returned fallback data, so findings were never stored. It now uses ICE's real `/api/v1/cases/{case_id}/...` routes. `test_every_client_call_exists_in_ice_openapi` checks each call against ICE's live OpenAPI schema.
- **FIX-ICE-02 — `ice_bridge.py` never reached ICE.** `str.rstrip("/api/v1")` strips a *character set*, so it turned `http://localhost:8001` into `:800`. It now uses suffix-safe normalisation. The unconditional `POST /mcp` is removed: neither service serves MCP over HTTP, so it was a guaranteed 404 on every call. Set `ICE_MCP_HTTP_URL` to opt back in.
- **Fabricated fallbacks removed.** Offline `create_case` reported `created: True`, `ingest_evidence` returned a fake `ev_local_001`, and `decide` invented `confidence: 0.85`. Offline answers now say `"source": "offline_fallback"` and create nothing.
- **"cached_offline" / "buffered_locally" were not cached or buffered.** They are now real: see the outbox below.
- **The placeholder `case_default` is mapped to a real ICE case.** The order is `ICE_DEFAULT_CASE_ID`, then a case titled `ICE_DEFAULT_CASE_TITLE`, which is created on the first write. Phase 1 auto-ingest now writes to a per-repo case (`"RepoIntel: <repo_id>"`) instead of the id `case_<repo_id>`, which never existed.
- **Async client reused across event loops.** MCP tools call `asyncio.run()` per request, which broke the cached `AsyncClient`. The client is now rebuilt per loop.
- **`sync_import_learnharness`.** It raised a `NameError` (missing `Path` import) that was swallowed, and it hard-coded an ICE path outside the workspace. It now uses `ICE_DIR`, or the sibling `../ICE-improved/ice`, and passes arguments to the subprocess as argv instead of interpolating them into code.
- **FIX-ICE-05 — rate-limit bypass.** The limiter bucketed requests on the unvalidated `x-api-key` header, so a random value per request evaded it. Buckets are now per client IP. Trusted callers can be exempted with `RATE_LIMIT_EXEMPT_IPS`, which is empty by default.
- **Event loop blocking.** `/api/v1/ice/import-learnharness` (subprocess), `/ice/event` and the advise SQLite fallback no longer run blocking work on the event loop.

### Added
- **Circuit breaker with a half-open single probe** (`ICE_BREAKER_COOLDOWN`), plus a short connect timeout (`ICE_CONNECT_TIMEOUT`). A refused connect to a closed local port takes 6–8 s on Windows; with ICE down, only one request per cooldown pays that cost, capped at 1 s.
- **Durable outbox** (`<REPOINTEL_DATA_DIR>/ice_outbox.jsonl`, bounded by `ICE_OUTBOX_MAX`). Findings and events that hit transport errors or 5xx are queued and replayed by `flush_outbox()`; 4xx responses are reported, not queued. It is safe under concurrent appends, and appends made during a flush survive.
- **Endpoints.** `GET /api/v1/ice/context` (concurrent summary, hypotheses, contradictions, gaps and suggestions), `GET /api/v1/ice/outbox` and `POST /api/v1/ice/outbox/flush`. Mutating `/ice/*` routes now honour `REQUIRE_AUTH`.
- **Payload changes.** Findings are sent with `source_type: TOOL` and a `repointel://` source URI. Severities are mapped (blocker/critical → CRITICAL, major → HIGH, …).
- **Tests.** `tests/unit/test_ice_bridge_contract.py` has 29 tests covering the contract, case resolution, breaker, outbox durability and concurrency, and the rate-limit fix.
- **Config.** New ICE variables are documented in `.env.example`, and `mcp.example.json` now points inside `C:\claude.env`.

## [1.2.0] — Codebase Health & First-Week Platform - 2026-11-02

### Added
- **Codebase Health & Gap Analysis (`gap_analyzer.py`):** AST-driven detection of untested modules (`test_gap`), missing/incomplete docstrings (`doc_gap`), unfinished stub features (`incomplete_feature` via `NotImplementedError`, pass-only bodies, TODO/FIXME markers), and unguarded file I/O operations (`error_handling_gap`).
- **Architectural Intent Layer (`intent_checker.py`):** Declarative validation of `.repointel/architecture.yml` against observed call and import edges in `repointel.db`, detecting forbidden cross-layer dependencies.
- **Goal Decomposition & L3 Agentic Planner (`planner.py`):** Multi-hop goal decomposition with fast-path bypass for direct queries; decomposes complex architectural missions into structured subtasks.
- **REST Endpoints & MCP Tools:** Added `GET /api/v1/repos/{repo_id}/gaps`, `GET /api/v1/repos/{repo_id}/health-score`, `GET /api/v1/repos/{repo_id}/intent`, plus MCP stdio tools `list_gaps` and `get_health_score`.
- **Health Tab & KPI Console (`index.html`):** 5-column dashboard bento grid with codebase health letter grade (A-F) and score (0-100), dedicated Codebase Health tab (`06 // CODEBASE HEALTH`) with severity ASCII bars, gap filters, and architecture rule violation inspector.
- **Safety Feature Flags:** All new capabilities gated behind environment flags (`ENABLE_GAP_ANALYSIS=0`, `ENABLE_INTENT_LAYER=0`, `ENABLE_GOAL_DECOMPOSITION=0`) ensuring 100% backward compatibility for the base demo flow.

## [0.9.0-MVP] - 2026-10-30 (Review 1 / Pitch Stage - Current)

### Added
- **Core Intelligence:** Tree-sitter AST parsing, BM25 + Dense + Graph hybrid retrieval, RRF fusion, FlashRank ONNX reranking (`ms-marco-MiniLM-L-12-v2`), and LLM synthesis with citations.
- **Persistent Code Graph:** Unified `SQLiteGraphStore` (`repointel.db`) with `WITH RECURSIVE` CTEs for sub-millisecond upstream blast radius & call tree analysis.
- **AST Merkle Fingerprinting:** Structural subtree hashing in `incremental.py` to prevent redundant re-parsing and re-embedding on comments/formatting edits.
- **Dual-Engine SAST:** `SASTOrchestrator` combining sub-15ms `ast-grep` syntactic linting with local offline `Semgrep` taint tracking (`config/semgrep/security-audit.yaml`).
- **Explainable AI (XAI):** `QualityPredictor.explain_prediction` powered by TreeSHAP for defect attribution, exposed via `GET /api/v1/findings/{repo}/predictions/explain`.
- **Observability:** OpenTelemetry native spans and LiteLLM OTel callbacks.
- **Tactile UI Console:** Industrial dot-matrix interface featuring live SSE stepper (`retrieval` -> `nli` -> `answer`), Atom One Dark code highlighting, and interactive force-directed `vis-network` knowledge and blast radius graphs.
- **ICE Bridge:** One-directional adapter (`backend/app/core/bridge/ice_adapter.py`) mapping RepoIntel findings to ICE evidence payloads.

### Deferred to v1.0.0 (Final Showcase on High-End GPU/RAM Workstation)
- **Neo4j & PostgreSQL:** Adapters are fully written and tested in code; disabled by default (`GRAPH_STORE=sqlite`, `RELATIONAL_STORE=sqlite`) to eliminate multi-service Docker friction during evaluation.
- **FAISS HNSW Vector Store:** NumPy exact search is used for mathematical precision on local repositories (<10k chunks).
- **CodeQL & SonarQube:** Enterprise runners coded; built-in AST + Semgrep provide zero-CLI instant local analysis.
- **React Dashboard:** Zero-dependency Vanilla JS ensures zero build steps, zero node_modules, and sub-10ms UI load latency.
- **Full Cloud SWE-bench:** 8-question local evaluation benchmark is active for rapid local iteration.
