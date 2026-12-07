"""FIX-UI-LEARN: explain anything on screen at the reader's level.

A finding, an ICE idea card, a case item or a selected phrase is explained for one of three readers:
someone new to programming, someone with some experience, or an expert. The explanation names the
basic ideas the reader needs first (each of which can be explained in turn), why it matters in this
code, what to do, and when it is acceptable to leave it as it is. One language-model call; results
are cached per (level, item). Without a model, a fallback says so and invents nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from pathlib import PurePosixPath
from typing import Any

LEVELS = {
    "new": ("The reader has just started programming. Use no jargon; when a technical word is "
            "unavoidable, define it in one plain sentence. Use one everyday analogy. List in "
            "'basics' the foundations they must understand first, starting from the most basic "
            "(for example: what a function is, what a file path is, what 'async' code is)."),
    "some": ("The reader can program but does not know this area. Explain the concept and why it "
             "matters in this code. Define less common terms in 'basics'."),
    "expert": ("The reader is an experienced engineer. Be brief and precise: the mechanism, the "
               "consequence, edge cases and the fix. 'basics' may be empty."),
}
KINDS = {"finding", "idea", "case", "term", "text", "answer"}
_SECRET = re.compile(r"(^|/)(\.env(?!\.example$)[^/]*|id_[rd]sa[^/]*|[^/]*\.(pem|key|p12|pfx|db|sqlite3?)"
                     r"|credentials[^/]*|secrets?[^/]*)$", re.I)

SYSTEM = ("You explain software to people at a stated level. Be accurate. Use only the context "
          "given; if the context does not settle something, say so instead of guessing. Never "
          "invent file names, functions or facts. Reply with one JSON object and nothing else.")

SCHEMA = """{
  "in_short": "1-2 sentences: what this means, at the reader's level",
  "basics": [{"term": "a foundation idea", "meaning": "one or two plain sentences"}],
  "why_it_matters": "why it matters in this code (or in general when there is no code)",
  "when_it_is_fine": "judge from the file path and code: in a one-off script, a test, a local dev tool or a fixture many such warnings are acceptable; say whether that applies here and why, or '' if it is never acceptable",
  "what_to_do": ["concrete step", "..."],
  "try_asking": ["a follow-up question about this repository's code", "..."]
}"""

_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_LOCK = threading.Lock()
_MAX = 300


def is_secret_path(path: str) -> bool:
    return bool(path) and bool(_SECRET.search(PurePosixPath(path.replace("\\", "/")).as_posix()))


def build_prompt(item: dict, level: str, code: str = "") -> str:
    parts = [f"Reader level: {LEVELS.get(level, LEVELS['new'])}", f"Kind of item: {item.get('kind', 'text')}"]
    for key, label in (("title", "Item"), ("text", "Details"), ("rule", "Rule id"),
                       ("file_path", "File"), ("context", "Where the reader saw it")):
        if item.get(key):
            parts.append(f"{label}: {str(item[key])[:2000]}")
    if code:
        parts.append(f"The code it refers to:\n```\n{code[:3000]}\n```")
    parts.append("Explain it for this reader. Answer with JSON exactly in this shape:\n" + SCHEMA)
    return "\n\n".join(parts)


def _parse(raw: str) -> dict | None:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(d, dict) or not str(d.get("in_short", "")).strip():
        return None

    def strs(v: Any, n: int) -> list[str]:
        return [str(x)[:400] for x in (v if isinstance(v, list) else []) if str(x).strip()][:n]

    basics = [{"term": str(b.get("term", ""))[:80], "meaning": str(b.get("meaning", ""))[:500]}
              for b in (d.get("basics") if isinstance(d.get("basics"), list) else [])
              if isinstance(b, dict) and b.get("term")][:6]
    return {
        "in_short": str(d["in_short"])[:800],
        "basics": basics,
        "why_it_matters": str(d.get("why_it_matters", ""))[:1200],
        "when_it_is_fine": str(d.get("when_it_is_fine", ""))[:800],
        "what_to_do": strs(d.get("what_to_do"), 5),
        "try_asking": strs(d.get("try_asking"), 3),
    }


def cache_key(item: dict, level: str) -> str:
    raw = json.dumps({k: item.get(k) for k in ("kind", "title", "text", "rule", "file_path", "line")},
                     sort_keys=True, default=str)
    return hashlib.sha256(f"{level}|{raw}".encode()).hexdigest()


def explain(item: dict, level: str, invoke, code: str = "") -> dict:
    """invoke(prompt, system) -> str. Never raises: failures return an honest fallback."""
    level = level if level in LEVELS else "new"
    key = cache_key(item, level)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return {**_CACHE[key], "cached": True}
    try:
        raw = invoke(build_prompt(item, level, code), SYSTEM)
    except Exception as exc:  # the model chain is down or out of quota
        return {"source": "offline_fallback", "level": level,
                "error": f"No language model answered ({type(exc).__name__}). Try again later, "
                         "or use the Glossary for the words on this page."}
    out = _parse(raw)
    if out is None:
        return {"source": "offline_fallback", "level": level,
                "error": "The model's answer could not be read. Try again."}
    out.update(source="llm", level=level, used_code=bool(code))
    with _LOCK:
        _CACHE[key] = out
        while len(_CACHE) > _MAX:
            _CACHE.popitem(last=False)
    return out
