"""Phase 0：Benchmark 必须使用隔离的状态数据库。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import agent
import openai


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_PATH = PROJECT_ROOT / "benchmarks" / "benchmark_v1.py"


def _load_benchmark():
    spec = importlib.util.spec_from_file_location(
        "repomedic_benchmark_v1", BENCHMARK_PATH
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_benchmark_uses_isolated_state_store(tmp_path, monkeypatch):
    benchmark = _load_benchmark()
    repo = tmp_path / "case_repo"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    (repo / "test_calc.py").write_text(
        "import unittest\n"
        "from calc import add\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    class FakeOpenAI:
        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setenv("apikey", "test-key")
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)

    captured = {}

    def fake_run_agent(*args, **kwargs):
        captured["state_path"] = Path(agent.STATE_MANAGER.store.path)
        return "ok"

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)

    case = benchmark.CASES["subtract_diagnose"]
    benchmark.run_real_agent(case, repo, workdir)

    state_path = captured["state_path"].resolve()
    assert state_path.is_relative_to(workdir.resolve())
    assert state_path.exists()
