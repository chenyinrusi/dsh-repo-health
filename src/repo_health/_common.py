"""Shared helpers for the repo-health scanners."""

from __future__ import annotations

import os
import sys
from pathlib import Path

DEFAULT_PKGS = ("src", "backend")

# rglob walks into node_modules (minutes on a real repo) — always walk with
# in-place pruning instead.
DEFAULT_PRUNE_DIRS = frozenset({
    "node_modules", ".git", "__pycache__", ".next", "venv", ".venv",
    "dist", "build", ".mypy_cache", ".pytest_cache", ".ruff_cache",
})


def ensure_utf8_stdout() -> None:
    """Windows consoles default to cp1252/cp936 and garble non-ASCII output."""
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover - older Pythons lack reconfigure
            pass


def parse_pkgs(value: str | None,
               default: tuple[str, ...] = DEFAULT_PKGS) -> tuple[str, ...]:
    """Parse a comma-separated package list, falling back to the default."""
    if not value:
        return default
    return tuple(p.strip() for p in value.split(",") if p.strip())


def walk_py(root: Path,
            pkgs: tuple[str, ...] = DEFAULT_PKGS,
            prune: frozenset[str] = DEFAULT_PRUNE_DIRS) -> list[Path]:
    """Return all ``*.py`` files under each package dir, pruning noise dirs."""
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
