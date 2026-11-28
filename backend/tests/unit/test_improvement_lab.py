"""Improvement Lab evaluation suite.

1. Guard recall: every class of destructive / hallucinated change must be
   rejected (removed functions, stubbed or gutted bodies, "... existing code ..."
   elisions, mass deletion, emptied files, unresolved imports, out-of-scope
   files, syntax errors, new dynamic SQL).
2. Guard precision: a benign improvement must pass.
3. Edit application: SEARCH blocks must match exactly once inside the sandbox.
4. Lifecycle on a real temporary git repo with a scripted engine:
   ready -> apply -> revert, stale-apply refusal, revert refusal after manual
   edits, and test-regression detection.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("REPOINTEL_WARMUP", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.lab import engines, guards  # noqa: E402
from app.core.lab import lab as lab_mod  # noqa: E402

BASE = '''"""Cart utilities."""
import json


def calculate_total(items, tax=0.1):
    """Sum item prices and apply tax."""
    subtotal = 0.0
    for item in items:
        price = float(item["price"])
        qty = int(item.get("qty", 1))
        if qty < 0:
            raise ValueError("negative quantity")
        subtotal += price * qty
    total = subtotal * (1 + tax)
    return round(total, 2)


def to_json(items):
    return json.dumps(items)


class Cart:
    def __init__(self):
        self.items = []

    def add(self, item):
        self.items.append(item)
'''


def _eval(after, before=BASE, path="shop/cart.py", allowed=("shop/cart.py",), tmp=Path(".")):
    return guards.evaluate_changes({path: (before, after)}, list(allowed), tmp)


def _blocking(res):
    return {i["guard"] for i in res["issues"] if i["blocking"]}


# ----------------------------------------------------------- guard recall
@pytest.mark.parametrize("name,after,expected", [
    ("removed function", BASE.replace('def to_json(items):\n    return json.dumps(items)\n', ""), "removed_symbols"),
    ("stubbed body", BASE.replace('    return json.dumps(items)', '    pass'), "stubbed_body"),
    ("gutted body", BASE.split("def calculate_total")[0] + 'def calculate_total(items, tax=0.1):\n    """Sum."""\n    return 0\n\n\ndef to_json(items):\n    return json.dumps(items)\n\n\nclass Cart:\n    def __init__(self):\n        self.items = []\n\n    def add(self, item):\n        self.items.append(item)\n', "gutted_body"),
    ("elision", BASE.replace('def to_json(items):', '# ... existing code ...\ndef to_json(items):'), "elided_code"),
    ("emptied", "", "emptied_file"),
    ("hallucinated import", BASE.replace("import json", "import json\nimport ultra_fast_cart_lib"), "unresolved_import"),
    ("syntax error", BASE.replace("def to_json(items):", "def to_json(items)"), "syntax"),
    ("new dynamic sql", BASE + '\n\ndef find(cur, name):\n    cur.execute(f"SELECT * FROM carts WHERE name = \'{name}\'")\n', "new_security_findings"),
])
def test_guards_reject_destructive_changes(name, after, expected, tmp_path):
    res = _eval(after, tmp=tmp_path)
    assert not res["ok"], name
    assert expected in _blocking(res), (name, res["issues"])


def test_mass_deletion_rejected(tmp_path):
    big = BASE + "\n".join(f"# note {i}" for i in range(80)) + "\n"
    res = _eval(BASE, before=big, tmp=tmp_path)
    assert "mass_deletion" in _blocking(res)


def test_out_of_scope_file_rejected(tmp_path):
    res = guards.evaluate_changes({"shop/other.py": (BASE, BASE + "\nX = 1\n")}, ["shop/cart.py"], tmp_path)
    assert "out_of_scope" in _blocking(res)


# ----------------------------------------------------------- guard precision
def test_benign_improvement_passes(tmp_path):
    better = BASE.replace(
        '    return json.dumps(items)',
        '    """Serialise items as JSON (sorted keys for stable output)."""\n    return json.dumps(items, sort_keys=True)')
    res = _eval(better, tmp=tmp_path)
    assert res["ok"], res["issues"]
    assert res["lines_added"] >= 1 and res["lines_removed"] == 1


# ----------------------------------------------------------- edit application
def test_apply_blocks_exact_unique_match(tmp_path):
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "cart.py").write_text(BASE, encoding="utf-8")
    text = (
        "shop/cart.py\n<<<<<<< SEARCH\n    return json.dumps(items)\n=======\n"
        "    return json.dumps(items, sort_keys=True)\n>>>>>>> REPLACE\n\n"
        "shop/cart.py\n<<<<<<< SEARCH\n    return imaginary_code()\n=======\n    pass\n>>>>>>> REPLACE\n\n"
        "shop/cart.py\n<<<<<<< SEARCH\n        self.items\n=======\n        self.things\n>>>>>>> REPLACE\n\n"
        "../outside.py\n<<<<<<< SEARCH\n\n=======\nx = 1\n>>>>>>> REPLACE\n"
    )
    blocks = engines.parse_blocks(text)
    assert len(blocks) == 4
    res = engines.apply_blocks(blocks, tmp_path, ["shop/cart.py"])
    assert [a["path"] for a in res["applied"]] == ["shop/cart.py"]
    reasons = sorted(r["reason"] for r in res["rejected"])
    assert reasons == ["SEARCH text matches 2 places", "SEARCH text not found", "file not in allowed targets"]
    assert "sort_keys=True" in (tmp_path / "shop" / "cart.py").read_text()
    assert not (tmp_path.parent / "outside.py").exists()


# ----------------------------------------------------------- lifecycle
def _git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _offline_critic(monkeypatch):
    monkeypatch.setattr(engines, "review_change", lambda ins, diff, exclude_model=None: {
        "model": "stub", "verdict": "approve", "summary": "", "issues": []})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    (r / "shop").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "shop" / "__init__.py").write_text("")
    (r / "shop" / "cart.py").write_text(BASE, encoding="utf-8")
    (r / "tests" / "test_cart.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n"
        "from shop.cart import calculate_total, to_json\n\n"
        "def test_total():\n    assert calculate_total([{'price': 10, 'qty': 2}], tax=0) == 20\n\n"
        "def test_json():\n    assert to_json([1]) == '[1]'\n", encoding="utf-8")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    monkeypatch.setenv("LAB_ALLOWED_ROOT", str(tmp_path))
    return r


def _wait(lab, pid, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        p = lab.load(pid)
        if p["status"] in ("ready", "review", "rejected", "failed"):
            return p
        time.sleep(0.3)
    raise AssertionError("proposal did not finish")


def _scripted(new_text):  # noqa: D401
    def fake(instruction, files, root, allowed, context="", max_tokens=4000):
        (root / "shop" / "cart.py").write_text(new_text, encoding="utf-8")
        return {"engine": "litellm", "model": "scripted", "applied": [{"path": "shop/cart.py"}], "rejected": []}
    return fake


TEST_CMD = f'"{sys.executable}" -m pytest tests -q -p no:cacheprovider'


def test_lifecycle_apply_and_revert(repo, tmp_path, monkeypatch):
    better = BASE.replace("    return json.dumps(items)", "    return json.dumps(items, sort_keys=True)")
    monkeypatch.setattr(engines, "run_litellm", _scripted(better))
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    pid = lab.create("r1", str(repo), "Make to_json output stable.", ["shop/cart.py"], test_command=TEST_CMD)["id"]
    p = _wait(lab, pid)
    assert p["status"] == "ready", (p.get("error"), p.get("verdict"))
    assert p["tests_before"]["passed"] == 2 and p["tests_after"]["passed"] == 2
    assert "sort_keys=True" in p["diff"]
    assert (repo / "shop" / "cart.py").read_text() == BASE        # nothing touched before apply

    lab.apply(pid)
    assert "sort_keys=True" in (repo / "shop" / "cart.py").read_text()
    lab.revert(pid)
    assert (repo / "shop" / "cart.py").read_text() == BASE        # byte-identical restore
    assert lab.load(pid)["status"] == "reverted"


def test_apply_refused_when_repo_changed_and_revert_refused_after_edit(repo, tmp_path, monkeypatch):
    better = BASE.replace("    return json.dumps(items)", "    return json.dumps(items, sort_keys=True)")
    monkeypatch.setattr(engines, "run_litellm", _scripted(better))
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    pid = lab.create("r1", str(repo), "Make to_json output stable.", ["shop/cart.py"], test_command=TEST_CMD)["id"]
    p = _wait(lab, pid)
    assert p["status"] == "ready", (p.get("error"), p.get("events"))
    (repo / "shop" / "cart.py").write_text(BASE + "\n# user edit\n", encoding="utf-8")
    with pytest.raises(lab_mod.LabError, match="changed since"):
        lab.apply(pid)
    (repo / "shop" / "cart.py").write_text(BASE, encoding="utf-8")
    lab.apply(pid)
    (repo / "shop" / "cart.py").write_text(better + "\n# edited after apply\n", encoding="utf-8")
    with pytest.raises(lab_mod.LabError, match="edited after apply"):
        lab.revert(pid)


def test_test_regression_is_rejected(repo, tmp_path, monkeypatch):
    broken = BASE.replace("    return round(total, 2)", "    return round(total, 2) + 1")
    monkeypatch.setattr(engines, "run_litellm", _scripted(broken))
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    pid = lab.create("r1", str(repo), "Tweak the total computation.", ["shop/cart.py"], test_command=TEST_CMD)["id"]
    p = _wait(lab, pid)
    assert p["status"] == "rejected"
    assert any(i["guard"] == "test_regression" for i in p["verdict"]["issues"])
    with pytest.raises(lab_mod.LabError, match="force"):
        lab.apply(pid)


def test_lab_refuses_repos_outside_allowed_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_ALLOWED_ROOT", str(tmp_path / "allowed"))
    (tmp_path / "allowed").mkdir()
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    with pytest.raises(lab_mod.LabError, match="only works on repositories under"):
        lab.create("r", str(tmp_path), "Do something useful here.", ["a.py"])


def test_test_runner_parses_coloured_output(repo, monkeypatch):
    """Regression: with FORCE_COLOR set, ANSI codes hid every PASSED/FAILED line
    and the lab saw zero tests (so regressions were invisible)."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("PY_COLORS", "1")
    r = lab_mod.ImprovementLab._run_tests(TEST_CMD, repo, 120)
    assert r["passed"] == 2, r


def test_no_tests_warning_and_critic_reject(repo, tmp_path, monkeypatch):
    better = BASE.replace("    return json.dumps(items)", "    return json.dumps(items, sort_keys=True)")
    monkeypatch.setattr(engines, "run_litellm", _scripted(better))
    monkeypatch.setattr(engines, "review_change", lambda ins, diff, exclude_model=None: {
        "model": "critic", "verdict": "reject", "summary": "changes output format", "issues": ["x"]})
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    pid = lab.create("r1", str(repo), "Make to_json output stable.", ["shop/cart.py"],
                     test_command="echo no tests here")["id"]
    p = _wait(lab, pid)
    guards_hit = {i["guard"]: i["blocking"] for i in p["verdict"]["issues"]}
    assert guards_hit.get("no_tests") is False          # visible, non-blocking warning
    assert guards_hit.get("critic_rejected") is True    # cross-model rejection blocks
    assert p["status"] == "rejected"


def test_warnings_need_acknowledgement(repo, tmp_path, monkeypatch):
    better = BASE.replace("    return json.dumps(items)", "    return json.dumps(items, sort_keys=True)")
    monkeypatch.setattr(engines, "run_litellm", _scripted(better))
    monkeypatch.setattr(engines, "review_change", lambda ins, diff, exclude_model=None: {
        "model": "critic", "verdict": "concerns", "summary": "check callers", "issues": []})
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    pid = lab.create("r1", str(repo), "Make to_json output stable.", ["shop/cart.py"], test_command=TEST_CMD)["id"]
    p = _wait(lab, pid)
    assert p["status"] == "review"
    with pytest.raises(lab_mod.LabError, match="acknowledge"):
        lab.apply(pid)
    lab.apply(pid, acknowledge=True)
    assert lab.load(pid)["applied"]["acknowledged"] is True


def test_import_breaking_change_counts_as_regression(repo, tmp_path, monkeypatch):
    # removing to_json makes the test module fail at import: its tests vanish
    broken = BASE.replace('def to_json(items):\n    return json.dumps(items)\n', "")
    monkeypatch.setattr(engines, "run_litellm", _scripted(broken))
    lab = lab_mod.ImprovementLab(tmp_path / "data")
    pid = lab.create("r1", str(repo), "Remove dead code from the cart.", ["shop/cart.py"], test_command=TEST_CMD)["id"]
    p = _wait(lab, pid)
    hit = {i["guard"] for i in p["verdict"]["issues"] if i["blocking"]}
    assert {"removed_symbols", "test_regression"} <= hit, p["verdict"]["issues"]
