"""Tests for the unwired-module reachability scanner."""

from __future__ import annotations

import json

from repo_health import reach_scan


def build_repo(tmp_path):
    app = tmp_path / "src" / "app"
    tool = tmp_path / "src" / "tool"
    app.mkdir(parents=True)
    tool.mkdir(parents=True)
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "main.py").write_text(
        'if __name__ == "__main__":\n    from .util import helper\n'
        '    from .loader import load\n    helper()\n    load()\n',
        encoding="utf-8")
    (app / "util.py").write_text("def helper():\n    pass\n", encoding="utf-8")
    # loader is a reachable file that mentions src.app.dead — used as a valid
    # DYNAMIC reason anchor in the audit tests
    (app / "loader.py").write_text(
        "# dynamic import: src.app.dead\n\ndef load():\n    pass\n", encoding="utf-8")
    (app / "dead.py").write_text("def unused():\n    pass\n", encoding="utf-8")
    (tool / "__main__.py").write_text("from .impl import f\nf()\n", encoding="utf-8")
    (tool / "impl.py").write_text("def f():\n    pass\n", encoding="utf-8")
    return tmp_path


def test_entrypoints_and_unreachable(tmp_path):
    res = reach_scan.analyze(build_repo(tmp_path))
    assert "src.app.main" in res["entrypoints"]
    assert "src.tool.__main__" in res["entrypoints"]
    assert res["unreachable"] == ["src.app.dead"]
    assert res["total_modules"] == 7


def test_ancestor_package_reachable(tmp_path):
    res = reach_scan.analyze(build_repo(tmp_path))
    # src.app (the __init__) is an ancestor of entry module src.app.main
    assert "src.app" in res["all_modules"]
    assert "src.app" not in res["unreachable"]


def test_diff_baseline_separates_wired_from_deleted(tmp_path):
    root = build_repo(tmp_path)
    res = reach_scan.analyze(root)
    base = {"unreachable": ["src.app.dead", "src.tool.impl"],
            "entrypoints_at_freeze": sorted(res["entrypoints"])}
    # wire up dead.py, delete impl.py (keep loader imported so it stays reachable)
    (root / "src" / "app" / "main.py").write_text(
        'if __name__ == "__main__":\n    from .util import helper\n'
        '    from .loader import load\n'
        '    from .dead import unused\n'
        '    helper()\n    load()\n    unused()\n',
        encoding="utf-8")
    (root / "src" / "tool" / "impl.py").unlink()
    d = reach_scan.diff_baseline(base, reach_scan.analyze(root))
    assert d["wired"] == ["src.app.dead"]
    assert d["deleted"] == ["src.tool.impl"]
    assert d["added"] == []


def test_diff_baseline_new_unwired(tmp_path):
    root = build_repo(tmp_path)
    res = reach_scan.analyze(root)
    base = {"unreachable": ["src.app.dead"],
            "entrypoints_at_freeze": sorted(res["entrypoints"])}
    (root / "src" / "app" / "newdead.py").write_text(
        "def x():\n    pass\n", encoding="utf-8")
    d = reach_scan.diff_baseline(base, reach_scan.analyze(root))
    assert d["added"] == ["src.app.newdead"]


def test_test_only_classification(tmp_path):
    root = build_repo(tmp_path)
    # a test-infra package referenced by tests/ is informational, not blocking
    (root / "src" / "testing").mkdir(parents=True)
    (root / "src" / "testing" / "helpers.py").write_text(
        "def make():\n    pass\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text(
        "from src.testing.helpers import make\n", encoding="utf-8")
    res = reach_scan.analyze(root)
    # test_only is an informational subset of the unreachable set (it is only
    # excluded from the blocking "added" calculation in diff_baseline)
    assert "src.testing.helpers" in res["test_only"]
    assert "src.testing.helpers" in res["unreachable"]


def test_audit_reasons_violations(tmp_path):
    root = build_repo(tmp_path)
    res = reach_scan.analyze(root)
    # three entries: one valid reason, one reasonless, one bad anchor
    base = {
        "unreachable": ["src.app.dead", "src.app.util", "src.tool.impl"],
        "_reasons": {
            # ok: loader.py mentions src.app.dead and loader.py itself is reachable
            "src.app.dead": {"verdict": "DYNAMIC", "anchor": "src/app/loader.py",
                             "note": "importlib by name"},
            # V2: no reason for src.app.util
            # V4: anchor file does not exist
            "src.tool.impl": {"verdict": "LAZY", "anchor": "nope/does-not-exist.py"},
        },
    }
    viol = reach_scan.audit_reasons(root, res, base)
    rules = {v["module"]: v["rule"] for v in viol}
    assert rules.get("src.app.util") == "V2_no_reason"
    assert rules.get("src.tool.impl") == "V4_anchor_missing"
    assert "src.app.dead" not in rules  # valid reason: no violation


def test_audit_reasons_v7_overdue(tmp_path):
    root = build_repo(tmp_path)
    res = reach_scan.analyze(root)
    base = {
        "unreachable": ["src.app.dead"],
        "_reasons": {
            "src.app.dead": {"verdict": "PENDING_DECISION",
                             "anchor": "src/app/loader.py", "due": "2000-01-01"},
        },
    }
    viol = reach_scan.audit_reasons(root, res, base)
    assert viol[0]["rule"] == "V7_overdue"


def test_write_baseline_preserves_reasons(tmp_path):
    root = build_repo(tmp_path)
    bp = root / reach_scan.BASELINE_NAME
    bp.write_text(json.dumps({
        "unreachable": ["src.app.dead"],
        "entrypoints_at_freeze": [],
        "_reasons": {"src.app.dead": {"verdict": "DYNAMIC", "anchor": "src/app/loader.py"}},
    }), encoding="utf-8")
    assert reach_scan.write_baseline(root) == 0
    payload = json.loads(bp.read_text(encoding="utf-8"))
    assert payload["_reasons"]["src.app.dead"]["verdict"] == "DYNAMIC"


def test_selftest_passes():
    assert reach_scan.selftest(quiet=True) == 0
