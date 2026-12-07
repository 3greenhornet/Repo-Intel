"""Backend pieces of the workbench UI: module map (FIX-UI-MAP), honest ICE status (FIX-UI-STATUS)
and the allow-listed ICE pass-through (FIX-UI-PROXY)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.bridge.ice_client import IceClient  # noqa: E402
from app.core.storage.sqlite_graph_store import SQLiteGraphStore, _cycles  # noqa: E402

R = "r1"


def _sym(path, name, line=1):
    return f"sym:{R}:{path}::{name}::{line}"


@pytest.fixture
def store(tmp_path):
    s = SQLiteGraphStore(tmp_path / "g.db")
    files = ["pkg/a/x.py", "pkg/a/y.py", "pkg/b/z.py", "README.md", "other.py"]
    for f in files:
        s.add_node(f"file:{R}:{f}", f, "File", f)
    syms = {"pkg/a/x.py": ["fx"], "pkg/a/y.py": ["fy"], "pkg/b/z.py": ["fz"], "other.py": ["fo"]}
    for f, names in syms.items():
        for n in names:
            s.add_node(_sym(f, n), n, "Function", f)
            s.add_edge(f"file:{R}:{f}", _sym(f, n), "CONTAINS")
    s.add_edge(_sym("pkg/a/x.py", "fx"), _sym("pkg/b/z.py", "fz"), "CALLS")
    s.add_edge(_sym("pkg/b/z.py", "fz"), _sym("pkg/a/y.py", "fy"), "CALLS")   # a <-> b: a cycle
    s.add_edge(_sym("pkg/a/x.py", "fx"), _sym("pkg/a/y.py", "fy"), "CALLS")
    s.add_edge(_sym("other.py", "fo"), _sym("pkg/a/x.py", "fx"), "IMPORTS")
    s.conn.commit()
    return s


def test_root_skips_single_folder_and_lists_docs_aside(store):
    m = store.get_module_map(R, "")
    names = {n["name"] for n in m["nodes"]}
    assert names == {"pkg", "other.py"}                 # README.md has no code
    assert [o["name"] for o in m["other"]] == ["README.md"]
    e = {(x["source"], x["target"]): x for x in m["edges"]}
    assert e[("other.py", "pkg/")]["imports"] == 1


def test_folder_level_aggregates_and_finds_cycles(store):
    m = store.get_module_map(R, "pkg")
    assert m["path"] == "pkg/"
    assert {n["id"] for n in m["nodes"]} == {"pkg/a/", "pkg/b/"}
    e = {(x["source"], x["target"]): x["calls"] for x in m["edges"]}
    assert e[("pkg/a/", "pkg/b/")] == 1 and e[("pkg/b/", "pkg/a/")] == 1
    assert m["cycles"] == [["pkg/a/", "pkg/b/"]]
    assert [o["id"] for o in m["outside"]] == ["other.py"]   # who reaches in from outside
    assert [c["name"] for c in m["breadcrumb"]] == ["pkg"]


def test_file_level_lists_symbols_and_outside_callers(store):
    m = store.get_module_map(R, "pkg/a/y.py")
    assert m["level"] == "file"
    assert [n["name"] for n in m["nodes"]] == ["fy"]
    assert m["nodes"][0]["callers_outside"] == 2              # fx (same folder, other file) and fz
    assert {o["file"] for o in m["outside"]} == {"pkg/a/x.py", "pkg/b/z.py"}


def test_file_level_nested_symbol_of_same_file_is_not_outside(store):
    # A method/nested function of y.py that is not CONTAINS-linked to the file node.
    store.add_node(_sym("pkg/a/y.py", "inner", 9), "inner", "Function", "pkg/a/y.py")
    store.add_edge(_sym("pkg/a/y.py", "fy"), _sym("pkg/a/y.py", "inner", 9), "CALLS")
    store.conn.commit()
    m = store.get_module_map(R, "pkg/a/y.py")
    assert "pkg/a/y.py" not in {o["file"] for o in m["outside"]}
    assert m["nodes"][0]["callees_outside"] == 0


def test_other_repos_never_leak_in(store):
    store.add_node("file:r2:pkg/a/x.py", "pkg/a/x.py", "File", "pkg/a/x.py")
    store.conn.commit()
    assert store.get_module_map("r2", "")["nodes"] == []      # r2 has no code symbols
    assert store.get_module_map("nope", "")["level"] == "empty"


def test_cycles_iterative_and_deep():
    n = 5000
    ids = [str(i) for i in range(n)]
    edges = [(str(i), str(i + 1)) for i in range(n - 1)] + [(str(n - 1), "0")]
    assert len(_cycles(ids, edges)[0]) == n                  # no RecursionError
    assert _cycles(["a", "b"], [("a", "b")]) == []


# --------------------------------------------------------------------------- ICE status + proxy

def _client(tmp_path, handler):
    c = IceClient(base_url="http://ice.test", outbox_path=tmp_path / "o.jsonl", breaker_cooldown=60)
    c._get_async_client = lambda: httpx.AsyncClient(base_url=c.base_url, transport=httpx.MockTransport(handler))
    return c


@pytest.mark.parametrize("exc,state,failure", [
    (httpx.ConnectError("refused"), "down", "not_running"),
    (httpx.ReadTimeout("slow"), "busy", "not_answering"),
])
def test_status_tells_busy_from_down(tmp_path, exc, state, failure):
    def handler(req):
        raise exc
    s = asyncio.run(_client(tmp_path, handler).get_status())
    assert (s["state"], s["failure"], s["connected"]) == (state, failure, False)
    assert s["checked_at"] and s["latency_ms"] >= 0


def test_status_ok_closes_breaker_and_reports_latency(tmp_path):
    c = _client(tmp_path, lambda req: httpx.Response(200, json={"status": "ok"}))
    c._breaker_open_until = 10**12
    s = asyncio.run(c.get_status())
    assert s["state"] == "working" and s["connected"] is True and s["breaker_open"] is False


@pytest.mark.parametrize("method,path,ok", [
    ("GET", "/cases", True),
    ("GET", "/cases/case_0123456789ab/briefing", True),
    ("GET", "/cases/case_0123456789ab/../../admin", False),
    ("GET", "/cases/case_01.23/events", False),
    ("GET", "/repointel/event", False),
    ("POST", "/cases/case_0123456789ab/evidence", False),    # evidence only via case_engine paths
    ("POST", "/actions/act_1/approve", True),
    ("POST", "/autopilot/pause", True),
    ("DELETE", "/cases", False),
])
def test_proxy_allow_list(tmp_path, method, path, ok):
    assert _client(tmp_path, lambda r: httpx.Response(200)).proxy_allowed(method, path) is ok


def test_proxy_refuses_before_network_and_does_not_queue(tmp_path):
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ConnectError("down")
    c = _client(tmp_path, handler)
    assert asyncio.run(c.aproxy("GET", "/repointel/event"))[0] == 403
    assert not calls
    assert asyncio.run(c.aproxy("POST", "/autopilot/step"))[0] is None
    assert c.outbox.approx_size() == 0                        # a refused live write is never queued
