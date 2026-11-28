"""engines.py — how the Improvement Lab gets code edits from an LLM.

Two engines, both writing only inside the proposal's sandbox:

* ``litellm`` (built in): asks for aider-style SEARCH/REPLACE blocks and applies
  a block only if its SEARCH text matches the sandbox file EXACTLY ONCE — an
  edit cannot touch code the model merely imagined. Uses RepoIntel's LiteLLM
  provider chain (configured model first, then every keyed provider) so a 429
  on one provider falls through to the next.
* ``aider`` (optional): runs the aider CLI from its own venv
  (``AIDER_BIN`` or ``<workspace>/.venv-aider/Scripts/aider``) on the sandbox;
  on a rate-limit / provider failure the next model in the chain is tried.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from app.utils.logger import get_logger

logger = get_logger(__name__)

_BLOCK = re.compile(
    r"^(?P<path>[^\n`]+?)\s*\n(?:```[\w-]*\n)?<{5,9} SEARCH\s*\n(?P<search>.*?)\n?={5,9}\s*\n(?P<replace>.*?)\n?>{5,9} REPLACE",
    re.DOTALL | re.MULTILINE,
)

SYSTEM = """You are a careful senior engineer making a minimal, surgical change to an existing codebase.
Rules:
- Change only what the task needs. Keep every existing function, class, comment and behaviour unless the task explicitly requires changing it.
- Never replace working code with simplified code, stubs, `pass`, or placeholders such as "... existing code ...".
- Only use libraries that are already imported or listed in the project.
- Output ONLY SEARCH/REPLACE blocks in exactly this format (no other prose):

path/to/file.py
<<<<<<< SEARCH
exact existing lines copied from the file
=======
the replacement lines
>>>>>>> REPLACE

The SEARCH part must be copied character-for-character from the file shown and be unique in that file.
Use several small blocks rather than one large block."""


def parse_blocks(text: str) -> list[dict]:
    return [{"path": m.group("path").strip().strip("`").strip(), "search": m.group("search"),
             "replace": m.group("replace")} for m in _BLOCK.finditer(text or "")]


def apply_blocks(blocks: list[dict], root: Path, allowed: list[str]) -> dict[str, Any]:
    """Apply SEARCH/REPLACE blocks with exact, unique matching."""
    applied, rejected = [], []
    allowed_set = {a.replace("\\", "/") for a in allowed}
    for b in blocks:
        rel = b["path"].replace("\\", "/").lstrip("./")
        target = (root / rel).resolve()
        if allowed_set and rel not in allowed_set:
            rejected.append({**b, "reason": "file not in allowed targets"})
            continue
        if root.resolve() not in target.parents:
            rejected.append({**b, "reason": "path escapes the sandbox"})
            continue
        if not target.exists():
            if b["search"].strip():
                rejected.append({**b, "reason": "file does not exist"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(b["replace"], encoding="utf-8")
            applied.append({"path": rel, "created": True})
            continue
        text = target.read_text(encoding="utf-8")
        search = b["search"]
        n = text.count(search) if search else 0
        if n != 1:
            # tolerate only trailing-whitespace differences, never fuzzy content
            norm = "\n".join(l.rstrip() for l in text.splitlines())
            s2 = "\n".join(l.rstrip() for l in search.splitlines())
            if s2 and norm.count(s2) == 1:
                text, search = norm + ("\n" if text.endswith("\n") else ""), s2
                n = 1
        if n != 1:
            rejected.append({**b, "reason": "SEARCH text not found" if n == 0 else f"SEARCH text matches {n} places"})
            continue
        target.write_text(text.replace(search, b["replace"], 1), encoding="utf-8")
        applied.append({"path": rel, "created": False})
    return {"applied": applied, "rejected": [{k: v for k, v in r.items() if k != "replace"} for r in rejected]}


def _chain() -> list[str]:
    from app.config import get_settings
    from app.core.reasoning.llm_client import LitellmProvider

    return LitellmProvider(os.getenv("LAB_MODEL") or get_settings().llm_model).chain


def run_litellm(instruction: str, files: dict[str, str], root: Path, allowed: list[str],
                context: str = "", max_tokens: int = 4000) -> dict[str, Any]:
    import litellm

    chain = _chain()
    shown = "\n\n".join(f"{p}\n```\n{c}\n```" for p, c in files.items())
    user = (f"Task:\n{instruction}\n\n" + (f"Context from analysis:\n{context}\n\n" if context else "")
            + f"Files (only these may be edited):\n\n{shown}")
    t0 = time.monotonic()
    last_err = None
    for model in chain:
        try:
            resp = litellm.completion(
                model=model, temperature=0.1, max_tokens=max_tokens, num_retries=1,
                messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            )
            text = resp.choices[0].message.content or ""
            blocks = parse_blocks(text)
            result = apply_blocks(blocks, root, allowed)
            usage = getattr(resp, "usage", None)
            return {"engine": "litellm", "model": model, "blocks": len(blocks), **result,
                    "seconds": round(time.monotonic() - t0, 1),
                    "tokens": {"prompt": getattr(usage, "prompt_tokens", None),
                               "completion": getattr(usage, "completion_tokens", None)},
                    "raw_preview": text[:1500]}
        except Exception as exc:  # rate limit / provider error -> next model
            last_err = f"{model}: {type(exc).__name__}: {str(exc)[:200]}"
            logger.warning(f"lab: model failed, trying next ({last_err})")
    return {"engine": "litellm", "error": f"all models failed; last: {last_err}", "applied": [], "rejected": [],
            "seconds": round(time.monotonic() - t0, 1)}


REVIEW_SYSTEM = """You are a strict code reviewer. You receive a task and a unified diff that claims to do it.
Judge ONLY what the diff shows. Look for: behaviour regressions, broken compatibility with existing data or
callers, security mistakes, code removed or simplified that the task did not ask to remove, made-up APIs,
and whether the task is actually accomplished. Return ONLY JSON:
{"verdict": "approve" | "concerns" | "reject", "summary": "one sentence", "issues": ["specific issue", ...]}
Use "reject" only for changes that are unsafe or clearly wrong; "concerns" for things a human must check."""


def review_change(instruction: str, diff: str, exclude_model: str | None = None) -> dict:
    """Second-opinion review by a DIFFERENT model than the one that wrote the
    change (cross-verification). Advisory unless it rejects."""
    import json as _json

    import litellm

    chain = _chain()
    order = [m for m in chain if m != exclude_model] + [m for m in chain if m == exclude_model]
    last = None
    for model in order:
        try:
            resp = litellm.completion(
                model=model, temperature=0.0, max_tokens=700, num_retries=1,
                messages=[{"role": "system", "content": REVIEW_SYSTEM},
                          {"role": "user", "content": f"Task:\n{instruction}\n\nDiff:\n{diff[:12000]}"}])
            text = resp.choices[0].message.content or ""
            m = re.search(r"\{.*\}", text, re.DOTALL)
            data = _json.loads(m.group(0)) if m else {}
            verdict = str(data.get("verdict", "")).lower()
            if verdict not in ("approve", "concerns", "reject"):
                raise ValueError("unparseable review")
            return {"model": model, "verdict": verdict, "summary": str(data.get("summary", ""))[:400],
                    "issues": [str(i)[:300] for i in (data.get("issues") or [])][:8],
                    "independent": model != exclude_model}
        except Exception as exc:
            last = f"{model}: {type(exc).__name__}: {str(exc)[:150]}"
    return {"model": None, "verdict": "unavailable", "summary": f"review failed ({last})", "issues": []}


def aider_bin() -> str | None:
    env = os.getenv("AIDER_BIN")
    if env and Path(env).exists():
        return env
    ws = Path(__file__).resolve().parents[5]
    for cand in (ws / ".venv-aider" / "Scripts" / "aider.exe", ws / ".venv-aider" / "bin" / "aider"):
        if cand.exists():
            return str(cand)
    return shutil.which("aider")


def run_aider(instruction: str, root: Path, allowed: list[str], context: str = "",
              timeout: int = 240, budget: int = 600) -> dict[str, Any]:
    exe = aider_bin()
    if not exe:
        return {"engine": "aider", "error": "aider not installed (set AIDER_BIN or create .venv-aider)",
                "applied": [], "rejected": []}
    msg = instruction + (f"\n\nContext from analysis:\n{context}" if context else "") + \
        "\n\nKeep all existing functions and behaviour; make the smallest change that does the task."
    t0 = time.monotonic()
    last_err = None
    attempts: list[dict] = []
    # aider keeps settings/caches under the home folder: keep them in the workspace.
    home = Path(__file__).resolve().parents[5] / ".cache" / "aider-home"
    home.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "AIDER_ANALYTICS": "false", "AIDER_CHECK_UPDATE": "false",
           "PYTHONIOENCODING": "utf-8", "HOME": str(home), "USERPROFILE": str(home)}
    def snapshot() -> dict:
        return {f: (root / f).read_bytes() if (root / f).is_file() else None for f in allowed}

    for model in _chain():
        before = snapshot()
        cmd = [exe, "--model", model, "--edit-format", "diff", "--yes-always", "--no-stream",
               "--no-auto-commits", "--no-dirty-commits", "--no-pretty", "--no-fancy-input",
               "--no-show-model-warnings", "--no-check-update", "--analytics-disable",
               "--map-tokens", "1024", "--message", msg, *allowed]
        remaining = budget - (time.monotonic() - t0)
        if remaining < 30:
            last_err = "time budget exhausted"
            break
        try:
            # stdin closed: aider must never wait for a keyboard that is not there
            res = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                                 timeout=min(timeout, remaining), env=env, encoding="utf-8",
                                 errors="replace", stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            last_err = f"{model}: timeout"
            attempts.append({"model": model, "result": "timeout"})
            continue
        out = (res.stdout or "") + (res.stderr or "")
        changed = [f for f, v in snapshot().items() if v != before[f]]
        if changed:
            # The edit landed; console noise or a late crash in aider's own
            # output handling does not undo it (guards judge the result).
            attempts.append({"model": model, "result": "ok", "changed": changed, "tail": out[-400:]})
            return {"engine": "aider", "model": model, "seconds": round(time.monotonic() - t0, 1),
                    "applied": [{"path": p} for p in changed], "rejected": [], "attempts": attempts,
                    "raw_preview": out[-1500:]}
        failed = (res.returncode != 0 or re.search(r"RateLimit|rate limit|\b429\b|quota|Traceback|APIError|"
                                                   r"AuthenticationError|NotFoundError", out, re.I))
        attempts.append({"model": model, "result": "error" if failed else "ok", "tail": out[-400:]})
        if not failed:
            return {"engine": "aider", "model": model, "seconds": round(time.monotonic() - t0, 1),
                    "applied": [{"path": p} for p in allowed], "rejected": [], "attempts": attempts,
                    "raw_preview": out[-1500:]}
        last_err = f"{model}: exit {res.returncode}: {out[-300:]}"
        logger.warning(f"lab: aider failed with {model}, trying next")
    return {"engine": "aider", "error": f"all models failed; last: {last_err}", "applied": [], "rejected": [],
            "attempts": attempts, "seconds": round(time.monotonic() - t0, 1)}
