"""Tests for the MCP tool handlers (importable without the mcp package)."""

from __future__ import annotations

import json

from repo_health import mcp_server


def test_drift_tool(tmp_path):
    (tmp_path / "src" / "d").mkdir(parents=True)
    (tmp_path / "backend" / "d").mkdir(parents=True)
    (tmp_path / "src" / "d" / "a.py").write_text(
        "class K:\n    def m(self): pass\n    def n(self): pass\n"
        "    def p(self): pass\n", encoding="utf-8")
    (tmp_path / "backend" / "d" / "b.py").write_text(
        "class K:\n    def m(self): pass\n    def n(self): pass\n"
        "    def q(self): pass\n", encoding="utf-8")
    res = mcp_server.drift_scan(str(tmp_path))
    assert "K" in res["pairs"]


def test_reach_tool(tmp_path):
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "main.py").write_text(
        'if __name__ == "__main__":\n    from .util import f\n    f()\n',
        encoding="utf-8")
    (tmp_path / "src" / "app" / "util.py").write_text("def f():\n    pass\n", encoding="utf-8")
    (tmp_path / "src" / "app" / "dead.py").write_text("def g():\n    pass\n", encoding="utf-8")
    res = mcp_server.reach_scan(str(tmp_path))
    assert res["unreachable"] == ["src.app.dead"]


def test_reach_reason_audit_tool(tmp_path):
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "main.py").write_text(
        'if __name__ == "__main__":\n    pass\n', encoding="utf-8")
    (tmp_path / "src" / "app" / "dead.py").write_text("def g():\n    pass\n", encoding="utf-8")
    bp = tmp_path / mcp_server._reach.BASELINE_NAME
    bp.write_text(json.dumps({
        "unreachable": ["src.app.dead"], "entrypoints_at_freeze": [],
        "_reasons": {},
    }), encoding="utf-8")
    res = mcp_server.reach_reason_audit(str(tmp_path))
    assert any(v["rule"] == "V2_no_reason" for v in res)


def test_prompt_bloat_tool(tmp_path):
    log = tmp_path / "logs" / "prompt_inspections.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(json.dumps({"segments": [
        {"name": "skills", "pct": 60.0, "kind": "system"},
    ]}) for _ in range(3)) + "\n", encoding="utf-8")
    res = mcp_server.prompt_bloat(str(tmp_path))
    assert res["pct_by_name"]["skills"] == 60.0


def test_evidence_tool(tmp_path):
    log = tmp_path / "evidence.jsonl"
    log.write_text("\n".join(json.dumps({
        "ts": "2026-01-01T00:00:00", "tool": "t", "passed": True,
        "suggested_action": "pass", "issues": []}) for _ in range(10)) + "\n",
        encoding="utf-8")
    res = mcp_server.evidence_calibration(str(log))
    assert res["total"] == 10


def test_registration_tool_missing_config(tmp_path):
    res = mcp_server.registration(str(tmp_path))
    assert "error" in res
