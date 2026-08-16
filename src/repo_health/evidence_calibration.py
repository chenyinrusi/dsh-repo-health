#!/usr/bin/env python
"""Evidence-gate decision log calibration summary.

An evidence gate records every decision (pass / warn / skip) as a JSONL line.
Before you trust its enforcement mode, calibrate against real usage: a gate
that warns too often gets tuned into irrelevance; a gate that warns on
legitimate behavior gets disabled. This scanner summarizes the accumulated
log to answer "is the gate calibrated yet?".

Judgement:
- samples >= ``--min-samples`` (default 50) AND no tool with >= 3 records has
  >= 30% warnings AND no marker hits → calibrated enough to consider a stricter
  mode.
- otherwise → keep observing. Same "insufficient samples → no conclusion"
  discipline as the prompt-bloat scanner: a handful of records cannot support
  a confident verdict.

Record schema consumed (JSONL lines):
    {"ts": ..., "passed": bool, "suggested_action": "pass|warn|summarize|skip",
     "tool": str, "issues": [str, ...]}

Usage:
    python -m repo_health.evidence_calibration [--path LOG] [--min-samples N] [--markers a,b,c]
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import tempfile
from pathlib import Path

from ._common import ensure_utf8_stdout

ensure_utf8_stdout()

DEFAULT_LOG_PATH = Path("logs/evidence_gate.jsonl")


def _load_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def summarize(records: list[dict], min_samples: int = 50,
              markers: tuple[str, ...] = ()) -> dict:
    """Pure: reduce the decision log to a calibration summary."""
    total = len(records)
    passed = sum(1 for r in records if r.get("passed"))
    warned = sum(1 for r in records
                 if r.get("suggested_action") in ("warn", "summarize"))
    skipped = sum(1 for r in records if r.get("suggested_action") == "skip")
    ts_list = sorted(r.get("ts", "") for r in records if r.get("ts"))

    by_tool: dict[str, dict[str, int]] = collections.defaultdict(
        lambda: {"total": 0, "passed": 0, "warned": 0, "skipped": 0})
    for r in records:
        tool = r.get("tool", "unknown")
        by_tool[tool]["total"] += 1
        if r.get("passed"):
            by_tool[tool]["passed"] += 1
        elif r.get("suggested_action") == "skip":
            by_tool[tool]["skipped"] += 1
        else:
            by_tool[tool]["warned"] += 1

    issue_kinds: collections.Counter[str] = collections.Counter()
    for r in records:
        for issue in r.get("issues", []):
            kind = issue.split(":", 1)[0] if ":" in issue else issue
            issue_kinds[kind] += 1

    marker_hits = [
        r for r in records
        if any(m in " ".join(r.get("issues", [])) for m in markers)
    ] if markers else []

    # ── calibration conclusion ──
    if total < min_samples:
        code, message = "insufficient_samples", (
            f"samples {total} < {min_samples} — keep observing, do not switch to "
            "a stricter enforcement mode.")
    else:
        worst_warn = max(
            (s["warned"] / s["total"] for s in by_tool.values() if s["total"] >= 3),
            default=0.0)
        if marker_hits:
            code, message = "marker_hits", (
                f"samples sufficient ({total}) but {len(marker_hits)} records hit "
                "the configured markers — confirm whether they are false positives "
                "before tightening the gate.")
        elif worst_warn < 0.3:
            code, message = "calibrated", (
                f"samples sufficient ({total}), worst tool warning rate "
                f"{worst_warn:.0%} < 30% — a stricter mode is worth considering.")
        else:
            code, message = "high_warn_tool", (
                f"samples sufficient ({total}) but a tool warns at "
                f"{worst_warn:.0%} — exempt those tools first, then tighten.")

    return {
        "total": total,
        "passed": passed,
        "warned": warned,
        "skipped": skipped,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "time_span": [ts_list[0][:19], ts_list[-1][:19]] if ts_list else [],
        "by_tool": {k: dict(v) for k, v in sorted(
            by_tool.items(), key=lambda kv: -kv[1]["total"])},
        "issue_kinds": dict(issue_kinds.most_common(10)),
        "marker_hits": marker_hits[:10],
        "conclusion": {"code": code, "message": message},
    }


def render(summary: dict, path: str) -> None:
    print(f"== Evidence gate calibration summary ==")
    print(f"log path  : {path}")
    print(f"records   : {summary['total']}")
    if summary["time_span"]:
        print(f"time span : {summary['time_span'][0]} ~ {summary['time_span'][1]}")
    if summary["total"]:
        print(f"pass rate : {summary['pass_rate']*100:.1f}%  "
              f"({summary['passed']}/{summary['total']})")
        print(f"warn      : {summary['warned']} "
              f"({summary['warned']/summary['total']*100:.1f}%)")
        print(f"skip      : {summary['skipped']} "
              f"({summary['skipped']/summary['total']*100:.1f}%)")
        print()
        print("── by tool ──")
        for tool, s in summary["by_tool"].items():
            warn_pct = s["warned"] / s["total"] * 100 if s["total"] else 0
            flag = ("  <-- false-positive candidate (high warn)"
                    if s["total"] >= 3 and warn_pct >= 30 else "")
            print(f"  {tool:<24} total={s['total']:<4} pass={s['passed']:<4} "
                  f"warn={s['warned']:<4} skip={s['skipped']:<4} "
                  f"({warn_pct:.0f}% warn){flag}")
        print()
        if summary["issue_kinds"]:
            print("── by issue kind (noise sources) ──")
            for kind, count in summary["issue_kinds"].items():
                print(f"  {kind:<30} {count}")
            print()
    if summary["marker_hits"]:
        print(f"── marker hits ({len(summary['marker_hits'])} samples) ──")
        for r in summary["marker_hits"]:
            print(f"  [{r.get('ts', '')[:19]}] tool={r.get('tool')}")
            for issue in r.get("issues", [])[:3]:
                print(f"      {issue[:120]}")
        print()
    print("── conclusion ──")
    print(f"  {summary['conclusion']['message']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="evidence-gate decision log calibration")
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument("--path", default=str(DEFAULT_LOG_PATH), help="JSONL log path")
    parser.add_argument("--min-samples", type=int, default=50,
                        help="minimum records before a calibration conclusion (default 50)")
    parser.add_argument("--markers", default="",
                        help="comma-separated substrings; records whose issues hit "
                             "any marker are surfaced as samples for manual review")
    parser.add_argument("--json", action="store_true", help="structured output")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    # a relative --path is resolved against --root so that
    # `repo-health all --root X` behaves uniformly across subcommands
    path = Path(args.path)
    if not path.is_absolute():
        path = Path(args.root).resolve() / path
    records = _load_records(path)
    if not records:
        print(f"== Evidence gate calibration summary ==")
        print(f"log path: {path}")
        print("records: 0 — no data yet. The gate records as it runs.")
        return 0

    markers = tuple(m for m in args.markers.split(",") if m.strip())
    summary = summarize(records, args.min_samples, markers)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    else:
        render(summary, str(path))
    return 0


def selftest(quiet: bool = False) -> int:
    def say(*a: object) -> None:
        if not quiet:
            print(*a)

    say("  self-test (synthetic fixture):")
    ok = True
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "evidence.jsonl"
        records = []
        for i in range(10):
            records.append({"ts": f"2026-01-0{i % 9 + 1}T00:00:00",
                            "tool": "read_file" if i % 2 else "web_search",
                            "passed": i % 3 != 0,
                            "suggested_action": "pass" if i % 3 else "warn",
                            "issues": ["EVIDENCE_MISSING: no source cited"] if i % 3 == 0 else []})
        p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        s = summarize(_load_records(p), min_samples=50)
        if s["total"] == 10 and s["passed"] == 6 and s["warned"] == 4:
            say("    ✅ totals computed (10 records, 6 pass, 4 warn)")
        else:
            ok = False
            say(f"    ❌ totals wrong: {s['total']} {s['passed']} {s['warned']}")
        if s["conclusion"]["code"] == "insufficient_samples":
            say("    ✅ insufficient samples -> keep observing")
        else:
            ok = False
            say(f"    ❌ conclusion wrong: {s['conclusion']}")

        s2 = summarize(_load_records(p), min_samples=5, markers=("EVIDENCE_MISSING",))
        if s2["marker_hits"] and s2["conclusion"]["code"] == "marker_hits":
            say("    ✅ marker hits surface samples and block the conclusion")
        else:
            ok = False
            say(f"    ❌ marker logic wrong: {s2['conclusion']}")

    if ok:
        say("  [OK] self-test passed\n")
        return 0
    say("\n  [FAIL] self-test failed.\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
