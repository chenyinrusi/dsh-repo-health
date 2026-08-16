"""Tests for the multi-source definition drift scanner."""

from __future__ import annotations

import json

import pytest

from repo_health import drift_scan


def build_repo(tmp_path):
    """A-class pair (SameThing), B-class collision (OnlyName), single (Lone)."""
    (tmp_path / "src" / "dup").mkdir(parents=True)
    (tmp_path / "backend" / "dup").mkdir(parents=True)
    (tmp_path / "src" / "dup" / "alpha.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def c(self): pass\n", encoding="utf-8")
    (tmp_path / "backend" / "dup" / "beta.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def d(self): pass\n", encoding="utf-8")
    (tmp_path / "src" / "dup" / "gamma.py").write_text(
        "class OnlyName:\n    def x(self): pass\n", encoding="utf-8")
    (tmp_path / "backend" / "dup" / "delta.py").write_text(
        "class OnlyName:\n    def y(self): pass\n", encoding="utf-8")
    (tmp_path / "src" / "dup" / "single.py").write_text(
        "class Lone:\n    pass\n", encoding="utf-8")
    return tmp_path


def test_analyze_classifies_a_pair_and_b_collision(tmp_path):
    res = drift_scan.analyze(build_repo(tmp_path))
    assert "SameThing" in res["pairs"]
    assert "OnlyName" in res["name_collisions_only"]
    # single definition ignored entirely
    assert "Lone" not in res["pairs"]
    assert "Lone" not in res["name_collisions_only"]


def test_asymmetric_change_is_drift(tmp_path):
    root = build_repo(tmp_path)
    base = drift_scan.analyze(root)["pairs"]
    (root / "src" / "dup" / "alpha.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def z(self): pass\n", encoding="utf-8")
    ck = drift_scan.compute_check(base, drift_scan.analyze(root)["pairs"])
    drifted = {d["name"] for d in ck["drifted"]}
    assert "SameThing" in drifted
    assert ck["added_pairs"] == []


def test_sync_change_is_not_drift(tmp_path):
    root = build_repo(tmp_path)
    base = drift_scan.analyze(root)["pairs"]
    (root / "src" / "dup" / "alpha.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def z(self): pass\n    def w(self): pass\n", encoding="utf-8")
    (root / "backend" / "dup" / "beta.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def d(self): pass\n    def w(self): pass\n", encoding="utf-8")
    ck = drift_scan.compute_check(base, drift_scan.analyze(root)["pairs"])
    assert ck["drifted"] == []


def test_resolved_and_added_pairs(tmp_path):
    root = build_repo(tmp_path)
    base = drift_scan.analyze(root)["pairs"]
    # delete the backend copy -> pair resolved
    (root / "backend" / "dup" / "beta.py").write_text(
        "class DifferentThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def d(self): pass\n", encoding="utf-8")
    now = drift_scan.analyze(root)["pairs"]
    ck = drift_scan.compute_check(base, now)
    assert ck["resolved_pairs"] == ["SameThing"]
    # create a brand-new pair elsewhere -> added (overlap must be >= 0.5)
    (root / "src" / "dup" / "epsilon.py").write_text(
        "class NewPair:\n    def m(self): pass\n    def n(self): pass\n"
        "    def p(self): pass\n", encoding="utf-8")
    (root / "backend" / "dup" / "zeta.py").write_text(
        "class NewPair:\n    def m(self): pass\n    def n(self): pass\n"
        "    def q(self): pass\n", encoding="utf-8")
    ck2 = drift_scan.compute_check(now, drift_scan.analyze(root)["pairs"])
    assert ck2["added_pairs"] == ["NewPair"]


def test_write_baseline_and_check_roundtrip(tmp_path, capsys):
    root = build_repo(tmp_path)
    assert drift_scan.write_baseline(root) == 0
    bp = root / drift_scan.BASELINE_NAME
    assert bp.exists()
    payload = json.loads(bp.read_text(encoding="utf-8"))
    assert len(payload["pairs"]) == 1
    # clean state passes
    assert drift_scan.check(root) == 0
    # asymmetric edit fails
    (root / "src" / "dup" / "alpha.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def z(self): pass\n", encoding="utf-8")
    assert drift_scan.check(root) == 1
    out = capsys.readouterr().out
    assert "SameThing" in out


def test_missing_baseline_aborts(tmp_path):
    assert drift_scan.check(tmp_path) == 2


def test_selftest_passes(capsys):
    assert drift_scan.selftest() == 0
    assert "自证" in capsys.readouterr().out or "self-test" in capsys.readouterr().out


def test_pkgs_parameter_respects_custom_packages(tmp_path):
    (tmp_path / "lib" / "x").mkdir(parents=True)
    (tmp_path / "lib" / "x" / "a.py").write_text(
        "class Klass:\n    def m(self): pass\n", encoding="utf-8")
    (tmp_path / "lib" / "x" / "b.py").write_text(
        "class Klass:\n    def m(self): pass\n    def n(self): pass\n", encoding="utf-8")
    res = drift_scan.analyze(tmp_path, pkgs=("lib",))
    assert "Klass" in res["pairs"]
    # default pkgs (src,backend) see nothing
    assert drift_scan.analyze(tmp_path)["pairs"] == {}
