"""test_ice_integration.py — Unit tests for RepoIntel -> ICE cognitive bridge."""
import os
os.environ["ICE_TIMEOUT"] = "0.05"
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from fastapi.testclient import TestClient

from app.core.bridge.ice_client import IceClient, get_ice_client
from app.core.bridge.ice_adapter import finding_to_ice_evidence, export_findings_for_ice
from app.core.mcp.server import dispatch, TOOLS
from app.core.agent.tools import ToolExecutor, TOOL_SCHEMAS
from app.main import app


def test_ice_client_initialization_and_fallback():
    client = IceClient(base_url="http://localhost:9999", timeout=0.1)  # Fast timeout for tests
    assert client.base_url == "http://localhost:9999"

    # Status check should report offline fallback without throwing
    status = client.sync_get_status()
    assert status["connected"] is False
    assert status["mode"] == "offline_resilient_fallback"

    # Goals fallback
    goals = client.sync_get_active_goals()
    assert isinstance(goals, list)
    assert len(goals) > 0
    assert "statement" in goals[0]

    # Hypotheses fallback
    hyps = client.sync_get_hypotheses()
    assert isinstance(hyps, list)

    # Next step advice fallback
    advice = client.sync_advise_next_step("user authentication", clarity_level=2)
    assert advice["goal"] == "user authentication"
    assert advice["clarity_level"] == 2
    assert "recommended_actions" in advice
    assert len(advice["recommended_actions"]) > 0


def test_ice_adapter_conversions():
    mock_finding = {
        "id": "f_123",
        "rule_id": "sql-injection-risk",
        "severity": "critical",
        "message": "Potential SQL injection in auth query.",
        "file_path": "app/api/auth.py",
        "line_start": 42,
        "line_end": 45,
        "finding_type": "vulnerability",
    }
    evidence = finding_to_ice_evidence(mock_finding)
    assert evidence["evidence_type"] == "TOOL_RESULT"
    assert "[CRITICAL]" in evidence["content"]
    assert evidence["metadata"]["rule_id"] == "sql-injection-risk"

    batch = export_findings_for_ice([mock_finding])
    assert len(batch) == 1
    assert batch[0]["metadata"]["file_path"] == "app/api/auth.py"


def test_repointel_mcp_server_ice_tools():
    tool_names = [t["name"] for t in TOOLS]
    assert "ice_get_goals" in tool_names
    assert "ice_get_intent_profile" in tool_names
    assert "ice_get_hypotheses" in tool_names
    assert "ice_ingest_finding" in tool_names
    assert "ice_advise_next_step" in tool_names

    # Test dispatching ice_get_goals
    req_goals = {
        "jsonrpc": "2.0",
        "id": 201,
        "method": "tools/call",
        "params": {"name": "ice_get_goals", "arguments": {"case_id": "case_test"}},
    }
    resp = dispatch(req_goals)
    assert resp is not None
    assert resp["id"] == 201
    assert "result" in resp

    # Test dispatching ice_advise_next_step
    req_advise = {
        "jsonrpc": "2.0",
        "id": 202,
        "method": "tools/call",
        "params": {
            "name": "ice_advise_next_step",
            "arguments": {"statement": "payment checkout", "clarity_level": 3},
        },
    }
    resp_adv = dispatch(req_advise)
    assert resp_adv is not None
    assert resp_adv["id"] == 202
    assert "result" in resp_adv


def test_repointel_agent_ice_tools():
    schema_names = [s["name"] for s in TOOL_SCHEMAS]
    assert "get_project_goals" in schema_names
    assert "query_ice_hypotheses" in schema_names
    assert "report_finding_to_ice" in schema_names
    assert "ask_ice_advice" in schema_names

    # Mock executor with dummy pipelines
    class DummyPhase:
        pass

    executor = ToolExecutor(DummyPhase(), DummyPhase())

    goals_res = executor.execute("get_project_goals", {}, "repo_test")
    assert "goals" in goals_res
    assert isinstance(goals_res["goals"], list)

    advice_res = executor.execute("ask_ice_advice", {"goal": "cache layer", "clarity_level": 2}, "repo_test")
    assert "recommended_actions" in advice_res


def test_repointel_rest_ice_endpoints():
    client = TestClient(app)

    # 1. Status endpoint
    r_status = client.get("/api/v1/ice/status")
    assert r_status.status_code == 200
    assert "connected" in r_status.json()

    # 2. Goals endpoint
    r_goals = client.get("/api/v1/ice/goals")
    assert r_goals.status_code == 200
    assert isinstance(r_goals.json(), list)

    # 3. Intent endpoint
    r_intent = client.get("/api/v1/ice/intent")
    assert r_intent.status_code == 200

    # 4. Advise endpoint
    r_adv = client.post(
        "/api/v1/ice/advise",
        json={"statement": "OAuth2 authentication", "clarity_level": 2},
    )
    assert r_adv.status_code == 200
    data = r_adv.json()
    assert "recommended_actions" in data
    assert data["goal"] == "OAuth2 authentication"
