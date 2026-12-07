"""test_ice_bridge_contract.py — RepoIntel -> ICE wire contract, resilience and load (FIX-ICE-*).

Uses an in-memory fake ICE (httpx.MockTransport) so it needs no running server.
The contract test additionally loads ICE's real FastAPI app in a subprocess (the
two projects both use the top-level package name ``app``) and asserts that every
(method, path) the client emits exists in ICE's OpenAPI schema.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.bridge.ice_client import IceClient, to_ice_severity  # noqa: E402
from app.core.mcp.ice_bridge import IceBridge  # noqa: E402

ICE_DIR = Path(__file__).resolve().parents[4] / "ICE-improved" / "ice"
CASE_RE = re.compile(r"case_[0-9a-f]{12}")


# --------------------------------------------------------------------------- fake ICE

class FakeIce:
    """Minimal stand-in for ICE's REST surface. Records every request."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[tuple[str, dict]] = []
        self.cases: list[dict] = []
        self.evidence: dict[str, list] = {}
        self.down = False
        self.db_down = False
        self.attempts = 0
        self.lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.attempts += 1
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        with self.lock:
            self.calls.append((method, path))
            if body is not None:
                self.bodies.append((path, body))
        p = path.removeprefix("/api/v1")
        if p == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if p == "/cases" and method == "GET":
            return httpx.Response(200, json=list(self.cases))
        if p == "/cases" and method == "POST":
            if self.db_down:
                return httpx.Response(503, json={"code": "DATABASE_UNAVAILABLE"})
            with self.lock:
                cid = f"case_{len(self.cases):012x}"
                self.cases.append({"case_id": cid, "title": body["title"], "status": "open"})
            return httpx.Response(201, json=self.cases[-1])
        m = re.fullmatch(r"/cases/(case_[0-9a-f]{12})/(\w[\w-]*)", p)
        if m:
            cid, res = m.groups()
            if cid not in {c["case_id"] for c in self.cases}:
                return httpx.Response(404, json={"code": "CASE_NOT_FOUND"})
            if res == "evidence" and method == "POST":
                if self.db_down:
                    return httpx.Response(503, json={"code": "DATABASE_UNAVAILABLE"})
                with self.lock:
                    ev = {"evidence_id": f"ev_{len(self.evidence.get(cid, []))}", **body}
                    self.evidence.setdefault(cid, []).append(ev)
                return httpx.Response(201, json=ev)
            if res == "summary":
                return httpx.Response(200, json={"case_id": cid})
            if res == "intent-profile":
                return httpx.Response(200, json={"case_id": cid, "slots": {}})
            if res == "investigate":
                return httpx.Response(200, json={"case_id": cid})
            if res == "ach":
                return httpx.Response(200, json={"matrix": []})
            return httpx.Response(200, json=[])
        if p in ("/repointel/advise", "/repointel/event", "/guide/walkthrough", "/guide/import-learnharness"):
            return httpx.Response(200, json={"ok": True, "source": "fake_ice", **(body or {})})
        return httpx.Response(404, json={"detail": "Not Found"})


class MockClient(IceClient):
    def __init__(self, fake: FakeIce, tmp_path: Path, **kw):
        super().__init__(base_url="http://ice.test", outbox_path=tmp_path / "outbox.jsonl", **kw)
        self._fake = fake

    def _get_sync_client(self):
        if self._sync_client is None:
            self._sync_client = httpx.Client(base_url=self.base_url,
                                             transport=httpx.MockTransport(self._fake.handler))
        return self._sync_client

    def _get_async_client(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._client is None or self._client_loop is not loop:
            self._client = httpx.AsyncClient(base_url=self.base_url,
                                             transport=httpx.MockTransport(self._fake.handler))
            self._client_loop = loop
        return self._client


@pytest.fixture
def fake():
    return FakeIce()


@pytest.fixture
def client(fake, tmp_path):
    return MockClient(fake, tmp_path, breaker_cooldown=60.0)


FINDING = {"id": "F1", "rule_id": "sql-injection", "severity": "critical",
           "file_path": "app/db.py", "line_start": 12, "message": "raw SQL"}


# --------------------------------------------------------------------------- URL handling

@pytest.mark.parametrize("url,expected", [
    ("http://localhost:8001", "http://localhost:8001"),
    ("http://localhost:8001/", "http://localhost:8001"),
    ("http://localhost:8001/api/v1", "http://localhost:8001"),
    ("http://ice.internal:8011/api/v1/", "http://ice.internal:8011"),
])
def test_base_url_normalisation_keeps_port(url, expected):
    # Regression: str.rstrip("/api/v1") turned :8001 into :800.
    assert IceClient(base_url=url).base_url == expected
    assert IceBridge(base_url=url).base_url == expected


def test_severity_mapping():
    assert to_ice_severity("blocker") == "CRITICAL"
    assert to_ice_severity("critical") == "CRITICAL"
    assert to_ice_severity("major") == "HIGH"
    assert to_ice_severity("minor") == "MEDIUM"
    assert to_ice_severity("info") == "LOW"
    assert to_ice_severity("HIGH") == "HIGH"


# --------------------------------------------------------------------------- routes & cases

def test_reads_use_case_scoped_routes(client, fake):
    fake.cases.append({"case_id": "case_00000000abcd", "title": "x", "status": "open"})
    cid = "case_00000000abcd"
    client.sync_get_active_goals(case_id=cid, kind="goal")
    client.sync_get_hypotheses(case_id=cid, status="active")
    client.sync_get_research_gaps(case_id=cid)
    client.sync_get_intent_profile(case_id=cid)
    paths = [p for _, p in fake.calls]
    assert f"/api/v1/cases/{cid}/goals" in paths
    assert f"/api/v1/cases/{cid}/hypotheses" in paths
    assert f"/api/v1/cases/{cid}/gaps" in paths
    assert f"/api/v1/cases/{cid}/intent-profile" in paths
    assert not any(p in ("/api/v1/goals", "/api/v1/hypotheses", "/api/v1/gaps") for p in paths)


def test_placeholder_case_read_never_creates(client, fake):
    goals = client.sync_get_active_goals(case_id="case_default")
    assert goals[0]["source"] == "offline_fallback"
    assert ("POST", "/api/v1/cases") not in fake.calls


def test_ingest_creates_case_once_and_attributes_tool_source(client, fake):
    r1 = client.sync_ingest_finding(FINDING, case_id="case_default")
    r2 = client.sync_ingest_finding({**FINDING, "id": "F2"}, case_id="case_default")
    assert r1["status"] == r2["status"] == "ingested"
    assert r1["case_id"] == r2["case_id"]
    assert fake.calls.count(("POST", "/api/v1/cases")) == 1  # cached afterwards
    body = next(b for p, b in fake.bodies if p.endswith("/evidence"))
    assert body["evidence_type"] == "TOOL_RESULT"
    assert body["source_type"] == "TOOL"
    assert body["source_uri"].startswith("repointel://")
    assert body["content"].startswith("[CRITICAL]")


def test_repo_scoped_cases_are_separate(client, fake):
    a = client.sync_ingest_finding(FINDING, case_id=None, repo_id="repo-a")
    b = client.sync_ingest_finding(FINDING, case_id=None, repo_id="repo-b")
    assert a["case_id"] != b["case_id"]
    assert {c["title"] for c in fake.cases} == {"RepoIntel: repo-a", "RepoIntel: repo-b"}


def test_explicit_unknown_case_is_rejected_not_queued(client, fake):
    r = client.sync_ingest_finding(FINDING, case_id="case_ffffffffffff")
    assert r["status"] == "rejected" and r["http_status"] == 404
    assert client.outbox.size() == 0


def test_non_json_finding_values_do_not_break_requests(client, fake):
    import datetime
    r = client.sync_ingest_finding({**FINDING, "detected_at": datetime.datetime.now(),
                                    "path": Path("x/y.py")}, case_id="case_default")
    assert r["status"] == "ingested"


# --------------------------------------------------------------------------- breaker & outbox

def test_breaker_limits_attempts_when_ice_is_down(client, fake):
    fake.down = True
    for _ in range(25):
        client.sync_get_status()
    # Only the first call reaches the transport; the rest short-circuit.
    assert fake.attempts == 1
    assert client.breaker_open
    assert client.sync_get_status()["connected"] is False


def test_offline_writes_are_durable_and_replayed(client, fake):
    fake.down = True
    r = client.sync_ingest_finding(FINDING, case_id="case_default")
    e = client.sync_emit_repointel_event("FindingDetected", severity="critical", finding_id="F1")
    assert r["status"] == "queued_offline" and e["status"] == "queued_offline"
    assert client.outbox.size() == 2

    fake.down = False
    client.reset_breaker()
    res = client.flush_outbox()
    assert res == {"connected": True, "sent": 2, "dropped": 0, "remaining": 0}
    assert sum(len(v) for v in fake.evidence.values()) == 1
    assert ("POST", "/api/v1/repointel/event") in fake.calls


def test_5xx_is_retryable_4xx_is_dropped(client, fake):
    fake.db_down = True
    r = client.sync_ingest_finding(FINDING, case_id="case_default")
    assert r["status"] == "queued_offline"
    fake.db_down = False
    # Poison item: explicit case id that ICE does not know -> 404 -> dropped on replay.
    client.outbox.append("evidence", {"case_id": "case_eeeeeeeeeeee", "repo_id": None,
                                      "body": {"content": "x", "evidence_type": "TOOL_RESULT"}})
    res = client.flush_outbox()
    assert res["sent"] == 1 and res["dropped"] == 1 and res["remaining"] == 0


def test_flush_stops_at_first_transport_failure(client, fake):
    fake.down = True
    for i in range(5):
        client.sync_ingest_finding({**FINDING, "id": f"F{i}"}, case_id="case_default")
    fake.down = False
    client.reset_breaker()
    # Go down again after the health check -> first replay fails -> nothing lost.
    original = fake.handler
    state = {"n": 0}

    def flaky(req):
        state["n"] += 1
        if state["n"] > 1:
            raise httpx.ConnectError("gone", request=req)
        return original(req)

    client._sync_client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(flaky))
    res = client.flush_outbox()
    assert res["sent"] == 0 and res["remaining"] == 5


def test_outbox_bound_drops_oldest(tmp_path, fake):
    c = MockClient(fake, tmp_path)
    c.outbox.max_items = 50
    for i in range(80):
        c.outbox.append("event", {"event_type": "E", "i": i})
    items = c.outbox._read()
    assert len(items) == 50
    assert items[0]["payload"]["i"] == 30 and items[-1]["payload"]["i"] == 79


def test_outbox_concurrent_appends_are_not_lost(tmp_path, fake):
    c = MockClient(fake, tmp_path)
    threads, per = 32, 50

    def worker(t):
        for i in range(per):
            c.outbox.append("event", {"t": t, "i": i})

    ts = [threading.Thread(target=worker, args=(t,)) for t in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    items = c.outbox._read()  # every line must parse
    assert len(items) == threads * per
    assert len({i["id"] for i in items}) == threads * per


def test_appends_during_flush_survive(client, fake):
    fake.down = True
    client.sync_emit_repointel_event("E1")
    fake.down = False
    client.reset_breaker()
    original = fake.handler

    def handler(req):
        if req.url.path.endswith("/repointel/event"):
            client.outbox.append("event", {"event_type": "late"})  # arrives mid-flush
        return original(req)

    client._sync_client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(handler))
    res = client.flush_outbox()
    assert res["sent"] == 1
    assert [i["payload"]["event_type"] for i in client.outbox._read()] == ["late"]


# --------------------------------------------------------------------------- async / load

def test_async_client_survives_multiple_event_loops(client, fake):
    # MCP tools call asyncio.run() per request; a loop-bound AsyncClient used to break.
    for _ in range(3):
        assert asyncio.run(client.get_status())["connected"] is True


def test_concurrent_async_reads(client, fake):
    fake.cases.append({"case_id": "case_000000000001", "title": "x", "status": "open"})

    async def go():
        return await asyncio.gather(*(
            client.get_hypotheses(case_id="case_000000000001") for _ in range(500)))

    out = asyncio.run(go())
    assert len(out) == 500 and all(o == [] for o in out)


def test_concurrent_ingest_from_threads(client, fake):
    errors = []

    def worker(n):
        try:
            for i in range(20):
                r = client.sync_ingest_finding({**FINDING, "id": f"{n}-{i}"}, case_id="case_default")
                assert r["status"] == "ingested"
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    ts = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    assert len(fake.cases) == 1  # case lock prevents duplicate default cases
    assert sum(len(v) for v in fake.evidence.values()) == 16 * 20


def test_investigation_context_concurrent(client, fake):
    fake.cases.append({"case_id": "case_000000000002", "title": "x", "status": "open"})
    ctx = asyncio.run(client.get_investigation_context("case_000000000002"))
    assert ctx["connected"] is True
    assert set(ctx) >= {"summary", "hypotheses", "contradictions", "gaps", "suggestions"}


# --------------------------------------------------------------------------- bridge

def test_bridge_offline_fallbacks_do_not_fabricate(fake, tmp_path):
    fake.down = True
    bridge = IceBridge(client=MockClient(fake, tmp_path))
    create = asyncio.run(bridge.invoke_tool("create_case", {"title": "t", "objective": "o"}))
    decide = asyncio.run(bridge.invoke_tool("decide", {"case_id": "case_000000000003"}))
    ingest = asyncio.run(bridge.invoke_tool("ingest_evidence", {"content": "c"}))
    for r in (create, decide):
        assert r["source"] == "offline_fallback"
        assert r.get("created") is not True and "confidence" not in r
    assert ingest["status"] == "queued_offline"
    assert "ev_local_001" not in json.dumps(ingest)


def test_bridge_unknown_tool(fake, tmp_path):
    bridge = IceBridge(client=MockClient(fake, tmp_path))
    r = asyncio.run(bridge.invoke_tool("does_not_exist", {}))
    assert "error" in r and "known_tools" in r


# --------------------------------------------------------------------------- contract vs real ICE

def _ice_openapi() -> dict:
    code = ("import json, sys; from app.main import app; "
            "sys.stdout.write('\\n' + json.dumps({p: sorted(m.upper() for m in v) "
            "for p, v in app.openapi()['paths'].items()}))")
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ICE_DIR), capture_output=True,
                         text=True, timeout=180)
    if res.returncode != 0:
        pytest.skip(f"ICE app not importable here: {res.stderr[-300:]}")
    return json.loads(res.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not (ICE_DIR / "app" / "main.py").exists(), reason="ICE checkout not present")
def test_every_client_call_exists_in_ice_openapi(fake, tmp_path):
    client = MockClient(fake, tmp_path)
    bridge = IceBridge(client=client)
    cid = "case_0000000000aa"
    fake.cases.append({"case_id": cid, "title": "c", "status": "open"})

    client.sync_get_status()
    client.sync_get_active_goals(case_id=cid)
    client.sync_get_intent_profile(case_id=cid)
    client.sync_get_hypotheses(case_id=cid)
    client.sync_get_research_gaps(case_id=cid)
    client.sync_advise_next_step("x", case_id=cid)
    client.sync_ingest_finding(FINDING, case_id="case_default")
    client.sync_emit_repointel_event("FindingDetected", case_id=cid)
    client.sync_import_learnharness()
    client.sync_get_socratic_walkthrough("auth")
    asyncio.run(client.get_investigation_context(cid))
    for tool in ("get_case_summary", "list_cases", "list_hypotheses", "list_contradictions", "list_gaps",
                 "list_actions", "list_goals", "get_intent_profile", "build_ach_matrix", "build_timeline",
                 "get_suggestions", "list_evidence", "decide"):
        asyncio.run(bridge.invoke_tool(tool, {"case_id": cid}))
    asyncio.run(bridge.invoke_tool("search_evidence", {"case_id": cid, "query": "login"}))
    asyncio.run(bridge.invoke_tool("ingest_evidence", {"case_id": cid, "content": "c"}))
    asyncio.run(bridge.invoke_tool("create_case", {"title": "t", "objective": "o"}))

    spec = _ice_openapi()
    used = {(m, CASE_RE.sub("{case_id}", p)) for m, p in fake.calls}
    missing = sorted((m, p) for m, p in used if m not in spec.get(p, []))
    assert not missing, f"RepoIntel calls ICE routes that do not exist: {missing}"


@pytest.mark.skipif(not (ICE_DIR / "app" / "main.py").exists(), reason="ICE checkout not present")
def test_dashboard_proxy_allow_list_matches_real_ice_routes():
    """FIX-UI-PROXY: every allow-listed pattern must reach at least one real ICE route."""
    from app.core.bridge import ice_client as ic

    spec = _ice_openapi()
    concrete = {m: [re.sub(r"\{[^}]+\}", "x_1", p).removeprefix("/api/v1")
                    for p, ms in spec.items() if m in ms] for m in ("GET", "POST")}
    dead = [(m, pat.pattern) for m, pats in (("GET", ic._PROXY_GET), ("POST", ic._PROXY_POST))
            for pat in pats
            # alternation groups: every alternative must exist, so test each one separately
            for alt in _expand(pat.pattern)
            if not any(re.fullmatch(alt, p) for p in concrete[m])]
    assert not dead, f"allow-listed paths with no ICE route: {dead}"


def _expand(pattern: str) -> list[str]:
    """Split the first top-level (a|b|c) group into one pattern per alternative, recursively."""
    m = re.search(r"\(([^()]*\|[^()]*)\)", pattern)
    if not m:
        return [pattern]
    out = []
    for alt in m.group(1).split("|"):
        out += _expand(pattern[:m.start()] + alt + pattern[m.end():])
    return out


def test_missing_default_case_lookup_is_cached_for_reads(client, fake):
    for _ in range(20):
        client.sync_get_hypotheses(case_id="case_default")
    assert fake.calls.count(("GET", "/api/v1/cases")) == 1
    # A write still creates the case immediately, and reads then use it.
    r = client.sync_ingest_finding(FINDING, case_id="case_default")
    assert r["status"] == "ingested"
    client.sync_get_hypotheses(case_id="case_default")
    assert ("GET", f"/api/v1/cases/{r['case_id']}/hypotheses") in fake.calls


def test_rate_limit_cannot_be_bypassed_with_random_api_keys(monkeypatch):
    import uuid as _uuid

    from fastapi.testclient import TestClient

    import app.main as main_mod
    from app.api.security import InMemoryTokenBucket

    monkeypatch.setattr(main_mod, "_rate_limiter", InMemoryTokenBucket(5, 0.0))
    monkeypatch.setattr(main_mod, "_RATE_LIMIT_EXEMPT", set())
    c = TestClient(main_mod.app)
    codes = [c.get("/api/v1/ice/outbox", headers={"x-api-key": _uuid.uuid4().hex}).status_code
             for _ in range(8)]
    assert codes.count(429) == 3


def test_rate_limit_exempt_ip(monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main_mod
    from app.api.security import InMemoryTokenBucket

    monkeypatch.setattr(main_mod, "_rate_limiter", InMemoryTokenBucket(1, 0.0))
    monkeypatch.setattr(main_mod, "_RATE_LIMIT_EXEMPT", {"testclient"})
    c = TestClient(main_mod.app)
    assert all(c.get("/api/v1/ice/outbox").status_code == 200 for _ in range(5))


def test_half_open_breaker_sends_a_single_probe(client, fake):
    import time as _time

    fake.down = True
    client.sync_get_status()                      # trips the breaker
    assert fake.attempts == 1
    client._breaker_open_until = _time.monotonic() - 0.01   # cooldown elapsed -> half-open
    original = fake.handler

    def slow_down(req):
        _time.sleep(0.3)
        return original(req)                      # still down -> ConnectError

    client._sync_client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(slow_down))
    ts = [threading.Thread(target=client.sync_get_status) for _ in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert fake.attempts == 2                     # exactly one probe for 12 concurrent callers
    assert client.breaker_open                    # failed probe re-opened it

    fake.down = False
    client._breaker_open_until = _time.monotonic() - 0.01
    client._sync_client = None
    assert client.sync_get_status()["connected"] is True
    assert client._breaker_open_until == 0.0      # successful probe closed it
