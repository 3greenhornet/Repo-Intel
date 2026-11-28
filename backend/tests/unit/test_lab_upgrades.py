"""Tests for Step 4 Improvement Lab auto-file discovery, repair loop, and anti-Goodhart guards."""
from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.lab import engines, guards, lab as lab_mod


def _wait_prop(lab: lab_mod.ImprovementLab, pid: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        p = lab.load(pid)
        if p["status"] not in lab_mod.ImprovementLab.RUNNING:
            return p
        time.sleep(0.05)
    return lab.load(pid)


def test_anti_goodhart_guard_blocks_guard_and_test_weakening(tmp_path: Path):
    before_test = "def test_ok():\n    assert 1 == 1\n    assert 2 == 2\n"
    after_test_weak = "def test_ok():\n    assert 1 == 1\n"
    res = guards.evaluate_changes(
        {"tests/test_ok.py": (before_test, after_test_weak)},
        ["tests/test_ok.py"],
        tmp_path,
    )
    assert res["ok"] is False
    assert any(i["guard"] == "anti_goodhart" for i in res["issues"])

    res2 = guards.evaluate_changes(
        {
            "app/mod.py": ("def f(): return 1\n", "def f(): return 2\n"),
            "app/core/lab/guards.py": ("x = 1\n", "x = 2\n"),
        },
        ["app/mod.py", "app/core/lab/guards.py"],
        tmp_path,
    )
    assert res2["ok"] is False
    assert any(i["guard"] == "anti_goodhart" for i in res2["issues"])


def test_lab_auto_file_discovery_and_repair_loop(tmp_path: Path, monkeypatch):
    import subprocess

    monkeypatch.setattr(lab_mod, "allowed_root", lambda: tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pricing.py").write_text("def compute_discount(price):\n    return price * 0.9\n", encoding="utf-8")
    (repo / "unrelated.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    # Auto-discovery picks pricing.py without passing files
    calls = {"n": 0}

    def fake_litellm(instruction, baseline, sandbox, files, context=""):
        calls["n"] += 1
        assert "pricing.py" in files
        if calls["n"] == 1:
            # First attempt produces broken syntax -> repair loop should recover!
            (sandbox / "pricing.py").write_text("def compute_discount(price):\n    return (((price\n", encoding="utf-8")
            return {"model": "fake-small", "applied": [{"path": "pricing.py"}], "rejected": []}
        assert "Previous attempt failed verification" in context
        (sandbox / "pricing.py").write_text(
            "def compute_discount(price):\n    return max(0.0, price * 0.9)\n",
            encoding="utf-8",
        )
        return {"model": "fake-small", "applied": [{"path": "pricing.py"}], "rejected": []}

    monkeypatch.setattr(engines, "run_litellm", fake_litellm)
    monkeypatch.setattr(engines, "review_change", lambda *a, **k: {"verdict": "approve", "model": "critic"})

    lab = lab_mod.ImprovementLab(tmp_path / "lab_data")
    prop = lab.create(
        repo_id="r-auto",
        repo_path=str(repo),
        instruction="Clamp negative values in compute_discount inside pricing module",
        files=[],
    )
    done = _wait_prop(lab, prop["id"])
    assert calls["n"] == 2
    assert done["attempts"] == 2
    assert done["status"] in ("ready", "review")
    assert "pricing.py" in done["proposed"]


def test_lab_endpoint_rejects_non_loopback_when_require_auth_off():
    import os
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.main import _enforce_lab_local_safety

    os.environ["REQUIRE_AUTH"] = "0"
    from app import config
    config._settings = None
    try:
        scope = {"type": "http", "method": "POST", "path": "/api/v1/lab/proposals", "headers": [], "client": ("10.0.0.5", 1234)}
        req = Request(scope)
        try:
            _enforce_lab_local_safety(req)
            assert False, "Expected HTTPException for non-loopback Lab call with REQUIRE_AUTH=0"
        except HTTPException as exc:
            assert exc.status_code == 403
    finally:
        config._settings = None
