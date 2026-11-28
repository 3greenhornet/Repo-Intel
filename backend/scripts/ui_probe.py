"""Live headless UI & API contract probe for RepoIntel (and optional ICE).

Validates without external dependencies (using FastAPI TestClient in-process or
live HTTP URLs), plus runs a real headless Chromium DOM/console audit when Playwright
and its browser binaries are available.

Usage:
    python scripts/ui_probe.py [--url http://127.0.0.1:8000]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_STATIC_REF_RE = re.compile(r"""<(?:script|link)\b[^>]*?\b(?:src|href)=["'](/static/[^"'?]+)""", re.IGNORECASE)
_JS_API_RE = re.compile(
    r"""(?:api|cached|fetch)\(\s*(?:"(/api/v1/[^"]+)"|'(/api/v1/[^']+)'|`(/api/v1/[^`]+)`)"""
)


def _substitute_js_templates(url: str) -> str:
    """Replace balanced JS `${...}` template expressions cleanly even when quotes appear inside."""
    out: list[str] = []
    i = 0
    n = len(url)
    while i < n:
        if url[i : i + 2] == "${":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if url[j] == "{":
                    depth += 1
                elif url[j] == "}":
                    depth -= 1
                j += 1
            expr = url[i + 2 : j - 1]
            # Preserve query-string suffix boundary if the template expression appends ?foo=...
            if "?" in expr and not out[-1:] == ["/"]:
                out.append("")
            else:
                out.append("placeholder")
            i = j
        else:
            out.append(url[i])
            i += 1
    return "".join(out)


def _match_route(clean_url: str, route_regexes: list[re.Pattern[str]], registered_paths: set[str]) -> bool:
    if any(rx.match(clean_url) for rx in route_regexes):
        return True
    # Also match dynamic action suffix (e.g. /proposals/placeholder/placeholder -> /proposals/{pid}/apply)
    parts = clean_url.strip("/").split("/")
    for rp in registered_paths:
        rparts = rp.strip("/").split("/")
        if len(parts) != len(rparts):
            continue
        if all(p == rp_part or rp_part.startswith("{") or p == "placeholder" for p, rp_part in zip(parts, rparts)):
            return True
    return False


def probe_in_process() -> dict[str, Any]:
    """Run UI, asset, OpenAPI, and contract checks via FastAPI TestClient."""
    os.environ.setdefault("REPOINTEL_WARMUP", "0")
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    failures: list[str] = []
    checks: dict[str, Any] = {}

    for path in ("/", "/api/v1/health", "/api/v1/repos", "/api/v1/lab/status", "/api/v1/ice/outbox"):
        resp = client.get(path)
        checks[path] = resp.status_code
        if resp.status_code >= 500:
            failures.append(f"GET {path} returned {resp.status_code}")

    html = client.get("/").text
    assets = _STATIC_REF_RE.findall(html)
    checks["static_assets"] = {}
    for asset in assets:
        r = client.get(asset)
        checks["static_assets"][asset] = r.status_code
        if r.status_code != 200 or not r.text.strip():
            failures.append(f"Static asset {asset} failed ({r.status_code})")

    # Verify static JS static /api/v1/... endpoints exist in OpenAPI spec
    openapi = client.get("/openapi.json").json()
    registered = set(openapi.get("paths", {}).keys())
    route_regexes = [
        re.compile("^" + re.sub(r"\\\{[^}]+\\\}", r"[^/?]+", re.escape(p)) + "$")
        for p in registered
    ]
    app_js = client.get("/static/app.js").text
    unmatched_js_apis: list[str] = []
    for g1, g2, g3 in _JS_API_RE.findall(app_js):
        raw = g1 or g2 or g3
        clean = _substitute_js_templates(raw).split("?")[0]
        if not _match_route(clean, route_regexes, registered):
            unmatched_js_apis.append(clean)
    checks["unmatched_js_apis"] = sorted(set(unmatched_js_apis))
    if unmatched_js_apis:
        failures.append(f"app.js references missing API paths: {sorted(set(unmatched_js_apis))}")

    return {"ok": not failures, "failures": failures, "checks": checks}


def probe_live_url(base_url: str) -> dict[str, Any]:
    """Probe a running RepoIntel HTTP instance + optional Playwright console/DOM check."""
    import httpx

    base = base_url.rstrip("/")
    failures: list[str] = []
    checks: dict[str, Any] = {}
    with httpx.Client(timeout=8.0) as client:
        for path in ("/", "/api/v1/health", "/api/v1/repos", "/api/v1/lab/status"):
            r = client.get(f"{base}{path}")
            checks[path] = r.status_code
            if r.status_code >= 400:
                failures.append(f"GET {path} -> {r.status_code}")
        html = client.get(f"{base}/").text
        for asset in _STATIC_REF_RE.findall(html):
            r = client.get(f"{base}{asset}")
            checks[asset] = r.status_code
            if r.status_code != 200:
                failures.append(f"GET {asset} -> {r.status_code}")

    playwright_status = "skipped (not installed)"
    try:
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH",
                              str(Path(__file__).resolve().parents[3] / ".cache" / "ms-playwright"))
        from playwright.sync_api import sync_playwright

        pages_checked = _walk_pages(sync_playwright, base, failures)
        checks["pages_checked"] = pages_checked
        playwright_status = "passed" if not any(f.startswith("[ui]") for f in failures) else "failed"
    except ImportError as exc:
        playwright_status = f"skipped ({exc})"

    checks["playwright"] = playwright_status
    return {"ok": not failures, "failures": failures, "checks": checks}


_GLITCH_RE = re.compile(r"\b(undefined|NaN)\b|\[object Object\]")


def _walk_pages(sync_playwright, base: str, failures: list[str]) -> list[dict]:
    """Open every page linked from the navigation in headless Chromium and
    record console errors, uncaught exceptions, failed API calls (>= 500)
    and text glitches a user would see ("undefined", "NaN", "[object Object]")."""
    out: list[dict] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
        page.on("console", lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None)
        page.on("response", lambda r: errors.append(f"HTTP {r.status} {r.url}")
                if r.status >= 500 and "/api/" in r.url else None)
        page.goto(base, wait_until="load")
        page.wait_for_selector("#nav a", timeout=30000)
        hrefs = [h for h in page.eval_on_selector_all("#nav a", "els => els.map(e => e.getAttribute('href'))")
                 if h and h.startswith("#/")]
        for href in hrefs:
            errors.clear()
            page.goto(f"{base}/{href}", wait_until="load")
            # the dashboard polls, so "network idle" never happens: wait until the
            # page's skeleton placeholders are gone (rendered or errored), max 60 s
            try:
                page.wait_for_function(
                    "() => { const v = document.querySelector('#view');"
                    " return v && !v.querySelector('.skeleton') && v.innerText.trim().length > 0; }",
                    timeout=60000)
            except Exception:
                errors.append("page did not finish rendering within 60 s")
            text = page.inner_text("#view") if page.locator("#view").count() else page.inner_text("body")
            glitches = sorted({m.group(0) for m in _GLITCH_RE.finditer(text)})
            row = {"page": href, "errors": list(errors), "glitches": glitches, "chars": len(text)}
            out.append(row)
            for e in errors:
                failures.append(f"[ui] {href}: {e[:200]}")
            if glitches:
                failures.append(f"[ui] {href}: visible text contains {glitches}")
        browser.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="RepoIntel UI & contract probe")
    parser.add_argument("--url", default="", help="Optional running server URL (defaults to in-process TestClient)")
    args = parser.parse_args()
    result = probe_live_url(args.url) if args.url else probe_in_process()
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
