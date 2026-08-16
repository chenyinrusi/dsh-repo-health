"""Tests for the unified CLI entry point."""

from __future__ import annotations

from repo_health import cli


def build_repo(tmp_path):
    """A repo with one drift pair, one unwired module, and one registration gap."""
    (tmp_path / "src" / "dup").mkdir(parents=True)
    (tmp_path / "backend" / "dup").mkdir(parents=True)
    (tmp_path / "src" / "dup" / "a.py").write_text(
        "class K:\n    def m(self): pass\n    def n(self): pass\n"
        "    def p(self): pass\n", encoding="utf-8")
    (tmp_path / "backend" / "dup" / "b.py").write_text(
        "class K:\n    def m(self): pass\n    def n(self): pass\n"
        "    def q(self): pass\n", encoding="utf-8")
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "main.py").write_text(
        'if __name__ == "__main__":\n    pass\n', encoding="utf-8")
    (tmp_path / "src" / "app" / "dead.py").write_text(
        "def x():\n    pass\n", encoding="utf-8")
    return tmp_path


def test_help_returns_zero(capsys):
    assert cli.main(["--help"]) == 0
    assert "drift" in capsys.readouterr().out


def test_unknown_command_returns_2(capsys):
    assert cli.main(["nope"]) == 2


def test_all_runs_every_scanner(tmp_path, capsys):
    build_repo(tmp_path)
    # "all" runs drift / reach / prompt-bloat / evidence / registration in
    # report mode; scanners with no data or no config must skip, not fail
    assert cli.main(["all", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    for name in ("drift", "reach", "prompt-bloat", "evidence", "registration"):
        assert name in out


def test_all_with_absolute_configless_registration_skips(tmp_path, capsys):
    # registration without a config file in report mode is a skip, not an error
    assert cli.main(["registration", "--root", str(tmp_path)]) == 0


def test_drift_command_against_real_repo(tmp_path, capsys):
    build_repo(tmp_path)
    assert cli.main(["drift", "--root", str(tmp_path)]) == 0
    assert "K" in capsys.readouterr().out
