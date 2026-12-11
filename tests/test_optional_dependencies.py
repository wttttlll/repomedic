"""Phase 0：PPT 是可选插件，不得影响核心导入和默认工具集。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import agent
from core.runner import _build_available_tools


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _run_without_pptx(code: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["REPOMEDIC_ENABLE_PPT"] = "0"
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_core_import_does_not_require_pptx():
    result = _run_without_pptx(
        "import sys; sys.modules['pptx'] = None; import agent; "
        "print('ok')"
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_local_tools_import_does_not_require_pptx():
    result = _run_without_pptx(
        "import sys; sys.modules['pptx'] = None; "
        "import tools.local_tools; print('ok')"
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_default_skill_catalog_excludes_non_code_skills():
    catalog = agent.SKILL_LOADER.format_skill_catalog()
    assert "repo-debug" in catalog
    assert "ppt-generator" not in catalog
    assert "academic-paper-writer" not in catalog


def test_default_code_mode_does_not_expose_ppt_tools():
    services = agent._build_services()
    names = {
        tool["function"]["name"]
        for tool in _build_available_tools(
            services,
            allow_write=True,
            mcp_tools=None,
            skill_catalog="",
        )
    }
    if not services.enable_ppt:
        assert "generate_ppt" not in names
        assert "inspect_ppt_template" not in names
    assert "write_file" in names
