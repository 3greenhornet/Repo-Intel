"""FIX-ASK-CITE: file:line references to lines the agent read become citations."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.agent.investigator import cited_reads  # noqa: E402

PAD = [
    {"observation": {"file": "docs/CLAUDE.md", "start_line": 40, "end_line": 46,
                     "lines": [{"line": i, "text": f"line {i}"} for i in range(40, 47)]}},
    {"observation": {"matches": [{"file": "GAP-ACCOUNTING.md", "line": 64, "text": "research mode"}]}},
]


def test_references_to_read_lines_become_citations():
    cites = cited_reads("See (CLAUDE.md:44) and GAP-ACCOUNTING.md:64, also x.py:9.", PAD)
    assert [(c.source_file, c.line_start) for c in cites] == [("docs/CLAUDE.md", 44), ("GAP-ACCOUNTING.md", 64)]
    assert cites[0].snippet == "line 44" and cites[0].chunk_type == "read"


def test_ranges_and_unread_lines():
    cites = cited_reads("CLAUDE.md:42-44 and CLAUDE.md:90", PAD)
    assert len(cites) == 1 and cites[0].line_end == 44 and cites[0].snippet.count("\n") == 2
