"""FIX-UI-LEARN: level-aware explanations."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.learn import explain as ex  # noqa: E402

ITEM = {"kind": "finding", "title": "Async functions should not open files with blocking methods",
        "rule": "ruff-ASYNC230", "file_path": "scripts/run.py", "line": 35}
GOOD = json.dumps({"in_short": "Reading a file this way pauses everything else.",
                   "basics": [{"term": "async", "meaning": "code that can wait without blocking"}],
                   "why_it_matters": "x", "when_it_is_fine": "in a one-off script",
                   "what_to_do": ["use asyncio.to_thread"], "try_asking": ["Where is run.py used?"]})


def test_levels_change_the_prompt_and_code_is_included():
    new, expert = ex.build_prompt(ITEM, "new", "35  open(p)"), ex.build_prompt(ITEM, "expert")
    assert "just started programming" in new and "open(p)" in new
    assert "experienced engineer" in expert and "```" not in expert


def test_parse_cache_and_level_key():
    ex._CACHE.clear()
    calls = []
    def invoke(p, s):
        calls.append(p)
        return "Sure! " + GOOD
    a = ex.explain(ITEM, "new", invoke)
    assert a["source"] == "llm" and a["basics"][0]["term"] == "async" and a["when_it_is_fine"]
    assert ex.explain(ITEM, "new", invoke)["cached"] and len(calls) == 1
    ex.explain(ITEM, "expert", invoke)
    assert len(calls) == 2


def test_failures_are_honest_and_not_cached():
    ex._CACHE.clear()
    def down(p, s):
        raise RuntimeError("quota")
    r = ex.explain(ITEM, "some", down)
    assert r["source"] == "offline_fallback" and "in_short" not in r
    assert ex.explain(ITEM, "some", lambda p, s: "no json here")["source"] == "offline_fallback"
    assert not ex._CACHE


def test_secret_files_are_recognised():
    for p in (".env", "app/.env.local", "keys/server.pem", "data/repointel.db", "credentials.json"):
        assert ex.is_secret_path(p), p
    for p in (".env.example", "app/main.py", "docs/environment.md"):
        assert not ex.is_secret_path(p), p
