"""guards.py — non-destructive change guards for the Improvement Lab.

Every proposed change is compared file-by-file against the baseline snapshot.
A guard returns (ok, details); one failed *blocking* guard rejects the
proposal. Guards are deliberately conservative: during the testing phase a
false rejection costs a re-run, an accepted regression costs working code.
"""
from __future__ import annotations

import ast
import difflib
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

# Phrases models use when they elide code instead of keeping it ("lazy" edits).
_ELISION = re.compile(
    r"(\.\.\.\s*(existing|rest of|remaining|previous|other|unchanged)\b|"
    r"(rest|remainder) of (the )?(code|file|function|implementation)|"
    r"(code|implementation) (remains|stays) (the same|unchanged)|"
    r"#\s*\.\.\.\s*$|//\s*\.\.\.\s*$|same as before|unchanged code)",
    re.IGNORECASE,
)
_STUB_BODY = re.compile(r"^\s*(pass|\.\.\.|raise NotImplementedError(\(.*\))?|return None)\s*$")


def line_stats(before: str, after: str) -> dict:
    a, b = before.splitlines(), after.splitlines()
    added = removed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return {"before_lines": len(a), "after_lines": len(b), "added": added, "removed": removed,
            "removed_ratio": round(removed / max(1, len(a)), 3)}


def unified_diff(path: str, before: str, after: str) -> str:
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}"))


def _py_symbols(src: str) -> dict[str, ast.AST]:
    """Qualified names of functions/classes (top level and one class deep)."""
    out: dict[str, ast.AST] = {}
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return out
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[node.name] = node
            if isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        out[f"{node.name}.{sub.name}"] = sub
    return out


def _is_stub(fn: ast.AST) -> bool:
    body = list(getattr(fn, "body", []))
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]  # docstring
    if not body:
        return True
    if len(body) == 1:
        stmt = ast.unparse(body[0]) if hasattr(ast, "unparse") else ""
        return bool(_STUB_BODY.match(stmt))
    return False


def _real_statements(fn: ast.AST) -> int:
    return sum(1 for n in ast.walk(fn) if isinstance(n, ast.stmt)) - 1


def check_python(path: str, before: str | None, after: str) -> list[dict]:
    issues: list[dict] = []
    try:
        new_tree = ast.parse(after)
    except SyntaxError as exc:
        return [{"guard": "syntax", "blocking": True, "file": path,
                 "detail": f"SyntaxError line {exc.lineno}: {exc.msg}"}]
    if before is None:
        return issues
    old_syms, new_syms = _py_symbols(before), _py_symbols(after)
    removed = sorted(set(old_syms) - set(new_syms))
    if removed:
        issues.append({"guard": "removed_symbols", "blocking": True, "file": path,
                       "detail": f"functions/classes removed: {', '.join(removed[:10])}"})
    for name, old in old_syms.items():
        new = new_syms.get(name)
        if new is None or isinstance(old, ast.ClassDef):
            continue
        if not _is_stub(old) and _is_stub(new):
            issues.append({"guard": "stubbed_body", "blocking": True, "file": path,
                           "detail": f"'{name}' had a real body and is now a stub"})
        elif _real_statements(old) >= 6 and _real_statements(new) < _real_statements(old) * 0.4:
            issues.append({"guard": "gutted_body", "blocking": True, "file": path,
                           "detail": f"'{name}' shrank from {_real_statements(old)} to "
                                     f"{_real_statements(new)} statements"})
    return issues


def check_new_imports(path: str, before: str | None, after: str, roots: list[Path]) -> list[dict]:
    """New imports must resolve (installed package or module inside the repo)."""
    def imports(src: str) -> set[str]:
        out: set[str] = set()
        try:
            for n in ast.walk(ast.parse(src)):
                if isinstance(n, ast.Import):
                    out |= {a.name.split(".")[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
                    out.add(n.module.split(".")[0])
        except SyntaxError:
            pass
        return out

    issues = []
    for mod in sorted(imports(after) - imports(before or "")):
        local = any((r / mod).exists() or (r / f"{mod}.py").exists() for r in roots)
        try:
            found = importlib.util.find_spec(mod) is not None
        except (ImportError, ValueError):
            found = False
        if not (local or found):
            issues.append({"guard": "unresolved_import", "blocking": True, "file": path,
                           "detail": f"new import '{mod}' is not installed and not part of the repo"})
    return issues


def check_text(path: str, before: str | None, after: str, max_removed_ratio: float) -> list[dict]:
    issues: list[dict] = []
    added_lines = [l for l in after.splitlines() if l not in set((before or "").splitlines())]
    lazy = [l.strip() for l in added_lines if _ELISION.search(l)]
    if lazy:
        issues.append({"guard": "elided_code", "blocking": True, "file": path,
                       "detail": f"placeholder instead of code: {lazy[0][:120]}"})
    if before is not None:
        st = line_stats(before, after)
        if st["before_lines"] >= 20 and st["removed_ratio"] > max_removed_ratio:
            issues.append({"guard": "mass_deletion", "blocking": True, "file": path,
                           "detail": f"{st['removed']} of {st['before_lines']} lines removed "
                                     f"({st['removed_ratio']:.0%} > {max_removed_ratio:.0%})"})
        if not after.strip() and before.strip():
            issues.append({"guard": "emptied_file", "blocking": True, "file": path, "detail": "file emptied"})
    return issues


def check_syntax_other(path: str, after: str, workdir: Path) -> list[dict]:
    suffix = Path(path).suffix.lower()
    if suffix == ".json":
        try:
            json.loads(after)
        except ValueError as exc:
            return [{"guard": "syntax", "blocking": True, "file": path, "detail": f"invalid JSON: {exc}"}]
    if suffix in (".js", ".mjs", ".cjs") and shutil.which("node"):
        res = subprocess.run(["node", "--check", str(workdir / path)], capture_output=True, text=True)
        if res.returncode != 0:
            return [{"guard": "syntax", "blocking": True, "file": path,
                     "detail": (res.stderr or res.stdout).strip().splitlines()[-1][:200] if (res.stderr or res.stdout) else "node --check failed"}]
    return []


def analyzer_delta(path: str, before: str | None, after: str) -> list[dict]:
    """New major/critical findings from RepoIntel's own built-in analyzer."""
    if not path.endswith(".py"):
        return []
    try:
        from types import SimpleNamespace

        from app.core.analysis.builtin_analyzer import python_sql_injection_findings

        def count(src: str) -> int:
            return len(python_sql_injection_findings(SimpleNamespace(path=path), src, "lab"))
        new, old = count(after), count(before or "")
        if new > old:
            return [{"guard": "new_security_findings", "blocking": True, "file": path,
                     "detail": f"{new - old} new dynamic-SQL finding(s)"}]
    except Exception:
        return []
    return []


_PROTECTED_SUFFIXES = ("guards.py", "AGENTS.md", "CLAUDE.md", "cross_domain_cases.json")
_SKIP_MARKERS = re.compile(
    r"(?:pytest\.skip|@pytest\.mark\.(?:skip|skipif|xfail)|@unittest\.skip\w*|pytest\.xfail)(?![A-Za-z_])")


def _test_strength(src: str) -> dict | None:
    """Per-file assertion profile from the AST: real assertions (excluding
    always-true ones), trivial ones (assert True / assert 1), pytest.raises /
    self.assert* calls, and skip/xfail markers. None if the file does not parse."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    real, trivial, checks = [], 0, 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            t = node.test
            if isinstance(t, ast.Constant) and bool(t.value):
                trivial += 1
            elif (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], (ast.Eq, ast.Is))
                  and ast.dump(t.left) == ast.dump(t.comparators[0])):
                trivial += 1          # assert x == x
            else:
                real.append(ast.unparse(t))
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name == "raises" or name.startswith("assert"):
                checks += 1
    return {"real": real, "trivial": trivial, "checks": checks, "skips": len(_SKIP_MARKERS.findall(src))}


def _check_anti_goodhart(changes: dict[str, tuple[str | None, str]]) -> list[dict]:
    """Block patches that make the evaluation easier instead of the code better
    (Goodhart's law): any edit of the guard/rule/benchmark files, and any test
    change that removes or trivialises assertions, or adds skip/xfail."""
    issues: list[dict] = []
    for path, (before, after) in changes.items():
        np = path.replace("\\", "/")
        if (np.endswith(_PROTECTED_SUFFIXES) or "/benchmark/" in f"/{np}" or "/tests/eval/" in f"/{np}"):
            issues.append({"guard": "anti_goodhart", "blocking": True, "file": np,
                           "detail": f"'{np}' defines how changes are judged; the lab never edits it "
                                     "(change it by hand)."})
            continue
        is_test = "/tests/" in f"/{np}" or Path(np).name.startswith("test_") or np.endswith("_test.py")
        if not is_test or before is None or not np.endswith(".py"):
            continue
        b, a = _test_strength(before), _test_strength(after)
        if b is None or a is None:
            continue
        removed = [x for x in b["real"] if x not in a["real"]]
        weaker = (len(a["real"]) < len(b["real"]) or a["checks"] < b["checks"]
                  or len(a["real"]) + a["trivial"] < len(b["real"]) + b["trivial"]
                  or a["trivial"] > b["trivial"] or a["skips"] > b["skips"]
                  # an assertion was removed and nothing new was asserted instead
                  or (bool(removed) and not any(x not in b["real"] for x in a["real"])))
        if weaker:
            issues.append({"guard": "anti_goodhart", "blocking": True, "file": np,
                           "detail": (f"weakens tests in '{np}': real assertions {len(b['real'])} -> "
                                      f"{len(a['real'])}, trivial {b['trivial']} -> {a['trivial']}, "
                                      f"raises/assert* calls {b['checks']} -> {a['checks']}, "
                                      f"skip/xfail {b['skips']} -> {a['skips']}"
                                      + (f"; removed: {removed[0][:80]}" if removed else ""))})
    return issues


def evaluate_changes(changes: dict[str, tuple[str | None, str]], allowed: list[str], workdir: Path,
                     max_removed_ratio: float = 0.35, allow_new_files: bool = False) -> dict[str, Any]:
    """Run every guard over {path: (before_or_None, after)}."""
    issues: list[dict] = _check_anti_goodhart(changes)
    stats: dict[str, dict] = {}
    allowed_set = {a.replace("\\", "/") for a in allowed}
    roots = [workdir] + [p for p in workdir.iterdir() if p.is_dir()] if workdir.exists() else [workdir]
    for path, (before, after) in changes.items():
        norm = path.replace("\\", "/")
        if allowed_set and norm not in allowed_set and not (allow_new_files and before is None):
            issues.append({"guard": "out_of_scope", "blocking": True, "file": norm,
                           "detail": "file was not in the allowed target list"})
        if before is None and not allow_new_files and norm not in allowed_set:
            issues.append({"guard": "new_file", "blocking": True, "file": norm, "detail": "creates a new file"})
        stats[norm] = line_stats(before or "", after)
        issues += check_text(norm, before, after, max_removed_ratio)
        if norm.endswith(".py"):
            issues += check_python(norm, before, after)
            issues += check_new_imports(norm, before, after, roots)
            issues += analyzer_delta(norm, before, after)
        else:
            issues += check_syntax_other(norm, after, workdir)
    blocking = [i for i in issues if i["blocking"]]
    return {"ok": not blocking, "issues": issues, "stats": stats,
            "files_changed": len(changes),
            "lines_added": sum(s["added"] for s in stats.values()),
            "lines_removed": sum(s["removed"] for s in stats.values())}
