"""Structural Standards, Lifecycle, UI-API Contract, Auth & Stub Auditor.

Automatically detects the class of gaps usually found only by manual inspection:
  1. CRUD / lifecycle omissions (e.g. Create/Read or storage delete helper with no Delete route,
     or a Delete/Update endpoint never wired into any UI client).
  2. UI <-> API contract mismatches (frontend fetch/client URLs missing on backend, or
     missing HTML script/stylesheet local assets).
  3. Mutating API endpoints (POST/PUT/PATCH/DELETE) missing an auth dependency.
  4. Placeholder / "fake UI" / stub handlers inside non-test route/UI code.
  5. Core modules lacking any reference in the repository's test suite.

Works generically across Python (FastAPI/Flask/SQLite), JS/TS, and HTML without hardcoded rules.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.ingestion.file_walker import FileRecord, walk_repository
from app.models.finding import Finding

_ROUTE_DECORATOR_RE = re.compile(
    r"""(?:router|app|bp|blueprint)\.(get|post|put|patch|delete)\(\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_JS_ROUTE_RE = re.compile(
    r"""(?:router|app)\.(get|post|put|patch|delete)\(\s*["'`]([^"'`]+)["'`]""",
    re.IGNORECASE,
)
_UI_FETCH_RE = re.compile(
    r"""(?:fetch|api|cached|axios\.(?:get|post|put|patch|delete)|requests\.(?:get|post|put|patch|delete)|httpx\.[a-z]+)\(\s*(?:f?"(/[^"]+)"|f?'(/[^']+)'|`(/[^`]+)`)""",
    re.IGNORECASE,
)
_METHOD_HINT_RE = re.compile(r"""method\s*:\s*["'](GET|POST|PUT|PATCH|DELETE)["']""", re.IGNORECASE)
_ASSET_ATTR_RE = re.compile(r"""<(?:script|link)\b[^>]*?\b(?:src|href)=["']([^"']+)["']""", re.IGNORECASE)
_STUB_TEXT_RE = re.compile(
    r"""\b(?:not implemented yet|coming soon|todo:\s*wire|placeholder ui|fake data|mock response)\b""",
    re.IGNORECASE,
)
_AUTH_HINT_RE = re.compile(
    r"""\b(?:require_auth|verify_token|current_user|get_current_user|login_required|auth_required|Depends\([^)]*auth)\b""",
    re.IGNORECASE,
)
_PUBLIC_MUTATION_RE = re.compile(
    r"""/(?:auth|login|logout|token|refresh|webhook|webhooks|health|ping|metrics)(?:/|$)""",
    re.IGNORECASE,
)
_CRUD_STORE_RE = re.compile(r"""def\s+(create|insert|store|add|delete|remove|update)_([a-z0-9_]+)\s*\(""")
_METHOD_WORDS = {"get", "post", "put", "patch", "delete"}


@dataclass
class RouteEndpoint:
    method: str
    path: str
    file_path: str
    line_start: int
    handler_name: str
    has_auth: bool
    is_stub: bool = False


@dataclass
class AuditReport:
    findings: list[Finding] = field(default_factory=list)
    endpoints: list[dict[str, Any]] = field(default_factory=list)
    lifecycle_gaps: list[dict[str, Any]] = field(default_factory=list)
    ui_contract_gaps: list[dict[str, Any]] = field(default_factory=list)
    auth_gaps: list[dict[str, Any]] = field(default_factory=list)
    stub_handlers: list[dict[str, Any]] = field(default_factory=list)
    untested_modules: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": {
                "total_findings": len(self.findings),
                "endpoints_scanned": len(self.endpoints),
                "lifecycle_gaps": len(self.lifecycle_gaps),
                "ui_contract_gaps": len(self.ui_contract_gaps),
                "auth_gaps": len(self.auth_gaps),
                "stub_handlers": len(self.stub_handlers),
                "untested_modules": len(self.untested_modules),
            },
            "lifecycle_gaps": self.lifecycle_gaps,
            "ui_contract_gaps": self.ui_contract_gaps,
            "auth_gaps": self.auth_gaps,
            "stub_handlers": self.stub_handlers,
            "untested_modules": self.untested_modules,
            "endpoints": self.endpoints,
            "findings": [
                {
                    "id": f.id,
                    "tool": f.tool,
                    "rule_id": f.rule_id,
                    "severity": f.severity,
                    "finding_type": f.finding_type,
                    "file_path": f.file_path,
                    "line_start": f.line_start,
                    "message": f.message,
                }
                for f in self.findings
            ],
        }


def _normalize_route_pattern(path: str) -> str:
    clean = path.split("?")[0].strip()
    out: list[str] = []
    i = 0
    n = len(clean)
    while i < n:
        if clean[i : i + 2] == "${":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if clean[j] == "{":
                    depth += 1
                elif clean[j] == "}":
                    depth -= 1
                j += 1
            expr = clean[i + 2 : j - 1]
            if "?" in expr and out[-1:] != ["/"]:
                out.append("")
            else:
                out.append("{param}")
            i = j
        else:
            out.append(clean[i])
            i += 1
    clean = "".join(out)
    clean = re.sub(r"\{[^}]+\}", "{param}", clean)
    clean = re.sub(r":[a-zA-Z_][a-zA-Z0-9_]*", "{param}", clean)
    return clean.rstrip("/") or "/"


def _resource_stem(path: str) -> str | None:
    norm = _normalize_route_pattern(path)
    parts = [p for p in norm.split("/") if p and p not in ("api", "v1", "v2", "{param}")]
    if not parts:
        return None
    last = parts[-1].lower()
    if last in {"status", "health", "search", "summary", "explain", "stream", "outbox", "flush"}:
        return None
    if last.endswith("ies") and len(last) > 4:
        return last[:-3] + "y"
    if last.endswith("s") and not last.endswith("ss") and len(last) > 3:
        return last[:-1]
    return last


def _route_to_regex(route_path: str) -> re.Pattern[str]:
    norm = _normalize_route_pattern(route_path)
    escaped = re.escape(norm).replace(r"\{param\}", r"[^/?]+")
    return re.compile(rf"^{escaped}$")


def _extract_python_routes(rel_path: str, source: str) -> list[RouteEndpoint]:
    routes: list[RouteEndpoint] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return routes

    lines = source.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        matched: list[tuple[str, str]] = []
        dec_text_parts: list[str] = []
        for dec in node.decorator_list:
            seg = ast.get_source_segment(source, dec) or ""
            dec_text_parts.append(seg)
            m = _ROUTE_DECORATOR_RE.search(seg)
            if m:
                matched.append((m.group(1).upper(), m.group(2)))
        if not matched:
            continue

        start = node.lineno
        end = getattr(node, "end_lineno", start)
        body_src = "\n".join(lines[max(0, start - 1) : min(len(lines), end)])
        sig_and_decs = "\n".join(dec_text_parts) + "\n" + "\n".join(lines[max(0, start - 1) : min(len(lines), start + 6)])
        has_auth = bool(_AUTH_HINT_RE.search(sig_and_decs) or _AUTH_HINT_RE.search(body_src))

        # Check trivial/stub bodies (only pass / NotImplementedError / placeholder string)
        is_stub = False
        stmts = [
            s for s in node.body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))
        ]
        if not stmts or (len(stmts) == 1 and isinstance(stmts[0], ast.Pass)):
            is_stub = True
        elif len(stmts) == 1 and isinstance(stmts[0], ast.Raise):
            raised = ast.get_source_segment(source, stmts[0]) or ""
            if "NotImplementedError" in raised:
                is_stub = True
        elif _STUB_TEXT_RE.search(body_src):
            is_stub = True

        for method, raw_path in matched:
            routes.append(
                RouteEndpoint(
                    method=method,
                    path=raw_path,
                    file_path=rel_path,
                    line_start=start,
                    handler_name=node.name,
                    has_auth=has_auth,
                    is_stub=is_stub,
                )
            )
    return routes


def _is_test_path(rel_path: str) -> bool:
    low = rel_path.replace("\\", "/").lower()
    name = low.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{low}"
        or low.startswith("tests/")
        or name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
    )


def run_audit_analysis(
    repo_path: Path | str,
    files: list[FileRecord] | None = None,
) -> AuditReport:
    """Run structural lifecycle, UI contract, auth guard, stub, and test-gap audit."""
    root = Path(repo_path).resolve()
    if files is None:
        files = walk_repository(root) if root.exists() else []

    report = AuditReport()
    endpoints: list[RouteEndpoint] = []
    ui_calls: list[tuple[str, str, str, int]] = []  # (method_hint, raw_url, rel_path, line_no)
    store_actions: dict[str, set[str]] = {}  # resource_stem -> {"delete", "create", ...}
    ui_texts: list[tuple[str, str]] = []
    test_contents: list[str] = []
    core_modules: list[tuple[str, str]] = []  # (stem, rel_path)
    html_files: list[tuple[Path, str, str]] = []

    for rec in files:
        rel = rec.path.replace("\\", "/")
        fpath = root / rel
        if not fpath.is_file() or rec.size_bytes > 512_000:
            continue
        try:
            content = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        if _is_test_path(rel):
            test_contents.append(content)
            continue

        low = rel.lower()
        if low.endswith(".py"):
            endpoints.extend(_extract_python_routes(rel, content))
            for verb, entity in _CRUD_STORE_RE.findall(content):
                stem = entity.lower().rstrip("s") if len(entity) > 3 else entity.lower()
                store_actions.setdefault(stem, set()).add(verb.lower())
            if "/core/" in f"/{low}" and not low.endswith("__init__.py"):
                mod_name = Path(rel).stem
                if mod_name not in ("__init__", "config"):
                    core_modules.append((mod_name, rel))

        if low.endswith((".js", ".jsx", ".ts", ".tsx")) or (
            low.endswith(".py") and ("/ui/" in f"/{low}" or "streamlit" in low or "dashboard" in low)
        ):
            ui_texts.append((rel, content))
            for m in _JS_ROUTE_RE.finditer(content):
                ln = content.count("\n", 0, m.start()) + 1
                endpoints.append(
                    RouteEndpoint(
                        method=m.group(1).upper(),
                        path=m.group(2),
                        file_path=rel,
                        line_start=ln,
                        handler_name="<route>",
                        has_auth=_AUTH_HINT_RE.search(content[max(0, m.start() - 120) : m.end() + 200]) is not None,
                        is_stub=bool(_STUB_TEXT_RE.search(content[m.end() : m.end() + 250])),
                    )
                )
            for idx, line in enumerate(content.splitlines(), start=1):
                for call in _UI_FETCH_RE.finditer(line):
                    url = call.group(1) or call.group(2) or call.group(3) or ""
                    if not url.startswith("/"):
                        continue
                    mm = _METHOD_HINT_RE.search(line)
                    mhint = mm.group(1).upper() if mm else "ANY"
                    ui_calls.append((mhint, url, rel, idx))

        if low.endswith((".html", ".htm")):
            html_files.append((fpath, rel, content))

    report.endpoints = [
        {
            "method": e.method,
            "path": e.path,
            "file_path": e.file_path,
            "line_start": e.line_start,
            "handler": e.handler_name,
            "has_auth": e.has_auth,
        }
        for e in endpoints
    ]

    # 1. Stub & "fake UI" placeholders
    for ep in endpoints:
        if ep.is_stub:
            item = {"file_path": ep.file_path, "line_start": ep.line_start, "path": ep.path, "method": ep.method}
            report.stub_handlers.append(item)
            report.findings.append(
                Finding(
                    tool="audit",
                    rule_id="audit-stub-handler",
                    message=f"Endpoint {ep.method} {ep.path} ({ep.handler_name}) looks like a stub or placeholder.",
                    severity="major",
                    file_path=ep.file_path,
                    line_start=ep.line_start,
                    line_end=ep.line_start,
                    finding_type="incomplete_feature",
                    confidence=0.85,
                )
            )
    for rel, content in ui_texts:
        for idx, line in enumerate(content.splitlines(), start=1):
            if _STUB_TEXT_RE.search(line):
                report.stub_handlers.append({"file_path": rel, "line_start": idx, "path": line.strip()[:80]})
                report.findings.append(
                    Finding(
                        tool="audit",
                        rule_id="audit-ui-placeholder",
                        message=f"Possible fake/placeholder UI handler at {rel}:{idx}: {line.strip()[:100]}",
                        severity="minor",
                        file_path=rel,
                        line_start=idx,
                        line_end=idx,
                        finding_type="incomplete_feature",
                        confidence=0.75,
                    )
                )

    # 2. Mutating API endpoints missing auth guard (only when repo uses auth at all)
    repo_uses_auth = any(e.has_auth for e in endpoints)
    if repo_uses_auth:
        for ep in endpoints:
            if ep.method in ("POST", "PUT", "PATCH", "DELETE") and not ep.has_auth:
                if _PUBLIC_MUTATION_RE.search(ep.path):
                    continue
                gap = {"method": ep.method, "path": ep.path, "file_path": ep.file_path, "line_start": ep.line_start}
                report.auth_gaps.append(gap)
                report.findings.append(
                    Finding(
                        tool="audit",
                        rule_id="audit-mutating-route-no-auth",
                        message=f"Mutating endpoint {ep.method} {ep.path} appears to lack an authentication dependency.",
                        severity="major",
                        file_path=ep.file_path,
                        line_start=ep.line_start,
                        line_end=ep.line_start,
                        finding_type="vulnerability",
                        confidence=0.80,
                    )
                )

    # 3. UI <-> API contract verification & HTML static asset existence
    if endpoints:
        backend_matchers = [(_route_to_regex(ep.path), ep) for ep in endpoints]
        seen_dead: set[tuple[str, str]] = set()
        for _mhint, raw_url, rel, idx in ui_calls:
            norm = _normalize_route_pattern(raw_url)
            if not norm.startswith("/api/"):
                continue
            if not any(rx.match(norm) for rx, _ep in backend_matchers):
                if (rel, norm) in seen_dead:
                    continue
                seen_dead.add((rel, norm))
                gap = {"file_path": rel, "line_start": idx, "url": raw_url, "kind": "dead_ui_call"}
                report.ui_contract_gaps.append(gap)
                report.findings.append(
                    Finding(
                        tool="audit",
                        rule_id="audit-dead-ui-endpoint",
                        message=f"UI client calls '{raw_url}' at {rel}:{idx}, which has no matching backend route.",
                        severity="major",
                        file_path=rel,
                        line_start=idx,
                        line_end=idx,
                        finding_type="bug",
                        confidence=0.85,
                    )
                )

        # Check if backend DELETE endpoints for core resources are actually wired into any UI client
        if ui_texts:
            combined_ui = "\n".join(c for _, c in ui_texts)
            for ep in endpoints:
                if ep.method != "DELETE":
                    continue
                stem = _resource_stem(ep.path)
                if not stem:
                    continue
                # Check if UI mentions DELETE together with resource stem/path prefix
                base_prefix = _normalize_route_pattern(ep.path).split("{param}")[0].rstrip("/")
                has_ui_wire = (
                    (base_prefix and base_prefix in combined_ui and "DELETE" in combined_ui.upper())
                    or f"delete {stem}" in combined_ui.lower()
                )
                if not has_ui_wire:
                    gap = {"file_path": ep.file_path, "line_start": ep.line_start, "path": ep.path, "resource": stem, "kind": "unwired_delete"}
                    report.lifecycle_gaps.append(gap)
                    report.findings.append(
                        Finding(
                            tool="audit",
                            rule_id="audit-unwired-delete-action",
                            message=f"Backend supports DELETE {ep.path}, but no UI control appears to invoke DELETE for '{stem}'.",
                            severity="minor",
                            file_path=ep.file_path,
                            line_start=ep.line_start,
                            line_end=ep.line_start,
                            finding_type="incomplete_feature",
                            confidence=0.72,
                        )
                    )

    # Lifecycle check: storage layer has delete_<entity> yet backend has POST/GET and zero DELETE for entity
    by_resource: dict[str, set[str]] = {}
    first_ep: dict[str, RouteEndpoint] = {}
    for ep in endpoints:
        stem = _resource_stem(ep.path)
        if not stem:
            continue
        by_resource.setdefault(stem, set()).add(ep.method)
        first_ep.setdefault(stem, ep)
    for stem, methods in by_resource.items():
        if "POST" in methods and "DELETE" not in methods:
            verbs = store_actions.get(stem, set())
            if "delete" in verbs or "remove" in verbs:
                ep = first_ep[stem]
                gap = {"resource": stem, "methods": sorted(methods), "store_verbs": sorted(verbs), "kind": "missing_delete_route"}
                report.lifecycle_gaps.append(gap)
                report.findings.append(
                    Finding(
                        tool="audit",
                        rule_id="audit-missing-lifecycle-delete",
                        message=f"Resource '{stem}' has storage delete/remove support and POST route, but no DELETE API route.",
                        severity="major",
                        file_path=ep.file_path,
                        line_start=ep.line_start,
                        line_end=ep.line_start,
                        finding_type="incomplete_feature",
                        confidence=0.80,
                    )
                )

    for fpath, rel, content in html_files:
        for attr in _ASSET_ATTR_RE.findall(content):
            if attr.startswith(("http://", "https://", "//", "data:", "#")):
                continue
            clean = attr.split("?")[0].lstrip("/")
            # Try relative to HTML file and static/<name> suffix
            rel_candidate = (fpath.parent / clean).resolve()
            tail_candidate = (fpath.parent / clean.replace("static/", "", 1)).resolve() if clean.startswith("static/") else None
            exists = rel_candidate.is_file() or (tail_candidate is not None and tail_candidate.is_file())
            if not exists:
                report.ui_contract_gaps.append({"file_path": rel, "asset": attr, "kind": "missing_asset"})
                report.findings.append(
                    Finding(
                        tool="audit",
                        rule_id="audit-missing-static-asset",
                        message=f"HTML file {rel} references local asset '{attr}' which was not found.",
                        severity="major",
                        file_path=rel,
                        line_start=1,
                        line_end=1,
                        finding_type="bug",
                        confidence=0.85,
                    )
                )

    # 4. Critical core modules without any test reference
    if test_contents:
        all_tests = "\n".join(test_contents)
        for mod_name, rel in core_modules:
            if mod_name not in all_tests:
                report.untested_modules.append(rel)
                report.findings.append(
                    Finding(
                        tool="audit",
                        rule_id="audit-untested-module",
                        message=f"Core module '{rel}' ({mod_name}) is not referenced by any test file.",
                        severity="info",
                        file_path=rel,
                        line_start=1,
                        line_end=1,
                        finding_type="test_gap",
                        confidence=0.70,
                    )
                )

    return report
