"""Scheduled self-audit (FIX-AUTO-01): RepoIntel checks the repositories it
knows about on its own and reports what is NEW since the last run.

One run, per indexed repository whose source is on local disk:
  1. incremental re-index (only changed files are re-parsed and re-analysed,
     including the external analyzers and the structural auditor);
  2. diff of open findings against the previous run's snapshot (identity is
     rule + file + message, so line shifts do not count as "new"); findings
     the user dismissed in triage are excluded;
  3. ICE goal maturity re-check for the repo's active goals (best effort —
     ICE being down never fails the audit), which can in turn trigger ICE's
     automatic discovery for stalled goals;
  4. a JSON + Markdown report in <REPOINTEL_DATA_DIR>/reports/.

Scheduling: SELF_AUDIT_INTERVAL_HOURS (default 24; 0 disables) with the first
run SELF_AUDIT_FIRST_DELAY_MIN after start-up (default 10). A run can also be
started from the dashboard or POST /api/v1/self-audit/run. Only one run at a
time; the scheduler never raises into the server.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.utils.logger import get_logger

logger = get_logger(__name__)
_RUN_LOCK = threading.Lock()
_SEVERITY_ORDER = {"blocker": 0, "critical": 1, "major": 2, "minor": 3, "info": 4}


def _data_dir() -> Path:
    from app.config import get_settings

    try:
        base = Path(get_settings().data_dir)
    except Exception:
        base = Path(os.getenv("REPOINTEL_DATA_DIR", "data"))
    return base / "reports"


def _identity(row: dict) -> str:
    return f"{row.get('rule_id') or ''}|{row.get('file_path') or ''}|{(row.get('message') or '')[:120]}"


def _open_findings(db, repo_id: str) -> list[dict]:
    rows = db.get_findings(repo_id, limit=100000)
    triage = db.get_triage(repo_id) if hasattr(db, "get_triage") else {}
    out = []
    for r in rows:
        fp = f"{r.get('rule_id') or ''}|{r.get('file_path') or ''}|{r.get('line_start') or 0}"
        t = triage.get(fp)
        if t and t.get("status") != "open":
            continue
        out.append(r)
    return out


def _ice_goal_sync(repo_id: str, name: str) -> dict:
    try:
        from app.core.bridge.ice_client import get_ice_client

        client = get_ice_client()
        cid = client.repo_case(name, False)
        if not cid:
            return {"skipped": "no ICE case for this repository"}
        out = []
        for g in client.list_goals_with_maturity(cid)[:8]:
            if g.get("status") not in ("active", "exploring"):
                continue
            try:
                r = client.sync_goal_maturity(g["goal_id"], repo_id)
                out.append({"goal": g.get("statement", "")[:120], "maturity": r.get("maturity"),
                            "progress": r.get("progress_status"), "auto_discovery": r.get("auto_discovery")})
            except Exception as exc:
                out.append({"goal": g.get("statement", "")[:120], "error": str(exc)[:160]})
        return {"case_id": cid, "goals": out}
    except Exception as exc:
        return {"skipped": f"ICE unavailable: {exc}"[:200]}


def run_self_audit(phase1, reindex: bool = True, sync_goals: bool = True) -> dict[str, Any]:
    """One full self-audit run (blocking; call from a thread)."""
    from app.db.sqlite_store import repo_display_name

    if not _RUN_LOCK.acquire(blocking=False):
        return {"status": "already_running"}
    try:
        t0 = time.monotonic()
        out_dir = _data_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        state_path = out_dir / "self_audit_state.json"
        try:
            prev = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev = {}
        report: dict[str, Any] = {"started": datetime.now(timezone.utc).isoformat(), "repos": []}
        new_state: dict[str, list[str]] = {}
        for rec in phase1.db.list_repositories():
            repo_id = rec["id"]
            name = repo_display_name(rec.get("name") or rec.get("url") or "", repo_id)
            src = Path(str(rec.get("url") or ""))
            entry: dict[str, Any] = {"repo_id": repo_id, "name": name}
            if rec.get("status") not in (None, "ready") or not src.exists():
                entry["skipped"] = "not ready or source not on local disk"
                report["repos"].append(entry)
                if repo_id in prev:
                    new_state[repo_id] = prev[repo_id]
                continue
            if reindex:
                try:
                    up = phase1.incremental_update(repo_id)
                    entry["reindex"] = {k: up.get(k) for k in ("changed_files", "files_changed", "status",
                                                               "seconds") if k in up} or {"done": True}
                except Exception as exc:
                    entry["reindex_error"] = str(exc)[:200]
            rows = _open_findings(phase1.db, repo_id)
            ids = {_identity(r): r for r in rows}
            new_state[repo_id] = sorted(ids)
            first_run = repo_id not in prev
            before = set(prev.get(repo_id, []))
            new = [ids[k] for k in ids if k not in before] if not first_run else []
            fixed = sorted(before - set(ids)) if not first_run else []
            new.sort(key=lambda r: (_SEVERITY_ORDER.get(r.get("severity"), 9), r.get("file_path") or ""))
            by_sev: dict[str, int] = {}
            for r in rows:
                by_sev[r.get("severity") or "info"] = by_sev.get(r.get("severity") or "info", 0) + 1
            entry.update({
                "open_findings": len(rows), "by_severity": by_sev, "baseline_run": first_run,
                "new": [{k: r.get(k) for k in ("severity", "tool", "rule_id", "file_path", "line_start", "message")}
                        for r in new[:50]],
                "new_count": len(new), "resolved_count": len(fixed),
                "lifecycle_and_auth": [{k: r.get(k) for k in ("rule_id", "file_path", "message")} for r in rows
                                       if str(r.get("rule_id", "")).startswith(("audit-lifecycle", "audit-no-auth",
                                                                                "audit-mutating"))][:10],
            })
            if sync_goals:
                entry["ice_goals"] = _ice_goal_sync(repo_id, name)
            report["repos"].append(entry)
        report["seconds"] = round(time.monotonic() - t0, 1)
        report["finished"] = datetime.now(timezone.utc).isoformat()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        (out_dir / f"self_audit_{stamp}.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        (out_dir / f"self_audit_{stamp}.md").write_text(render_markdown(report), encoding="utf-8")
        (out_dir / "latest.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new_state), encoding="utf-8")
        os.replace(tmp, state_path)
        report["status"] = "done"
        return report
    finally:
        _RUN_LOCK.release()


def render_markdown(report: dict) -> str:
    lines = [f"# RepoIntel self-audit — {report.get('finished', '')}", ""]
    for r in report.get("repos", []):
        lines.append(f"## {r['name']}")
        if r.get("skipped"):
            lines += [f"Skipped: {r['skipped']}", ""]
            continue
        sev = ", ".join(f"{k} {v}" for k, v in sorted(r.get("by_severity", {}).items(),
                                                       key=lambda kv: _SEVERITY_ORDER.get(kv[0], 9)))
        if r.get("baseline_run"):
            lines.append(f"First run: baseline recorded ({r['open_findings']} open findings: {sev}).")
        else:
            lines.append(f"{r['new_count']} new, {r['resolved_count']} resolved; {r['open_findings']} open ({sev}).")
        for f in r.get("new", [])[:15]:
            lines.append(f"- **{f['severity']}** `{f['rule_id']}` {f['file_path']}:{f['line_start']} — {f['message'][:160]}")
        if r.get("lifecycle_and_auth"):
            lines.append("")
            lines.append("Lifecycle / auth gaps:")
            for f in r["lifecycle_and_auth"]:
                lines.append(f"- `{f['rule_id']}` {f['message'][:200]}")
        goals = (r.get("ice_goals") or {}).get("goals") or []
        if goals:
            lines.append("")
            lines.append("ICE goals:")
            for g in goals:
                lines.append(f"- {g.get('goal')}: {g.get('maturity') or g.get('error')}"
                             f" ({g.get('progress', '')}{'; ' + g['auto_discovery'] if g.get('auto_discovery') else ''})")
        lines.append("")
    lines.append(f"_{report.get('seconds')} s_")
    return "\n".join(lines) + "\n"


def latest_report() -> dict | None:
    try:
        return json.loads((_data_dir() / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


async def scheduler_loop(get_phase1) -> None:
    """Background loop started from the app lifespan."""
    import asyncio

    hours = float(os.getenv("SELF_AUDIT_INTERVAL_HOURS", "24") or 0)
    if hours <= 0:
        return
    await asyncio.sleep(float(os.getenv("SELF_AUDIT_FIRST_DELAY_MIN", "10")) * 60)
    while True:
        try:
            await asyncio.to_thread(run_self_audit, get_phase1())
        except Exception as exc:
            logger.warning(f"self-audit run failed: {exc}")
        await asyncio.sleep(hours * 3600)
