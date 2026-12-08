"""app/core/bridge/event_ledger.py — the versioned integration event feed.

The ICE × RepoIntel contract gap (ICE's PLAN.md §5 A / CONSOLIDATION
§2.4-2 and the ICE-side audit: "no versioned event feed — no GET
/events, no cursor/since/subscription endpoint; event flow is push-only
toward ICE"): a push webhook is best-effort — when ICE is down the
event is gone unless the outbox happens to hold it. A friend asking
"what did I miss?" needs a PULL surface with monotonic ordering.

This module provides it:
  * `record_event(...)` — append one event to the `integration_events`
    table with a monotonically increasing per-database seq (AUTOINCREMENT
    rowid). Called at every emit point (the same places that push to
    ICE's webhook), so the ledger and the push share one source;
  * `read_events(repo_id, since, limit)` — cursor-based read: events
    with seq > since, ascending, bounded by limit (default/max 200);
    returns the next cursor so the caller pages cleanly;
  * `latest_seq(repo_id)` — the current head (ICE stores it and resumes
    from there; a friend that falls behind replays deterministically).

Event vocabulary (versioned contract v1, additive only):
  RepositoryFilesChanged · SymbolGraphChanged · FindingDetected ·
  FindingUpdated · IndexCompleted · IndexIncremental
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

EVENT_FEED_VERSION = "v1"
DEFAULT_LIMIT = 100
MAX_LIMIT = 200

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS integration_events (
  seq         INTEGER PRIMARY KEY AUTOINCREMENT,
  event_type  TEXT NOT NULL,
  repo_id     TEXT NOT NULL DEFAULT 'default',
  file_path   TEXT,
  symbol      TEXT,
  finding_id  TEXT,
  severity    TEXT,
  details     TEXT NOT NULL DEFAULT '{}',
  case_id     TEXT,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_integration_events_repo_seq
  ON integration_events(repo_id, seq);
"""

_local = threading.local()
_schema_lock = threading.Lock()
_ensured_paths: set[str] = set()


def ledger_enabled() -> bool:
    """Opt-in toggle for automatic pipeline event-ledger recording."""
    return os.getenv("REPOINTEL_EVENT_LEDGER", "0").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _conn(db_path) -> sqlite3.Connection:
    conn = getattr(_local, "event_ledger_conn", None)
    if conn is None or getattr(_local, "event_ledger_path", None) != str(db_path):
        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        _local.conn_ledger = conn
        _local.event_ledger_conn = conn
        _local.event_ledger_path = str(db_path)
    return conn


def close_connections() -> None:
    """Close this thread's cached SQLite connection (important on Windows temp cleanup)."""
    conn = getattr(_local, "event_ledger_conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn_ledger = None
        _local.event_ledger_conn = None
        _local.event_ledger_path = None


def _ensure_schema(db_path) -> None:
    key = str(db_path)
    if key in _ensured_paths:
        return
    with _schema_lock:
        if key in _ensured_paths:
            return
        conn = _conn(db_path)
        conn.executescript(_LEDGER_DDL)
        conn.commit()
        _ensured_paths.add(key)


def record_event(
    db_path,
    event_type: str,
    repo_id: str = "default",
    file_path: Optional[str] = None,
    symbol: Optional[str] = None,
    finding_id: Optional[str] = None,
    severity: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    case_id: Optional[str] = None,
) -> int:
    """Append one event to the ledger; returns its seq (the cursor value).

    Never raises into the caller's pipeline: a ledger failure is logged
    and returns -1 (the push webhook remains the primary path; the
    ledger is the replayable record).
    """
    try:
        _ensure_schema(db_path)
        conn = _conn(db_path)
        cur = conn.execute(
            """
            INSERT INTO integration_events
              (event_type, repo_id, file_path, symbol, finding_id,
               severity, details, case_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type, repo_id, file_path, symbol, finding_id,
                severity, json.dumps(details or {}, default=str),
                case_id, datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or -1)
    except Exception as exc:  # pragma: no cover - ledger must never break indexing
        _ensured_paths.discard(str(db_path))
        logger.warning(f"event ledger write failed ({event_type}): {exc}")
        return -1


def read_events(
    db_path,
    repo_id: Optional[str] = None,
    since: int = 0,
    limit: int = DEFAULT_LIMIT,
) -> Dict[str, Any]:
    """Cursor-based read: events with seq > since, ascending, bounded.

    Returns {feed_version, repo_id, events: [...], next_cursor, count}.
    next_cursor is the max seq returned (or `since` when the page is
    empty) — pass it back as the next `since`.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
    _ensure_schema(db_path)
    conn = _conn(db_path)
    if repo_id:
        rows = conn.execute(
            "SELECT * FROM integration_events WHERE repo_id = ? AND seq > ? "
            "ORDER BY seq ASC LIMIT ?",
            (repo_id, int(since), limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM integration_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
            (int(since), limit),
        ).fetchall()
    events = []
    for r in rows:
        try:
            details = json.loads(r["details"] or "{}")
        except (TypeError, ValueError):
            details = {}
        events.append({
            "seq": r["seq"],
            "event_type": r["event_type"],
            "repo_id": r["repo_id"],
            "file_path": r["file_path"],
            "symbol": r["symbol"],
            "finding_id": r["finding_id"],
            "severity": r["severity"],
            "details": details,
            "case_id": r["case_id"],
            "created_at": r["created_at"],
        })
    next_cursor = events[-1]["seq"] if events else int(since)
    return {
        "feed_version": EVENT_FEED_VERSION,
        "repo_id": repo_id,
        "events": events,
        "next_cursor": next_cursor,
        "count": len(events),
        "has_more": len(events) == limit,
    }


def latest_seq(db_path, repo_id: Optional[str] = None) -> int:
    """The current head of the feed (0 when empty)."""
    try:
        _ensure_schema(db_path)
        conn = _conn(db_path)
        if repo_id:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM integration_events WHERE repo_id = ?",
                (repo_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM integration_events"
            ).fetchone()
        return int(row["m"]) if row else 0
    except Exception:
        return 0
