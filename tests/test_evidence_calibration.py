"""Tests for the evidence-gate calibration summary."""

from __future__ import annotations

import json

from repo_health import evidence_calibration


def make_records(n=10):
    records = []
    for i in range(n):
        records.append({"ts": f"2026-01-0{i % 9 + 1}T00:00:00",
                        "tool": "read_file" if i % 2 else "web_search",
                        "passed": i % 3 != 0,
                        "suggested_action": "pass" if i % 3 else "warn",
                        "issues": (["EVIDENCE_MISSING: no source cited"]
                                   if i % 3 == 0 else [])})
    return records


def test_summarize_totals():
    s = evidence_calibration.summarize(make_records(), min_samples=50)
    assert s["total"] == 10
    assert s["passed"] == 6
    assert s["warned"] == 4
    assert s["conclusion"]["code"] == "insufficient_samples"


def test_summarize_sufficient_high_warn():
    records = make_records(60)
    s = evidence_calibration.summarize(records, min_samples=50)
    assert s["conclusion"]["code"] == "high_warn_tool"


def test_marker_hits_block_conclusion():
    s = evidence_calibration.summarize(make_records(60), min_samples=50,
                                       markers=("EVIDENCE_MISSING",))
    assert s["marker_hits"]
    assert s["conclusion"]["code"] == "marker_hits"


def test_empty_log(tmp_path):
    p = tmp_path / "nope.jsonl"
    assert evidence_calibration._load_records(p) == []


def test_selftest_passes():
    assert evidence_calibration.selftest(quiet=True) == 0
