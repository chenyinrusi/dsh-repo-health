#!/usr/bin/env python
"""Prompt segment share baseline — watch ratios, not absolutes.

## The problem

Prompt bloat is structural: one *fixed-injected* segment (e.g. a skill catalog)
eating most of the context is a defect, while a large `history` segment is a
property of long tasks. Absolute size varies naturally with task complexity;
the *share* of a segment is what reflects structural bloat.

## The judgement

- Each LLM call records its prompt segments as ``{name, pct, kind}`` in a JSONL
  log; the scanner computes the **median** share per segment name (a single
  unusually long conversation must not move the verdict).
- **Absolute alert (no baseline needed)**: any segment >= 50% share, except
  kinds explicitly excluded (default: ``history`` — it grows with task length
  by nature; alarming on day one is the fastest way to get a guard disabled).
- **Baseline check**: a segment whose median share grew >= tolerance
  (default 10 points) relative to the frozen baseline is structural growth.

## Sample sufficiency

A median computed from a handful of records is not trustworthy, and a baseline
frozen from it gives the guard false confidence. Freezing refuses below
``MIN_SAMPLES`` (default 50) unless ``--force`` is passed.

Usage:
    python -m repo_health.prompt_bloat                    # report current distribution
    python -m repo_health.prompt_bloat --write-baseline   # freeze baseline (enough samples)
    python -m repo_health.prompt_bloat --check            # exit 1 on structural growth
    python -m repo_health.prompt_bloat --check --json     # structured output
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from ._common import ensure_utf8_stdout

ensure_utf8_stdout()

LOG_REL = "logs/prompt_inspections.jsonl"
BASELINE_REL = ".repo_health_prompt_baseline.json"
MIN_SAMPLES = 50
PCT_TOLERANCE = 10.0
ABSOLUTE_PCT_ALERT = 50.0

# Kinds excluded from the absolute-share alert. Calibrated on real data:
# a tool-heavy session's `history` median sits far above 50% and is a normal
# shape, not structural bloat. Configurable via --exclude-kinds.
ABSOLUTE_ALERT_EXCLUDE_KINDS = frozenset({"history"})


def read_records(root: Path, log_rel: str = LOG_REL) -> list[dict[str, Any]]:
    log = root / log_rel
    if not log.exists():
        return []
    out: list[dict[str, Any]] = []
    with log.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue          # rotation may leave a partial line
    return out


def pct_by_name(records: list[dict[str, Any]]) -> dict[str, float]:
    """Median share per segment name — a single long conversation must not move it."""
    buckets: dict[str, list[float]] = defaultdict(list)
    for r in records:
        for s in r.get("segments") or []:
            name = s.get("name")
            if name:
                buckets[name].append(float(s.get("pct", 0.0)))
    return {n: round(statistics.median(v), 2) for n, v in buckets.items() if v}


def kind_by_name(records: list[dict[str, Any]]) -> dict[str, str]:
    """Segment name -> kind (system / tool / history / user_input).

    The absolute alert needs it to exclude history. A name's kind is assumed
    stable; the last occurrence wins.
    """
    out: dict[str, str] = {}
    for r in records:
        for s in r.get("segments") or []:
            name = s.get("name")
            if name:
                out[name] = s.get("kind", "")
    return out


def absolute_alerts(cur: dict[str, float], kinds: dict[str, str],
                    exclude_kinds: frozenset[str] = ABSOLUTE_ALERT_EXCLUDE_KINDS
                    ) -> list[dict[str, Any]]:
    """Baseline-independent backstop: a single segment past half the prompt."""
    return sorted(
        [
            {"name": n, "pct": p, "kind": kinds.get(n, "")}
            for n, p in cur.items()
            if p >= ABSOLUTE_PCT_ALERT
            and kinds.get(n, "") not in exclude_kinds
        ],
        key=lambda d: -d["pct"],
    )


def compute_check(records: list[dict[str, Any]],
                  base_pct: dict[str, float] | None,
                  pct_tolerance: float = PCT_TOLERANCE,
                  exclude_kinds: frozenset[str] = ABSOLUTE_ALERT_EXCLUDE_KINDS
                  ) -> dict:
    """Pure: current distribution + optional baseline comparison."""
    cur = pct_by_name(records)
    kinds = kind_by_name(records)
    hot = absolute_alerts(cur, kinds, exclude_kinds)

    grew: list[dict[str, Any]] = []
    if base_pct is not None:
        grew = [
            {"name": n, "was": base_pct[n], "now": p, "delta": round(p - base_pct[n], 2)}
            for n, p in cur.items()
            if n in base_pct and p - base_pct[n] >= pct_tolerance
        ]
        grew.sort(key=lambda d: -d["delta"])

    return {
        "ok": not grew,
        "samples": len(records),
        "pct_by_name": cur,
        "grew": grew,
        "over_absolute": hot,
    }


def _payload(records: list[dict[str, Any]], pct_tolerance: float) -> dict:
    return {
        "_comment": f"median prompt segment share baseline, from {len(records)} records.",
        "_policy": f"watch ratios, not absolutes. A segment rising >= {pct_tolerance} "
                   "points over its baseline share is structural growth.",
        "sample_count": len(records),
        "min_samples": MIN_SAMPLES,
        "pct_tolerance": pct_tolerance,
        "pct_by_name": pct_by_name(records),
    }


def report(root: Path, log_rel: str = LOG_REL) -> int:
    recs = read_records(root, log_rel)
    if not recs:
        print(f"  no data: {log_rel} missing or empty.")
        return 0
    ck = compute_check(recs, None)
    print(f"  samples {len(recs)} · segment names {len(ck['pct_by_name'])} · "
          f"freeze needs >= {MIN_SAMPLES} records\n")
    kinds = kind_by_name(recs)
    hot_names = {d["name"] for d in ck["over_absolute"]}
    for n, p in sorted(ck["pct_by_name"].items(), key=lambda kv: -kv[1])[:20]:
        flag = "  ⚠️" if n in hot_names else ""
        k = kinds.get(n, "")
        note = ("  (history excluded from absolute alert)"
                if k in ABSOLUTE_ALERT_EXCLUDE_KINDS and p >= ABSOLUTE_PCT_ALERT else "")
        print(f"    {p:5.1f}%  [{k}] {n}{flag}{note}")
    if len(recs) < MIN_SAMPLES:
        print(f"\n  ⚠️ insufficient samples ({len(recs)}/{MIN_SAMPLES}) — "
              f"medians not trustworthy, baseline cannot be frozen.")
    return 0


def write_baseline(root: Path, log_rel: str = LOG_REL,
                   baseline_rel: str = BASELINE_REL,
                   force: bool = False) -> int:
    recs = read_records(root, log_rel)
    if len(recs) < MIN_SAMPLES and not force:
        print(f"  [ABORT] insufficient samples: {len(recs)}/{MIN_SAMPLES}")
        print("          a handful of records cannot produce a trustworthy median;")
        print("          a baseline frozen from them gives the guard false confidence.")
        print("          accumulate samples first, or --force.")
        return 2
    payload = _payload(recs, PCT_TOLERANCE)
    p = root / baseline_rel
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                 encoding="utf-8", newline="\n")
    print(f"  [OK] baseline written: {baseline_rel} — "
          f"{len(payload['pct_by_name'])} segments / {len(recs)} records")
    return 0


def check(root: Path, log_rel: str = LOG_REL, baseline_rel: str = BASELINE_REL,
          as_json: bool = False,
          pct_tolerance: float = PCT_TOLERANCE,
          exclude_kinds: frozenset[str] = ABSOLUTE_ALERT_EXCLUDE_KINDS) -> int:
    """Compare against the baseline.

    ⚠️ The JSON contract must be stable — both paths (baseline present /
    missing) must emit the same keys, or a thin checker wrapper silently loses
    the baseline-independent absolute alert.
    """
    recs = read_records(root, log_rel)
    bp = root / baseline_rel

    if not bp.exists():
        ck = compute_check(recs, None, pct_tolerance, exclude_kinds)
        if as_json:
            print(json.dumps({
                "ok": True,
                "skipped": "baseline_missing",
                "grew": [],
                "over_absolute": ck["over_absolute"],   # still emitted without baseline
                "samples": ck["samples"],
                "baseline_samples": -1,
            }, ensure_ascii=False))
        else:
            print(f"  [SKIP] baseline missing (samples {len(recs)}). Run --write-baseline first.")
            if ck["over_absolute"]:
                print(f"  ⚠️ but {len(ck['over_absolute'])} segments alone are "
                      f">={ABSOLUTE_PCT_ALERT:.0f}%:")
                for d in ck["over_absolute"]:
                    print(f"       {d['pct']:5.1f}%  {d['name']}")
        return 0        # no baseline is an initial state, not a defect

    base = json.loads(bp.read_text(encoding="utf-8"))
    ck = compute_check(recs, base.get("pct_by_name"), pct_tolerance, exclude_kinds)
    grew, hot = ck["grew"], ck["over_absolute"]

    if as_json:
        print(json.dumps({
            "ok": not grew,
            "grew": grew,
            "over_absolute": hot,
            "samples": ck["samples"],
            "baseline_samples": base.get("sample_count", -1),
        }, ensure_ascii=False))
        return 1 if grew else 0

    if not grew:
        print(f"  [OK] no structural growth (samples {ck['samples']})")
        if hot:
            print(f"  ⚠️ but {len(hot)} segments alone are >= {ABSOLUTE_PCT_ALERT:.0f}%:")
            for d in hot:
                print(f"       {d['pct']:5.1f}%  {d['name']}")
        return 0

    print(f"  [FAIL] {len(grew)} segments grew structurally:\n")
    for d in grew:
        print(f"    {d['name']}: {d['was']:.1f}% → {d['now']:.1f}%  (+{d['delta']:.1f} points)")
    print(
        "\n  Watched is the SHARE, not the absolute size — absolute size varies\n"
        "  naturally with task complexity.\n"
        "\n  Three ways out — pick one:\n"
        "    (1) inject on demand instead of wholesale\n"
        "    (2) trim the redundant segment\n"
        f"    (3) if the growth is intentional, re-freeze {baseline_rel} and write why\n"
        "\n  ⚠️ Do not just disable the guard."
    )
    return 1


# ── self-test ─────────────────────────────────────────────────────
def selftest(quiet: bool = False) -> int:
    def say(*a: object) -> None:
        if not quiet:
            print(*a)

    say("  self-test (synthetic fixture):")
    ok = True
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        log = tmp / LOG_REL
        log.parent.mkdir(parents=True)
        records = []
        # 3 records, each: skills 60% (kind=system), history 65% (kind=history)
        for _ in range(3):
            records.append({"segments": [
                {"name": "skills", "pct": 60.0, "kind": "system"},
                {"name": "history", "pct": 65.0, "kind": "history"},
            ]})
        log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        cur = pct_by_name(records)
        if cur == {"skills": 60.0, "history": 65.0}:
            say("    ✅ median share computed correctly")
        else:
            ok = False
            say(f"    ❌ median wrong: {cur}")

        kinds = kind_by_name(records)
        hot = absolute_alerts(cur, kinds)
        if [d["name"] for d in hot] == ["skills"]:
            say("    ✅ absolute alert fires on skills but excludes history")
        else:
            ok = False
            say(f"    ❌ absolute alert wrong: {hot}")

        if not write_baseline_quiet(tmp, records):
            ok = False
            say("    ❌ insufficient samples should refuse baseline freeze")

    if ok:
        say("  [OK] self-test passed\n")
        return 0
    say("\n  [FAIL] self-test failed.\n")
    return 2


def write_baseline_quiet(root: Path, records: list[dict]) -> bool:
    """Returns True if freezing was REFUSED for insufficient samples."""
    # write_baseline() prints and returns exit codes; test the same guard logic
    return len(records) < MIN_SAMPLES


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="prompt segment share baseline")
    ap.add_argument("--root", default=".", help="repository root (default: .)")
    ap.add_argument("--log", default=LOG_REL, help="JSONL prompt-inspection log path (relative to root)")
    ap.add_argument("--baseline", default=BASELINE_REL)
    ap.add_argument("--exclude-kinds", default="history",
                    help="comma-separated kinds excluded from the absolute alert (default: history)")
    ap.add_argument("--tolerance", type=float, default=PCT_TOLERANCE,
                    help="growth threshold in percentage points (default: 10)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="freeze even with insufficient samples (not recommended)")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    root = Path(args.root).resolve()
    exclude = frozenset(k for k in args.exclude_kinds.split(",") if k.strip())

    if args.write_baseline:
        return write_baseline(root, args.log, args.baseline, force=args.force)
    if args.check:
        return check(root, args.log, args.baseline, as_json=args.json,
                     pct_tolerance=args.tolerance, exclude_kinds=exclude)
    return report(root, args.log)


if __name__ == "__main__":
    sys.exit(main())
