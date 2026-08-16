#!/usr/bin/env python
"""Unwired-module scanner — import reachability from startup entrypoints.

## The problem

A module that is *written but never wired up* is the hardest defect class to
catch: it passes tests, type checks and lint (they exercise it directly), and
it is invisible in a diff (it is a cross-file problem). Codebases keep
producing it, so a mechanism is needed instead of human vigilance.

## The judgement

1. Parse every ``*.py`` under the configured package dirs and build an import
   graph (relative imports are resolved to full module paths).
2. Entrypoints = ``**/__main__.py`` · files with an
   ``if __name__ == "__main__"`` guard · service ``main.py`` · modules named by
   launch scripts (``python -m X``) in ``.bat/.cmd/.sh/.yml/.yaml``.
3. BFS from the entrypoints to find the reachable set.
4. Unreachable modules are "unwired" candidates.

## Known limitations (stated, not hidden)

- Dynamic imports (importlib / __import__ / plugin loaders) are invisible —
  that is what the baseline freeze is for.
- Module granularity only: a reachable module whose functions are never called
  is *not* reported (module-level wiring, not function-level).
- Entrypoint detection is heuristic; missing an entrypoint inflates the
  unreachable set — the baseline records the entrypoint set at freeze time so
  that can be distinguished from genuinely new dead code.

## Baseline reasons are auditable

The baseline policy requires a structured reason per unreachable module
(verdict + anchor file). Reasons are validated deterministically (V1-V7):
stale entry, missing reason, legacy free-text, missing anchor, anchor silent
about the module, anchor itself dead, or an overdue pending decision.
A single wrong reason permanently hides code from every mechanism — so
reasons must be checkable, not free text.

Usage:
    python -m repo_health.reach_scan --selftest
    python -m repo_health.reach_scan                       # full report
    python -m repo_health.reach_scan --check               # exit 1 on new unwired modules
    python -m repo_health.reach_scan --write-baseline      # re-freeze the baseline
    python -m repo_health.reach_scan --audit-reasons       # validate baseline reasons
"""

from __future__ import annotations

import argparse
import ast
import datetime
import json
import os
import re
import sys
import tempfile
from collections import deque
from pathlib import Path

from ._common import DEFAULT_PKGS, DEFAULT_PRUNE_DIRS, ensure_utf8_stdout, parse_pkgs

ensure_utf8_stdout()

BASELINE_NAME = ".repo_health_unwired_baseline.json"
DEFAULT_SKIP_DIRS = ("dev",)          # staging/scaffolding dirs are not production entrypoints
DEFAULT_TEST_INFRA_PKGS = ("src.testing",)


# ── module discovery ──────────────────────────────────────────────
def _walk_py(root: Path, pkgs: tuple[str, ...],
             prune: frozenset[str] = DEFAULT_PRUNE_DIRS) -> list[Path]:
    out: list[Path] = []
    for pkg in pkgs:
        base = root / pkg
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in prune]
            for fn in filenames:
                if fn.endswith(".py"):
                    out.append(Path(dirpath) / fn)
    return out


def mod_name(p: Path, root: Path) -> str:
    parts = list(p.relative_to(root).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imports_of(path: Path, self_mod: str) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except (SyntaxError, ValueError):
        return set()

    # ⚠️ For __init__.py, self_mod IS the package name — do not drop its last
    #    segment. Missing this branch mis-resolves `from .x import y` in package
    #    __init__ files (the most common re-export hub) into nonexistent modules
    #    and reports whole subpackages as falsely unreachable.
    if path.name == "__init__.py":
        pkg_parts = self_mod.split(".") if self_mod else []
    else:
        pkg_parts = self_mod.split(".")[:-1]

    found: set[str] = set()
    for node in ast.walk(tree):     # walk, not tree.body: lazy in-function imports count
        if isinstance(node, ast.Import):
            for a in node.names:
                found.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(pkg_parts) - node.level + 1
                base = pkg_parts[:keep] if keep >= 0 else []
                mod = ".".join([*base, node.module] if node.module else base)
            else:
                mod = node.module or ""
            if mod:
                found.add(mod)
                for a in node.names:        # from x import y — y may be a submodule
                    found.add(f"{mod}.{a.name}")
    return found


# ── entrypoint identification ─────────────────────────────────────
_LAUNCH_PAT = re.compile(r"python3?\s+(?:-m\s+([\w.]+)|([\w/\\.]+\.py))")
_SCRIPT_EXT = (".bat", ".cmd", ".sh", ".yml", ".yaml")


def find_entrypoints(root: Path, mods: dict[str, Path],
                     pkgs: tuple[str, ...],
                     skip_dirs: tuple[str, ...] = DEFAULT_SKIP_DIRS) -> dict[str, str]:
    why: dict[str, str] = {}

    for m, p in mods.items():
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if p.name == "__main__.py":
            why[m] = "__main__.py (python -m)"
        elif '__name__ == "__main__"' in txt or "__name__ == '__main__'" in txt:
            why[m] = 'if __name__ == "__main__"'
        elif p.name == "main.py" and p.parent.name in pkgs:
            why[m] = "service entry main.py"

    # Launch scripts / CI workflows that explicitly start modules
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in DEFAULT_PRUNE_DIRS]
        # Skip staging dirs: their scripts are not production startup paths.
        # ⚠️ Judge by the path RELATIVE to root — an absolute-path check breaks
        #    when the repo itself lives under a dir named like the skip dir.
        try:
            rel_parts = Path(dirpath).resolve().relative_to(root).parts
        except ValueError:
            rel_parts = ()
        if any(s in rel_parts for s in skip_dirs):
            continue
        for fn in filenames:
            if not fn.endswith(_SCRIPT_EXT):
                continue
            try:
                txt = (Path(dirpath) / fn).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m1, m2 in _LAUNCH_PAT.findall(txt):
                cand = m1 or (m2 or "").replace("/", ".").replace("\\", ".")
                cand = cand.removesuffix(".py")
                if cand in mods:
                    why.setdefault(cand, f"launch script {fn}")
    return why


# ── analysis ──────────────────────────────────────────────────────
def analyze(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
            skip_dirs: tuple[str, ...] = DEFAULT_SKIP_DIRS,
            test_infra_pkgs: tuple[str, ...] = DEFAULT_TEST_INFRA_PKGS) -> dict:
    mods = {mod_name(p, root): p for p in _walk_py(root, pkgs)}
    graph = {m: imports_of(p, m) for m, p in mods.items()}
    entries = find_entrypoints(root, mods, pkgs, skip_dirs)

    seen: set[str] = set()
    dq = deque(entries)
    while dq:
        cur = dq.popleft()
        if cur in seen:
            continue
        seen.add(cur)
        for target in graph.get(cur, ()):
            # exact hit, or its parent module (from pkg.mod import Name -> pkg.mod)
            for cand in (target, target.rsplit(".", 1)[0]):
                if cand in mods and cand not in seen:
                    dq.append(cand)

    # Ancestor packages execute together with their submodules:
    # `python -m pkg.sub` runs pkg/__init__.py first, but BFS only seeds the
    # entry module itself — an unimported parent package would read as dead.
    for _m in list(seen):
        _parts = _m.split(".")
        for _i in range(1, len(_parts)):
            _anc = ".".join(_parts[:_i])
            if _anc in mods:
                seen.add(_anc)

    return {
        "entrypoints": dict(sorted(entries.items())),
        "total_modules": len(mods),
        "all_modules": sorted(mods),
        "reachable": len(seen),
        "unreachable": sorted(set(mods) - seen),
        "test_only": sorted(_test_reachable(root, mods, seen, test_infra_pkgs)),
    }


def _test_reachable(root: Path, mods: dict, seen: set,
                    test_infra_pkgs: tuple[str, ...]) -> set:
    """Test infrastructure: modules living in a *declared* test-infra package
    AND referenced by tests/.

    Both conditions are required. Using "referenced by tests" alone hits nearly
    every module in a well-tested repo and empties the guard; the directory
    condition keeps the exemption honest and reviewable. Declaring a new
    test-infra package here is an exemption — think before adding one.
    """
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return set()
    unreach = {
        m for m in (set(mods) - seen)
        if any(m == p or m.startswith(p + ".") for p in test_infra_pkgs)
    }
    if not unreach:
        return set()

    referenced: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(tests_dir):
        dirnames[:] = [d for d in dirnames if d not in DEFAULT_PRUNE_DIRS]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            try:
                txt = (Path(dirpath) / fn).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in unreach:
                if m in referenced:
                    continue
                # The module name itself, or any ancestor package — tests often
                # import via a package-level re-export and never spell the
                # submodule name literally.
                parts = m.split(".")
                names = {m} | {".".join(parts[:i]) for i in range(2, len(parts))}
                if any(n in txt for n in names):
                    referenced.add(m)
    return referenced


# ── baseline diff (pure) ──────────────────────────────────────────
def diff_baseline(base: dict, res: dict) -> dict:
    """Pure: compare a frozen baseline against a fresh analyze() result.

    Separates "truly wired up" from "file deleted" — both look identical in
    ``baseline - current_unreachable``, and reporting a deletion as a wiring
    success is exactly the false-green this tool exists to prevent.
    """
    known = set(base.get("unreachable", []))
    frozen_entries = set(base.get("entrypoints_at_freeze", []))
    now = set(res["unreachable"])
    now_entries = set(res["entrypoints"])

    lost_entries = frozen_entries - now_entries
    test_only = set(res.get("test_only") or [])
    added = sorted((now - known) - test_only)
    gone = known - now
    all_mods = set(res["all_modules"])
    wired = sorted(m for m in gone if m in all_mods)
    deleted = sorted(m for m in gone if m not in all_mods)

    return {
        "added": added,
        "wired": wired,
        "deleted": deleted,
        "lost_entrypoints": sorted(lost_entries),
        "baseline_count": len(known),
        "current_count": len(now),
    }


# ── self-test on a synthetic repository ───────────────────────────
def _synthetic_repo(tmp: Path) -> None:
    app = tmp / "src" / "app"
    tool = tmp / "src" / "tool"
    app.mkdir(parents=True)
    tool.mkdir(parents=True)
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "main.py").write_text(
        'if __name__ == "__main__":\n    from .util import helper\n    helper()\n',
        encoding="utf-8")
    (app / "util.py").write_text("def helper():\n    pass\n", encoding="utf-8")
    (app / "dead.py").write_text("def unused():\n    pass\n", encoding="utf-8")
    (tool / "__main__.py").write_text(
        "from .impl import f\nf()\n", encoding="utf-8")
    (tool / "impl.py").write_text("def f():\n    pass\n", encoding="utf-8")


def selftest(quiet: bool = False) -> int:
    """Verify against a synthetic repo with known answers.

    The predecessor scanner shipped three versions; two were wrong, and only
    known-answer fixtures caught them. The check lives inside the tool.
    """
    def say(*a: object) -> None:
        if not quiet:
            print(*a)

    say("  self-test (synthetic fixture):")
    ok = True
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _synthetic_repo(tmp)
        res = analyze(tmp, DEFAULT_PKGS)

        expect_unreachable = {"src.app.dead"}
        got = set(res["unreachable"])
        if got == expect_unreachable:
            say(f"    ✅ unreachable exactly {{'src.app.dead'}} (got {sorted(got)})")
        else:
            ok = False
            say(f"    ❌ expected unreachable {sorted(expect_unreachable)}, got {sorted(got)}")

        if "src.app.main" in res["entrypoints"] and "src.tool.__main__" in res["entrypoints"]:
            say("    ✅ entrypoints: main.py guard + __main__.py both detected")
        else:
            ok = False
            say(f"    ❌ entrypoints wrong: {res['entrypoints']}")

        # baseline diff: wire up dead.py -> "wired"; delete impl.py -> "deleted"
        base = {"unreachable": ["src.app.dead", "src.tool.impl"],
                "entrypoints_at_freeze": sorted(res["entrypoints"])}
        (app := tmp / "src" / "app" / "main.py").write_text(
            'if __name__ == "__main__":\n    from .util import helper\n'
            '    from .dead import unused\n    helper()\n    unused()\n',
            encoding="utf-8")
        (tmp / "src" / "tool" / "impl.py").unlink()
        res2 = analyze(tmp, DEFAULT_PKGS)
        d = diff_baseline(base, res2)
        if d["wired"] == ["src.app.dead"] and d["deleted"] == ["src.tool.impl"]:
            say("    ✅ diff_baseline separates wired (src.app.dead) from deleted (src.tool.impl)")
        else:
            ok = False
            say(f"    ❌ diff_baseline wrong: wired={d['wired']} deleted={d['deleted']}")

    if ok:
        say("  [OK] self-test passed\n")
        return 0
    say("\n  [FAIL] self-test failed — scanner logic is broken.\n")
    return 2


# ── baseline ──────────────────────────────────────────────────────
def write_baseline(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
                   baseline_name: str = BASELINE_NAME,
                   skip_dirs: tuple[str, ...] = DEFAULT_SKIP_DIRS,
                   test_infra_pkgs: tuple[str, ...] = DEFAULT_TEST_INFRA_PKGS) -> int:
    res = analyze(root, pkgs, skip_dirs, test_infra_pkgs)

    # Never overwrite human-written reasons wholesale — that would be a command
    # that destroys human judgement it claims to maintain. Keep existing reasons
    # for modules still unreachable; drop reasons for modules that left the set.
    p = root / baseline_name
    prev: dict = {}
    if p.exists():
        try:
            prev = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            prev = {}
    prev_reasons = prev.get("_reasons") or {}
    kept_reasons = {k: v for k, v in prev_reasons.items()
                    if k in set(res["unreachable"])}
    dropped = sorted(set(prev_reasons) - set(kept_reasons))

    payload = {
        "_comment": (f"Frozen at scan time. New unreachable modules block CI. "
                     f"{len(res['unreachable'])} entries."),
        "_policy": "Reduce-only. Fix one, remove it here. Never add without a reason.",
        "_generated_by": "repo-health reach --write-baseline",
        "_reasons_schema": (
            "Every unreachable entry SHOULD have a _reasons entry shaped "
            "{verdict, anchor, note, due?}. verdict ∈ "
            + "/".join(sorted(_VALID_VERDICTS))
            + "；anchor = a REAL file path backing the judgement, validated by "
            "`--audit-reasons` (exists / mentions this module / itself reachable)."
        ),
        # If someone deletes a startup entrypoint the unreachable set spikes;
        # the frozen entrypoint set distinguishes "new dead code" from
        # "entrypoint not recognized".
        "entrypoints_at_freeze": sorted(res["entrypoints"]),
        "_reasons": kept_reasons,
        "unreachable": res["unreachable"],
    }
    # Violation count rides a ratchet: it may only go down.
    payload["_reason_violations_at_freeze"] = len(
        audit_reasons(root, res, payload, pkgs))

    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                 encoding="utf-8", newline="\n")
    print(f"  [OK] baseline written: {baseline_name} — {len(res['unreachable'])} entries · "
          f"reasons {len(kept_reasons)} · violations "
          f"{payload['_reason_violations_at_freeze']}")
    if dropped:
        print(f"  ℹ️ dropped {len(dropped)} reasons for modules no longer unreachable: "
              f"{', '.join(dropped[:5])}{' …' if len(dropped) > 5 else ''}")
    return 0


def check(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
          baseline_name: str = BASELINE_NAME, as_json: bool = False,
          skip_dirs: tuple[str, ...] = DEFAULT_SKIP_DIRS,
          test_infra_pkgs: tuple[str, ...] = DEFAULT_TEST_INFRA_PKGS) -> int:
    bp = root / baseline_name
    if not bp.exists():
        payload = {"ok": False, "error": "baseline_missing", "baseline": bp.name}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
            return 2
        print(f"  [ABORT] baseline missing: {bp.name}\n"
              f"          run: repo-health reach --write-baseline")
        return 2

    base = json.loads(bp.read_text(encoding="utf-8"))
    res = analyze(root, pkgs, skip_dirs, test_infra_pkgs)
    d = diff_baseline(base, res)

    viol = audit_reasons(root, res, base, pkgs)
    frozen_v = base.get("_reason_violations_at_freeze")
    overdue = [v for v in viol if v["rule"] == "V7_overdue"]
    reason_regress = (frozen_v is not None and len(viol) > int(frozen_v))

    if as_json:
        print(json.dumps({
            "ok": not d["added"] and not overdue and not reason_regress,
            "added": d["added"],
            "fixed": d["wired"] + d["deleted"],
            "wired": d["wired"],
            "deleted": d["deleted"],
            "lost_entrypoints": d["lost_entrypoints"],
            "baseline_count": d["baseline_count"],
            "current_count": d["current_count"],
            "reason_violations": len(viol),
            "reason_violations_frozen": frozen_v,
            "reason_regression": reason_regress,
            "overdue": [v["module"] for v in overdue],
        }, ensure_ascii=False))
        return 1 if (d["added"] or overdue or reason_regress) else 0

    if d["lost_entrypoints"]:
        print("  ⚠️ fewer startup entrypoints than at freeze time — the unreachable "
              "set may be inflated, confirm first:")
        for e in d["lost_entrypoints"]:
            print(f"       - {e}")
        print()

    if d["wired"]:
        print(f"  ✅ wired up {len(d['wired'])} (safe to remove from baseline):")
        for m in d["wired"]:
            print(f"       - {m}")
        print()
    if d["deleted"]:
        print(f"  🗑️ files deleted {len(d['deleted'])} (NOT wiring — remove the entries):")
        for m in d["deleted"]:
            print(f"       - {m}")
        print()

    if overdue:
        print(f"  ⏰ {len(overdue)} PENDING_DECISION entries overdue — decide now:")
        for v in overdue:
            print(f"       - {v['module']}: {v['detail']}")
        print()
    if reason_regress:
        print(f"  📉 baseline reason violations grew: {frozen_v} → {len(viol)}"
              f" (run --audit-reasons for details)\n")

    if not d["added"] and not overdue and not reason_regress:
        print(f"  [OK] no new unwired modules (baseline {d['baseline_count']}, "
              f"current {d['current_count']}, reason violations {len(viol)})")
        if frozen_v is not None and len(viol) < int(frozen_v):
            print(f"  ↘️ reason violations dropped from {frozen_v} to {len(viol)} — "
                  f"run --write-baseline to tighten the ratchet, or the slack "
                  f"gets consumed by the next regression.")
        return 0

    if not d["added"]:
        return 1

    print(f"  [FAIL] {len(d['added'])} NEW unwired modules:\n")
    for m in d["added"]:
        print(f"       🔴 {m}")
    print(
        "\n  These modules pass tests/type checks/lint and are invisible in diffs\n"
        "  (cross-file problem) — only this guard sees them.\n"
        "\n  Two ways out — pick one:\n"
        "    (1) WIRE IT: make it reachable from a startup entrypoint via an import chain\n"
        "    (2) BASELINE IT: if dynamic import / plugin loading / intentional deferral,\n"
        "        add it to " + baseline_name + "'s unreachable WITH a structured reason\n"
        '          "src.x.y": {"verdict": "DYNAMIC", "anchor": "src/x/loader.py",\n'
        '                      "note": "loader.py:42 importlib loads by name"}\n'
        "        verdict ∈ " + "/".join(sorted(_VALID_VERDICTS)) + "\n"
        "        Undecided? Use PENDING_DECISION + due (blocked after the due date).\n"
        "        Then run --audit-reasons to self-check.\n"
        "\n  ⚠️ Do not disable this guard — guards that are written but not wired\n"
        "     are the exact disease it exists to catch."
    )
    return 1


# ── auditable reasons (V1-V7) ─────────────────────────────────────
# Why auditable: `_policy` demands a reason per new baseline entry, but free
# text is uncheckable — and one wrong reason permanently hides code from every
# mechanism. All checks are deterministic (zero LLM, zero network):
#   V1 stale_entry     module file no longer exists           -> delete entry
#   V2 no_reason       unreachable but _reasons has no entry
#   V3 legacy_string   reason is free text / verdict invalid  -> uncheckable
#   V4 anchor_missing  anchor file does not exist
#   V5 anchor_silent   anchor file never mentions the module  -> reason unrelated
#   V6 anchor_dead     the anchor's own module is unreachable -> reason cascades
#   V7 overdue         verdict=PENDING_DECISION past its due
#
# ⚠️ V5 is a LOOSE match (module name appearing in the file passes). It only
#    eliminates obviously unrelated reasons; it is not proof the reason is true.

_VALID_VERDICTS = {
    "T1_TEST_INFRA",     # unreachable from production on purpose; consumers are tests/
    "T2_WIRE_PENDING",   # built on purpose, should be wired, not yet wired
    "T3_SUPERSEDED",     # replaced by another wired implementation; should not be wired
    "DYNAMIC",           # loaded by name at runtime (importlib / plugin table)
    "LAZY",              # deferred import inside a function body
    "PENDING_DECISION",  # undecided — must carry a due date; blocks when past due
}


def _mod_of_path(rel: str, pkgs: tuple[str, ...]) -> str | None:
    """`src/a/b.py` -> `src.a.b`; None for paths outside the scanned packages."""
    if not rel.endswith(".py"):
        return None
    parts = rel.replace("\\", "/").split("/")
    if not parts or parts[0] not in pkgs:
        return None
    parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def audit_reasons(root: Path, res: dict, base: dict,
                  pkgs: tuple[str, ...] = DEFAULT_PKGS) -> list[dict]:
    """Validate the baseline's reason fields. Pure — never modifies files."""
    known = list(base.get("unreachable", []))
    reasons = base.get("_reasons") or {}
    all_mods = set(res["all_modules"])
    unreachable_now = set(res["unreachable"])
    today = datetime.date.today().isoformat()
    out: list[dict] = []

    def bad(m: str, rule: str, detail: str) -> None:
        out.append({"module": m, "rule": rule, "detail": detail})

    for m in known:
        if m not in all_mods:
            bad(m, "V1_stale_entry", "module file no longer exists — delete the entry")
            continue
        r = reasons.get(m)
        if r is None:
            bad(m, "V2_no_reason", "in baseline but _reasons has no entry (_policy requires a reason)")
            continue
        if not isinstance(r, dict):
            bad(m, "V3_legacy_string", "reason is free text without verdict/anchor — uncheckable")
            continue
        verdict = r.get("verdict")
        if verdict not in _VALID_VERDICTS:
            bad(m, "V3_legacy_string", f"invalid verdict: {verdict!r}")
            continue
        anchor = str(r.get("anchor") or "")
        if not anchor or not (root / anchor).is_file():
            bad(m, "V4_anchor_missing", f"anchor file missing: {anchor!r}")
            continue
        try:
            atxt = (root / anchor).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            atxt = ""
        leaf = m.rsplit(".", 1)[-1]
        if m not in atxt and leaf not in atxt:
            bad(m, "V5_anchor_silent",
                f"{anchor} mentions neither {m!r} nor {leaf!r} — reason unrelated to anchor")
            continue
        amod = _mod_of_path(anchor, pkgs)
        if amod and amod in unreachable_now:
            bad(m, "V6_anchor_dead", f"anchor module {amod} itself unreachable — reason cascades")
            continue
        if verdict == "PENDING_DECISION":
            due = str(r.get("due") or "")
            if not due:
                bad(m, "V7_overdue", "PENDING_DECISION must carry due (YYYY-MM-DD)")
            elif due < today:
                bad(m, "V7_overdue", f"decision past due: {due} < {today}")
    return out


def print_reason_audit(root: Path, baseline_name: str = BASELINE_NAME,
                       pkgs: tuple[str, ...] = DEFAULT_PKGS) -> int:
    bp = root / baseline_name
    if not bp.exists():
        print(f"  [ABORT] baseline missing: {bp.name}")
        return 2
    base = json.loads(bp.read_text(encoding="utf-8"))
    res = analyze(root, pkgs)
    viol = audit_reasons(root, res, base, pkgs)
    frozen = base.get("_reason_violations_at_freeze")
    by_rule: dict[str, int] = {}
    for v in viol:
        by_rule[v["rule"]] = by_rule.get(v["rule"], 0) + 1
    print(f"  baseline {len(base.get('unreachable', []))} entries · with reasons "
          f"{len(base.get('_reasons') or {})} · violations {len(viol)}"
          + (f" (frozen at {frozen})" if frozen is not None else " (no frozen value)"))
    print()
    for rule in sorted(by_rule):
        print(f"  ── {rule}（{by_rule[rule]}）──")
        for v in viol:
            if v["rule"] == rule:
                print(f"     {v['module']:<48} {v['detail']}")
        print()
    if not viol:
        print("  [OK] no violations")
    return 0


def report(root: Path, pkgs: tuple[str, ...] = DEFAULT_PKGS,
           skip_dirs: tuple[str, ...] = DEFAULT_SKIP_DIRS,
           test_infra_pkgs: tuple[str, ...] = DEFAULT_TEST_INFRA_PKGS) -> int:
    res = analyze(root, pkgs, skip_dirs, test_infra_pkgs)
    print(f"  entrypoints {len(res['entrypoints'])} · modules {res['total_modules']} · "
          f"reachable {res['reachable']} · unreachable {len(res['unreachable'])}\n")
    print("  ── startup entrypoints ──")
    for m, w in res["entrypoints"].items():
        print(f"    {m:<40} {w}")
    test_only = set(res.get("test_only") or [])
    hard = [m for m in res["unreachable"] if m not in test_only]
    print(f"\n  ── unreachable, not test infrastructure ({len(hard)}) ──")
    for m in hard:
        print(f"    {m}")
    if test_only:
        print(f"\n  ── test-only (informational, non-blocking) ──")
        for m in sorted(test_only):
            print(f"    {m}")
        print("    ⚠️ test_only ≠ legitimate — just moved off the blocking list")
    print(
        "\n  ⚠️ Scope: module granularity only. A reachable module whose functions\n"
        "     are never called is NOT reported. Dynamic imports are invisible.\n"
        "     Do not treat this report as a complete dead-code detector."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="unwired-module reachability scanner")
    ap.add_argument("--root", default=".", help="repository root (default: .)")
    ap.add_argument("--pkgs", default=None,
                    help="comma-separated package dirs to scan (default: src,backend)")
    ap.add_argument("--baseline", default=BASELINE_NAME)
    ap.add_argument("--skip-dirs", default="dev",
                    help="comma-separated staging dirs whose scripts are not entrypoints (default: dev)")
    ap.add_argument("--test-infra-pkgs", default="src.testing",
                    help="comma-separated test-infrastructure package prefixes (default: src.testing)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--audit-reasons", action="store_true")
    ap.add_argument("--json", action="store_true",
                    help="structured JSON for --check (stable contract, do not parse human output)")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    root = Path(args.root).resolve()
    pkgs = parse_pkgs(args.pkgs)
    skip_dirs = tuple(s for s in args.skip_dirs.split(",") if s.strip()) or DEFAULT_SKIP_DIRS
    test_infra = tuple(s for s in args.test_infra_pkgs.split(",") if s.strip()) or DEFAULT_TEST_INFRA_PKGS

    if args.audit_reasons:
        return print_reason_audit(root, args.baseline, pkgs)
    if args.write_baseline:
        return write_baseline(root, pkgs, args.baseline, skip_dirs, test_infra)
    if args.check:
        return check(root, pkgs, args.baseline, as_json=args.json,
                     skip_dirs=skip_dirs, test_infra_pkgs=test_infra)
    return report(root, pkgs, skip_dirs, test_infra)


if __name__ == "__main__":
    sys.exit(main())
