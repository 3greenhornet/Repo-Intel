"""Tests for Step 3 automated contract, lifecycle, auth, stub, and UI auditing."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.core.analysis.audit_analyzer import run_audit_analysis


def test_audit_analyzer_catches_lifecycle_contract_auth_and_stub_gaps(tmp_path: Path):
    repo = tmp_path / "sample_app"
    (repo / "api").mkdir(parents=True)
    (repo / "ui").mkdir(parents=True)
    (repo / "store").mkdir(parents=True)
    (repo / "core").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "api" / "routes.py").write_text(
        """
from fastapi import Depends

def require_auth():
    return True

@app.post("/api/v1/widgets")
def create_widget(user=Depends(require_auth)):
    return {"ok": True}

@app.post("/api/v1/widgets/unprotected")
def create_widget_open():
    return {"ok": True}

@app.get("/api/v1/orders")
def list_orders():
    pass

@app.delete("/api/v1/orders/{oid}")
def delete_order(oid: str, user=Depends(require_auth)):
    return {"deleted": oid}
""",
        encoding="utf-8",
    )
    (repo / "store" / "repo.py").write_text(
        "def delete_widget(wid: str):\n    return True\n",
        encoding="utf-8",
    )
    (repo / "ui" / "app.js").write_text(
        """
async function load() {
  await fetch("/api/v1/does-not-exist");
  console.log("placeholder ui");
}
""",
        encoding="utf-8",
    )
    (repo / "ui" / "index.html").write_text(
        '<script src="/static/missing.js"></script>',
        encoding="utf-8",
    )
    (repo / "core" / "orphan_engine.py").write_text("def run(): return 1\n", encoding="utf-8")
    (repo / "tests" / "test_widgets.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    report = run_audit_analysis(repo)
    rules = {f.rule_id for f in report.findings}
    assert "audit-missing-lifecycle-delete" in rules
    assert "audit-mutating-route-no-auth" in rules
    assert "audit-stub-handler" in rules
    assert "audit-dead-ui-endpoint" in rules
    assert "audit-unwired-delete-action" in rules
    assert "audit-missing-static-asset" in rules
    assert "audit-ui-placeholder" in rules
    assert "audit-untested-module" in rules


def test_audit_endpoint_and_ui_probe_clean_on_repointel():
    import os
    os.environ["REPOINTEL_WARMUP"] = "0"
    from scripts.ui_probe import probe_in_process

    probe = probe_in_process()
    assert probe["ok"], f"UI probe failed: {probe}"
    assert probe["checks"]["static_assets"]["/static/app.js"] == 200
