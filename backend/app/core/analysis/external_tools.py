"""External analyzers run on ingested repositories (FIX-TOOLS-01).

Thin wrappers around maintained tools instead of hand-written rules:

  * ruff       — pyflakes (F), bugbear (B), flake8-bandit security rules (S),
                 pylint errors (PLE), async pitfalls (ASYNC). One pass, very fast.
                 Bandit itself is not run separately: ruff's S rules are its port,
                 so running both would only duplicate findings.
  * vulture    — dead code (unused functions/classes/imports, unreachable code).
  * radon      — cyclomatic complexity hotspots (in-process API).
  * gitleaks   — committed secrets (values are always redacted).
  * pip-audit  — known vulnerabilities in pinned Python requirements (OSV/PyPI;
                 needs network, skipped offline).

Every runner is optional (missing tool -> []), bounded by a timeout, scoped to
the files RepoIntel indexed, and switched off with ENABLE_<TOOL>=0. Nothing
raises into the indexing pipeline.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from app.models.finding import Finding
from app.models.repository import FileRecord
from app.utils.logger import get_logger

logger = get_logger(__name__)

_WORKSPACE_TOOLS = Path(__file__).resolve().parents[5] / ".cache" / "tools" / "bin"


def _enabled(tool: str) -> bool:
    return os.getenv(f"ENABLE_{tool.upper()}", "1").strip().lower() not in ("0", "false", "no")


def _indexed(files: list[FileRecord] | None) -> set[str] | None:
    return {f.path.replace("\\", "/") for f in files} if files else None


def _rel(path: str, root: Path) -> str:
    p = Path(path)
    try:
        return (p if not p.is_absolute() else p.resolve().relative_to(root)).as_posix()
    except ValueError:
        return p.as_posix()


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(f"{cmd[0]} failed: {exc}")
        return None


def _module_available(name: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(name) is not None


# --------------------------------------------------------------------------- ruff

_RUFF_SELECT = "E9,F,B,S,PLE,ASYNC"
_RUFF_MAJOR = re.compile(r"^(F821|F811|F632|F702|F704|F706|F707|E9\d\d|PLE\d+|B006|B008|B023|B904|ASYNC\d+|S\d+)$")
# exec / eval / unsafe yaml.load are critical; SQL built with f-strings (S608),
# shell=True and pickle need context, so they are "major" review items
# (consistent with FIX-UI-16 for RepoIntel's own SQL rule).
_RUFF_CRITICAL = {"S102", "S307", "S506"}
# S101: asserts are fine. B008: FastAPI/Typer `Depends()`/`Option()` defaults are the
# framework idiom, not a bug.
_RUFF_IGNORE = "S101,B008"
# hard-coded-password heuristics fire on names like "token_type"; keep them low
_RUFF_WEAK = {"S105", "S106", "S107"}


def run_ruff(repo_path: Path | str, files: list[FileRecord] | None = None, timeout: int = 120) -> list[Finding]:
    if not _enabled("ruff") or not _module_available("ruff"):
        return []
    root = Path(repo_path).resolve()
    proc = _run([sys.executable, "-m", "ruff", "check", "--isolated", "--output-format", "json",
                 "--select", _RUFF_SELECT, "--ignore", _RUFF_IGNORE, "--exit-zero", "--no-cache",
                 "--extend-exclude", "data,node_modules,.venv,venv", "."], cwd=root, timeout=timeout)
    if proc is None or not proc.stdout.strip().startswith("["):
        return []
    keep = _indexed(files)
    out: list[Finding] = []
    trusted_sql: dict[str, set[int]] = {}
    for r in json.loads(proc.stdout):
        rel = _rel(r.get("filename", ""), root)
        if keep is not None and rel not in keep:
            continue
        code = r.get("code") or "ruff"
        if code == "S608":
            # FIX-050: same check as RepoIntel's own SQL rule — an f-string that
            # interpolates only constant identifiers or `$n` indices is not
            # injectable, so it is not reported.
            if rel not in trusted_sql:
                from app.core.analysis.builtin_analyzer import trusted_sql_lines
                try:
                    trusted_sql[rel] = trusted_sql_lines((root / rel).read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    trusted_sql[rel] = set()
            if (r.get("location") or {}).get("row") in trusted_sql[rel]:
                continue
        sev = "critical" if code in _RUFF_CRITICAL else ("major" if _RUFF_MAJOR.match(code) else "minor")
        if code in _RUFF_WEAK:
            sev = "minor"
        test_file = "/tests/" in f"/{rel}" or Path(rel).name.startswith("test_")
        if test_file and code.startswith("S"):
            continue  # security rules on test fixtures are noise
        loc, end = r.get("location") or {}, r.get("end_location") or {}
        out.append(Finding(
            id="", tool="ruff", rule_id=f"ruff-{code}", message=r.get("message", ""), severity=sev,
            finding_type="vulnerability" if code.startswith("S") else ("bug" if sev != "minor" else "code_smell"),
            file_path=rel, line_start=loc.get("row", 0), line_end=end.get("row", loc.get("row", 0)),
            metadata={"url": r.get("url"), "fixable": bool(r.get("fix"))},
        ))
    return out


# --------------------------------------------------------------------------- vulture

_VULTURE_LINE = re.compile(r"^(?P<file>.+?):(?P<line>\d+): (?P<msg>.+?) \((?P<conf>\d+)% confidence")


def _decorated_or_entry(path: Path, line: int) -> bool:
    """Framework entry points (decorated routes, fixtures, CLI commands) look
    unused to vulture; skip definitions that carry a decorator."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and (
                node.lineno == line or any(d.lineno == line for d in node.decorator_list)):
            return bool(node.decorator_list) or node.name.startswith(("test_", "__"))
    return False


def run_vulture(repo_path: Path | str, files: list[FileRecord] | None = None, timeout: int = 120) -> list[Finding]:
    if not _enabled("vulture") or not _module_available("vulture"):
        return []
    root = Path(repo_path).resolve()
    py = sorted(p for p in (_indexed(files) or set()) if p.endswith(".py")) if files else ["."]
    if not py:
        return []
    proc = _run([sys.executable, "-m", "vulture", *py, "--min-confidence", "60",
                 "--exclude", "*/tests/*,test_*.py,*/migrations/*"], cwd=root, timeout=timeout)
    if proc is None:
        return []
    out: list[Finding] = []
    for ln in proc.stdout.splitlines():
        m = _VULTURE_LINE.match(ln.strip())
        if not m:
            continue
        rel, line, msg, conf = _rel(m["file"], root), int(m["line"]), m["msg"], int(m["conf"])
        kind = msg.split(" '")[0].replace("unused ", "").replace(" ", "-")
        if conf < 90:
            # below 90% only definitions are worth a look (variables/attributes
            # at 60% are mostly settings fields and framework hooks)
            if kind not in ("function", "method", "class") or _decorated_or_entry(root / rel, line):
                continue
        out.append(Finding(
            id="", tool="vulture", rule_id=f"vulture-{kind}", message=f"{msg} (vulture {conf}% confidence)",
            severity="minor", finding_type="code_smell", file_path=rel, line_start=line, line_end=line,
            confidence=conf / 100.0, metadata={"confidence": conf},
        ))
    return out


# --------------------------------------------------------------------------- radon

def run_radon(repo_path: Path | str, files: list[FileRecord] | None = None, min_complexity: int = 15) -> list[Finding]:
    """Functions with cyclomatic complexity >= 15 (radon grade C high / D-F)."""
    if not _enabled("radon") or not _module_available("radon"):
        return []
    from radon.complexity import cc_rank, cc_visit

    root = Path(repo_path).resolve()
    out: list[Finding] = []
    seen: set = set()
    for rel in sorted(p for p in (_indexed(files) or set()) if p.endswith(".py")):
        try:
            blocks = cc_visit((root / rel).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        for b in blocks:
            # a class's own score aggregates its methods: report the methods
            items = list(b.methods) if hasattr(b, "methods") else [b]
            for it in items:
                cc = getattr(it, "complexity", 0)
                if cc < min_complexity or (rel, it.lineno, it.name) in seen:
                    continue
                seen.add((rel, it.lineno, it.name))
                grade = cc_rank(cc)
                out.append(Finding(
                    id="", tool="radon", rule_id=f"radon-complexity-{grade}",
                    message=f"'{it.name}' has cyclomatic complexity {cc} (grade {grade}); hard to test and change",
                    severity="major" if grade in ("E", "F") else "minor", finding_type="code_smell",
                    file_path=rel, line_start=it.lineno, line_end=getattr(it, "endline", it.lineno),
                    metadata={"complexity": cc, "grade": grade},
                ))
    return out


# --------------------------------------------------------------------------- gitleaks

_GITLEAKS_CONFIG = """[extend]
useDefault = true

[[allowlists]]
description = "vendored, generated and data folders"
paths = ['''(^|[/\\\\])(\\.venv|venv|node_modules|\\.git|__pycache__|\\.cache|\\.mypy_cache|\\.ruff_cache|dist|build)([/\\\\]|$)''']
"""


def gitleaks_bin() -> str | None:
    for cand in (os.getenv("GITLEAKS_BIN"), shutil.which("gitleaks"),
                 str(_WORKSPACE_TOOLS / "gitleaks.exe"), str(_WORKSPACE_TOOLS / "gitleaks")):
        if cand and Path(cand).is_file():
            return cand
    return None


def _git_ignored(root: Path, rels: list[str]) -> set[str]:
    if not rels or not (root / ".git").exists():
        return set()
    try:
        # NUL-separated: text-mode stdin on Windows would turn "\n" into "\r\n"
        # and git would then look for ".env\r", which never matches.
        proc = subprocess.run(["git", "check-ignore", "-z", "--stdin"], cwd=str(root),
                              input=chr(0).join(sorted(set(rels))).encode("utf-8"),
                              capture_output=True, timeout=30)
        return {p.replace("\\", "/") for p in proc.stdout.decode("utf-8", "replace").split(chr(0)) if p}
    except (OSError, subprocess.TimeoutExpired):
        return set()


def run_gitleaks(repo_path: Path | str, files: list[FileRecord] | None = None, timeout: int = 180) -> list[Finding]:
    exe = gitleaks_bin()
    if not _enabled("gitleaks") or not exe:
        return []
    root = Path(repo_path).resolve()
    with tempfile.TemporaryDirectory(prefix="ri-gitleaks-") as tmp:
        cfg, report = Path(tmp) / "gitleaks.toml", Path(tmp) / "report.json"
        cfg.write_text(_GITLEAKS_CONFIG, encoding="utf-8")
        proc = _run([exe, "dir", str(root), "--config", str(cfg), "--report-format", "json",
                     "--report-path", str(report), "--redact", "--no-banner", "--exit-code", "0",
                     "--max-target-megabytes", "2"], timeout=timeout)
        if proc is None or not report.is_file():
            return []
        try:
            leaks = json.loads(report.read_text(encoding="utf-8") or "[]")
        except ValueError:
            return []
    keep = _indexed(files)
    ignored = _git_ignored(root, [_rel(lk.get("File", ""), root) for lk in leaks])
    out: list[Finding] = []
    for lk in leaks:
        rel = _rel(lk.get("File", ""), root)
        if keep is not None and rel not in keep and not Path(rel).name.startswith(".env"):
            continue
        if rel in ignored:
            continue  # a secret in a git-ignored local file (.env) is where it belongs
        try:
            src_line = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()[lk.get("StartLine", 1) - 1]
        except (OSError, IndexError):
            src_line = "x"
        if re.match(r"^\s*[A-Za-z0-9_.-]+\s*[=:]\s*['\"]?['\"]?\s*(#.*)?$", src_line):
            continue  # empty KEY= placeholder
        out.append(Finding(
            id="", tool="gitleaks", rule_id=f"gitleaks-{lk.get('RuleID', 'secret')}",
            message=f"Possible secret ({lk.get('Description', 'secret')}); value redacted",
            severity="critical", finding_type="vulnerability", file_path=rel,
            line_start=lk.get("StartLine", 0), line_end=lk.get("EndLine", lk.get("StartLine", 0)),
            metadata={"entropy": lk.get("Entropy"), "rule": lk.get("RuleID")},
        ))
    return out


# --------------------------------------------------------------------------- pip-audit

_PIN = re.compile(r"^\s*([A-Za-z0-9_.\-\[\]]+)\s*==\s*([A-Za-z0-9_.+\-!]+)")


def run_pip_audit(repo_path: Path | str, files: list[FileRecord] | None = None, timeout: int = 120) -> list[Finding]:
    """Audit exactly-pinned requirements (name==version) without installing
    anything (--disable-pip --no-deps). Unpinned lines cannot be audited
    reliably and are skipped."""
    if not _enabled("pip_audit") or not _module_available("pip_audit"):
        return []
    root = Path(repo_path).resolve()
    reqs = sorted(p for p in (_indexed(files) or set())
                  if re.search(r"(^|/)requirements[^/]*\.txt$", p) and "/node_modules/" not in p)
    out: list[Finding] = []
    for rel in reqs[:5]:
        try:
            lines = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        pins = {}
        for i, ln in enumerate(lines, 1):
            m = _PIN.match(ln.split("#")[0])
            if m:
                pins[m[1].split("[")[0].lower().replace("_", "-")] = (m[2], i)
        if not pins:
            continue
        with tempfile.TemporaryDirectory(prefix="ri-pipaudit-") as tmp:
            req = Path(tmp) / "requirements.txt"
            req.write_text("\n".join(f"{n}=={v}" for n, (v, _) in pins.items()) + "\n", encoding="utf-8")
            proc = _run([sys.executable, "-m", "pip_audit", "-r", str(req), "--disable-pip", "--no-deps",
                         "-f", "json", "--progress-spinner", "off"], timeout=timeout)
        if proc is None or not proc.stdout.strip().startswith("{"):
            continue
        for dep in json.loads(proc.stdout).get("dependencies", []):
            name = (dep.get("name") or "").lower().replace("_", "-")
            for v in dep.get("vulns", []):
                line = pins.get(name, ("", 0))[1]
                fix = ", ".join(v.get("fix_versions") or []) or "no fixed version listed"
                out.append(Finding(
                    id="", tool="pip-audit", rule_id=f"pip-audit-{v.get('id')}",
                    message=f"{dep.get('name')} {dep.get('version')} has {v.get('id')} (fix: {fix})",
                    severity="major", finding_type="vulnerability", file_path=rel,
                    line_start=line, line_end=line,
                    metadata={"aliases": v.get("aliases"), "fix_versions": v.get("fix_versions")},
                ))
    return out


# --------------------------------------------------------------------------- all

RUNNERS = {"ruff": run_ruff, "vulture": run_vulture, "radon": run_radon,
           "gitleaks": run_gitleaks, "pip_audit": run_pip_audit}


def run_external_analyzers(repo_path: Path | str, files: list[FileRecord] | None = None) -> tuple[list[Finding], dict]:
    """Run every available analyzer; returns (findings, per-tool stats)."""
    import time

    findings: list[Finding] = []
    stats: dict = {}
    for name, fn in RUNNERS.items():
        t0 = time.monotonic()
        try:
            got = fn(repo_path, files)
        except Exception as exc:  # contract: an analyzer never breaks indexing
            logger.warning(f"{name} analyzer failed: {exc}")
            got = []
            stats[name] = {"error": str(exc)[:200]}
        findings += got
        stats.setdefault(name, {})
        stats[name].update({"findings": len(got), "seconds": round(time.monotonic() - t0, 2)})
    return findings, stats
