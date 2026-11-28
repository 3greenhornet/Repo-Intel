# Frontend

## Current state

The dashboard served at `GET /` is a **dependency-free single-page app** in
`backend/app/static/` (`index.html`, `app.css`, `app.js`). There is no build
step, no npm, and no CDN: fonts are system fonts and charts are inline SVG and
HTML, so it works fully offline. It supports light and dark themes, uses hash
routing (`#/findings`, `#/risk?file=...`) and has keyboard shortcuts (`/` to ask,
`r` to reload, `Esc` to close).

Pages:
- **Overview**: health grade, findings by severity and category, top priorities, riskiest files, recent questions, and index details.
- **Ask**: streamed answers with numbered inline citations that open the cited source, evidence conflicts with excerpts, and a multi-step agent mode.
- **Findings**: deduplicated across analyzers, with filter, sort, paginate and CSV export. Each finding opens a detail drawer with code, "Ask about this" and "Send to ICE".
- **Priorities**: findings ranked by severity and blast radius.
- **Risk**: per-file defect and debt predictions with tree-path attributions.
- **Architecture**: repo-scoped graph statistics, most-called symbols, and a blast-radius analyzer with an SVG graph.
- **Health & gaps**: score breakdown, gap list, and architecture-rule violations.
- **Repositories**: index a path or URL, and re-sync incrementally.
- **ICE link**: connection and outbox status, outbox replay, investigation context, and next-step advice.

The previous console is kept at `/static/legacy.html`.

## Future: React 18 port

A React 18 port that consumes the same REST API is future work. The API is
stable and documented in `docs/api.md`; the endpoints the React port would
consume are:

- `POST /api/v1/query` and `POST /api/v1/query/stream` (SSE)
- `GET /api/v1/findings/{repo_id}` and `GET /api/v1/findings/{repo_id}/recommendations`
- `GET /api/v1/architecture/{repo_id}`
- `POST /api/v1/ingest` and `POST /api/v1/ingest/update/{repo_id}`
- `POST /api/v1/auth/token` (when REQUIRE_AUTH=1)

The static dashboard implements the exact same views and can be used as a
functional reference for the port.

## Why not React for the MVP

The MVP's primary goal is validating the pipeline end-to-end. Introducing
npm, a build step, and a separate dev server adds operational friction that
does not advance the pipeline. The static dashboard demonstrates the same
functionality with zero build infrastructure.
