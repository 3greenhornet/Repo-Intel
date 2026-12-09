"""ice_client.py — Resilient Bidirectional Client: RepoIntel -> ICE (§Cognitive Bridge).

Allows RepoIntel to query and leverage ICE's executive and cognitive capabilities:
1. Evolving Project Model: active goals, intent kinds, clarity levels 1-4.
2. 8-Slot Intent Profile: problem, users, outcomes, scenarios, constraints, assumptions.
3. Competing Hypotheses, contradictions and research gaps.
4. Evidence Ingestion: pushes RepoIntel SAST/AST findings into ICE's investigation graph.
5. Progress Advice: checks goal clarity against code maturity without false-alarm fatigue.
6. Code-understanding guide (LearnHarness import, Socratic walkthrough).

Wire contract (FIX-ICE-01): every path below is ICE's real route, mounted under
``/api/v1`` in ``ICE-improved/ice/app/main.py``. Case-scoped resources live at
``/cases/{case_id}/...``. ICE case ids look like ``case_<12 hex>``; the
placeholder ids ``case_default`` / ``default`` / empty are resolved to a real
ICE case (``ICE_DEFAULT_CASE_ID``, or a case titled ``ICE_DEFAULT_CASE_TITLE``
that is created on first write).

Resilience rules (RepoIntel must never fail because ICE is unreachable):
- Transport errors open a short circuit breaker (``ICE_BREAKER_COOLDOWN`` s) so
  a dead ICE costs one connect attempt, not one per call, under load.
- Reads return deterministic fallbacks tagged ``"source": "offline_fallback"``.
- Writes (findings, events) that fail with a transport error or 5xx are
  appended to a durable JSONL outbox and replayed by ``flush_outbox()``;
  4xx rejections are reported, not queued (they would never succeed).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.utils.time import utc_now

logger = logging.getLogger("repointel.bridge.ice")

_ICE_URL = os.environ.get("ICE_URL", "http://localhost:8001")
_TIMEOUT = float(os.environ.get("ICE_TIMEOUT", "8.0"))
_BREAKER_COOLDOWN = float(os.environ.get("ICE_BREAKER_COOLDOWN", "5.0"))
# Separate, short connect timeout: on Windows a refused connect to a closed
# local port takes several seconds to fail, which a reachable ICE never needs.
_CONNECT_TIMEOUT = float(os.environ.get("ICE_CONNECT_TIMEOUT", "1.0"))
_OUTBOX_MAX = int(os.environ.get("ICE_OUTBOX_MAX", "10000"))
_DEFAULT_CASE_ID = os.environ.get("ICE_DEFAULT_CASE_ID", "").strip()
_DEFAULT_CASE_TITLE = os.environ.get("ICE_DEFAULT_CASE_TITLE", "RepoIntel workspace")
# "research": a repository case tracks goals, findings and improvements over
# time; ICE turns its high-priority gaps into SEARCH actions (code or web).
# "debug" expects a single incident with competing failure hypotheses.
_DEFAULT_CASE_TYPE = os.environ.get("ICE_DEFAULT_CASE_TYPE", "research")
# How long a "no such case yet" lookup is remembered for reads (avoids listing
# every ICE case on every placeholder read while no default case exists).
_CASE_MISS_TTL = float(os.environ.get("ICE_CASE_MISS_TTL", "30"))

# Placeholder case ids used throughout RepoIntel's tools/routes.
_CASE_ALIASES = {"", "case_default", "default", None}

# Status check (FIX-UI-STATUS): its own timeout, and above this latency ICE counts as "slow".
_STATUS_TIMEOUT = float(os.environ.get("ICE_STATUS_TIMEOUT", "6.0"))
_SLOW_MS = int(os.environ.get("ICE_SLOW_MS", "1500"))
_PROXY_TIMEOUT = float(os.environ.get("ICE_PROXY_TIMEOUT", "20.0"))

# Dashboard pass-through allow-list (FIX-UI-PROXY). Ids are [A-Za-z0-9_-] only: no dots or
# slashes, so nothing can climb out of the listed routes. Every pattern must match a real ICE
# route: tests/unit/test_ice_bridge_contract.py checks them against ICE's OpenAPI.
_ID = r"[A-Za-z0-9_-]+"
_PROXY_GET = [re.compile(p) for p in (
    r"/health", r"/health/ready", r"/autopilot", r"/cases", r"/mechanisms", r"/discovery/fields",
    r"/controls",
    rf"/cases/{_ID}",
    rf"/cases/{_ID}/(summary|evidence|claims|hypotheses|contradictions|gaps|state|suggestions|metrics"
    r"|actions|decisions|events|timeline|ach|briefing|goals|intent-profile|plan|trace|llm-usage"
    r"|predictions|calibration|perspectives|research-outline|proposed-edges|goal-edges|threads/debt"
    r"|consistency|introspection|trajectory|goal-reconciliation|workspace|causal-edges)",
    rf"/goals/{_ID}", rf"/goals/{_ID}/(maturity|dependencies)",
    rf"/hypotheses/{_ID}", rf"/hypotheses/{_ID}/(versions|graph)",
    rf"/evidence/{_ID}", rf"/evidence/{_ID}/(chain|credibility)",
    rf"/claims/{_ID}", rf"/actions/{_ID}", rf"/contradictions/{_ID}", rf"/gaps/{_ID}",
    rf"/decisions/{_ID}/attribution",
)]
_PROXY_POST = [re.compile(p) for p in (
    r"/autopilot/(step|pause|resume|run)",
    r"/autonomy",
    r"/controls",
    r"/controls/note",
    rf"/cases/{_ID}/observer/run",
    rf"/actions/{_ID}/(approve|reject|execute)",
    rf"/contradictions/{_ID}/resolve", rf"/gaps/{_ID}/resolve", rf"/predictions/{_ID}/resolve",
    rf"/proposed-edges/{_ID}/(accept|reject)",
    rf"/cases/{_ID}/(goals|ask|cycle|agent-note|research-questions)",
    rf"/goals/{_ID}/(revise|status|maturity/sync|decompose)",
    rf"/discovery/mechanisms/{_ID}/decision",
)]

# backend/app/core/bridge/ice_client.py -> parents[4] = repo root
_REPO_ROOT = Path(__file__).resolve().parents[4]


def _data_dir() -> Path:
    env = os.environ.get("REPOINTEL_DATA_DIR")
    return Path(env).resolve() if env else _REPO_ROOT / "data"


def _ice_dir() -> Optional[Path]:
    """ICE checkout used by the in-process LearnHarness fallback."""
    env = os.environ.get("ICE_DIR")
    candidates = [Path(env)] if env else []
    candidates.append(_REPO_ROOT.parent / "ICE-improved" / "ice")  # shared workspace sibling
    for c in candidates:
        if (c / "case_engine").is_dir():
            return c
    return None


def to_ice_severity(sev: Optional[str]) -> str:
    """Map RepoIntel severities (blocker/critical/major/minor/info) to ICE's scale."""
    s = (sev or "").lower()
    return {
        "blocker": "CRITICAL", "critical": "CRITICAL",
        "high": "HIGH", "major": "HIGH",
        "medium": "MEDIUM", "minor": "MEDIUM",
        "low": "LOW", "info": "LOW",
    }.get(s, (sev or "MEDIUM").upper())


def _jsonable(obj: Any) -> Any:
    """Round-trip through json with default=str so dataclasses/datetimes never break a request."""
    return json.loads(json.dumps(obj, default=str))


# ---------------------------------------------------------------------------
# Durable outbox
# ---------------------------------------------------------------------------

class _Outbox:
    """Append-only JSONL queue of writes that could not reach ICE."""

    def __init__(self, path: Optional[Path] = None, max_items: int = _OUTBOX_MAX):
        self._path = path
        self.max_items = max_items
        self._lock = threading.Lock()
        self._count: Optional[int] = None  # cached line count (this process's view)

    @property
    def path(self) -> Path:
        return self._path or (_data_dir() / "ice_outbox.jsonl")

    def _read(self) -> List[dict]:
        p = self.path
        if not p.exists():
            return []
        items = []
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                logger.warning("Dropping corrupt ICE outbox line")
        return items

    def _write(self, items: List[dict]) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("".join(json.dumps(i, default=str) + "\n" for i in items), encoding="utf-8")
        os.replace(tmp, p)

    def append(self, kind: str, payload: dict) -> str:
        item_id = f"obx_{uuid.uuid4().hex[:12]}"
        item = {"id": item_id, "kind": kind, "payload": payload, "queued_at": time.time()}
        line = json.dumps(item, default=str) + "\n"
        with self._lock:
            p = self.path
            p.parent.mkdir(parents=True, exist_ok=True)
            if self._count is None:
                self._count = len(self._read())
            with open(p, "a", encoding="utf-8") as f:
                f.write(line)
            self._count += 1
            # Enforce the bound: drop the oldest entries (logged, never silent).
            if self._count > self.max_items:
                items = self._read()
                dropped = max(0, len(items) - self.max_items)
                if dropped:
                    logger.warning("ICE outbox over %d items; dropping %d oldest",
                                   self.max_items, dropped)
                    items = items[dropped:]
                    self._write(items)
                self._count = len(items)
        return item_id

    def size(self) -> int:
        """Exact count (re-reads the file)."""
        with self._lock:
            self._count = len(self._read())
            return self._count

    def approx_size(self) -> int:
        """Cheap count for hot paths (status checks); exact on first use."""
        if self._count is None:
            return self.size()
        return self._count

    def drain(self, sender, limit: int = 500) -> Dict[str, Any]:
        """Replay up to ``limit`` items with ``sender(item) -> 'sent'|'retry'|'drop'``.

        The lock is not held during network replay; finished ids are removed
        from a fresh re-read afterwards, so items appended meanwhile survive.
        """
        with self._lock:
            snapshot = self._read()[:limit]
        done: set = set()
        sent = dropped = 0
        for item in snapshot:
            outcome = sender(item)
            if outcome == "sent":
                sent += 1
                done.add(item.get("id"))
            elif outcome == "drop":
                dropped += 1
                done.add(item.get("id"))
            else:
                break  # ICE went away mid-flush: stop hammering it.
        with self._lock:
            remaining = [i for i in self._read() if i.get("id") not in done]
            if done:
                self._write(remaining)
            self._count = len(remaining)
        return {"sent": sent, "dropped": dropped, "remaining": len(remaining)}


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class IceClient:
    """Client for RepoIntel to interact with ICE (Investigation Continuity Engine)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        outbox_path: Optional[Path] = None,
        breaker_cooldown: Optional[float] = None,
    ):
        url = (base_url or _ICE_URL).rstrip("/")
        self.base_url = url.removesuffix("/api/v1").rstrip("/")
        self.timeout = timeout if timeout is not None else _TIMEOUT
        self.connect_timeout = min(_CONNECT_TIMEOUT, self.timeout)
        self.breaker_cooldown = _BREAKER_COOLDOWN if breaker_cooldown is None else breaker_cooldown
        self.outbox = _Outbox(outbox_path)
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._sync_client: Optional[httpx.Client] = None
        self._sync_lock = threading.Lock()
        self._breaker_open_until = 0.0
        # Half-open state: after a trip, only one in-flight probe may test ICE;
        # concurrent callers short-circuit instead of each paying a connect timeout.
        self._probe_lock = threading.Lock()
        self._case_cache: Dict[str, str] = {}
        self._case_miss_until: Dict[str, float] = {}
        self._case_lock = threading.Lock()

    # ----------------------------------------------------------------- transport

    def _get_async_client(self) -> httpx.AsyncClient:
        # An AsyncClient is bound to the loop it was first used on; MCP tools
        # call asyncio.run() per request, so rebuild it when the loop changes.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self._timeout())
            self._client_loop = loop
        return self._client

    def _get_sync_client(self) -> httpx.Client:
        with self._sync_lock:
            if self._sync_client is None or self._sync_client.is_closed:
                self._sync_client = httpx.Client(
                    base_url=self.base_url,
                    timeout=self._timeout(),
                    limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
                )
            return self._sync_client

    def _timeout(self, total: Optional[float] = None) -> httpx.Timeout:
        t = total or self.timeout
        return httpx.Timeout(t, connect=min(self.connect_timeout, t))

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        if self._sync_client and not self._sync_client.is_closed:
            self._sync_client.close()

    @property
    def breaker_open(self) -> bool:
        return time.monotonic() < self._breaker_open_until

    def _admit(self) -> Tuple[bool, bool]:
        """(admitted, is_probe). Closed breaker admits everyone; half-open admits one probe."""
        until = self._breaker_open_until
        if until == 0.0:
            return True, False
        if time.monotonic() < until:
            return False, False
        if self._probe_lock.acquire(blocking=False):
            return True, True
        return False, False

    def _end_probe(self, is_probe: bool, reachable: bool) -> None:
        if not is_probe:
            return
        if reachable:
            self._breaker_open_until = 0.0
        self._probe_lock.release()

    def _trip(self, exc: Exception) -> None:
        self._breaker_open_until = time.monotonic() + self.breaker_cooldown
        logger.debug("ICE unreachable at %s (%s); breaker open %.1fs",
                     self.base_url, exc, self.breaker_cooldown)

    def reset_breaker(self) -> None:
        self._breaker_open_until = 0.0

    @staticmethod
    def _decode(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return None

    async def _arequest(self, method: str, path: str, *, params: Optional[dict] = None,
                        json_body: Any = None) -> Tuple[Optional[int], Any]:
        """Returns (status, body). status None == ICE unreachable (or breaker open)."""
        admitted, probe = self._admit()
        if not admitted:
            return None, None
        try:
            resp = await self._get_async_client().request(
                method, f"/api/v1{path}",
                params={k: v for k, v in (params or {}).items() if v is not None} or None,
                json=_jsonable(json_body) if json_body is not None else None,
            )
        except httpx.TransportError as exc:
            self._trip(exc)
            self._end_probe(probe, False)
            return None, None
        except Exception as exc:  # never let the bridge raise into a pipeline
            logger.debug("ICE request %s %s failed: %s", method, path, exc)
            self._end_probe(probe, False)
            return None, None
        self._end_probe(probe, True)
        if resp.status_code >= 400:
            logger.debug("ICE %s %s -> HTTP %s", method, path, resp.status_code)
        return resp.status_code, self._decode(resp)

    def _request(self, method: str, path: str, *, params: Optional[dict] = None,
                 json_body: Any = None, timeout: Optional[float] = None) -> Tuple[Optional[int], Any]:
        admitted, probe = self._admit()
        if not admitted:
            return None, None
        try:
            resp = self._get_sync_client().request(
                method, f"/api/v1{path}",
                params={k: v for k, v in (params or {}).items() if v is not None} or None,
                json=_jsonable(json_body) if json_body is not None else None,
                timeout=self._timeout(timeout),
            )
        except httpx.TransportError as exc:
            self._trip(exc)
            self._end_probe(probe, False)
            return None, None
        except Exception as exc:
            logger.debug("ICE request %s %s failed: %s", method, path, exc)
            self._end_probe(probe, False)
            return None, None
        self._end_probe(probe, True)
        if resp.status_code >= 400:
            logger.debug("ICE %s %s -> HTTP %s", method, path, resp.status_code)
        return resp.status_code, self._decode(resp)

    # -------------------------------------------------------------- case ids

    @staticmethod
    def is_placeholder_case(case_id: Optional[str]) -> bool:
        return case_id in _CASE_ALIASES

    def _case_title(self, repo_id: Optional[str]) -> str:
        return f"RepoIntel: {repo_id}" if repo_id else _DEFAULT_CASE_TITLE

    def resolve_case_id(self, case_id: Optional[str] = None, *, create: bool = False,
                        repo_id: Optional[str] = None) -> Optional[str]:
        """Map a placeholder case id to a real ICE case id (sync).

        Explicit ids pass through untouched. Returns None when no real case
        exists and ``create`` is False, or when ICE is unreachable.
        """
        if not self.is_placeholder_case(case_id):
            return case_id
        if _DEFAULT_CASE_ID and not repo_id:
            return _DEFAULT_CASE_ID
        title = self._case_title(repo_id)
        with self._case_lock:
            if title in self._case_cache:
                return self._case_cache[title]
            if not create and time.monotonic() < self._case_miss_until.get(title, 0.0):
                return None
            status, body = self._request("GET", "/cases", params={"limit": 1000})
            if status == 200 and isinstance(body, list):
                for c in body:
                    if c.get("title") == title and c.get("status") not in ("resolved", "abandoned"):
                        self._case_cache[title] = c["case_id"]
                        return c["case_id"]
            if not create or status is None:
                if status is not None:
                    self._case_miss_until[title] = time.monotonic() + _CASE_MISS_TTL
                return None
            status, body = self._request("POST", "/cases", json_body={
                "title": title,
                "objective": (
                    f"Track and investigate code-intelligence findings reported by RepoIntel"
                    f"{' for repository ' + repo_id if repo_id else ''}."
                ),
                "case_type": _DEFAULT_CASE_TYPE,
            }, timeout=max(self.timeout, 20.0))
            if status in (200, 201) and isinstance(body, dict) and body.get("case_id"):
                self._case_cache[title] = body["case_id"]
                self._case_miss_until.pop(title, None)
                logger.info("Created ICE case %s (%s)", body["case_id"], title)
                return body["case_id"]
            return None

    async def aresolve_case_id(self, case_id: Optional[str] = None, *, create: bool = False,
                               repo_id: Optional[str] = None) -> Optional[str]:
        if not self.is_placeholder_case(case_id):
            return case_id
        if _DEFAULT_CASE_ID and not repo_id:
            return _DEFAULT_CASE_ID
        # Fast path without a thread hop: cached hit, or a remembered miss for reads.
        title = self._case_title(repo_id)
        if title in self._case_cache:
            return self._case_cache[title]
        if not create and time.monotonic() < self._case_miss_until.get(title, 0.0):
            return None
        if self.breaker_open:
            return None
        # Resolution needs the network: run the sync path off the event loop.
        return await asyncio.to_thread(self.resolve_case_id, case_id, create=create, repo_id=repo_id)

    def case_for_repo(self, repo_id: str, create: bool = True) -> Optional[str]:
        """The ICE case that collects one repository's findings ('RepoIntel: <repo_id>')."""
        return self.resolve_case_id(None, create=create, repo_id=repo_id)

    # ------------------------------------------------------- 1. status

    def _status_payload(self, status: Optional[int], body: Any) -> Dict[str, Any]:
        base = {
            "base_url": self.base_url,
            "outbox_pending": self.outbox.approx_size(),
            "breaker_open": self.breaker_open,
        }
        if status == 200:
            return {"connected": True, **base, "details": body}
        return {
            **base,
            "connected": False,
            "mode": "offline_resilient_fallback",
            "http_status": status,
            "message": "ICE server is not reachable on ICE_URL. Using local fallback.",
        }

    async def get_status(self) -> Dict[str, Any]:
        """Check ICE and say *how* it is: working, slow, busy (accepts but does not answer) or down.

        FIX-UI-STATUS: the dashboard said "ICE offline" while ICE was up but saturated (100 % CPU,
        /health 0.1-10 s, our 8 s timeout tripped the breaker). This check bypasses the breaker so
        the answer is always fresh, measures latency and tells a read timeout (process alive, busy)
        from a refused connection (process not running). A success closes the breaker early.
        """
        t0 = time.monotonic()
        status: Optional[int] = None
        body: Any = None
        failure: Optional[str] = None
        try:
            resp = await self._get_async_client().get(
                "/api/v1/health", timeout=self._timeout(_STATUS_TIMEOUT))
            status, body = resp.status_code, self._decode(resp)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            failure = "not_running"
            self._trip(exc)
        except httpx.TimeoutException as exc:
            failure = "not_answering"
            self._trip(exc)
        except httpx.TransportError as exc:
            failure = "transport_error"
            self._trip(exc)
        except Exception as exc:  # never raise into the dashboard
            failure = "error"
            logger.debug("ICE status check failed: %s", exc)
        latency_ms = round((time.monotonic() - t0) * 1000)
        if status == 200:
            self.reset_breaker()
            state = "working" if latency_ms <= _SLOW_MS else "slow"
        elif failure == "not_answering":
            state = "busy"
        elif status is not None:
            state, failure = "error", f"http_{status}"
        else:
            state = "down"
        payload = self._status_payload(status, body)
        payload.update(state=state, latency_ms=latency_ms, failure=failure,
                       checked_at=utc_now().isoformat(timespec="seconds"),
                       slow_threshold_ms=_SLOW_MS, breaker_open=self.breaker_open)
        return payload

    # ------------------------------------------------------- dashboard pass-through
    def proxy_allowed(self, method: str, path: str) -> bool:
        pats = _PROXY_GET if method == "GET" else _PROXY_POST if method == "POST" else ()
        return any(p.fullmatch(path) for p in pats)

    async def aproxy(self, method: str, path: str, *, params: Optional[dict] = None,
                     json_body: Any = None, timeout: Optional[float] = None) -> Tuple[Optional[int], Any]:
        """Forward one allow-listed dashboard call to ICE: (status, body); status None = unreachable.

        Only paths on _PROXY_GET / _PROXY_POST pass; everything else is refused before any network
        call. Writes that fail in transit are NOT queued: the user is looking at the screen and is
        told it did not happen (fallback rule 3: never reported as done).
        """
        if not self.proxy_allowed(method, path):
            return 403, {"detail": f"{method} {path} is not exposed to the dashboard"}
        admitted, probe = self._admit()
        if not admitted:
            return None, None
        try:
            resp = await self._get_async_client().request(
                method, f"/api/v1{path}",
                params={k: v for k, v in (params or {}).items() if v is not None} or None,
                json=_jsonable(json_body) if json_body is not None else None,
                timeout=self._timeout(timeout or _PROXY_TIMEOUT),
            )
        except httpx.TransportError as exc:
            self._trip(exc)
            self._end_probe(probe, False)
            return None, None
        except Exception as exc:
            logger.debug("ICE proxy %s %s failed: %s", method, path, exc)
            self._end_probe(probe, False)
            return None, None
        self._end_probe(probe, True)
        return resp.status_code, self._decode(resp)

    def sync_get_status(self) -> Dict[str, Any]:
        status, body = self._request("GET", "/health")
        return self._status_payload(status, body)

    # ------------------------------------------------------- 2. goals & intent

    @staticmethod
    def _fallback_goals(case_id: Optional[str]) -> List[Dict[str, Any]]:
        return [{
            "goal_id": "goal_default_core",
            "case_id": case_id or "case_default",
            "statement": "Develop and maintain secure, reliable codebase architecture.",
            "kind": "goal",
            "clarity_level": 3,
            "clarity": "partially specified project",
            "origin": "repo_observation",
            "status": "active",
            "source": "offline_fallback",
        }]

    async def get_active_goals(self, case_id: Optional[str] = "case_default",
                               kind: Optional[str] = None) -> List[Dict[str, Any]]:
        """Active (non-superseded) project goals with intent kinds and clarity levels."""
        cid = await self.aresolve_case_id(case_id)
        if cid:
            status, body = await self._arequest(
                "GET", f"/cases/{cid}/goals", params={"kind": kind, "include_superseded": "false"})
            if status == 200 and isinstance(body, list):
                return body
        return self._fallback_goals(case_id)

    def sync_get_active_goals(self, case_id: Optional[str] = "case_default",
                              kind: Optional[str] = None) -> List[Dict[str, Any]]:
        cid = self.resolve_case_id(case_id)
        if cid:
            status, body = self._request(
                "GET", f"/cases/{cid}/goals", params={"kind": kind, "include_superseded": "false"})
            if status == 200 and isinstance(body, list):
                return body
        return self._fallback_goals(case_id)

    @staticmethod
    def _fallback_intent(case_id: Optional[str]) -> Dict[str, Any]:
        return {
            "case_id": case_id,
            "status": "offline_fallback",
            "source": "offline_fallback",
            "slots": {
                "problem": "Repository intelligence and evidence-grounded AST reasoning",
                "users": "Software engineers, security analysts, and AI development agents",
                "outcomes": "Deterministic code graph exploration, vulnerability triage, and blast radius calculation",
                "constraints": "Sub-second AST traversals, zero memory leaks, local execution without mandatory GPU",
            },
        }

    async def get_intent_profile(self, case_id: Optional[str] = "case_default") -> Dict[str, Any]:
        """The 8-slot intent profile (problem, users, outcomes, scenarios, constraints...)."""
        cid = await self.aresolve_case_id(case_id)
        if cid:
            status, body = await self._arequest("GET", f"/cases/{cid}/intent-profile")
            if status == 200 and isinstance(body, dict):
                return body
        return self._fallback_intent(case_id)

    def sync_get_intent_profile(self, case_id: Optional[str] = "case_default") -> Dict[str, Any]:
        cid = self.resolve_case_id(case_id)
        if cid:
            status, body = self._request("GET", f"/cases/{cid}/intent-profile")
            if status == 200 and isinstance(body, dict):
                return body
        return self._fallback_intent(case_id)

    # ------------------------------------------------ 3. hypotheses, gaps, ...

    async def _case_list(self, case_id, suffix, params=None) -> List[Dict[str, Any]]:
        cid = await self.aresolve_case_id(case_id)
        if cid:
            status, body = await self._arequest("GET", f"/cases/{cid}/{suffix}", params=params)
            if status == 200 and isinstance(body, list):
                return body
        return []

    def _sync_case_list(self, case_id, suffix, params=None) -> List[Dict[str, Any]]:
        cid = self.resolve_case_id(case_id)
        if cid:
            status, body = self._request("GET", f"/cases/{cid}/{suffix}", params=params)
            if status == 200 and isinstance(body, list):
                return body
        return []

    async def get_hypotheses(self, case_id: Optional[str] = "case_default",
                             status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Competing hypotheses being investigated in ICE."""
        return await self._case_list(case_id, "hypotheses", {"status": status})

    def sync_get_hypotheses(self, case_id: Optional[str] = "case_default",
                            status: Optional[str] = None) -> List[Dict[str, Any]]:
        return self._sync_case_list(case_id, "hypotheses", {"status": status})

    async def get_research_gaps(self, case_id: Optional[str] = "case_default") -> List[Dict[str, Any]]:
        """Open information gaps for the case."""
        return await self._case_list(case_id, "gaps")

    def sync_get_research_gaps(self, case_id: Optional[str] = "case_default") -> List[Dict[str, Any]]:
        return self._sync_case_list(case_id, "gaps")

    async def get_contradictions(self, case_id: Optional[str] = "case_default",
                                 status: Optional[str] = "active") -> List[Dict[str, Any]]:
        return await self._case_list(case_id, "contradictions", {"status": status})

    async def get_case_summary(self, case_id: Optional[str] = "case_default") -> Optional[Dict[str, Any]]:
        cid = await self.aresolve_case_id(case_id)
        if cid:
            status, body = await self._arequest("GET", f"/cases/{cid}/summary")
            if status == 200 and isinstance(body, dict):
                return body
        return None

    async def get_investigation_context(self, case_id: Optional[str] = "case_default") -> Dict[str, Any]:
        """Summary + hypotheses + contradictions + gaps + suggestions in one call (concurrent)."""
        cid = await self.aresolve_case_id(case_id)
        if not cid:
            return {"case_id": case_id, "connected": False, "source": "offline_fallback",
                    "summary": None, "hypotheses": [], "contradictions": [], "gaps": [],
                    "suggestions": []}
        summary, hyps, contras, gaps, sugg = await asyncio.gather(
            self.get_case_summary(cid), self.get_hypotheses(cid), self.get_contradictions(cid),
            self.get_research_gaps(cid), self._case_list(cid, "suggestions"),
        )
        return {"case_id": cid, "connected": summary is not None, "summary": summary,
                "hypotheses": hyps, "contradictions": contras, "gaps": gaps, "suggestions": sugg}

    # -------------------------------------------- 4. advice & code maturity

    async def advise_next_step(self, statement: str, clarity_level: int = 2,
                               case_id: str = "case_default") -> Dict[str, Any]:
        """Ask ICE for actionable next steps combining goal clarity with code reality."""
        payload = {"statement": statement, "clarity_level": clarity_level, "case_id": case_id}
        status, body = await self._arequest("POST", "/repointel/advise", json_body=payload)
        if status == 200 and isinstance(body, dict):
            return body
        # SQLite I/O: keep it off the event loop.
        return await asyncio.to_thread(self._local_advise_fallback, statement, clarity_level)

    def sync_advise_next_step(self, statement: str, clarity_level: int = 2,
                              case_id: str = "case_default") -> Dict[str, Any]:
        payload = {"statement": statement, "clarity_level": clarity_level, "case_id": case_id}
        status, body = self._request("POST", "/repointel/advise", json_body=payload)
        if status == 200 and isinstance(body, dict):
            return body
        return self._local_advise_fallback(statement, clarity_level)

    def _local_advise_fallback(self, statement: str, clarity_level: int) -> Dict[str, Any]:
        """Deterministic advice generator combining goal clarity with code reality."""
        candidate_symbols: List[str] = []
        callers_found: List[str] = []
        code_maturity = "no_candidate"

        db_path = _data_dir() / "repointel.db"
        if db_path.exists():
            try:
                uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=5)
                try:
                    cur = conn.cursor()
                    raw_words = re.findall(r"[a-z0-9_]{3,}", statement.lower())
                    stop_words = {"the", "and", "for", "with", "must", "should", "will", "all", "project", "system"}
                    keywords = [w for w in raw_words if w not in stop_words][:3]
                    for kw in keywords:
                        cur.execute(
                            "SELECT qualified_name FROM nodes WHERE qualified_name LIKE ? LIMIT 3",
                            (f"%{kw}%",),
                        )
                        candidate_symbols.extend(r[0] for r in cur.fetchall())
                    candidate_symbols = list(dict.fromkeys(candidate_symbols))[:5]
                    if candidate_symbols:
                        code_maturity = "candidate"
                        for sym in candidate_symbols[:2]:
                            cur.execute(
                                "SELECT source FROM edges WHERE target = ? AND relation = 'calls' LIMIT 3",
                                (sym,),
                            )
                            callers_found.extend(r[0] for r in cur.fetchall())
                        callers_found = list(dict.fromkeys(callers_found))[:5]
                        if callers_found:
                            code_maturity = "connected"
                finally:
                    conn.close()
            except Exception as exc:
                logger.debug("Local SQLite check in advise fallback failed: %s", exc)

        actions = []
        if clarity_level <= 2:
            status_note = "Early/exploratory goal (Clarity 1-2). Missing callers/tests are EXPECTED, not defects."
            actions.append(f"Define schema / interface contracts for '{statement}'.")
            actions.append("Draft intent open questions to confirm edge cases before building implementations.")
        elif clarity_level == 3:
            status_note = "Partially specified goal (Clarity 3). Implement candidate functions and connect to routes."
            actions.append(f"Scaffold candidate classes and functions implementing '{statement}'.")
            actions.append("Wire functions into router dispatchers.")
        else:
            status_note = "Defined engineering objective (Clarity 4). High rigor required."
            actions.append("Ensure automated tests assert invariants and performance thresholds.")
            actions.append("Validate input sanitization and error handling.")

        return {
            "goal": statement,
            "clarity_level": clarity_level,
            "code_maturity": code_maturity,
            "status_diagnosis": status_note,
            "recommended_actions": actions,
            "candidate_symbols": candidate_symbols,
            "callers_found": callers_found,
            "source": "repointel_knowledge_base",
        }

    # ------------------------------------- 5. findings -> ICE evidence graph

    @staticmethod
    def _finding_evidence(finding: Dict[str, Any], repo_id: Optional[str]) -> Dict[str, Any]:
        finding = _jsonable(finding or {})
        sev = to_ice_severity(finding.get("severity"))
        fpath = finding.get("file_path", "?")
        line = finding.get("line_start", 0)
        content = (
            f"[{sev}] {finding.get('rule_id', 'finding')} in {fpath}:{line}\n"
            f"{finding.get('message', '')}"
        ).strip()
        return {
            "content": content,
            "evidence_type": "TOOL_RESULT",
            "source_type": "TOOL",
            "source_uri": f"repointel://{repo_id or finding.get('repo_id') or 'default'}/{fpath}:{line}",
            "metadata": {"tool": "repointel", "repo_id": repo_id, "finding": finding},
        }

    def _send_evidence(self, case_id: Optional[str], repo_id: Optional[str],
                       body: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """Deliver one evidence payload. Returns (outcome, response) with outcome sent|retry|drop."""
        cid = self.resolve_case_id(case_id, create=True, repo_id=repo_id)
        if not cid:
            return "retry", {}
        status, resp = self._request(
            "POST",
            f"/cases/{cid}/evidence",
            json_body=body,
            timeout=max(self.timeout, 20.0),
        )
        if status in (200, 201) and isinstance(resp, dict):
            return "sent", {**resp, "status": "ingested", "case_id": cid}
        if status is None or status >= 500 or status == 429:
            return "retry", {}
        return "drop", {"status": "rejected", "http_status": status, "detail": resp, "case_id": cid}

    def sync_ingest_finding(self, finding: Dict[str, Any], case_id: Optional[str] = "case_default",
                            repo_id: Optional[str] = None) -> Dict[str, Any]:
        """Push a RepoIntel finding into ICE as TOOL_RESULT evidence (queued if ICE is down)."""
        body = self._finding_evidence(finding, repo_id)
        outcome, resp = self._send_evidence(case_id, repo_id, body)
        if outcome == "sent":
            return resp
        if outcome == "drop":
            return resp
        obx = self.outbox.append("evidence", {"case_id": case_id, "repo_id": repo_id, "body": body})
        return {
            "status": "queued_offline",
            "outbox_id": obx,
            "finding_id": (finding or {}).get("id") or (finding or {}).get("rule_id"),
            "case_id": case_id,
            "content": body["content"],
        }

    async def ingest_finding(self, finding: Dict[str, Any], case_id: Optional[str] = "case_default",
                             repo_id: Optional[str] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(self.sync_ingest_finding, finding, case_id, repo_id)

    def sync_ingest_findings(self, findings: List[Dict[str, Any]], case_id: Optional[str] = None,
                             repo_id: Optional[str] = None, limit: int = 200) -> Dict[str, Any]:
        """Batch ingest; resolves the case once and stops hitting ICE once it is down."""
        results = {"ingested": 0, "queued_offline": 0, "rejected": 0, "skipped_over_limit": 0}
        for i, f in enumerate(findings):
            if i >= limit:
                results["skipped_over_limit"] = len(findings) - limit
                break
            r = self.sync_ingest_finding(f, case_id=case_id, repo_id=repo_id)
            key = r.get("status")
            results[key if key in results else "rejected"] += 1
        return results

    # ------------------------------------------------- events (webhook)

    def sync_emit_repointel_event(
        self,
        event_type: str,
        repo_id: str = "default",
        file_path: Optional[str] = None,
        symbol: Optional[str] = None,
        finding_id: Optional[str] = None,
        severity: Optional[str] = None,
        details: Optional[dict] = None,
        case_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Emit an event to ICE's webhook (POST /api/v1/repointel/event).

        ``case_id`` is forwarded only when it is a real id; ICE then persists
        HIGH/CRITICAL findings and test failures as case evidence.
        """
        payload = {
            "event_type": event_type,
            "repo_id": repo_id,
            "file_path": file_path,
            "symbol": symbol,
            "finding_id": finding_id,
            "severity": to_ice_severity(severity) if severity else None,
            "details": details or {},
            "case_id": None if self.is_placeholder_case(case_id) else case_id,
        }
        status, body = self._request("POST", "/repointel/event", json_body=payload)
        if status == 200 and isinstance(body, dict):
            return body
        if status is not None and 400 <= status < 500 and status != 429:
            return {"event_emitted": event_type, "status": "rejected", "http_status": status,
                    "detail": body, "repo_id": repo_id}
        obx = self.outbox.append("event", payload)
        return {"event_emitted": event_type, "status": "queued_offline",
                "outbox_id": obx, "repo_id": repo_id}

    async def emit_repointel_event(self, event_type: str, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self.sync_emit_repointel_event, event_type, **kwargs)

    # ------------------------------------------- goals & research (dashboard)

    def _ok(self, status, body, what: str):
        if status is None:
            raise ConnectionError("ICE is unreachable")
        if status >= 400:
            detail = body.get("detail") if isinstance(body, dict) else body
            raise ValueError(f"ICE rejected {what} (HTTP {status}): {detail}")
        return body

    def repo_case(self, repo_name: str, create: bool = False) -> Optional[str]:
        """The ICE case for one repository ("RepoIntel: <repo_name>")."""
        return self.resolve_case_id(None, create=create, repo_id=repo_name)

    def list_goals_with_maturity(self, case_id: str) -> List[Dict[str, Any]]:
        status, body = self._request("GET", f"/cases/{case_id}/goals",
                                     params={"include_superseded": "false"})
        goals = self._ok(status, body, "goal listing") or []
        for g in goals:
            s2, m = self._request("GET", f"/goals/{g['goal_id']}/maturity")
            g["latest_maturity"] = m if s2 == 200 and isinstance(m, dict) else None
        return goals

    def create_goal(self, case_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        status, body = self._request("POST", f"/cases/{case_id}/goals", json_body=payload)
        return self._ok(status, body, "goal creation")

    def set_goal_status(self, goal_id: str, status: str, note: str = "") -> Dict[str, Any]:
        """satisfied / abandoned / active / exploring — ICE keeps the goal in its
        history (no hard delete); abandoned goals drop out of active lists."""
        status_code, body = self._request("POST", f"/goals/{goal_id}/status",
                                          json_body={"status": status, "decided_by": "user", "note": note})
        return self._ok(status_code, body, "goal status")

    def sync_goal_maturity(self, goal_id: str, repo: Optional[str]) -> Dict[str, Any]:
        # A maturity check runs goal decomposition, semantic search and graph
        # queries; on a busy laptop it measured ~3 min, so 60 s made RepoIntel
        # report "ICE is unreachable" while ICE was still working.
        status, body = self._request("POST", f"/goals/{goal_id}/maturity/sync", params={"repo": repo},
                                     timeout=max(self.timeout, float(os.getenv("ICE_SYNC_TIMEOUT", "300"))))
        return self._ok(status, body, "maturity sync")

    def web_research(self, case_id: str, query: str, include_github: bool = False,
                     max_results: int = 3) -> Dict[str, Any]:
        status, body = self._request(
            "POST", f"/cases/{case_id}/evidence/web-research",
            json_body={"query": query, "include_github": include_github,
                       "max_results": max_results, "ingest": True},
            timeout=max(self.timeout, 120.0))
        return self._ok(status, body, "web research")

    # ------------------------------------------------------- outbox control

    def _replay(self, item: dict) -> str:
        kind, p = item.get("kind"), item.get("payload", {})
        if kind == "evidence":
            outcome, _ = self._send_evidence(p.get("case_id"), p.get("repo_id"), p.get("body", {}))
            return outcome
        if kind == "event":
            status, _ = self._request("POST", "/repointel/event", json_body=p)
            if status == 200:
                return "sent"
            if status is not None and 400 <= status < 500 and status != 429:
                return "drop"
            return "retry"
        logger.warning("Unknown ICE outbox item kind %r dropped", kind)
        return "drop"

    def flush_outbox(self, limit: int = 500) -> Dict[str, Any]:
        """Replay queued writes. Safe to call repeatedly; stops at the first transport failure."""
        status, _ = self._request("GET", "/health")
        if status != 200:
            return {"connected": False, "sent": 0, "dropped": 0, "remaining": self.outbox.size()}
        return {"connected": True, **self.outbox.drain(self._replay, limit=limit)}

    def outbox_status(self) -> Dict[str, Any]:
        return {"path": str(self.outbox.path), "pending": self.outbox.size(),
                "max_items": self.outbox.max_items, "breaker_open": self.breaker_open}

    # ------------------------------ 6. LearnHarness & Socratic guidance

    def sync_import_learnharness(self, data_dir: Optional[str] = None,
                                 max_sessions: int = 5) -> Dict[str, Any]:
        """Synchronize external LearnHarness sessions into ICE (HTTP, then in-process fallback)."""
        status, body = self._request("POST", "/guide/import-learnharness",
                                     json_body={"data_dir": data_dir, "max_sessions": max_sessions},
                                     timeout=max(self.timeout, 30.0))
        if status == 200 and isinstance(body, dict):
            return body

        ice_dir = _ice_dir()
        if ice_dir is not None:
            code = (
                "import sys, json; sys.path.insert(0, sys.argv[1]); "
                "from case_engine.code_understanding import CodeUnderstandingEngine; "
                "d = None if sys.argv[2] == '' else sys.argv[2]; "
                "print(json.dumps(CodeUnderstandingEngine().read_external_learnharness("
                "data_dir=d, max_sessions=int(sys.argv[3])), default=str))"
            )
            try:
                res = subprocess.run(
                    [sys.executable, "-c", code, str(ice_dir), data_dir or "", str(int(max_sessions))],
                    capture_output=True, text=True, timeout=60, cwd=str(ice_dir),
                )
                if res.returncode == 0 and res.stdout.strip():
                    out = json.loads(res.stdout.strip().splitlines()[-1])
                    out.setdefault("source", "ice_code_understanding_local")
                    return out
                logger.debug("Local CodeUnderstandingEngine failed: %s", res.stderr[-500:])
            except Exception as exc:
                logger.debug("Local CodeUnderstandingEngine subprocess failed: %s", exc)

        return {
            "available": False,
            "sessions_imported": 0,
            "message": "ICE is unreachable and no local ICE checkout was found (set ICE_DIR).",
            "source": "offline_fallback",
        }

    def sync_get_socratic_walkthrough(self, topic: str, case_id: str = "case_default") -> Dict[str, Any]:
        """Progressive Socratic walkthrough and architecture diagram from ICE."""
        status, body = self._request("POST", "/guide/walkthrough",
                                     json_body={"topic": topic, "case_id": case_id},
                                     timeout=max(self.timeout, 30.0))
        if status == 200 and isinstance(body, dict):
            return body
        return {
            "topic": topic,
            "case_id": case_id,
            "ladder_step": "R0_Attention",
            "prompt": f"Focus attention on the core architectural invariants of '{topic}'.",
            "hints": ["Examine data flow across component boundaries.", "Check state mutability guarantees."],
            "source": "socratic_fallback",
        }


_global_ice_client: Optional[IceClient] = None
_global_lock = threading.Lock()


def get_ice_client() -> IceClient:
    """Singleton getter for the RepoIntel -> ICE bridge client."""
    global _global_ice_client
    if _global_ice_client is None:
        with _global_lock:
            if _global_ice_client is None:
                _global_ice_client = IceClient()
    return _global_ice_client
