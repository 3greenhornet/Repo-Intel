"""Bidirectional Cognitive Adapter: RepoIntel <-> ICE (§Cognitive Bridge).

Enables bidirectional collaboration between RepoIntel and ICE:
1. RepoIntel -> ICE: exports AST/SAST findings formatted as ICE evidence.
2. ICE -> RepoIntel: exposes IceClient to query active goals, clarity levels,
   hypotheses, and research questions.

All network I/O goes through the shared ``IceClient`` (FIX-ICE-03), so every
path honours ICE_URL, the circuit breaker and the durable outbox.
"""
from __future__ import annotations

import logging
from typing import Any

from app.models.finding import Finding
from app.core.bridge.ice_client import IceClient, get_ice_client, to_ice_severity

logger = logging.getLogger("repointel.bridge.ice")


def finding_to_ice_evidence(finding: Finding | dict) -> dict[str, Any]:
    """Maps a RepoIntel Finding to the body of ICE's POST /cases/{case_id}/evidence."""
    if isinstance(finding, dict):
        sev = finding.get("severity", "info").upper()
        msg = finding.get("message", "")
        fpath = finding.get("file_path", "?")
        lstart = finding.get("line_start", 0)
        rule = finding.get("rule_id", "finding")
        ftype = finding.get("finding_type", "vulnerability")
        lend = finding.get("line_end", lstart)
    else:
        sev = finding.severity.upper()
        msg = finding.message
        fpath = finding.file_path
        lstart = finding.line_start
        rule = finding.rule_id
        ftype = finding.finding_type
        lend = finding.line_end

    return {
        "content": f"[{sev}] {msg}\nFile: {fpath}:{lstart}",
        "evidence_type": "TOOL_RESULT",
        # Attribute to a TOOL source (ICE otherwise records a HUMAN source).
        "source_type": "TOOL",
        "source_uri": f"repointel://{fpath}:{lstart}",
        "metadata": {
            "tool": "repointel",
            "rule_id": rule,
            "severity": sev.lower(),
            "ice_severity": to_ice_severity(sev),
            "file_path": fpath,
            "line_start": lstart,
            "line_end": lend,
            "finding_type": ftype,
        },
    }


def export_findings_for_ice(findings: list[Finding | dict]) -> list[dict[str, Any]]:
    """Batch converts RepoIntel findings into ICE-compatible evidence list."""
    return [finding_to_ice_evidence(f) for f in findings]


async def notify_ice_of_event(event_type: str, details: dict) -> dict[str, Any]:
    """Emit an event to ICE's webhook (POST /api/v1/repointel/event).

    Returns ICE's reaction, or a queued/rejected status. Never raises.
    """
    return await get_ice_client().emit_repointel_event(
        event_type,
        repo_id=details.get("repo_id", "default"),
        file_path=details.get("file_path"),
        symbol=details.get("symbol"),
        finding_id=details.get("finding_id"),
        severity=details.get("severity", "MEDIUM"),
        details=details,
        case_id=details.get("case_id"),
    )


def sync_notify_ice_of_event(event_type: str, details: dict) -> dict[str, Any]:
    """Synchronous wrapper for notify_ice_of_event."""
    client = get_ice_client()
    return client.sync_emit_repointel_event(
        event_type=event_type,
        repo_id=details.get("repo_id", "default"),
        file_path=details.get("file_path"),
        symbol=details.get("symbol"),
        finding_id=details.get("finding_id"),
        severity=details.get("severity", "MEDIUM"),
        details=details,
        case_id=details.get("case_id"),
    )


__all__ = [
    "IceClient",
    "get_ice_client",
    "to_ice_severity",
    "finding_to_ice_evidence",
    "export_findings_for_ice",
    "notify_ice_of_event",
    "sync_notify_ice_of_event",
]
