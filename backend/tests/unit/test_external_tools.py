"""FIX-TOOLS-01: ruff / vulture / radon / gitleaks / pip-audit wrappers."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.analysis import external_tools as et  # noqa: E402
from app.core.ingestion.file_walker import walk_repository  # noqa: E402


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "proj"
    (r / "app").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "app" / "api.py").write_text(
        "import os\n"
        "from fastapi import APIRouter, Depends\n"
        "router = APIRouter()\n\n"
        "def dep():\n    return 1\n\n"
        "@router.get('/x')\n"
        "def route(d=Depends(dep)):\n    return d\n\n"
        "def run(cmd):\n    return eval(cmd)\n\n"
        "def never_called():\n    return 2\n\n"
        "def query(conn, name):\n    return conn.execute(f\"SELECT * FROM t WHERE n = '{name}'\")\n",
        encoding="utf-8")
    branches = "\n".join(f"    if x == {i}:\n        return {i}" for i in range(20))
    (r / "app" / "complex.py").write_text(f"def big(x):\n{branches}\n    return -1\n", encoding="utf-8")
    (r / "tests" / "test_api.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    (r / ".env.example").write_text("GITHUB_TOKEN=\nOTHER=\n", encoding="utf-8")
    (r / "config.py").write_text('AWS_KEY = "AKIAIOSFODNN7EXAMPLQ"\n'  # gitleaks:allow (fake key: the fixture under test)
                                 'GH = "ghp_1234567890abcdefghijklmnopqrstuvwxyzAB"\n', encoding="utf-8")  # gitleaks:allow
    return r


def test_ruff_findings_and_calibration(repo):
    f = et.run_ruff(repo, walk_repository(repo))
    rules = {x.rule_id: x for x in f}
    assert rules["ruff-S307"].severity == "critical"            # eval
    assert rules["ruff-S608"].severity == "major"               # f-string SQL: review item
    assert "ruff-B008" not in rules                             # FastAPI Depends() idiom
    assert not any(x.file_path.startswith("tests/") and x.rule_id.startswith("ruff-S") for x in f)


def test_vulture_skips_decorated_routes(repo):
    f = et.run_vulture(repo, walk_repository(repo))
    msgs = " ".join(x.message for x in f)
    assert "never_called" in msgs
    assert "'route'" not in msgs                                # decorated entry point


def test_radon_flags_complex_function_once(repo):
    f = et.run_radon(repo, walk_repository(repo))
    big = [x for x in f if "'big'" in x.message]
    assert len(big) == 1 and big[0].metadata["complexity"] >= 15


@pytest.mark.skipif(et.gitleaks_bin() is None, reason="gitleaks not installed")
def test_gitleaks_redacts_and_skips_placeholders_and_ignored(repo):
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text("local.env\n", encoding="utf-8")
    (repo / "local.env").write_text('GH = "ghp_1234567890abcdefghijklmnopqrstuvwxyzAB"\n', encoding="utf-8")  # gitleaks:allow
    f = et.run_gitleaks(repo, walk_repository(repo))
    files = {x.file_path for x in f}
    assert "config.py" in files
    assert ".env.example" not in files                          # empty KEY= lines
    assert "local.env" not in files                             # git-ignored local secrets
    assert all("ghp_" not in x.message for x in f)              # never store the value


def test_disabled_tools_return_nothing(repo, monkeypatch):
    for tool in et.RUNNERS:
        monkeypatch.setenv(f"ENABLE_{tool.upper()}", "0")
    findings, stats = et.run_external_analyzers(repo, walk_repository(repo))
    assert findings == [] and set(stats) == set(et.RUNNERS)


def test_pip_audit_only_audits_pins(repo, monkeypatch):
    (repo / "requirements.txt").write_text("requests\nflask>=2\n", encoding="utf-8")
    called = []
    monkeypatch.setattr(et, "_run", lambda *a, **k: called.append(a) or None)
    assert et.run_pip_audit(repo, walk_repository(repo)) == []
    assert called == []                                         # nothing pinned -> no network call
