"""FIX-SEC-01..03: agent test execution, advise auth, anti-Goodhart guard."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.lab import guards  # noqa: E402


def _goodhart(before: str, after: str, path: str = "tests/test_x.py") -> list[dict]:
    return guards._check_anti_goodhart({path: (before, after)})


BEFORE = "def test_a():\n    assert f(1) == 2\n    assert g() is None\n"


@pytest.mark.parametrize("after,why", [
    ("def test_a():\n    assert True\n    assert g() is None\n", "assert True replaces a real check"),
    ("def test_a():\n    assert f(1) == f(1)\n    assert g() is None\n", "tautology replaces a real check"),
    ("def test_a():\n    assert g() is None\n", "assertion removed"),
    ("import pytest\n@pytest.mark.skip\ndef test_a():\n    assert f(1) == 2\n    assert g() is None\n", "skip added"),
    ("import pytest\n@pytest.mark.xfail\ndef test_a():\n    assert f(1) == 2\n    assert g() is None\n", "xfail added"),
])
def test_weakened_tests_are_blocked(after, why):
    issues = _goodhart(BEFORE, after)
    assert issues and issues[0]["blocking"], why


@pytest.mark.parametrize("after", [
    "def test_a():\n    assert f(1) == 2\n    assert g() is None\n    assert h() == 3\n",   # stronger
    "def test_a():\n    assert f(1) == 3\n    assert g() is None\n",                     # changed expectation
    "def test_a():\n    assert f( 1 )==2\n    assert g() is None  # same, reformatted\n",
])
def test_legitimate_test_edits_pass(after):
    assert _goodhart(BEFORE, after) == []


@pytest.mark.parametrize("path", ["app/core/lab/guards.py", "CLAUDE.md", "ice/benchmark/cases.json",
                                  "benchmark/cross_domain_cases.json"])
def test_protected_files_blocked_even_alone(path):
    issues = guards._check_anti_goodhart({path: ("x = 1\n", "x = 2\n")})
    assert issues and issues[0]["blocking"]


def test_unittest_assert_calls_count():
    before = "class T:\n    def test(self):\n        self.assertEqual(f(), 1)\n"
    after = "class T:\n    def test(self):\n        f()\n"
    assert _goodhart(before, after)


# --------------------------------------------------------------------------- agent tests tool

def _executor(tmp_path, url):
    from app.core.agent.tools import ToolExecutor

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_env.py").write_text(
        "import os, pathlib\n"
        "def test_no_secrets():\n"
        "    assert 'GROQ_API_KEY' not in os.environ\n"
        "def test_writes_stay_in_sandbox():\n"
        "    pathlib.Path('written_by_test.txt').write_text('x')\n", encoding="utf-8")
    phase1 = SimpleNamespace(_repo_paths={"r1": repo},
                             db=SimpleNamespace(get_repository=lambda rid: {"url": url}))
    return ToolExecutor(phase1, None), repo


def test_agent_tests_disabled_by_default(tmp_path, monkeypatch):
    from app.core.agent.tools import render_tool_list

    monkeypatch.delenv("AGENT_RUN_TESTS", raising=False)
    ex, _ = _executor(tmp_path, str(tmp_path / "repo"))
    out = ex._run_targeted_tests("r1")
    assert out["passed"] is False and "disabled" in out["error"]
    assert "run_targeted_tests" not in render_tool_list()


def test_agent_tests_sandboxed_and_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_TESTS", "1")
    monkeypatch.setenv("GROQ_API_KEY", "secret-value")
    ex, repo = _executor(tmp_path, str(tmp_path / "repo"))
    out = ex._run_targeted_tests("r1", timeout=60)
    assert out["passed"] is True, out
    assert not (repo / "written_by_test.txt").exists()   # ran in a throw-away copy


def test_agent_tests_refuse_remote_clones(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_TESTS", "1")
    monkeypatch.delenv("AGENT_RUN_TESTS_REMOTE", raising=False)
    ex, _ = _executor(tmp_path, "https://github.com/someone/evil")
    out = ex._run_targeted_tests("r1")
    assert out["passed"] is False and "remote" in out["error"]


def test_advise_routes_require_auth():
    from app.main import app

    for route in app.routes:
        if getattr(route, "path", "") in ("/api/v1/ice/advise", "/api/v1/repointel/advise"):
            deps = [d.call.__name__ for d in route.dependant.dependencies]
            assert "require_auth" in deps
