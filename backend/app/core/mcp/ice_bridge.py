"""ice_bridge.py — tool-name bridge from RepoIntel to ICE.

RepoIntel's MCP server uses this when it needs investigation context:
"what's the hypothesis for this bug?", "what contradictions exist?",
"what's the plan for this feature?"

Transport (FIX-ICE-02):
1. Optional HTTP JSON-RPC MCP endpoint, only when ``ICE_MCP_HTTP_URL`` is set.
   ICE's MCP server is stdio-only, so the previous unconditional ``POST /mcp``
   was a guaranteed 404 on every call.
2. ICE REST, using the real ``/api/v1/cases/{case_id}/...`` routes. All HTTP
   goes through the shared ``IceClient`` (one base URL, one circuit breaker,
   one placeholder-case resolver, one outbox).
3. Offline fallback. Fallbacks never fabricate ICE state: no fake ids, no
   ``created: True``, no invented confidence. They are tagged
   ``"source": "offline_fallback"``.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

import httpx

from app.core.bridge.ice_client import IceClient, get_ice_client

logger = logging.getLogger(__name__)

_ICE_MCP_HTTP_URL = os.environ.get("ICE_MCP_HTTP_URL", "").strip()

_OFFLINE = {"source": "offline_fallback", "connected": False}

# tool name -> (method, path template, query/body builder)
_REST_TOOLS: Dict[str, tuple] = {
    "create_case": ("POST", "/cases", None),
    "list_cases": ("GET", "/cases", None),
    "get_case_summary": ("GET", "/cases/{cid}/summary", None),
    "ingest_evidence": ("POST", "/cases/{cid}/evidence", None),
    "list_evidence": ("GET", "/cases/{cid}/evidence", None),
    "list_hypotheses": ("GET", "/cases/{cid}/hypotheses", None),
    "list_contradictions": ("GET", "/cases/{cid}/contradictions", None),
    "list_gaps": ("GET", "/cases/{cid}/gaps", None),
    "list_actions": ("GET", "/cases/{cid}/actions", None),
    "list_goals": ("GET", "/cases/{cid}/goals", None),
    "get_intent_profile": ("GET", "/cases/{cid}/intent-profile", None),
    "decide": ("POST", "/cases/{cid}/investigate", None),
    "build_ach_matrix": ("GET", "/cases/{cid}/ach", None),
    "build_timeline": ("GET", "/cases/{cid}/timeline", None),
    "get_suggestions": ("GET", "/cases/{cid}/suggestions", None),
    "search_evidence": ("GET", "/cases/{cid}/search",
                        lambda a: {"q": a.get("query", ""), "limit": a.get("limit", 10)}),
}


class IceBridge:
    """Bidirectional bridge: RepoIntel -> ICE, addressed by ICE tool name."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None,
                 client: Optional[IceClient] = None):
        if client is not None:
            self.client = client
        elif base_url is not None or timeout is not None:
            self.client = IceClient(base_url=base_url, timeout=timeout)
        else:
            self.client = get_ice_client()
        # Suffix-safe normalisation (str.rstrip("/api/v1") strips a character
        # set and turned http://localhost:8001 into http://localhost:800).
        self.base_url = self.client.base_url
        self.timeout = self.client.timeout

    async def close(self) -> None:
        await self.client.close()

    async def invoke_tool(self, tool_name: str, arguments: dict) -> dict:
        """Call any ICE tool by name."""
        arguments = dict(arguments or {})
        if _ICE_MCP_HTTP_URL:
            result = await self._try_mcp_http(tool_name, arguments)
            if result is not None:
                return result
        return await self._rest(tool_name, arguments)

    async def _try_mcp_http(self, tool_name: str, arguments: dict) -> Optional[dict]:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": tool_name, "arguments": arguments}}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as http:
                resp = await http.post(_ICE_MCP_HTTP_URL, json=request)
            if resp.status_code == 200:
                data = resp.json()
                if "result" in data:
                    return data["result"]
        except Exception as exc:
            logger.debug("ICE MCP-over-HTTP failed for %s: %s; using REST", tool_name, exc)
        return None

    async def _rest(self, tool_name: str, arguments: dict) -> dict:
        if tool_name not in _REST_TOOLS:
            return {"error": f"Unknown ICE tool '{tool_name}'",
                    "known_tools": sorted(_REST_TOOLS)}

        method, template, builder = _REST_TOOLS[tool_name]
        raw_case = arguments.pop("case_id", None)
        cid = None
        if "{cid}" in template:
            # Writes may create the default RepoIntel case; reads never do.
            cid = await self.client.aresolve_case_id(
                raw_case, create=(tool_name == "ingest_evidence"), repo_id=arguments.get("repo_id"))
            if not cid:
                return await self._offline_fallback(tool_name, raw_case, arguments)
        path = template.format(cid=cid)

        if builder is not None:
            params, body = builder(arguments), None
        elif method == "GET":
            params, body = {k: v for k, v in arguments.items() if v is not None}, None
        else:
            params, body = None, arguments

        if tool_name == "ingest_evidence":
            body = {"source_type": "TOOL", **(body or {})}
            body.pop("repo_id", None)

        if method == "GET":
            status, data = await self.client._arequest("GET", path, params=params)
        else:
            status, data = await self.client._arequest("POST", path, json_body=body)

        if status is not None and status < 400:
            return data if isinstance(data, dict) else {"items": data, "case_id": cid}
        if status is not None and status < 500:
            return {"error": f"ICE rejected {tool_name}", "http_status": status,
                    "detail": data, "case_id": cid}
        return await self._offline_fallback(tool_name, raw_case if cid is None else cid, arguments)

    async def _offline_fallback(self, tool_name: str, case_id: Optional[str], arguments: dict) -> dict:
        """Honest offline answers: empty collections, no fabricated state."""
        case_id = case_id or "case_default"
        if tool_name == "ingest_evidence":
            # Durable: queue it so it reaches ICE once ICE is back.
            body = {"source_type": "TOOL", **{k: v for k, v in arguments.items() if k != "repo_id"}}
            obx = self.client.outbox.append(
                "evidence", {"case_id": case_id, "repo_id": arguments.get("repo_id"), "body": body})
            return {**_OFFLINE, "status": "queued_offline", "outbox_id": obx, "case_id": case_id}
        if tool_name in ("create_case", "decide"):
            return {**_OFFLINE, "status": "unavailable", "tool": tool_name, "case_id": case_id,
                    "message": "ICE is unreachable; nothing was created or decided."}
        if tool_name == "get_case_summary":
            return {**_OFFLINE, "case_id": case_id, "summary": None}
        if tool_name == "build_ach_matrix":
            return {**_OFFLINE, "case_id": case_id, "matrix": [], "best_hypothesis": None}
        if tool_name == "search_evidence":
            return {**_OFFLINE, "query": arguments.get("query", ""), "results": []}
        if tool_name == "get_intent_profile":
            return self.client._fallback_intent(case_id)
        if tool_name == "list_goals":
            return {**_OFFLINE, "items": self.client._fallback_goals(case_id)}
        # list_* / timeline / suggestions
        return {**_OFFLINE, "case_id": case_id, "items": []}

    # Convenience wrappers
    async def get_case_summary(self, case_id: str) -> dict:
        return await self.invoke_tool("get_case_summary", {"case_id": case_id})

    async def list_hypotheses(self, case_id: str) -> list[dict] | dict:
        return await self.invoke_tool("list_hypotheses", {"case_id": case_id})

    async def get_suggestions(self, case_id: str) -> list[dict] | dict:
        return await self.invoke_tool("get_suggestions", {"case_id": case_id})

    async def search_evidence(self, case_id: str, query: str, limit: int = 10) -> list[dict] | dict:
        return await self.invoke_tool("search_evidence",
                                      {"case_id": case_id, "query": query, "limit": limit})

    async def build_ach_matrix(self, case_id: str) -> dict:
        return await self.invoke_tool("build_ach_matrix", {"case_id": case_id})


_bridge: IceBridge | None = None


def get_bridge() -> IceBridge:
    global _bridge
    if _bridge is None:
        _bridge = IceBridge()
    return _bridge


async def call_ice(tool_name: str, arguments: dict) -> dict:
    """RepoIntel-side tool: invoke an ICE tool by name."""
    return await get_bridge().invoke_tool(tool_name, arguments)
