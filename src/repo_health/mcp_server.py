"""MCP server exposing the repo-health scanners as read-only tools.

Run with stdio transport:

    python -m repo_health.mcp_server

Requires the optional dependency:  pip install "dsh-repo-health[mcp]"

All tools are read-only: they report and compare against existing baselines but
never write them (baselines are managed through the CLI). Large repositories
may exceed MCP's default tool timeout — raise the client's timeout or pass
narrower ``root`` values.

Tool list:
    drift_scan(root, pkgs)                        — multi-source definition drift
    reach_scan(root, pkgs, test_infra_pkgs)       — unwired-module reachability
    reach_reason_audit(root, baseline, pkgs)      — baseline reason violations (V1-V7)
    prompt_bloat(root, log, exclude_kinds)        — prompt segment shares
    evidence_calibration(path, min_samples, markers) — evidence-gate log summary
    registration(root, config)                    — config-driven registration checks
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._common import parse_pkgs
from . import drift_scan as _drift
from . import evidence_calibration as _evidence
from . import prompt_bloat as _bloat
from . import reach_scan as _reach
from . import registration_scan as _registration


# ── tool handlers (plain functions, callable without the mcp package) ──
def drift_scan(root: str, pkgs: str = "src,backend") -> dict[str, Any]:
    """Detect multi-source definition drift.

    Same name defined in more than one place with overlapping structure; the
    A/B classification distinguishes guarded pairs from name collisions.
    """
    return _drift.analyze(Path(root), parse_pkgs(pkgs))


def reach_scan(root: str, pkgs: str = "src,backend",
               test_infra_pkgs: str = "src.testing") -> dict[str, Any]:
    """Find modules unreachable from any startup entrypoint ("wired but dead")."""
    return _reach.analyze(Path(root), parse_pkgs(pkgs),
                          test_infra_pkgs=parse_pkgs(test_infra_pkgs))


def reach_reason_audit(root: str, baseline: str = _reach.BASELINE_NAME,
                       pkgs: str = "src,backend") -> list[dict[str, Any]]:
    """Validate baseline reason fields for the unwired-module baseline (V1-V7)."""
    root_p = Path(root)
    bp = root_p / baseline
    if not bp.exists():
        return [{"error": "baseline_missing", "baseline": baseline}]
    import json
    base = json.loads(bp.read_text(encoding="utf-8"))
    res = _reach.analyze(root_p, parse_pkgs(pkgs))
    return _reach.audit_reasons(root_p, res, base, parse_pkgs(pkgs))


def prompt_bloat(root: str, log: str = _bloat.LOG_REL,
                 exclude_kinds: str = "history") -> dict[str, Any]:
    """Report prompt segment median shares + absolute alerts (read-only)."""
    records = _bloat.read_records(Path(root), log)
    ck = _bloat.compute_check(
        records, None,
        exclude_kinds=frozenset(k for k in exclude_kinds.split(",") if k.strip()))
    return {"samples": ck["samples"],
            "min_samples": _bloat.MIN_SAMPLES,
            "pct_by_name": ck["pct_by_name"],
            "over_absolute": ck["over_absolute"]}


def evidence_calibration(path: str = "logs/evidence_gate.jsonl",
                         min_samples: int = 50,
                         markers: str = "") -> dict[str, Any]:
    """Summarize an evidence-gate decision log (JSONL) for calibration."""
    records = _evidence._load_records(Path(path))
    if not records:
        return {"total": 0, "conclusion": {"code": "no_data",
                                           "message": "no records yet"}}
    return _evidence.summarize(
        records, min_samples,
        markers=tuple(m for m in markers.split(",") if m.strip()))


def registration(root: str, config: str = _registration.DEFAULT_CONFIG) -> dict[str, Any]:
    """Run config-driven registration completeness checks."""
    root_p = Path(root)
    try:
        cfg = _registration.load_config(root_p, config)
    except FileNotFoundError as e:
        return {"error": str(e)}
    return _registration.run_config(root_p, cfg)


# ── MCP registration (optional dependency) ─────────────────────────
# FastMCP lives in the standalone `fastmcp` package (current) or in older
# `mcp.server.fastmcp` (mcp SDK 1.x). Support both; neither → plain handlers
# still work and are covered by tests.
try:
    from fastmcp import FastMCP
except ImportError:  # pragma: no cover
    try:
        from mcp.server.fastmcp import FastMCP  # type: ignore
    except ImportError:  # pragma: no cover
        FastMCP = None  # type: ignore[assignment,misc]


def _build_server():
    mcp = FastMCP("repo-health")
    mcp.tool()(drift_scan)
    mcp.tool()(reach_scan)
    mcp.tool()(reach_reason_audit)
    mcp.tool()(prompt_bloat)
    mcp.tool()(evidence_calibration)
    mcp.tool()(registration)
    return mcp


if __name__ == "__main__":
    if FastMCP is None:
        raise SystemExit("mcp is not installed; run: pip install 'dsh-repo-health[mcp]'")
    _build_server().run()
