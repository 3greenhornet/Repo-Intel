"""lab.py — the Improvement Lab: propose -> evaluate -> apply -> revert.

Lifecycle of one proposal (all state under <data_dir>/lab/<id>/):

1. snapshot   copy the repo's tracked + untracked (non-ignored) files into
              sandbox/ and commit them as the baseline. The user's repository
              and its .git are never written to at this stage.
2. baseline   run the test command in the sandbox and record per-test results.
3. edit       an engine (litellm SEARCH/REPLACE, or aider) edits the sandbox.
4. evaluate   guards (scope, syntax, deletions, removed/stubbed functions,
              elision placeholders, unresolved imports, new security findings)
              + the test command again; any test that passed in the baseline
              and fails now is a regression. Verdict: ready | rejected.
5. apply      (explicit user action) only if the repository files still equal
              the baseline; originals are backed up, new files written.
6. revert     (explicit user action) restores the backups, only if the files
              still equal what apply wrote (nobody edited them since).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app.core.lab import engines, guards
from app.utils.logger import get_logger

logger = get_logger(__name__)
_RUN_LOCK = threading.Lock()
_MAX_FILE_BYTES = 400_000


def _sha(text: str | bytes) -> str:
    return hashlib.sha256(text if isinstance(text, bytes) else text.encode("utf-8")).hexdigest()


def allowed_root() -> Path:
    """Repositories the lab may write to (LAB_ALLOWED_ROOT, default: the workspace)."""
    env = os.getenv("LAB_ALLOWED_ROOT")
    return Path(env).resolve() if env else Path(__file__).resolve().parents[5]


class LabError(ValueError):
    pass


class ImprovementLab:
    RUNNING = ("queued", "snapshotting", "baseline_tests", "editing", "evaluating")

    def __init__(self, data_dir: Path) -> None:
        self.root = Path(data_dir) / "lab"
        self.root.mkdir(parents=True, exist_ok=True)
        # A proposal that was running when the server stopped can never finish.
        for f in self.root.glob("*/proposal.json"):
            try:
                prop = json.loads(f.read_text(encoding="utf-8"))
                if prop.get("status") in self.RUNNING:
                    prop["error"] = "interrupted: the server restarted while this proposal was running"
                    prop.setdefault("events", []).append({"t": round(time.time(), 1), "status": "failed",
                                                          "note": prop["error"]})
                    prop["status"] = "failed"
                    f.write_text(json.dumps(prop, indent=2, default=str), encoding="utf-8")
                    shutil.rmtree(f.parent / "sandbox", ignore_errors=True)
            except (OSError, ValueError):
                continue

    # ------------------------------------------------------------------ storage
    def _dir(self, pid: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{12}", pid or ""):
            raise LabError("invalid proposal id")
        return self.root / pid

    def load(self, pid: str) -> dict:
        p = self._dir(pid) / "proposal.json"
        if not p.exists():
            raise LabError("proposal not found")
        # Windows: a concurrent os.replace() by the worker thread can make the
        # file briefly unreadable (sharing violation) — retry instead of failing.
        for attempt in range(20):
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except (PermissionError, ValueError):
                if attempt == 19:
                    raise
                time.sleep(0.05)

    def _save(self, prop: dict) -> None:
        d = self._dir(prop["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "proposal.json.tmp"
        tmp.write_text(json.dumps(prop, indent=2, default=str), encoding="utf-8")
        for attempt in range(40):  # a reader holding the file open blocks replace on Windows
            try:
                os.replace(tmp, d / "proposal.json")
                return
            except PermissionError:
                if attempt == 39:
                    raise
                time.sleep(0.05)

    def list(self) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            f = d / "proposal.json"
            if f.exists():
                p = json.loads(f.read_text(encoding="utf-8"))
                out.append({k: p.get(k) for k in ("id", "repo_id", "repo_path", "instruction", "status",
                                                  "verdict", "engine", "created_at", "files", "summary")})
        return out

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                              encoding="utf-8", errors="replace")

    def _snapshot(self, repo: Path, sandbox: Path) -> int:
        listed = self._git(repo, "ls-files", "-co", "--exclude-standard", "-z")
        if listed.returncode != 0:
            raise LabError(f"not a git repository: {repo}")
        n = 0
        for rel in filter(None, listed.stdout.split("\0")):
            src = repo / rel
            if not src.is_file() or src.stat().st_size > 5_000_000:
                continue
            dst = sandbox / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n += 1
        self._git(sandbox, "init", "-q")
        self._git(sandbox, "add", "-A")
        self._git(sandbox, "-c", "user.name=lab", "-c", "user.email=lab@localhost",
                  "commit", "-qm", "baseline", "--no-verify")
        return n

    @staticmethod
    def _run_tests(cmd: str, cwd: Path, timeout: int) -> dict:
        """Run a pytest command and parse per-test outcomes (-rA summary)."""
        if not cmd:
            return {"skipped": True}
        full = cmd if "-rA" in cmd else cmd + " -rA"
        if "pytest" in full and "--color" not in full:
            full += " --color=no"
        t0 = time.monotonic()
        # Colour codes in front of PASSED/FAILED made every result unparseable
        # (0 tests seen => regressions invisible). Force plain output.
        env = {**os.environ, "REPOINTEL_WARMUP": "0", "PYTHONIOENCODING": "utf-8",
               "NO_COLOR": "1", "PY_COLORS": "0", "FORCE_COLOR": "0"}
        env.pop("FORCE_COLOR", None)
        try:
            res = subprocess.run(full, cwd=str(cwd), shell=True, capture_output=True, text=True,
                                 timeout=timeout, env=env, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return {"error": f"timed out after {timeout}s", "results": {}}
        out = re.sub(r"\x1b\[[0-9;]*m", "", res.stdout or "")
        results: dict[str, str] = {}
        for m in re.finditer(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+(\S+)", out, re.M):
            results[m.group(2).replace("\\", "/")] = m.group(1)
        summary = (out.strip().splitlines() or [""])[-1][-200:]
        return {"returncode": res.returncode, "results": results, "summary": summary,
                "seconds": round(time.monotonic() - t0, 1),
                "passed": sum(v == "PASSED" for v in results.values()),
                "failed": sum(v in ("FAILED", "ERROR") for v in results.values())}

    @staticmethod
    def default_test_command(sandbox: Path) -> tuple[str, str]:
        py = sys.executable
        if (sandbox / "backend" / "tests" / "unit").is_dir():
            return f'"{py}" -m pytest tests/unit -q -p no:cacheprovider', "backend"
        if (sandbox / "ice" / "tests" / "unit").is_dir():
            return f'"{py}" -m pytest tests/unit -m unit -q -p no:cacheprovider', "ice"
        if (sandbox / "tests").is_dir():
            return f'"{py}" -m pytest tests -q -p no:cacheprovider', "."
        return "", "."

    @staticmethod
    def discover_target_files(
        repo: Path,
        instruction: str,
        repo_id: str | None = None,
        limit: int = 5,
    ) -> list[str]:
        """Select the most relevant target files automatically via RepoIntel retrieval + lexical scoring."""
        scores: dict[str, float] = {}
        want_tests = any(w in instruction.lower() for w in ("test", "pytest", "assert", "spec"))

        # 1. Prefer already-indexed RepoIntel hybrid search + graph impact if active.
        if repo_id:
            try:
                from app import main as main_mod

                p1 = getattr(main_mod, "_phase1", None)
                p2 = getattr(main_mod, "_phase2", None)
                if p1 is not None and p2 is not None and repo_id in p1.vector_indexer.indexes:
                    step4 = p2.retrieval.execute_step_4(repo_id, instruction, top_k=12)
                    for rank_i, ev in enumerate(step4.evidence):
                        fp = ev.chunk.file_path.replace("\\", "/")
                        if (repo / fp).is_file():
                            scores[fp] = scores.get(fp, 0.0) + max(1.0, 12.0 - rank_i)
                            if ev.chunk.symbol_name:
                                for imp in p1.graph_store.get_impact_analysis(repo_id, ev.chunk.symbol_name)[:5]:
                                    imp_fp = (imp.get("file_path") or "").replace("\\", "/")
                                    if imp_fp and (repo / imp_fp).is_file():
                                        scores[imp_fp] = scores.get(imp_fp, 0.0) + 1.5
            except Exception:
                pass

        # 2. Fast lexical + filename scoring across local repo working tree (zero external deps).
        tokens = {
            tok.lower()
            for tok in re.findall(r"[A-Za-z0-9_]+", instruction)
            if len(tok) >= 3
        }
        from app.core.ingestion.file_walker import walk_repository

        for rec in walk_repository(repo):
            rel = rec.path.replace("\\", "/")
            if rec.category in ("binary", "generated", "vendored") or rec.size_bytes > _MAX_FILE_BYTES:
                continue
            is_test = "/tests/" in f"/{rel.lower()}" or Path(rel).name.lower().startswith("test_")
            path_lower = rel.lower()
            s = scores.get(rel, 0.0)
            for tok in tokens:
                if tok in path_lower:
                    s += 4.0
            fpath = repo / rel
            if s > 0 or (tokens and rec.category in ("code", "config")):
                try:
                    head = fpath.read_text(encoding="utf-8", errors="ignore")[:24000].lower()
                    hits = sum(1 for tok in tokens if tok in head)
                    s += hits * 1.2
                except OSError:
                    pass
            if s > 0:
                if is_test and not want_tests:
                    s *= 0.6
                scores[rel] = s

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return [fp for fp, _sc in ranked[:max(1, min(limit, 8))]]


    # ------------------------------------------------------------------ propose
    def create(self, repo_id: str, repo_path: str, instruction: str, files: list[str] | None = None,
               engine: str = "litellm", test_command: str | None = None, test_cwd: str | None = None,
               context: str = "", max_removed_ratio: float = 0.35, allow_new_files: bool = False,
               test_timeout: int = 900) -> dict:
        repo = Path(repo_path).resolve()
        if not repo.is_dir():
            raise LabError(f"repository folder not found: {repo}")
        if not repo.is_relative_to(allowed_root()):
            raise LabError(f"the lab only works on repositories under {allowed_root()}")
        cleaned = [f.replace("\\", "/").lstrip("/") for f in (files or []) if f and f.strip()]
        auto_discovered = False
        if not cleaned:
            cleaned = self.discover_target_files(repo, instruction, repo_id=repo_id)
            auto_discovered = True
        if not cleaned or len(cleaned) > 8:
            raise LabError("pick 1-8 target files (or provide more specific keywords for auto-discovery)")
        for f in cleaned:
            if ".." in f.split("/") or re.match(r"^[A-Za-z]:", f):
                raise LabError(f"invalid path: {f}")
        files = cleaned
        if engine not in ("litellm", "aider"):
            raise LabError("engine must be litellm or aider")
        pid = uuid.uuid4().hex[:12]
        prop = {"id": pid, "repo_id": repo_id, "repo_path": str(repo), "instruction": instruction.strip(),
                "files": files, "auto_discovered_files": auto_discovered, "engine": engine,
                "context": context[:4000],
                "max_removed_ratio": max_removed_ratio, "allow_new_files": allow_new_files,
                "status": "queued", "created_at": time.time(), "events": []}
        self._save(prop)
        threading.Thread(target=self._run, args=(pid, test_command, test_cwd, test_timeout),
                         daemon=True, name=f"lab-{pid}").start()
        return prop

    def _event(self, prop: dict, status: str, note: str = "") -> None:
        prop["status"] = status
        prop["events"].append({"t": round(time.time(), 1), "status": status, "note": note[:300]})
        self._save(prop)

    def _run(self, pid: str, test_command: str | None, test_cwd: str | None, test_timeout: int) -> None:
        prop = self.load(pid)
        d = self._dir(pid)
        sandbox = d / "sandbox"
        with _RUN_LOCK:
            try:
                self._event(prop, "snapshotting")
                n = self._snapshot(Path(prop["repo_path"]), sandbox)
                missing = [f for f in prop["files"] if not (sandbox / f).is_file()]
                if missing and not prop["allow_new_files"]:
                    raise LabError(f"target files not in the repository: {missing}")
                baseline = {f: (sandbox / f).read_text(encoding="utf-8", errors="replace")
                            for f in prop["files"] if (sandbox / f).is_file()}
                if any(len(t) > _MAX_FILE_BYTES for t in baseline.values()):
                    raise LabError("a target file is too large for the lab")
                prop["baseline_hashes"] = {f: _sha(t) for f, t in baseline.items()}
                prop["snapshot_files"] = n

                cmd, cwd = (test_command, test_cwd or ".") if test_command else self.default_test_command(sandbox)
                prop["test_command"], prop["test_cwd"] = cmd, cwd
                self._event(prop, "baseline_tests", cmd or "no test command")
                before_tests = self._run_tests(cmd, sandbox / cwd, test_timeout)
                prop["tests_before"] = {k: v for k, v in before_tests.items() if k != "results"}

                max_attempts = 3 if prop["engine"] == "litellm" else 1
                repair_note = ""
                edit: dict = {}
                changes: dict[str, tuple[str | None, str]] = {}
                verdict: dict = {}
                after_tests: dict = {"skipped": True}
                regressions: list[str] = []
                fixed: list[str] = []

                for attempt in range(1, max_attempts + 1):
                    if attempt > 1:
                        for bf, btxt in baseline.items():
                            tp = sandbox / bf
                            tp.parent.mkdir(parents=True, exist_ok=True)
                            tp.write_text(btxt, encoding="utf-8")
                        for ap in edit.get("applied", []):
                            ap_path = ap.get("path", "")
                            if ap_path and ap_path not in baseline:
                                (sandbox / ap_path).unlink(missing_ok=True)
                        self._event(prop, "editing", f"repair attempt {attempt}/{max_attempts}")
                    else:
                        self._event(prop, "editing", f"engine={prop['engine']}")

                    attempt_context = prop["context"]
                    if repair_note:
                        attempt_context = (attempt_context + "\n\n" + repair_note).strip()

                    if prop["engine"] == "aider":
                        edit = engines.run_aider(prop["instruction"], sandbox, prop["files"], attempt_context)
                    else:
                        edit = engines.run_litellm(prop["instruction"], baseline, sandbox, prop["files"], attempt_context)
                    prop["edit"] = edit
                    prop["attempts"] = attempt

                    if edit.get("error"):
                        if attempt < max_attempts:
                            repair_note = f"Previous attempt error: {edit['error']}. Emit exact SEARCH/REPLACE blocks matching the shown files."
                            continue
                        raise LabError(edit["error"])

                    changes = {}
                    for f in sorted(set(prop["files"]) | {a["path"] for a in edit.get("applied", [])}):
                        p = sandbox / f
                        after = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
                        before = baseline.get(f)
                        if before != after:
                            changes[f] = (before, after)
                    if not changes:
                        if attempt < max_attempts:
                            rej = edit.get("rejected", [])
                            repair_note = f"Previous SEARCH blocks did not match ({rej}). Copy the exact lines verbatim into <<<SEARCH."
                            continue
                        prop["verdict"] = {"ok": False, "reason": "the model produced no applicable change",
                                           "rejected_blocks": edit.get("rejected", [])}
                        self._event(prop, "rejected", "no change")
                        return

                    self._event(prop, "evaluating")
                    verdict = guards.evaluate_changes(changes, prop["files"], sandbox,
                                                      prop["max_removed_ratio"], prop["allow_new_files"])
                    after_tests = self._run_tests(cmd, sandbox / cwd, test_timeout)
                    after_res = after_tests.get("results") or {}
                    broken_run = (after_tests.get("returncode") not in (0, None)
                                  and any(s == "ERROR" for s in after_res.values()))
                    regressions = sorted(t for t, s in (before_tests.get("results") or {}).items()
                                         if s == "PASSED" and (after_res.get(t) in ("FAILED", "ERROR")
                                                               or (t not in after_res and broken_run)))
                    fixed = sorted(t for t, s in (before_tests.get("results") or {}).items()
                                   if s in ("FAILED", "ERROR") and (after_tests.get("results") or {}).get(t) == "PASSED")
                    prop["tests_after"] = {k: v for k, v in after_tests.items() if k != "results"}
                    if regressions:
                        verdict["issues"].append({"guard": "test_regression", "blocking": True, "file": "",
                                                  "detail": f"{len(regressions)} test(s) now fail: {', '.join(regressions[:5])}"})
                        verdict["ok"] = False
                    if after_tests.get("error"):
                        verdict["issues"].append({"guard": "tests_error", "blocking": True, "file": "",
                                                  "detail": after_tests["error"]})
                        verdict["ok"] = False

                    if verdict["ok"] or attempt >= max_attempts:
                        break
                    blockers = "; ".join(f"{i.get('guard')}: {i.get('detail')}" for i in verdict["issues"] if i.get("blocking"))
                    test_tail = (after_tests.get("tail") or "")[-1000:]
                    repair_note = f"Previous attempt failed verification ({blockers})." + (f"\nTest output:\n{test_tail}" if test_tail else "")
                verdict["tests_fixed"] = fixed
                verdict["rejected_blocks"] = edit.get("rejected", [])
                if not (before_tests.get("results") or {}):
                    verdict["issues"].append({
                        "guard": "no_tests", "blocking": False, "file": "",
                        "detail": "no tests were executed, so behaviour was not verified; review the diff carefully "
                                  "or pass a test command"})
                # Cross-verification: a different model reviews the diff.
                diff_text = "".join(guards.unified_diff(f, b or "", a) for f, (b, a) in changes.items())
                review = engines.review_change(prop["instruction"], diff_text, exclude_model=edit.get("model"))
                prop["review"] = review
                if review.get("verdict") == "reject":
                    verdict["issues"].append({"guard": "critic_rejected", "blocking": True, "file": "",
                                              "detail": f"{review.get('model')}: {review.get('summary', '')[:200]}"})
                    verdict["ok"] = False
                elif review.get("verdict") == "concerns":
                    verdict["issues"].append({"guard": "critic_concerns", "blocking": False, "file": "",
                                              "detail": f"{review.get('model')}: {review.get('summary', '')[:200]}"})
                prop["verdict"] = verdict
                prop["diff"] = "".join(guards.unified_diff(f, b or "", a) for f, (b, a) in changes.items())
                (d / "patch.diff").write_text(prop["diff"], encoding="utf-8")
                prop["proposed"] = {f: a for f, (_b, a) in changes.items()}
                prop["summary"] = (f"{len(changes)} file(s), +{verdict['lines_added']}/-{verdict['lines_removed']}, "
                                   f"tests {after_tests.get('passed', '?')} passed / {after_tests.get('failed', '?')} failed"
                                   f" (baseline {before_tests.get('passed', '?')}/{before_tests.get('failed', '?')})")
                # "ready" only when nothing needs a human look; otherwise
                # "review": apply then requires an explicit acknowledgement.
                warnings = [i for i in verdict["issues"] if not i["blocking"]]
                status = "rejected" if not verdict["ok"] else ("review" if warnings else "ready")
                if status == "rejected":
                    self._attach_ice_advice(prop)
                self._event(prop, status, "; ".join(
                    i["detail"] for i in verdict["issues"] if i["blocking"] or status == "review")[:300])
            except Exception as exc:
                prop["error"] = f"{type(exc).__name__}: {exc}"[:500]
                self._attach_ice_advice(prop)
                self._event(prop, "failed", prop["error"])
            finally:
                # The sandbox is only needed while evaluating; the proposal keeps
                # the proposed file contents and the diff.
                shutil.rmtree(sandbox, ignore_errors=True)

    # ------------------------------------------------------------------ apply / revert / discard
    @staticmethod
    def _attach_ice_advice(prop: dict) -> None:
        """Best-effort: when a Lab proposal fails or is rejected, ask ICE for guidance."""
        try:
            from app.core.bridge.ice_client import get_ice_client

            client = get_ice_client()
            if not client.is_reachable():
                return
            goal = f"Fix failed lab proposal: {prop.get('instruction', '')[:160]}"
            adv = client.advise(goal=goal, repo_id=prop.get("repo_id"))
            if isinstance(adv, dict) and adv.get("status") != "offline_fallback":
                prop["ice_advice"] = adv
        except Exception:
            pass

    def apply(self, pid: str, force: bool = False, acknowledge: bool = False) -> dict:
        prop = self.load(pid)
        if prop["status"] not in ("ready", "review", "rejected"):
            raise LabError(f"cannot apply a proposal in state '{prop['status']}'")
        if prop["status"] == "rejected" and not force:
            raise LabError("the guards rejected this proposal; it can only be applied with force")
        if prop["status"] == "review" and not (acknowledge or force):
            raise LabError("this proposal has review warnings; confirm you reviewed them (acknowledge)")
        repo = Path(prop["repo_path"])
        if not repo.resolve().is_relative_to(allowed_root()):
            raise LabError("repository is outside the allowed root")
        stale = []
        for f, h in prop.get("baseline_hashes", {}).items():
            p = repo / f
            cur = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
            if cur is None or _sha(cur) != h:
                stale.append(f)
        if stale:
            raise LabError(f"files changed since the proposal was made: {stale}; re-run the proposal")
        backup = self._dir(pid) / "backup"
        backup.mkdir(exist_ok=True)
        written = {}
        for f, content in prop["proposed"].items():
            p = repo / f
            if p.is_file():
                (backup / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, backup / f)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            written[f] = _sha(content)
        prop["applied"] = {"at": time.time(), "hashes": written, "from_status": prop["status"],
                           "forced": bool(force and prop["status"] == "rejected"),
                           "acknowledged": bool(acknowledge)}
        self._event(prop, "applied", ", ".join(written))
        return prop

    def revert(self, pid: str) -> dict:
        prop = self.load(pid)
        if prop["status"] != "applied":
            raise LabError("only an applied proposal can be reverted")
        repo = Path(prop["repo_path"])
        changed = []
        for f, h in prop["applied"]["hashes"].items():
            p = repo / f
            if not p.is_file() or _sha(p.read_text(encoding="utf-8", errors="replace")) != h:
                changed.append(f)
        if changed:
            raise LabError(f"files were edited after apply: {changed}; revert them manually (patch.diff is kept)")
        backup = self._dir(pid) / "backup"
        for f in prop["applied"]["hashes"]:
            src = backup / f
            if src.is_file():
                shutil.copy2(src, repo / f)
            else:
                (repo / f).unlink(missing_ok=True)  # file was created by the proposal
        self._event(prop, "reverted")
        return prop

    def discard(self, pid: str) -> dict:
        prop = self.load(pid)
        if prop["status"] == "applied":
            raise LabError("revert before discarding an applied proposal")
        if prop["status"] in self.RUNNING:
            raise LabError("proposal is still running")
        shutil.rmtree(self._dir(pid), ignore_errors=True)
        return {"id": pid, "discarded": True}


discover_target_files = ImprovementLab.discover_target_files
