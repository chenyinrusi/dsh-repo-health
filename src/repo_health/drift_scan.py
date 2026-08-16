#!/usr/bin/env python
"""Multi-source definition drift scanner.

## The problem

A codebase rots silently when the same concept is defined in more than one
place and only one of the copies gets updated. A field added to the API DTO
while the domain model stays behind means the API accepts data the domain
layer silently drops — no error, no failing test.

## The judgement

Duplication is a *state*; drift is an *event*. A checker that alarms on
"same name defined twice" misjudges legitimate layering (a domain dataclass
and an API DTO sharing a name is standard practice) and gets white-listed
into irrelevance. So this scanner classifies instead:

- **A class (guarded)** — same name *and* member-structure overlap >= threshold.
  These are "multi-source definitions" and are watched for drift.
- **B class (not guarded)** — same name but disjoint structure. This is a name
  collision, confusing to humans but not a data-consistency hazard.

## The three triggers

    one side of a baseline pair changed, the other didn't  -> DRIFT (HIGH)
    a new A-class pair appeared                            -> NEW (MEDIUM)
    both sides changed in sync                            -> PASS (must allow!)

The third rule is critical: if the guard punishes correct behavior (someone
diligently updating both copies), it will be disabled. Drift is only reported
when *asymmetric* change happens.

## Baseline policy

The baseline file is "reduce-only": fixing or merging a pair removes it.
Re-freezing blindly is equivalent to disabling the guard.

Usage:
    python -m repo_health.drift_scan --selftest
    python -m repo_health.drift_scan                       # report
    python -m repo_health.drift_scan --check               # exit 1 on drift/new pairs
    python -m repo_health.drift_scan --check --json        # structured output
    python -m repo_health.drift_scan --write-baseline
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from ._common import DEFAULT_PKGS, DEFAULT_PRUNE_DIRS, ensure_utf8_stdout, parse_pkgs

ensure_utf8_stdout()

BASELINE_NAME = ".repo_health_drift_baseline.json"
OVERLAP_THRESHOLD = 0.5

# Names that collide in any codebase and are not a "multi-source" signal.
GENERIC_NAMES = {
    "Config", "Settings", "Base", "Error", "Result", "Item", "Node", "State",
    "Context", "Meta", "Params", "Options", "Request", "Response", "Handler",
    "Manager", "Service", "Client", "Server", "Entry", "Record", "Event",
}


# ── scanning ──────────────────────────────────────────────────────
def _members(node: ast.ClassDef) -> list[str]:
    out: set[str] = set()
    for b in node.body:
        if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(b.name)
        elif isinstance(b, ast.AnnAssign) and isinstance(b.target, ast.Name):
            out.add(b.target.id)
        elif isinstance(b, ast.Assign):
            out |= {t.id for t in b.targets if isinstance(t, ast.Name)}
    return sorted(out)


def collect(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
            prune: frozenset[str] = DEFAULT_PRUNE_DIRS) -> dict[str, dict[str, list[str]]]:
    """name -> {"<relpath>:<lineno>": [members...]}"""
    raw: dict[str, dict[str, list[str]]] = defaultdict(dict)
    for pkg in pkgs:
        base = root / pkg
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in prune]
            for fn in filenames:
                if not fn.endswith(".py"):
                    continue
                p = Path(dirpath) / fn
                rel = str(p.relative_to(root)).replace("\\", "/")
                try:
                    tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
                except (SyntaxError, ValueError):
                    continue
                for n in tree.body:
                    if isinstance(n, ast.ClassDef) and n.name not in GENERIC_NAMES:
                        raw[n.name][f"{rel}:{n.lineno}"] = _members(n)
    return raw


def _overlap(sets: list[set[str]]) -> float:
    if not sets or not all(sets):
        return 0.0
    inter = set.intersection(*sets)
    union = set.union(*sets)
    return len(inter) / len(union) if union else 0.0


def analyze(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS) -> dict:
    """Pure: classify every multi-site name into A-class pairs or B-class collisions."""
    raw = collect(root, pkgs)
    a_class: dict[str, dict[str, list[str]]] = {}
    b_class: list[str] = []
    for name, sites in raw.items():
        if len(sites) < 2:
            continue
        if _overlap([set(v) for v in sites.values()]) >= OVERLAP_THRESHOLD:
            a_class[name] = dict(sorted(sites.items()))
        else:
            b_class.append(name)
    return {
        "threshold": OVERLAP_THRESHOLD,
        "pairs": dict(sorted(a_class.items())),
        "name_collisions_only": sorted(b_class),
    }


def _diff_members(old: list[str], new: list[str]) -> tuple[list[str], list[str]]:
    o, n = set(old), set(new)
    return sorted(n - o), sorted(o - n)


def compute_check(base_pairs: dict, now_pairs: dict) -> dict:
    """Pure: compare a frozen baseline's pairs against the current scan.

    Returns {"drifted": [...], "added_pairs": [...], "resolved_pairs": [...]}.
    Drift is only reported when one site changed while another stayed the same;
    sites are matched by *file path*, never by file:line (line numbers move
    on unrelated edits).
    """
    drifted: list[dict] = []
    added = sorted(set(now_pairs) - set(base_pairs))
    resolved = sorted(set(base_pairs) - set(now_pairs))

    for name, old_sites in base_pairs.items():
        new_sites = now_pairs.get(name)
        if not new_sites:
            continue
        changed, unchanged = [], []
        for site, old_members in old_sites.items():
            f = site.rsplit(":", 1)[0]
            match = next((s for s in new_sites if s.rsplit(":", 1)[0] == f), None)
            if match is None:
                changed.append({"site": site, "gone": True})
                continue
            plus, minus = _diff_members(old_members, new_sites[match])
            (changed if (plus or minus) else unchanged).append(
                {"site": match, "added": plus, "removed": minus})
        # Only "one side changed, the other didn't" is drift.
        # Both sides changing in sync is a legitimate edit — pass.
        if changed and unchanged:
            drifted.append({"name": name, "changed": changed,
                            "unchanged": [u["site"] for u in unchanged]})

    return {"drifted": drifted, "added_pairs": added, "resolved_pairs": resolved}


# ── self-test on a synthetic repository ───────────────────────────
def _synthetic_repo(tmp: Path) -> None:
    (tmp / "src" / "dup").mkdir(parents=True)
    (tmp / "backend" / "dup").mkdir(parents=True)
    # A-class pair: same name, overlapping members, split across two packages
    (tmp / "src" / "dup" / "alpha.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def c(self): pass\n", encoding="utf-8")
    (tmp / "backend" / "dup" / "beta.py").write_text(
        "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
        "    def d(self): pass\n", encoding="utf-8")
    # B-class: same name, disjoint members
    (tmp / "src" / "dup" / "gamma.py").write_text(
        "class OnlyName:\n    def x(self): pass\n", encoding="utf-8")
    (tmp / "backend" / "dup" / "delta.py").write_text(
        "class OnlyName:\n    def y(self): pass\n", encoding="utf-8")
    # Single definition — must be ignored
    (tmp / "src" / "dup" / "single.py").write_text(
        "class Lone:\n    pass\n", encoding="utf-8")


def selftest(quiet: bool = False) -> int:
    """Verify the scanner against a synthetic repo with known answers.

    The predecessor of this scanner shipped three versions; two were wrong,
    and only known-answer fixtures caught them. That check is built into the
    tool itself so it cannot be skipped.
    """
    def say(*a: object) -> None:
        if not quiet:
            print(*a)

    say("  工具自证（synthetic fixture）:")
    ok = True
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _synthetic_repo(tmp)

        res = analyze(tmp)
        if "SameThing" not in res["pairs"]:
            ok = False
            say("    ❌ SameThing 应判为 A 类多来源对")
        else:
            say("    ✅ SameThing 判为 A 类（同名 + 成员重合 ≥ 阈值）")
        if "OnlyName" not in res["name_collisions_only"]:
            ok = False
            say("    ❌ OnlyName 应判为 B 类仅撞名")
        else:
            say("    ✅ OnlyName 判为 B 类（同名但结构不相交）")
        if "Lone" in res["pairs"] or "Lone" in res["name_collisions_only"]:
            ok = False
            say("    ❌ Lone 单一定义应被忽略")
        else:
            say("    ✅ Lone 单一定义被忽略")

        # asymmetric change -> drift
        (tmp / "src" / "dup" / "alpha.py").write_text(
            "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
            "    def z(self): pass\n", encoding="utf-8")
        ck = compute_check(res["pairs"], analyze(tmp)["pairs"])
        if any(d["name"] == "SameThing" for d in ck["drifted"]):
            say("    ✅ 单边变更被判定为漂移")
        else:
            ok = False
            say("    ❌ 单边变更应判定为漂移")

        # sync change -> pass
        (tmp / "backend" / "dup" / "beta.py").write_text(
            "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
            "    def d(self): pass\n    def w(self): pass\n", encoding="utf-8")
        (tmp / "src" / "dup" / "alpha.py").write_text(
            "class SameThing:\n    def a(self): pass\n    def b(self): pass\n"
            "    def z(self): pass\n    def w(self): pass\n", encoding="utf-8")
        ck2 = compute_check(res["pairs"], analyze(tmp)["pairs"])
        if any(d["name"] == "SameThing" for d in ck2["drifted"]):
            ok = False
            say("    ❌ 双边同步变更不应判为漂移")
        else:
            say("    ✅ 双边同步变更放行")

    if ok:
        say("  [OK] 自证通过\n")
        return 0
    say("\n  [FAIL] 自证未通过 —— 扫描逻辑被改坏了。\n")
    return 2


# ── baseline ──────────────────────────────────────────────────────
def write_baseline(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
                   baseline_name: str = BASELINE_NAME) -> int:
    res = analyze(root, pkgs)
    payload = {
        "_comment": (
            f"Multi-source definition fingerprint, frozen with {len(res['pairs'])} pairs. "
            "Guards *drift*, not duplication: same-name is not a defect "
            "(a domain model / API DTO pair is legitimate layering)."
        ),
        "_policy": "Reduce-only. Merging or splitting a pair removes it here, with a reason.",
        "_generated_by": "repo-health drift --write-baseline",
        "_overlap_threshold": res["threshold"],
        "pairs": res["pairs"],
    }
    p = root / baseline_name
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                 encoding="utf-8", newline="\n")
    print(f"  [OK] baseline written: {baseline_name} — {len(res['pairs'])} pairs")
    return 0


def check(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
          baseline_name: str = BASELINE_NAME, as_json: bool = False) -> int:
    bp = root / baseline_name
    if not bp.exists():
        if as_json:
            print(json.dumps({"ok": False, "error": "baseline_missing"}, ensure_ascii=False))
        else:
            print(f"  [ABORT] baseline missing: {baseline_name}\n"
                  f"          run: repo-health drift --write-baseline")
        return 2

    base = json.loads(bp.read_text(encoding="utf-8"))
    ck = compute_check(base.get("pairs", {}), analyze(root, pkgs)["pairs"])
    drifted, added, resolved = ck["drifted"], ck["added_pairs"], ck["resolved_pairs"]

    if as_json:
        print(json.dumps({
            "ok": not (drifted or added),
            "drifted": drifted,
            "added_pairs": added,
            "resolved_pairs": resolved,
            "baseline_count": len(base.get("pairs", {})),
            "current_count": len(analyze(root, pkgs)["pairs"]),
        }, ensure_ascii=False))
        return 1 if (drifted or added) else 0

    if resolved:
        print(f"  ✅ Resolved {len(resolved)} pairs (safe to remove from baseline): "
              f"{', '.join(resolved)}\n")

    if not drifted and not added:
        print(f"  [OK] no drift, no new multi-source pair "
              f"(baseline {len(base.get('pairs', {}))} pairs)")
        return 0

    for d in drifted:
        print(f"  🔴 multi-source drift: {d['name']}")
        for u in d["unchanged"]:
            print(f"       {u:<44} unchanged")
        for c in d["changed"]:
            if c.get("gone"):
                print(f"       {c['site']:<44} gone")
            else:
                delta = " ".join([f"+{x}" for x in c["added"]]
                                 + [f"-{x}" for x in c["removed"]])
                print(f"       {c['site']:<44} {delta}")
        print()

    for name in added:
        print(f"  ⚠️ new multi-source pair: {name}")
        for s in analyze(root, pkgs)["pairs"][name]:
            print(f"       {s}")
        print()

    print(
        "  One side changed while the other didn't — e.g. the API accepts a\n"
        "  new field the domain layer silently drops. No error, no test failure.\n"
        "\n  Three ways out — pick one:\n"
        "    (1) update the other side too\n"
        f"    (2) if the two should genuinely diverge, remove the pair from {baseline_name} and write why\n"
        "    (3) merge into a single source\n"
        "\n  ⚠️ Do not blindly --write-baseline; that is equivalent to disabling the guard."
    )
    return 1


def report(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS) -> int:
    res = analyze(root, pkgs)
    print(f"  A-class multi-source pairs {len(res['pairs'])} · "
          f"name collisions only {len(res['name_collisions_only'])} · "
          f"threshold {res['threshold']}\n")
    for name, sites in res["pairs"].items():
        print(f"  ── {name}")
        for s, m in sites.items():
            print(f"       {s:<46} {len(m)} members")
    if res["name_collisions_only"]:
        print(f"\n  name collisions only (not guarded): "
              f"{', '.join(res['name_collisions_only'])}")
    print(
        "\n  ⚠️ Scope: Python only. Same-name ≠ defect: a domain model / API DTO\n"
        "     pair stays in the baseline to be *watched for drift*, not flagged."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="multi-source definition drift scanner")
    ap.add_argument("--root", default=".", help="repository root (default: .)")
    ap.add_argument("--pkgs", default=None,
                    help="comma-separated package dirs to scan (default: src,backend)")
    ap.add_argument("--baseline", default=BASELINE_NAME)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    root = Path(args.root).resolve()
    pkgs = parse_pkgs(args.pkgs)

    if args.write_baseline:
        return write_baseline(root, pkgs, args.baseline)
    if args.check:
        return check(root, pkgs, args.baseline, as_json=args.json)
    return report(root, pkgs)


if __name__ == "__main__":
    sys.exit(main())
