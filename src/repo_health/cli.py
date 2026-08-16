"""repo-health — read-only repository health scanners (unified CLI).

Usage:
    repo-health <command> [options]

Commands:
    drift          multi-source definition drift (report / --check / --write-baseline)
    reach          unwired-module reachability (report / --check / --write-baseline / --audit-reasons)
    prompt-bloat   prompt segment share baseline (report / --check / --write-baseline)
    evidence       evidence-gate decision log calibration summary
    registration   config-driven registration completeness (--config FILE)
    all            run every scanner in report mode

Every scanner accepts --root (default: the current directory). All scanners are
read-only except the explicit --write-baseline / --force commands.
"""

from __future__ import annotations

import sys

from . import drift_scan, evidence_calibration, prompt_bloat, reach_scan, registration_scan

USAGE = __doc__

SUBCOMMANDS: dict[str, object] = {
    "drift": drift_scan.main,
    "reach": reach_scan.main,
    "prompt-bloat": prompt_bloat.main,
    "evidence": evidence_calibration.main,
    "registration": registration_scan.main,
}


def _extract_root(argv: list[str]) -> str:
    for i, a in enumerate(argv):
        if a == "--root" and i + 1 < len(argv):
            return argv[i + 1]
    return "."


def _run_all(argv: list[str]) -> int:
    root = _extract_root(argv)
    rc = 0
    for cmd, fn in SUBCOMMANDS.items():
        print(f"\n{'='*60}\n  {cmd}\n{'='*60}")
        try:
            rc = max(rc, int(fn(["--root", root])))  # type: ignore[operator]
        except SystemExit as e:
            rc = max(rc, int(e.code or 0))
    return rc


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "all":
        return _run_all(rest)
    fn = SUBCOMMANDS.get(cmd)
    if fn is None:
        print(f"repo-health: unknown command '{cmd}'", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    return int(fn(rest))  # type: ignore[operator]


if __name__ == "__main__":
    sys.exit(main())
