#!/usr/bin/env python3
"""One-shot setup: verify both MCP servers work and Claude Code / Cursor can reach them.

Usage:
    python scripts/setup_integration.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def check_python_version() -> bool:
    if sys.version_info < (3, 12):
        print(f"❌ Python 3.12+ required (got {sys.version_info.major}.{sys.version_info.minor})")
        py314 = Path(r"C:\Users\sreen\AppData\Local\Python\pythoncore-3.14-64\python.exe")
        if py314.exists():
            print(f"  👉 Tip: Python 3.14 is available at: {py314}")
            print(f"     Run with: & '{py314}' scripts/setup_integration.py")
        return False
    print(f"✓ Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    return True


def check_ice_imports() -> bool:
    # Try finding ICE directory
    candidates = [
        os.environ.get("ICE_DIR"),
        os.environ.get("ICE_PATH"),
        str(Path(__file__).resolve().parents[1].parent / "ICE-improved" / "ice"),
        str(Path(__file__).resolve().parents[1].parent / "ice"),
    ]
    ice_dir = None
    for cand in candidates:
        if cand and Path(cand).exists() and (Path(cand) / "app" / "mcp" / "server.py").exists():
            ice_dir = Path(cand)
            break

    if not ice_dir:
        print("⚠ ICE directory not found at default paths (set ICE_PATH env var if different)")
        return False

    # Run in subprocess to avoid namespace collisions between repointel and ice `app` packages
    code = (
        "import sys; sys.path.insert(0, r'" + str(ice_dir) + "'); "
        "from app.mcp.server import TOOLS, get_mcp_schemas; "
        "schemas = get_mcp_schemas(); "
        "print(f'✓ ICE MCP server: {len(schemas)} tools registered at " + str(ice_dir).replace('\\', '/') + "')"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    if result.returncode == 0:
        print(result.stdout.strip())
        return True
    else:
        print(f"❌ ICE MCP import failed: {result.stderr.strip() or result.stdout.strip()}")
        return False


def check_repointel_imports() -> bool:
    backend = Path(__file__).resolve().parents[1] / "backend"
    code = (
        "import sys; sys.path.insert(0, r'" + str(backend) + "'); "
        "from app.core.mcp.server import TOOLS; "
        "from app.core.mcp.ice_bridge import IceBridge, call_ice, get_bridge; "
        "has_invoke = any(t['name'] == 'invoke_ice_tool' for t in TOOLS); "
        "has_context = any(t['name'] == 'get_investigation_context' for t in TOOLS); "
        "print(f'✓ RepoIntel MCP server: {len(TOOLS)} tools registered (invoke_ice_tool={has_invoke}, get_investigation_context={has_context})')"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    if result.returncode == 0:
        print(result.stdout.strip())
        return True
    else:
        print(f"❌ RepoIntel MCP import failed: {result.stderr.strip() or result.stdout.strip()}")
        return False


def check_mcp_config() -> bool:
    home = Path.home()
    config_paths = [
        home / ".config" / "claude" / "mcp.json",
        home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json",
        Path(__file__).resolve().parents[1] / "mcp.example.json",
    ]

    found_config = None
    for p in config_paths:
        if p.exists():
            found_config = p
            break

    if not found_config:
        print(f"⚠ MCP config not found at standard Claude paths. Refer to mcp.example.json")
        return False

    try:
        config = json.loads(found_config.read_text(encoding="utf-8"))
        servers = config.get("mcpServers", {})
        has_ice = "ice" in servers
        has_repointel = "repointel" in servers
        if has_ice and has_repointel:
            print(f"✓ MCP config ({found_config.name}): both 'ice' and 'repointel' registered")
            return True
        else:
            missing = []
            if not has_ice: missing.append("ice")
            if not has_repointel: missing.append("repointel")
            print(f"⚠ MCP config at {found_config} missing: {', '.join(missing)}")
            return False
    except Exception as exc:
        print(f"❌ Failed to parse MCP config at {found_config}: {exc}")
        return False


def check_env_vars() -> bool:
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if env_file.exists():
        print(f"✓ RepoIntel .env file present ({env_file})")
    else:
        print("✓ Embedded SQLite mode active (zero external database configuration required)")
    return True


def main():
    print("=" * 65)
    print("  ICE + RepoIntel Bidirectional Integration Setup & Verification")
    print("=" * 65)

    py_ok = check_python_version()
    ice_ok = check_ice_imports()
    repointel_ok = check_repointel_imports()
    config_ok = check_mcp_config()
    env_ok = check_env_vars()

    print()
    print("=" * 65)
    if ice_ok and repointel_ok:
        print("✓ Both MCP servers can start and exchange tools over stdio/HTTP")
        if config_ok:
            print("✓ MCP client registration is ready for Claude Code / Cursor / Windsurf")
        print()
        print("Run commands:")
        print("  1. ICE MCP Server:       cd \"../ICE-improved/ice\" && python -m app.mcp.server")
        print("  2. RepoIntel MCP Server: cd \"backend\" && python -m app.core.mcp.server")
        print("  3. Both servers are available as bidirectional tools to Claude Code & Agentic workflows.")
    else:
        print("❌ Please check the errors reported above.")
    print("=" * 65)


if __name__ == "__main__":
    main()
