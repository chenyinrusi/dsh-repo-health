"""Tests for the config-driven registration completeness scanner."""

from __future__ import annotations

from repo_health import registration_scan


def build_repo(tmp_path):
    (tmp_path / "src" / "agents").mkdir(parents=True)
    (tmp_path / "src" / "agents" / "coding.py").write_text(
        'CODER_ROLE = AgentRole("coder")\n', encoding="utf-8")
    (tmp_path / "src" / "agents" / "research.py").write_text(
        'RESEARCH_ROLE = AgentRole("researcher")\n', encoding="utf-8")
    (tmp_path / "src" / "agents" / "__init__.py").write_text(
        "from .coding import CODER_ROLE\n", encoding="utf-8")

    (tmp_path / "frontend" / "app" / "chat").mkdir(parents=True)
    (tmp_path / "frontend" / "app" / "settings").mkdir(parents=True)
    (tmp_path / "frontend" / "app" / "chat" / "page.tsx").write_text("", encoding="utf-8")
    (tmp_path / "frontend" / "app" / "settings" / "page.tsx").write_text("", encoding="utf-8")
    (tmp_path / "frontend" / "app" / "sidebar.tsx").write_text(
        "const NAV = [{ href: '/chat' }]\n", encoding="utf-8")

    (tmp_path / "src" / "llm").mkdir(parents=True)
    (tmp_path / "src" / "llm" / "base.py").write_text(
        "class LLMProvider:\n    DEEPSEEK = 'deepseek'\n    OPENAI = 'openai'\n",
        encoding="utf-8")
    (tmp_path / "src" / "llm" / "factory.py").write_text(
        "_map[LLMProvider.DEEPSEEK] = 1\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("DEEPSEEK_API_KEY=\n", encoding="utf-8")
    return tmp_path


CONFIG = {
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


def test_run_config_detects_missing(tmp_path):
    res = registration_scan.run_config(build_repo(tmp_path), CONFIG)
    assert res["agent_roles"]["missing"] == ["RESEARCH_ROLE"]
    assert res["frontend_sidebar"]["missing"] == ["/settings"]
    assert res["llm_providers"]["missing"] == ["OPENAI"]
    assert len(res["llm_providers"]["integration_gaps"]) == 1
    assert registration_scan.has_gaps(res)


def test_run_config_complete_when_wired(tmp_path):
    root = build_repo(tmp_path)
    (root / "src" / "agents" / "__init__.py").write_text(
        "from .coding import CODER_ROLE\nfrom .research import RESEARCH_ROLE\n",
        encoding="utf-8")
    (root / "frontend" / "app" / "sidebar.tsx").write_text(
        "const NAV = [{ href: '/chat' }, { href: '/settings' }]\n", encoding="utf-8")
    (root / "src" / "llm" / "factory.py").write_text(
        "_map[LLMProvider.DEEPSEEK] = 1\n_map[LLMProvider.OPENAI] = 2\n", encoding="utf-8")
    (root / ".env.example").write_text("DEEPSEEK_API_KEY=\nOPENAI_API_KEY=\n", encoding="utf-8")
    res = registration_scan.run_config(root, CONFIG)
    assert not registration_scan.has_gaps(res)


def test_unknown_kind_reports_error(tmp_path):
    res = registration_scan.run_config(tmp_path, {"checks": {"x": {"kind": "nope"}}})
    assert "error" in res["x"]


def test_invalid_regex_reports_clear_error(tmp_path):
    root = tmp_path
    (root / "agents").mkdir()
    (root / "agents" / "a.py").write_text("X_ROLE = AgentRole('x')\n", encoding="utf-8")
    cfg = {"checks": {"bad": {
        "kind": "regex-defined-vs-regex-registry",
        "defined_glob": "agents/*.py",
        "defined_skip": [],
        "defined_pattern": r"^(\w+_ROLE",   # unterminated group
        "registry_file": "agents/__init__.py",
        "registry_pattern": r"\b(\w+)\b",
    }}}
    res = registration_scan.run_config(root, cfg)
    assert "error" in res["bad"]
    assert "defined_pattern" in res["bad"]["error"]


def test_ast_inherits_pattern(tmp_path):
    root = tmp_path
    (root / "checkers").mkdir()
    (root / "checkers" / "a.py").write_text(
        "class FooChecker(BaseChecker):\n    pass\n", encoding="utf-8")
    (root / "checkers" / "b.py").write_text(
        "class BarChecker(BaseChecker):\n    pass\n", encoding="utf-8")
    (root / "coordinator.py").write_text(
        "def _build_checkers():\n    return [FooChecker()]\n", encoding="utf-8")
    cfg = {"checks": {"checkers": {
        "kind": "regex-defined-vs-regex-registry",
        "defined_glob": "checkers/*.py",
        "defined_skip": [],
        "defined_pattern": "ast-inherits:BaseChecker",
        "registry_file": "coordinator.py",
        "registry_pattern": r"(\w+Checker)\(\)",
        "registry_scope": "_build_checkers",
    }}}
    res = registration_scan.run_config(root, cfg)
    assert res["checkers"]["missing"] == ["BarChecker"]


def test_scope_extraction_tolerates_return_annotation(tmp_path):
    """The scope regex must not silently stop matching when a signature gains
    a return-type annotation (the exact drift that broke the original CAS tool
    against its own coordinator.py)."""
    root = tmp_path
    (root / "checkers").mkdir()
    (root / "checkers" / "a.py").write_text(
        "class FooChecker(BaseChecker):\n    pass\n", encoding="utf-8")
    (root / "coordinator.py").write_text(
        "def _build_checkers() -> list[BaseChecker]:\n"
        '    """factory"""\n'
        "    return [\n"
        "        FooChecker(),\n"
        "    ]\n",
        encoding="utf-8")
    body = registration_scan._function_body(
        (root / "coordinator.py").read_text(encoding="utf-8"), "_build_checkers")
    assert "FooChecker()" in body
    cfg = {"checks": {"checkers": {
        "kind": "regex-defined-vs-regex-registry",
        "defined_glob": "checkers/*.py",
        "defined_skip": [],
        "defined_pattern": "ast-inherits:BaseChecker",
        "registry_file": "coordinator.py",
        "registry_pattern": r"(\w+Checker)\(\)",
        "registry_scope": "_build_checkers",
    }}}
    res = registration_scan.run_config(root, cfg)
    assert res["checkers"]["missing"] == []


def test_router_kind_skip_files(tmp_path):
    root = tmp_path
    (root / "api").mkdir()
    (root / "api" / "a.py").write_text("router = APIRouter()\n", encoding="utf-8")
    (root / "api" / "ws.py").write_text("router = APIRouter()\n", encoding="utf-8")
    (root / "api" / "router.py").write_text(
        "from .a import router as a_router\ninclude_router(a_router)\n",
        encoding="utf-8")
    cfg = {"checks": {"api": {
        "kind": "router-modules-vs-router-py",
        "api_dir": "api",
        "router_file": "api/router.py",
        "skip_files": ["ws.py"],
    }}}
    res = registration_scan.run_config(root, cfg)
    assert res["api"]["missing"] == []
    cfg_no_skip = {"checks": {"api": {
        "kind": "router-modules-vs-router-py",
        "api_dir": "api",
        "router_file": "api/router.py",
    }}}
    res2 = registration_scan.run_config(root, cfg_no_skip)
    assert res2["api"]["missing"] == ["ws (no import)"]


def test_selftest_passes():
    assert registration_scan.selftest(quiet=True) == 0
