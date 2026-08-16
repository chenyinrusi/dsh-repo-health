#!/usr/bin/env python
"""Registration completeness scanner — config-driven "extension point → registry".

A codebase usually has a handful of extension points that must be registered
before they work: agent roles re-exported from a package `__init__`, checker
classes listed in a coordinator, API routers imported into a central router,
pages added to a sidebar, provider enum members wired into a factory and
their config files. Forgetting the registration is silent — the feature
compiles, tests green, and simply never loads.

Unlike the other scanners (whose semantics are fixed), what counts as an
"extension point" is architecture-specific. This scanner is driven by a TOML
config that declares each check. Four check kinds are built in:

1. ``regex-defined-vs-regex-registry`` — items defined by a regex (or an AST
   base-class scan) across files must appear in a registry file's regex.
2. ``router-modules-vs-router-py`` — modules defining an ``APIRouter`` must be
   imported AND passed to ``include_router`` in a central router file.
3. ``page-routes-vs-hrefs`` — every ``page.tsx`` route must have an ``href``
   entry in a navigation registry file.
4. ``enum-vs-registry-plus-integration`` — enum members must be registered in a
   factory AND appear in every declared integration file (env template, config
   fields, frontend lists, tests).

See ``config/registration.example.toml`` for a complete annotated example.

Usage:
    python -m repo_health.registration_scan --config registration.toml
    python -m repo_health.registration_scan --config registration.toml --check   # exit 1 on gaps
    python -m repo_health.registration_scan --config registration.toml --json
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import re
import sys
import tempfile
from pathlib import Path

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    tomllib = None  # type: ignore[assignment]

from ._common import ensure_utf8_stdout

ensure_utf8_stdout()

DEFAULT_CONFIG = "registration.toml"

_KINDS: dict[str, object] = {}


def _register(kind: str):
    def deco(fn):
        _KINDS[kind] = fn
        return fn
    return deco


def load_config(root: Path, config_path: str) -> dict:
    p = root / config_path
    if not p.exists():
        raise FileNotFoundError(f"registration config not found: {p} "
                                f"(copy config/registration.example.toml)")
    if tomllib is None:  # pragma: no cover - Python < 3.11
        raise RuntimeError("registration config requires Python >= 3.11 (tomllib)")
    with p.open("rb") as f:
        return tomllib.load(f)


# ── kind 1: regex-defined vs regex-registry ───────────────────────
def _ast_classes_inheriting(text: str, base: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef):
            for b in n.bases:
                bn = b.id if isinstance(b, ast.Name) else (b.attr if isinstance(b, ast.Attribute) else "")
                if bn == base:
                    out.append(n.name)
    return out


def _function_body(text: str, func_name: str) -> str:
    """Indentation-based extraction of a function body.

    Deliberately NOT regex-on-the-signature: signatures evolve (return type
    annotations, multi-line params) and a signature regex silently stops
    matching — the guard drifts away from the code it guards. Finding the
    `def name(` line and taking everything indented until the next top-level
    line is robust to signature changes.
    """
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines)
                  if re.match(rf"def\s+{re.escape(func_name)}\s*\(", l)), None)
    if start is None:
        return ""
    body: list[str] = []
    for line in lines[start + 1:]:
        if not line.strip():
            body.append(line)
            continue
        if line[:1] in (" ", "\t"):
            body.append(line)
        else:
            break
    return "\n".join(body)


@_register("regex-defined-vs-regex-registry")
def _check_regex_defined(root: Path, name: str, spec: dict) -> dict:
    defined: dict[str, str] = {}
    pattern = spec.get("defined_pattern", "")
    skip = spec.get("defined_skip", [])
    for f in sorted(root.glob(spec["defined_glob"])):
        if f.name.startswith("__") or any(fnmatch.fnmatch(f.name, s) for s in skip):
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if pattern.startswith("ast-inherits:"):
            base = pattern.split(":", 1)[1]
            for cls in _ast_classes_inheriting(text, base):
                defined.setdefault(cls, str(f.relative_to(root)))
        elif pattern:
            try:
                matches = list(re.finditer(pattern, text, re.MULTILINE))
            except re.error as e:
                return {"kind": "regex-defined-vs-regex-registry",
                        "error": f"invalid defined_pattern {pattern!r}: {e}"}
            for m in matches:
                defined.setdefault(m.group(1), str(f.relative_to(root)))

    reg_text = (root / spec["registry_file"]).read_text(encoding="utf-8", errors="replace")
    scope = spec.get("registry_scope")
    if scope:
        reg_text = _function_body(reg_text, scope)
    # Drop commented-out registration lines before matching
    reg_text = "\n".join(l for l in reg_text.splitlines() if not l.lstrip().startswith("#"))
    try:
        registered = set(re.findall(spec.get("registry_pattern", r"\b(\w+)\b"), reg_text))
    except re.error as e:
        return {"kind": "regex-defined-vs-regex-registry",
                "error": f"invalid registry_pattern {spec.get('registry_pattern')!r}: {e}"}
    missing = sorted(set(defined) - registered)
    return {"kind": "regex-defined-vs-regex-registry",
            "defined": len(defined), "registered": len(registered),
            "missing": missing}


# ── kind 2: router modules vs central router.py ───────────────────
@_register("router-modules-vs-router-py")
def _check_router_modules(root: Path, name: str, spec: dict) -> dict:
    api_dir = root / spec["api_dir"]
    router_file = root / spec["router_file"]
    rc = router_file.read_text(encoding="utf-8", errors="replace")
    router_name = Path(spec["router_file"]).name

    defined: dict[str, str] = {}
    skip = spec.get("skip_files", [])
    for f in sorted(api_dir.glob("*.py")):
        if f.name.startswith("__") or f.name == router_name:
            continue
        if any(fnmatch.fnmatch(f.name, s) for s in skip):
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if re.search(r"router\s*=\s*APIRouter|APIRouter\(", text):
            defined[f.stem] = f.name

    imports = dict(re.findall(r"from\s+\.(\w+)\s+import\s+router\s+as\s+(\w+_router)", rc))
    includes = set(re.findall(r"include_router\((\w+_router)\)", rc))
    gaps: list[str] = []
    for mod in defined:
        if mod not in imports:
            gaps.append(f"{mod} (no import)")
        elif imports[mod] not in includes:
            gaps.append(f"{mod} (imported but no include_router)")
    return {"kind": "router-modules-vs-router-py",
            "defined": len(defined), "registered": len(includes),
            "missing": gaps}


# ── kind 3: page routes vs href registry ──────────────────────────
@_register("page-routes-vs-hrefs")
def _check_page_routes(root: Path, name: str, spec: dict) -> dict:
    app_dir = root / spec["app_dir"]
    sidebar = root / spec["sidebar_file"]
    skip_hrefs = set(spec.get("skip_hrefs", ["/"]))
    skip_routes = set(spec.get("skip_routes", []))

    routes: set[str] = set()
    for f in app_dir.rglob("page.tsx"):
        rel = str(f.parent.relative_to(app_dir)).replace("\\", "/")
        routes.add("/" if rel == "." else f"/{rel}")
    sb = sidebar.read_text(encoding="utf-8", errors="replace")
    hrefs = set(re.findall(r"""href:\s*["']([^"']+)["']""", sb))
    missing = sorted((routes - hrefs - skip_hrefs) - skip_routes)
    return {"kind": "page-routes-vs-hrefs",
            "defined": len(routes), "registered": len(hrefs),
            "missing": missing}


# ── kind 4: enum vs registry + integration files ──────────────────
def _enum_members(text: str, enum_class: str) -> list[str]:
    start = text.find(f"class {enum_class}")
    if start < 0:
        return []
    rest = text[start:]
    members: list[str] = []
    in_enum = False
    for line in rest.splitlines():
        if line.startswith(f"class {enum_class}"):
            in_enum = True
            continue
        if in_enum:
            if line.startswith(" ") or line.startswith("\t"):
                m = re.match(r"\s+(\w+)\s*=", line)
                if m:
                    members.append(m.group(1))
            else:
                break
    return members


@_register("enum-vs-registry-plus-integration")
def _check_enum_registry(root: Path, name: str, spec: dict) -> dict:
    enum_text = (root / spec["enum_file"]).read_text(encoding="utf-8", errors="replace")
    members = _enum_members(enum_text, spec["enum_class"])
    reg_text = (root / spec["registry_file"]).read_text(encoding="utf-8", errors="replace")
    try:
        registered = set(re.findall(spec["registry_pattern"], reg_text))
    except re.error as e:
        return {"kind": "enum-vs-registry-plus-integration",
                "error": f"invalid registry_pattern {spec['registry_pattern']!r}: {e}"}
    missing = [m for m in members if m not in registered]
    skip = set(spec.get("skip_enum", []))

    gaps: list[dict] = []
    for item in spec.get("integration", []):
        try:
            content = (root / item["file"]).read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            gaps.append({"provider": "*", "location": item.get("label", item["file"]),
                         "detail": f"{item['file']} not found"})
            continue
        for m in members:
            if m in skip:
                continue
            search = item["pattern"].format(provider=m.lower(), UPPER=m.upper())
            if search not in content:
                gaps.append({"provider": m, "location": item.get("label", item["file"]),
                             "detail": f"missing '{search}'"})
    return {"kind": "enum-vs-registry-plus-integration",
            "defined": len(members), "registered": len(registered),
            "missing": missing, "integration_gaps": gaps}


def run_config(root: Path, config: dict) -> dict:
    results: dict = {}
    for cname, spec in (config.get("checks") or {}).items():
        fn = _KINDS.get(spec.get("kind", ""))
        if fn is None:
            results[cname] = {"error": f"unknown check kind {spec.get('kind')!r}"}
            continue
        results[cname] = fn(root, cname, spec)  # type: ignore[operator]
    return results


def has_gaps(results: dict) -> bool:
    for r in results.values():
        if r.get("missing") or r.get("integration_gaps"):
            return True
    return False


# ── self-test on a synthetic repository ───────────────────────────
def selftest(quiet: bool = False) -> int:
    def say(*a: object) -> None:
        if not quiet:
            print(*a)

    say("  self-test (synthetic fixture):")
    ok = True
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # kind 1: roles defined in src/agents/*.py, registry = __init__.py
        (tmp / "src" / "agents").mkdir(parents=True)
        (tmp / "src" / "agents" / "coding.py").write_text(
            'CODER_ROLE = AgentRole("coder")\n', encoding="utf-8")
        (tmp / "src" / "agents" / "research.py").write_text(
            'RESEARCH_ROLE = AgentRole("researcher")\n', encoding="utf-8")
        (tmp / "src" / "agents" / "__init__.py").write_text(
            "from .coding import CODER_ROLE\n", encoding="utf-8")  # research missing
        # kind 3: page routes vs sidebar
        (tmp / "frontend" / "app" / "chat").mkdir(parents=True)
        (tmp / "frontend" / "app" / "settings").mkdir(parents=True)
        (tmp / "frontend" / "app" / "chat" / "page.tsx").write_text("", encoding="utf-8")
        (tmp / "frontend" / "app" / "settings" / "page.tsx").write_text("", encoding="utf-8")
        (tmp / "frontend" / "app" / "sidebar.tsx").write_text(
            "const NAV = [{ href: '/chat' }]\n", encoding="utf-8")  # settings missing
        # kind 4: enum vs factory + integration
        (tmp / "src" / "llm").mkdir(parents=True)
        (tmp / "src" / "llm" / "base.py").write_text(
            "class LLMProvider:\n    DEEPSEEK = 'deepseek'\n    OPENAI = 'openai'\n",
            encoding="utf-8")
        (tmp / "src" / "llm" / "factory.py").write_text(
            "_map[LLMProvider.DEEPSEEK] = 1\n", encoding="utf-8")  # openai missing
        (tmp / ".env.example").write_text("DEEPSEEK_API_KEY=\n", encoding="utf-8")

        config = {
            "checks": {
                "agent_roles": {
                    "kind": "regex-defined-vs-regex-registry",
                    "defined_glob": "src/agents/*.py",
                    "defined_skip": ["__*.py"],
                    "defined_pattern": r"^(\w+_ROLE)\s*=\s*AgentRole\(",
                    "registry_file": "src/agents/__init__.py",
                    "registry_pattern": r"\b(\w+_ROLE)\b",
                },
                "frontend_sidebar": {
                    "kind": "page-routes-vs-hrefs",
                    "app_dir": "frontend/app",
                    "sidebar_file": "frontend/app/sidebar.tsx",
                    "skip_hrefs": ["/"],
                },
                "llm_providers": {
                    "kind": "enum-vs-registry-plus-integration",
                    "enum_file": "src/llm/base.py",
                    "enum_class": "LLMProvider",
                    "registry_file": "src/llm/factory.py",
                    "registry_pattern": r"LLMProvider\.(\w+)\]",
                    "integration": [
                        {"label": ".env.example", "file": ".env.example",
                         "pattern": "{UPPER}_API_KEY="},
                    ],
                },
            }
        }
        res = run_config(tmp, config)
        if res["agent_roles"]["missing"] == ["RESEARCH_ROLE"]:
            say("    ✅ kind 1: missing registry entry detected")
        else:
            ok = False
            say(f"    ❌ kind 1 wrong: {res['agent_roles']['missing']}")
        if res["frontend_sidebar"]["missing"] == ["/settings"]:
            say("    ✅ kind 3: page missing from sidebar detected")
        else:
            ok = False
            say(f"    ❌ kind 3 wrong: {res['frontend_sidebar']['missing']}")
        if res["llm_providers"]["missing"] == ["OPENAI"] and \
           len(res["llm_providers"]["integration_gaps"]) == 1:
            say("    ✅ kind 4: enum + integration gaps detected")
        else:
            ok = False
            say(f"    ❌ kind 4 wrong: {res['llm_providers']}")
        if has_gaps(res):
            say("    ✅ has_gaps() aggregates correctly")
        else:
            ok = False
            say("    ❌ has_gaps() should be True")

    if ok:
        say("  [OK] self-test passed\n")
        return 0
    say("\n  [FAIL] self-test failed.\n")
    return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="config-driven registration completeness scanner")
    ap.add_argument("--root", default=".", help="repository root (default: .)")
    ap.add_argument("--config", default=DEFAULT_CONFIG,
                    help=f"TOML config declaring the checks (default: {DEFAULT_CONFIG})")
    ap.add_argument("--check", action="store_true", help="exit 1 on gaps (CI mode)")
    ap.add_argument("--json", action="store_true", help="output as JSON")
    ap.add_argument("--selftest", action="store_true", help="run self-tests")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    root = Path(args.root).resolve()
    try:
        config = load_config(root, args.config)
    except FileNotFoundError as e:
        if args.check:
            print(f"  [ABORT] {e}")
            return 2
        # report mode: a missing config is "not configured yet", not an error
        print(f"  [SKIP] {e}")
        return 0

    results = run_config(root, config)
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for cname, data in results.items():
            print(f"\n{'='*50}\n  {cname}\n{'='*50}")
            if "error" in data:
                print(f"  ⚠️ {data['error']}")
                continue
            print(f"  kind      : {data['kind']}")
            print(f"  defined   : {data['defined']}   registered: {data['registered']}")
            if data.get("missing"):
                print(f"  ❌ missing : {', '.join(data['missing'])}")
            else:
                print("  ✅ complete")
            for g in data.get("integration_gaps", []):
                print(f"  ⚠️ {g.get('provider')}: {g.get('location')} — {g.get('detail')}")

    if args.check:
        return 1 if has_gaps(results) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
