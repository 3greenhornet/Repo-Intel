"""Auditor regression cases built from gaps a human found by hand (FIX-AUDIT-02).

Case 1 is the original RepoIntel (commit 94cf070): repositories could be
ingested and listed, but nothing in the API or UI could remove one. The store
had an internal `clear_repo()` graph reset, which a user cannot reach and
must not count as "removal".
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.analysis import audit_analyzer as aa  # noqa: E402


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _rules(root: Path) -> dict[str, list]:
    out: dict[str, list] = {}
    for f in aa.run_audit_analysis(root).findings:
        out.setdefault(f.rule_id, []).append(f)
    return out


def _old_repointel(root: Path) -> None:
    _write(root, "backend/app/db/store.py",
           "class Store:\n"
           "    def upsert_repository(self, snap): ...\n"
           "    def get_repository(self, rid): ...\n"
           "    def list_repositories(self): ...\n")
    _write(root, "backend/app/core/graph.py", "def clear_repo(rid):\n    pass\n")
    _write(root, "backend/app/main.py",
           "from fastapi import FastAPI, Depends\napp = FastAPI()\n"
           "def require_auth(): ...\n"
           "@app.post('/api/v1/ingest')\nasync def ingest(user=Depends(require_auth)): ...\n"
           "@app.get('/api/v1/repos')\nasync def list_repos(): ...\n"
           "@app.get('/api/v1/repos/{repo_id}')\nasync def get_repo(repo_id: str): ...\n")


def test_missing_repo_removal_is_found(tmp_path):
    _old_repointel(tmp_path)
    gaps = _rules(tmp_path).get("audit-lifecycle-no-remove", [])
    assert len(gaps) == 1 and "'repo'" in gaps[0].message


def test_adding_a_delete_route_clears_it(tmp_path):
    _old_repointel(tmp_path)
    main = tmp_path / "backend/app/main.py"
    main.write_text(main.read_text() + "@app.delete('/api/v1/repos/{repo_id}')\nasync def delete_repo(repo_id: str): ...\n")
    assert "audit-lifecycle-no-remove" not in _rules(tmp_path)


def test_status_patch_and_soft_delete_count_as_removal(tmp_path):
    _write(tmp_path, "app/routes.py",
           "from fastapi import APIRouter\nrouter = APIRouter()\n"
           "@router.post('/cases')\nasync def create_case(): ...\n"
           "@router.get('/cases')\nasync def list_cases(): ...\n"
           "@router.patch('/cases/{case_id}')\nasync def update_case(case_id: str, payload: dict):\n"
           "    return await svc.update_status(case_id, payload['status'])\n"
           "@router.post('/notes')\nasync def create_note(): ...\n"
           "@router.get('/notes')\nasync def list_notes(): ...\n"
           "@router.post('/notes/{note_id}/archive')\nasync def archive_note(note_id: str): ...\n")
    assert "audit-lifecycle-no-remove" not in _rules(tmp_path)


def test_append_only_records_are_not_flagged(tmp_path):
    _write(tmp_path, "app/routes.py",
           "from fastapi import APIRouter\nrouter = APIRouter()\n"
           "@router.post('/events')\nasync def add_event(): ...\n"
           "@router.get('/events')\nasync def list_events(): ...\n"
           "@router.post('/cases/{cid}/decisions')\nasync def decide(cid: str): ...\n"
           "@router.get('/cases/{cid}/decisions')\nasync def list_decisions(cid: str): ...\n")
    assert "audit-lifecycle-no-remove" not in _rules(tmp_path)


def test_no_auth_anywhere(tmp_path):
    routes = "".join(f"@router.post('/things{i}')\nasync def make{i}(): ...\n" for i in range(4))
    _write(tmp_path, "app/routes.py", "from fastapi import APIRouter\nrouter = APIRouter()\n" + routes)
    assert "audit-no-auth-anywhere" in _rules(tmp_path)
    _write(tmp_path, "app/security.py", "from fastapi.security import HTTPBearer\nbearer = HTTPBearer()\n")
    assert "audit-no-auth-anywhere" not in _rules(tmp_path)


def test_dynamic_ui_segment_matches_fixed_backend_segment(tmp_path):
    _write(tmp_path, "app/main.py",
           "from fastapi import FastAPI\napp = FastAPI()\n"
           "@app.post('/api/v1/lab/proposals/{pid}/apply')\nasync def apply(pid: str): ...\n"
           "@app.post('/api/v1/lab/proposals/{pid}/revert')\nasync def revert(pid: str): ...\n")
    _write(tmp_path, "app/static/app.js",
           'await api(`/api/v1/lab/proposals/${pid}/${act}${act === "apply" ? "?force=true" : ""}`, '
           '{ method: "POST" });\nawait api(`/api/v1/missing/${x}`);\n')
    dead = [f.message for f in _rules(tmp_path).get("audit-dead-ui-endpoint", [])]
    assert len(dead) == 1 and "/api/v1/missing" in dead[0]


def test_singular_forms():
    assert aa._singular("hypotheses") == "hypothesis"
    assert aa._singular("repositories") == "repository"
    assert aa._verb_entity("delete_findings_for_repo") == ("D", "finding")
