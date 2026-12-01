"""FIX-INC-01: incremental updates apply the repository's include/exclude patterns."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.models.repository import DeltaSnapshot, FileChange  # noqa: E402


class _DB:
    def __init__(self, cfg, indexed):
        self.cfg, self.indexed = cfg, indexed
        self.conn = SimpleNamespace(execute=self._exec, commit=lambda: None)

    def _exec(self, sql, args):
        if sql.startswith("SELECT config"):
            return SimpleNamespace(fetchone=lambda: (json.dumps(self.cfg),))
        self.cfg = json.loads(args[0])
        return SimpleNamespace(fetchone=lambda: None)

    def get_indexed_file_hashes(self, repo_id):
        return {p: ("h", 1) for p in self.indexed}


def _svc(cfg, indexed):
    from app.core.knowledge.knowledge_service import Phase1Pipeline

    svc = Phase1Pipeline.__new__(Phase1Pipeline)
    svc.db = _DB(cfg, indexed)
    return svc


def test_excluded_changes_are_dropped_and_stale_files_deleted():
    svc = _svc({"exclude_patterns": ["*repomix*", "logs/**"]}, indexed=["engine/a.py", "repomix.md"])
    delta = DeltaSnapshot(repo_id="r", added=[FileChange("engine/b.py", "A"), FileChange("repomix.md", "A"),
                                              FileChange("logs/run.txt", "A")],
                          modified=[FileChange("engine/a.py", "M")])
    out = svc._filter_delta("r", delta)
    assert [c.path for c in out.added] == ["engine/b.py"]
    assert [c.path for c in out.modified] == ["engine/a.py"]
    assert [c.path for c in out.deleted] == ["repomix.md"]   # slipped-in dump is removed


def test_include_patterns_restrict_and_patterns_roundtrip():
    svc = _svc({}, indexed=[])
    svc._save_patterns("r", ["src/**"], ["*.lock"])
    assert svc._patterns("r") == (["src/**"], ["*.lock"])
    out = svc._filter_delta("r", DeltaSnapshot(repo_id="r", added=[FileChange("src/x.py", "A"), FileChange("docs/y.md", "A"),
                                                                    FileChange("src/z.lock", "A")]))
    assert [c.path for c in out.added] == ["src/x.py"]
