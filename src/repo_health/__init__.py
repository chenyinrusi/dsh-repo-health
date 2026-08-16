"""repo-health — read-only repository health scanners.

Scanners:

- ``drift``       — multi-source definition drift (same name + overlapping
                    structure defined in several places, changed asymmetrically)
- ``reach``       — modules unreachable from any entrypoint ("wired but dead"),
                    with a deterministic reason-audit for baselines
- ``prompt_bloat``— prompt segment share baselines (watch ratios, not absolutes)
- ``evidence``    — evidence-gate decision log calibration summary
- ``registration``— config-driven "extension point → registry" completeness

Everything is read-only: scanners never modify the scanned repository except
the explicit ``--write-baseline`` commands.
"""

from __future__ import annotations

__version__ = "0.1.1"

__all__ = ["__version__"]
