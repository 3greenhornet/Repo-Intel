"""Built-in static analyzer — "repointel" tool (gap-filler for §4.2.3).

2026 Structural Analysis Architecture:
- Tier 1: `ast-grep` (Rust-powered `ast_grep_py`) sub-15ms concrete syntax tree matching.
- Tier 2: Python `ast` standard library walker for exact semantic node checking.
- Tier 3: Regex fallbacks for non-compiling/broken code syntax.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

try:
    from ast_grep_py import SgRoot  # type: ignore
    HAS_AST_GREP = True
except ImportError:
    HAS_AST_GREP = False

from app.core.ingestion.file_walker import read_file_content
from app.models.code import CodeIntelligence
from app.models.finding import Finding
from app.models.repository import FileRecord
from app.utils.logger import get_logger

logger = get_logger(__name__)

_SQL_START = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|WITH|REPLACE|MERGE)\b", re.I)
_SQL_ANY = re.compile(r"\b(SELECT\b.+\bFROM|INSERT\s+INTO|UPDATE\b.+\bSET|DELETE\s+FROM)\b", re.I | re.S)
_DB_CALLS = {"execute", "executemany", "executescript", "fetch", "fetchrow", "fetchval",
             "fetchall", "fetchone", "raw", "text", "read_sql", "read_sql_query", "query"}


def _const_text(node) -> str:
    """Literal text of a str expression (f-string literal parts, concatenations)."""
    import ast as _ast

    if isinstance(node, _ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, _ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, _ast.Constant) and isinstance(v.value, str))
    if isinstance(node, _ast.BinOp):
        return _const_text(node.left) + " " + _const_text(node.right)
    return ""


def _dynamic_sql_kind(node) -> str | None:
    """'f-string' / '% formatting' / 'concatenation' / '.format()' when `node`
    builds SQL text from non-literal values, else None."""
    import ast as _ast

    if isinstance(node, _ast.JoinedStr) and any(isinstance(v, _ast.FormattedValue) for v in node.values):
        kind = "f-string"
    elif isinstance(node, _ast.BinOp) and isinstance(node.op, _ast.Mod) and _const_text(node.left):
        kind = "% formatting"
    elif isinstance(node, _ast.BinOp) and isinstance(node.op, _ast.Add) and not (
            isinstance(node.left, _ast.Constant) and isinstance(node.right, _ast.Constant)):
        kind = "concatenation"
    elif (isinstance(node, _ast.Call) and isinstance(node.func, _ast.Attribute)
          and node.func.attr == "format" and _const_text(node.func.value)):
        return "format" if (_SQL_START.search(_const_text(node.func.value))
                            or _SQL_ANY.search(_const_text(node.func.value))) else None
    else:
        return None
    text = _const_text(node)
    return kind if (_SQL_START.search(text) or _SQL_ANY.search(text)) else None


_CONST_NAME = re.compile(r"^_*[A-Z][A-Z0-9_]*$")
_LIST_ADDERS = {"append", "extend", "insert"}


def _own_nodes(scope) -> list:
    """FIX-050 — nodes of `scope` without the bodies of nested functions, so a module-level pass does not see every function's locals."""
    import ast as _ast

    out, stack = [], [scope]
    while stack:
        n = stack.pop()
        out.append(n)
        for c in _ast.iter_child_nodes(n):
            if isinstance(c, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.Lambda)):
                continue  # its body is another scope
            stack.append(c)
    return out


class _TrustScope:
    """FIX-050 — which local names only ever hold trusted SQL text.

    A name is trusted when every way it is bound in the scope is one of:
    `x = <trusted>`, `x: T = <trusted>`, `x += <trusted>` or
    `x.append/extend/insert(<trusted>)`. Any other binding (parameter,
    loop/with/comprehension target, tuple unpacking, walrus) makes it
    untrusted. Module-level bindings are consulted for names the function
    never binds."""

    def __init__(self, scope, module_scope=None):
        import ast as _ast

        self.values: dict[str, list] = {}
        self.untrusted: set[str] = set()
        self.parent = module_scope
        if isinstance(scope, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
            a = scope.args
            for arg in a.posonlyargs + a.args + a.kwonlyargs + [a.vararg, a.kwarg]:
                if arg is not None:
                    self.untrusted.add(arg.arg)
        recognised: set[int] = set()
        nodes = _own_nodes(scope)
        for n in nodes:
            if isinstance(n, _ast.Assign):
                if len(n.targets) == 1 and isinstance(n.targets[0], _ast.Name):
                    self.values.setdefault(n.targets[0].id, []).append(n.value)
                    recognised.add(id(n.targets[0]))
                elif (len(n.targets) == 1 and isinstance(n.targets[0], _ast.Tuple)
                      and isinstance(n.value, _ast.Tuple)
                      and len(n.targets[0].elts) == len(n.value.elts)):
                    # `a, b = [...], []` pairs up element by element
                    for t, v in zip(n.targets[0].elts, n.value.elts):
                        if isinstance(t, _ast.Name):
                            self.values.setdefault(t.id, []).append(v)
                            recognised.add(id(t))
            elif isinstance(n, (_ast.AnnAssign, _ast.AugAssign)) and isinstance(n.target, _ast.Name):
                if n.value is not None and (isinstance(n, _ast.AnnAssign) or isinstance(n.op, _ast.Add)):
                    self.values.setdefault(n.target.id, []).append(n.value)
                    recognised.add(id(n.target))
            elif (isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                  and n.func.attr in _LIST_ADDERS and isinstance(n.func.value, _ast.Name)):
                vals = n.args[1:] if n.func.attr == "insert" else n.args
                for v in vals:
                    # extend(iterable): trust the iterable's elements via the iterable itself
                    self.values.setdefault(n.func.value.id, []).append(v)
        for n in nodes:
            if isinstance(n, _ast.Name) and isinstance(n.ctx, _ast.Store) and id(n) not in recognised:
                self.untrusted.add(n.id)

    def name_trusted(self, name: str, seen: set) -> bool:
        if name in seen:
            return True  # a cycle adds nothing new; other bindings decide
        if name in self.untrusted:
            return False
        vals = self.values.get(name)
        if vals is None:
            if self.parent is not None:
                return self.parent.name_trusted(name, seen)
            return bool(_CONST_NAME.match(name))  # imported CONSTANT by convention
        seen = seen | {name}
        return all(_trusted_sql_part(v, self, seen) for v in vals)


def _trusted_sql_part(node, scope: "_TrustScope", seen: set | None = None) -> bool:
    """FIX-050 — True when `node` can only produce SQL text written by the
    program itself: literals, numbers, `len(...)` (for `$n` placeholder
    indices), CONSTANT names, and locals built only from those (column
    lists, `col = $n` clauses joined with a literal separator)."""
    import ast as _ast

    seen = seen or set()
    if isinstance(node, _ast.Constant):
        return isinstance(node.value, (str, int, float, bool)) or node.value is None
    if isinstance(node, _ast.JoinedStr):
        return all(_trusted_sql_part(v, scope, seen) for v in node.values)
    if isinstance(node, _ast.FormattedValue):
        return _trusted_sql_part(node.value, scope, seen)
    if isinstance(node, _ast.Name):
        return scope.name_trusted(node.id, seen)
    if isinstance(node, _ast.IfExp):
        return _trusted_sql_part(node.body, scope, seen) and _trusted_sql_part(node.orelse, scope, seen)
    if isinstance(node, _ast.BinOp) and isinstance(node.op, (_ast.Add, _ast.Mod)):
        return _trusted_sql_part(node.left, scope, seen) and _trusted_sql_part(node.right, scope, seen)
    if isinstance(node, (_ast.List, _ast.Tuple)):
        return all(_trusted_sql_part(e, scope, seen) for e in node.elts)
    if isinstance(node, _ast.Call):
        f = node.func
        if isinstance(f, _ast.Name) and f.id == "len":
            return True  # an int: the `$n` placeholder index
        if isinstance(f, _ast.Attribute) and f.attr in ("join", "format"):
            return (_trusted_sql_part(f.value, scope, seen)
                    and all(_trusted_sql_part(a, scope, seen) for a in node.args)
                    and all(_trusted_sql_part(k.value, scope, seen) for k in node.keywords))
    return False


def trusted_sql_lines(source: str) -> set[int]:
    """FIX-050 — first lines of SQL-building expressions that interpolate
    only trusted parts (see `_trusted_sql_part`). Used to drop ruff S608 hits
    on the same patterns."""
    import ast as _ast

    try:
        tree = _ast.parse(source)
    except SyntaxError:
        return set()
    module_trust = _TrustScope(tree)
    scopes = [n for n in _ast.walk(tree) if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))] + [tree]
    out: set[int] = set()
    for scope in scopes:
        trust = module_trust if scope is tree else _TrustScope(scope, module_trust)
        for n in _own_nodes(scope):
            if isinstance(n, (_ast.JoinedStr, _ast.BinOp, _ast.Call)) and _dynamic_sql_kind(n) \
                    and _trusted_sql_part(n, trust):
                out.add(n.lineno)
    return out


def python_sql_injection_findings(file, source: str, tool: str) -> list:
    """FIX-UI-16 — AST rule (cf. Bandit B608): SQL text built with f-strings,
    %-formatting, concatenation or .format() and passed to a DB call
    (execute/fetch*/text/read_sql...) either directly or via a local variable
    in the same function. Parameterised queries ($1 / ? / %s with params)
    are not flagged. Severity 'major': dynamic SQL is a review item; it is
    only an injection if user input reaches the interpolated value."""
    import ast as _ast

    try:
        tree = _ast.parse(source)
    except SyntaxError:
        return []
    out = []
    scopes = [n for n in _ast.walk(tree) if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))] + [tree]
    seen: set = set()
    module_trust = _TrustScope(tree)
    for scope in scopes:
        trust = module_trust if scope is tree else _TrustScope(scope, module_trust)
        dynamic_vars: dict = {}
        body_nodes = _own_nodes(scope)
        for n in body_nodes:
            if isinstance(n, _ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], _ast.Name):
                kind = _dynamic_sql_kind(n.value)
                if kind:
                    dynamic_vars[n.targets[0].id] = kind
        for n in body_nodes:
            if not (isinstance(n, _ast.Call) and n.args):
                continue
            fname = n.func.attr if isinstance(n.func, _ast.Attribute) else (
                n.func.id if isinstance(n.func, _ast.Name) else "")
            if fname not in _DB_CALLS:
                continue
            arg = n.args[0]
            kind = _dynamic_sql_kind(arg) or (dynamic_vars.get(arg.id) if isinstance(arg, _ast.Name) else None)
            if not kind or (n.lineno, fname) in seen:
                continue
            if _trusted_sql_part(arg, trust):
                continue  # FIX-050: only constant identifiers / $n indices interpolated
            seen.add((n.lineno, fname))
            out.append(Finding(
                tool=tool, rule_id="repointel:security/sql-string-concat",
                message=(f"SQL built with {kind} is passed to {fname}(). If any interpolated value can "
                         "come from user input this is an injection risk; pass values as query "
                         "parameters ($1 / ? / %s) and keep only trusted identifiers in the text."),
                severity="major", finding_type="vulnerability", file_path=file.path,
                line_start=n.lineno, line_end=getattr(n, "end_lineno", n.lineno),
            ))
    return out


SATD_PATTERNS = [
    (re.compile(r"TODO\(?([\w\- ]*)\)?", re.I), "TODO"),
    (re.compile(r"FIXME", re.I), "FIXME"),
    (re.compile(r"XXX[:\s]", re.I), "XXX"),
    (re.compile(r"HACK[:\s]", re.I), "HACK"),
    (re.compile(r"DEBT[:\s]", re.I), "DEBT"),
]

SECURITY_RULES = [
    ("repointel:security/sql-string-concat",
     # FIX-UI-16: the old class "[%f]" + re.I matched the letter F of FROM,
     # flagging virtually every SQL string (incl. parameterised $1 queries).
     re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b.{0,120}?"
                r"(%s|%d|%\(|\$\{|\"\s*\+|\+\s*\"|'\s*\+|\+\s*'|\.format\()", re.I),
     "critical", "vulnerability",
     "Possible SQL injection: SQL query built via string concatenation/formatting. Use parameterized queries."),
    ("repointel:security/eval-usage",
     re.compile(r"\beval\s*\("),
     "critical", "vulnerability",
     "Use of eval() executes arbitrary code — remove or replace with ast.literal_eval."),
    ("repointel:security/exec-usage",
     re.compile(r"\bexec\s*\("),
     "critical", "vulnerability",
     "Use of exec() executes arbitrary code."),
    ("repointel:security/shell-true",
     re.compile(r"shell\s*=\s*True"),
     "major", "vulnerability",
     "subprocess with shell=True is unsafe with untrusted input."),
    ("repointel:security/hardcoded-secret",
     re.compile(r"(?i)(password|passwd|secret|api_key|apikey|token)\s*=\s*['\"][^'\"]{6,}['\"]"),
     "blocker", "vulnerability",
     "Hardcoded credential detected — move to environment variable or secret store."),
    ("repointel:security/weak-hash",
     re.compile(r"\b(hashlib\.(md5|sha1))\b|\"md5\"|'md5'"),
     "major", "vulnerability",
     "Weak hash algorithm (MD5/SHA1) — use SHA-256 or better."),
]

BUG_RULES = [
    ("repointel:bug/bare-except",
     re.compile(r"^\s*except\s*:"),
     "major", "bug",
     "Bare `except:` swallows all errors including KeyboardInterrupt/SystemExit."),
    ("repointel:bug/mutable-default-arg",
     re.compile(r"def\s+\w+\s*\([^)]*=\s*(\[\]|\{\})"),
     "major", "bug",
     "Mutable default argument is shared across calls — use None + default inside."),
    ("repointel:bug/eq-none",
     re.compile(r"[=!]=\s*None|None\s*[!=]="),
     "minor", "bug",
     "Comparison to None should use `is None` / `is not None`."),
]

COMPLEXITY_THRESHOLD = 10
LONG_FUNCTION_LINES = 50
DEEP_NESTING = 5
MANY_PARAMS = 7


class BuiltinAnalyzer:
    """AST/regex static analyzer producing Finding objects in documented format."""

    name = "repointel"

    def analyze_file(self, file: FileRecord, source: str, symbols_for_file: list) -> list[Finding]:
        findings: list[Finding] = []
        lines = source.splitlines()

        # ---- Tier 1 ast-grep & Tier 2 AST / Regex structural rules ------------
        findings.extend(self._ast_structural_rules(file, source, lines))

        # ---- SATD comments (§4.2.4) -------------------------------------------
        findings.extend(self._satd_findings(file, lines))

        # ---- per-symbol structural metrics -------------------------------------
        for sym in symbols_for_file:
            if sym.type not in ("function", "class"):
                continue
            body = "\n".join(lines[sym.location.start_line - 1: sym.location.end_line])
            findings.extend(self._symbol_metrics(file, sym, body))

        # ---- file-level metrics ------------------------------------------------
        findings.extend(self._file_metrics(file, source, lines, symbols_for_file))
        return findings

    # -------------------------------------------------------------------- rules
    def _ast_structural_rules(self, file: FileRecord, source: str, lines: list[str]) -> list[Finding]:
        """Multi-tier structural analysis: ast-grep (Rust) -> Python AST -> Regex."""
        if file.language != "python":
            out = []
            out.extend(self._regex_rules(file, lines, SECURITY_RULES))
            out.extend(self._regex_rules(file, lines, BUG_RULES))
            return out

        # 1. Try ast-grep (Rust-powered CST pattern matching)
        if HAS_AST_GREP:
            try:
                findings = self._ast_grep_rules(file, source)
                findings.extend(python_sql_injection_findings(file, source, self.name))
                findings.extend(self._regex_rules(file, lines, [
                    r for r in SECURITY_RULES if r[0] in (
                        "repointel:security/hardcoded-secret",
                        "repointel:security/weak-hash",
                    )
                ]))
                return findings
            except Exception as exc:
                logger.debug(f"ast-grep execution failed, falling back to python ast: {exc}")

        # 2. Try Python AST walker (Standard library, 100% accurate, zero dependency)
        try:
            findings = self._python_ast_rules(file, source)
            findings.extend(python_sql_injection_findings(file, source, self.name))
            findings.extend(self._regex_rules(file, lines, [
                r for r in SECURITY_RULES if r[0] in (
                    "repointel:security/hardcoded-secret",
                    "repointel:security/weak-hash",
                )
            ]))
            return findings
        except SyntaxError:
            out = []
            out.extend(self._regex_rules(file, lines, SECURITY_RULES))
            out.extend(self._regex_rules(file, lines, BUG_RULES))
            return out

    def _ast_grep_rules(self, file: FileRecord, source: str) -> list[Finding]:
        findings: list[Finding] = []
        sg = SgRoot(source, "python")
        root = sg.root()

        # Rule: bare except
        for node in root.find_all(pattern="except:"):
            rng = node.range()
            line = rng.start.line + 1
            findings.append(Finding(
                tool=self.name,
                rule_id="repointel:bug/bare-except",
                message="Bare `except:` swallows all errors including KeyboardInterrupt/SystemExit.",
                severity="major",
                finding_type="bug",
                file_path=file.path,
                line_start=line,
                line_end=rng.end.line + 1,
            ))

        # Rule: mutable default args
        for pat in (
            "def $NAME($$$PRE, $ARG = [], $$$POST): $$$BODY",
            "def $NAME($$$PRE, $ARG = {}, $$$POST): $$$BODY",
            "def $NAME($$$PRE, $ARG = set(), $$$POST): $$$BODY",
        ):
            for node in root.find_all(pattern=pat):
                rng = node.range()
                line = rng.start.line + 1
                findings.append(Finding(
                    tool=self.name,
                    rule_id="repointel:bug/mutable-default-arg",
                    message="Mutable default argument is shared across calls — use None + default inside.",
                    severity="major",
                    finding_type="bug",
                    file_path=file.path,
                    line_start=line,
                    line_end=rng.end.line + 1,
                ))

        # Rule: comparison to None
        for pat in ("$X == None", "None == $X", "$X != None", "None != $X"):
            for node in root.find_all(pattern=pat):
                rng = node.range()
                line = rng.start.line + 1
                findings.append(Finding(
                    tool=self.name,
                    rule_id="repointel:bug/eq-none",
                    message="Comparison to None should use `is None` / `is not None`.",
                    severity="minor",
                    finding_type="bug",
                    file_path=file.path,
                    line_start=line,
                    line_end=rng.end.line + 1,
                ))

        # Rule: eval & exec usage
        for node in root.find_all(pattern="eval($$$ARGS)"):
            rng = node.range()
            findings.append(Finding(
                tool=self.name,
                rule_id="repointel:security/eval-usage",
                message="Use of eval() executes arbitrary code — remove or replace with ast.literal_eval.",
                severity="critical",
                finding_type="vulnerability",
                file_path=file.path,
                line_start=rng.start.line + 1,
                line_end=rng.end.line + 1,
            ))

        for node in root.find_all(pattern="exec($$$ARGS)"):
            rng = node.range()
            findings.append(Finding(
                tool=self.name,
                rule_id="repointel:security/exec-usage",
                message="Use of exec() executes arbitrary code.",
                severity="critical",
                finding_type="vulnerability",
                file_path=file.path,
                line_start=rng.start.line + 1,
                line_end=rng.end.line + 1,
            ))

        # Rule: shell=True
        for node in root.find_all(pattern="$CALL($$$PRE, shell=True, $$$POST)"):
            rng = node.range()
            findings.append(Finding(
                tool=self.name,
                rule_id="repointel:security/shell-true",
                message="subprocess with shell=True is unsafe with untrusted input.",
                severity="major",
                finding_type="vulnerability",
                file_path=file.path,
                line_start=rng.start.line + 1,
                line_end=rng.end.line + 1,
            ))

        return findings

    def _python_ast_rules(self, file: FileRecord, source: str) -> list[Finding]:
        findings: list[Finding] = []
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                findings.append(Finding(
                    tool=self.name,
                    rule_id="repointel:bug/bare-except",
                    message="Bare `except:` swallows all errors including KeyboardInterrupt/SystemExit.",
                    severity="major",
                    finding_type="bug",
                    file_path=file.path,
                    line_start=getattr(node, "lineno", 1),
                    line_end=getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                ))

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defaults = node.args.defaults + [d for d in node.args.kw_defaults if d is not None]
                for default in defaults:
                    if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                        findings.append(Finding(
                            tool=self.name,
                            rule_id="repointel:bug/mutable-default-arg",
                            message=f"Mutable default argument in function '{node.name}' is shared across calls — use None.",
                            severity="major",
                            finding_type="bug",
                            file_path=file.path,
                            line_start=getattr(default, "lineno", node.lineno),
                            line_end=getattr(default, "end_lineno", node.lineno),
                        ))

            if isinstance(node, ast.Compare):
                for op, comp in zip(node.ops, node.comparators):
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        is_left_none = isinstance(node.left, ast.Constant) and node.left.value is None
                        is_right_none = isinstance(comp, ast.Constant) and comp.value is None
                        if is_left_none or is_right_none:
                            findings.append(Finding(
                                tool=self.name,
                                rule_id="repointel:bug/eq-none",
                                message="Comparison to None should use `is None` / `is not None`.",
                                severity="minor",
                                finding_type="bug",
                                file_path=file.path,
                                line_start=getattr(node, "lineno", 1),
                                line_end=getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                            ))

            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in ("eval", "exec"):
                    findings.append(Finding(
                        tool=self.name,
                        rule_id=f"repointel:security/{node.func.id}-usage",
                        message=f"Use of {node.func.id}() executes arbitrary code — remove or replace with ast.literal_eval.",
                        severity="critical",
                        finding_type="vulnerability",
                        file_path=file.path,
                        line_start=getattr(node, "lineno", 1),
                        line_end=getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                    ))

            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        findings.append(Finding(
                            tool=self.name,
                            rule_id="repointel:security/shell-true",
                            message="subprocess with shell=True is unsafe with untrusted input.",
                            severity="major",
                            finding_type="vulnerability",
                            file_path=file.path,
                            line_start=getattr(node, "lineno", 1),
                            line_end=getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                        ))

        return findings


    # -------------------------------------------------------------------- rules
    def _regex_rules(self, file, lines, rules) -> list[Finding]:
        out: list[Finding] = []
        for rule_id, pattern, severity, ftype, message in rules:
            for lineno, line in enumerate(lines, start=1):
                if pattern.search(line):
                    out.append(Finding(
                        tool=self.name, rule_id=rule_id, message=message,
                        severity=severity, finding_type=ftype,
                        file_path=file.path, line_start=lineno, line_end=lineno,
                    ))
        return out

    def _satd_findings(self, file, lines) -> list[Finding]:
        out: list[Finding] = []
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped.startswith(("#", "//", "*", "/*", "<!--")):
                # still scan inline trailing comments in python
                if "#" not in line:
                    continue
            for pattern, tag in SATD_PATTERNS:
                m = pattern.search(line)
                if m:
                    out.append(Finding(
                        tool=self.name, rule_id=f"repointel:satd/{tag.lower()}",
                        message=f"Self-admitted technical debt ({tag}): {stripped[:120]}",
                        severity="minor", finding_type="td_prediction",
                        file_path=file.path, line_start=lineno, line_end=lineno,
                    ))
                    break
        return out

    def _symbol_metrics(self, file, sym, body: str) -> list[Finding]:
        out: list[Finding] = []
        line_count = sym.location.end_line - sym.location.start_line + 1
        complexity = self._cyclomatic(body)
        params = self._param_count(sym.signature or "")

        if sym.type == "function" and complexity > COMPLEXITY_THRESHOLD:
            out.append(Finding(
                tool=self.name, rule_id="repointel:smell/high-complexity",
                message=f"Function '{sym.name}' has cyclomatic complexity {complexity} (threshold {COMPLEXITY_THRESHOLD}).",
                severity="major" if complexity > COMPLEXITY_THRESHOLD * 2 else "minor",
                finding_type="code_smell", file_path=file.path,
                line_start=sym.location.start_line, line_end=sym.location.end_line,
                symbol_id=sym.id, confidence=complexity / (COMPLEXITY_THRESHOLD * 3),
            ))
        if sym.type == "function" and line_count > LONG_FUNCTION_LINES:
            out.append(Finding(
                tool=self.name, rule_id="repointel:smell/long-function",
                message=f"Function '{sym.name}' spans {line_count} lines (threshold {LONG_FUNCTION_LINES}).",
                severity="minor", finding_type="code_smell",
                file_path=file.path, line_start=sym.location.start_line,
                line_end=sym.location.end_line, symbol_id=sym.id,
            ))
        if sym.type == "function" and params > MANY_PARAMS:
            out.append(Finding(
                tool=self.name, rule_id="repointel:smell/long-parameter-list",
                message=f"Function '{sym.name}' takes {params} parameters (threshold {MANY_PARAMS}).",
                severity="minor", finding_type="code_smell",
                file_path=file.path, line_start=sym.location.start_line,
                symbol_id=sym.id,
            ))
        nesting = self._max_nesting(body)
        if nesting > DEEP_NESTING:
            out.append(Finding(
                tool=self.name, rule_id="repointel:smell/deep-nesting",
                message=f"'{sym.name}' nests {nesting} levels deep (threshold {DEEP_NESTING}).",
                severity="minor", finding_type="code_smell",
                file_path=file.path, line_start=sym.location.start_line, symbol_id=sym.id,
            ))
        return out

    def _file_metrics(self, file, source, lines, symbols) -> list[Finding]:
        out: list[Finding] = []
        functions = [s for s in symbols if s.type == "function"]
        classes = [s for s in symbols if s.type == "class"]
        loc = sum(1 for line in lines if line.strip() and not line.strip().startswith("#"))
        if loc > 500 and (len(functions) + len(classes)) / max(loc, 1) < 0.01:
            out.append(Finding(
                tool=self.name, rule_id="repointel:smell/god-file",
                message=f"File has {loc} LOC but only {len(functions)} functions / {len(classes)} classes.",
                severity="major", finding_type="code_smell",
                file_path=file.path, line_start=1, line_end=loc,
            ))
        return out

    # ------------------------------------------------------------------ metrics
    @staticmethod
    def _cyclomatic(body: str) -> int:
        score = 1
        for kw in ("if ", "elif ", "else:", "for ", "while ", "except", "case ", "and ", "or ", "?:"):
            score += body.count(kw)
        return score

    @staticmethod
    def _param_count(signature: str) -> int:
        inner = signature[signature.find("(") + 1: signature.rfind(")")] if "(" in signature else ""
        parts = [p for p in inner.split(",") if p.strip() and p.strip() not in ("self", "cls")]
        return len(parts)

    @staticmethod
    def _max_nesting(body: str) -> int:
        depth = max_depth = 0
        for ch in body:
            if ch == "{":
                depth += 1
                max_depth = max(max_depth, depth)
            elif ch == "}":
                depth = max(0, depth - 1)
        # Python: indentation-based
        indents: list[int] = []
        for line in body.splitlines():
            if line.strip():
                indents.append(len(line) - len(line.lstrip()))
        if indents:
            max_depth = max(max_depth, max(indents) // 4)
        return max_depth


def run_builtin_analysis(
    repo_path: Path | str, files: list[FileRecord], code_intelligence: CodeIntelligence
) -> list[Finding]:
    """Run the built-in analyzer over all code files (driver)."""
    analyzer = BuiltinAnalyzer()
    symbols_by_file: dict[str, list] = {}
    for sym in code_intelligence.symbols:
        symbols_by_file.setdefault(sym.file_path, []).append(sym)

    findings: list[Finding] = []
    analyzed = 0
    for file in files:
        if file.category not in ("code",):
            # SATD also lives in comments of config/docs — scan .py only for AST rules
            continue
        content, ok = read_file_content(repo_path, file.path)
        if not ok:
            continue
        analyzed += 1
        file_findings = analyzer.analyze_file(file, content, symbols_by_file.get(file.path, []))
        findings.extend(file_findings)

    logger.info("builtin_analysis_complete", extra={"extra_fields": {
        "files_analyzed": analyzed, "findings": len(findings),
        "by_severity": _count_by(findings, "severity"),
        "by_type": _count_by(findings, "finding_type"),
    }})
    return findings


def _count_by(findings, attr) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in findings:
        key = getattr(f, attr, "unknown") or "unknown"
        out[key] = out.get(key, 0) + 1
    return out
