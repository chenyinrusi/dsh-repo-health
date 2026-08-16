"""Tests for the prompt segment share baseline scanner."""

from __future__ import annotations

import json

from repo_health import prompt_bloat


def write_log(root, n=3, skills_pct=60.0, history_pct=65.0):
    log = root / prompt_bloat.LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    records = []
    for _ in range(n):
        records.append({"segments": [
            {"name": "skills", "pct": skills_pct, "kind": "system"},
            {"name": "history", "pct": history_pct, "kind": "history"},
        ]})
    log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return records


def test_median_share(tmp_path):
    records = write_log(tmp_path)
    assert prompt_bloat.pct_by_name(records) == {"skills": 60.0, "history": 65.0}


def test_absolute_alert_excludes_history(tmp_path):
    records = write_log(tmp_path)
    cur = prompt_bloat.pct_by_name(records)
    kinds = prompt_bloat.kind_by_name(records)
    hot = prompt_bloat.absolute_alerts(cur, kinds)
    assert [d["name"] for d in hot] == ["skills"]  # history excluded


def test_compute_check_detects_growth(tmp_path):
    records = write_log(tmp_path)
    base = prompt_bloat.pct_by_name(records)
    # skills share grows past tolerance, history stays
    log = tmp_path / prompt_bloat.LOG_REL
    log.write_text("\n".join(json.dumps({"segments": [
        {"name": "skills", "pct": 75.0, "kind": "system"},
        {"name": "history", "pct": 65.0, "kind": "history"},
    ]}) for _ in range(3)) + "\n", encoding="utf-8")
    ck = prompt_bloat.compute_check(prompt_bloat.read_records(tmp_path), base)
    assert [d["name"] for d in ck["grew"]] == ["skills"]
    assert not ck["ok"]


def test_insufficient_samples_refuse_baseline(tmp_path, capsys):
    write_log(tmp_path, n=3)
    assert prompt_bloat.write_baseline(tmp_path) == 2
    assert "insufficient samples" in capsys.readouterr().out.lower()


def test_sufficient_samples_write_baseline(tmp_path):
    write_log(tmp_path, n=prompt_bloat.MIN_SAMPLES)
    assert prompt_bloat.write_baseline(tmp_path) == 0
    assert (tmp_path / prompt_bloat.BASELINE_REL).exists()


def test_check_no_baseline_skips(tmp_path):
    write_log(tmp_path)
    assert prompt_bloat.check(tmp_path) == 0


def test_selftest_passes():
    assert prompt_bloat.selftest(quiet=True) == 0
