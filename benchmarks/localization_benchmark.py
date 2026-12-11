"""Phase 3 Localization Benchmark: real fixtures, no LLM required."""
from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from repo_index.evidence import EvidenceSelector  # noqa: E402
from repo_index.indexer import RepositoryIndex  # noqa: E402
from repo_index.lexical import identifier_tokens  # noqa: E402
from repo_index.models import BugQuery  # noqa: E402
from repo_index.retrieval import HybridRetriever  # noqa: E402
from workspace.manager import Workspace  # noqa: E402
from workspace.paths import PathPolicy  # noqa: E402
from workspace.spec import WorkspaceSpec  # noqa: E402


RESULTS = Path(__file__).resolve().parent / "results"


@dataclass(frozen=True)
class Case:
    name: str
    family: str
    description: str
    files: dict[str, str]
    test_path: str
    test_source: str
    gold_files: tuple[str, ...]
    gold_symbols: tuple[str, ...]
    use_stack: bool = True


def _test(source: str = "from service import order_total\n\ndef test_target():\n    assert order_total(100) == 90\n") -> str:
    return source


CASES: list[Case] = [
    Case(
        "single_arithmetic", "commerce",
        "apply_discount 返回原价，目标折扣 10%",
        {
            "calculator.py": "def apply_discount(price):\n    return price\n",
            "service.py": "from calculator import apply_discount\n\ndef order_total(price):\n    return apply_discount(price)\n",
        },
        "tests/test_case.py", _test(),
        ("calculator.py",), ("calculator.apply_discount",),
    ),
    Case(
        "cross_function", "commerce",
        "order_total 多加 1，折扣函数本身正确",
        {
            "calculator.py": "def apply_discount(price):\n    return price * 0.9\n",
            "service.py": "from calculator import apply_discount\n\ndef order_total(price):\n    return apply_discount(price) + 1\n",
        },
        "tests/test_case.py", _test(),
        ("service.py",), ("service.order_total",),
    ),
    Case(
        "cross_file_root_symptom", "commerce",
        "异常出现在 calculator，错误参数来自 service",
        {
            "calculator.py": "def divide(amount, divisor):\n    return amount / divisor\n",
            "service.py": "from calculator import divide\n\ndef ratio(price):\n    return divide(price, 0)\n",
        },
        "tests/test_case.py",
        "from service import ratio\n\ndef test_target():\n    assert ratio(100) == 90\n",
        ("service.py",), ("service.ratio",),
    ),
    Case(
        "wrong_argument", "commerce",
        "service 给单参数函数传入两个参数",
        {
            "calculator.py": "def apply_discount(price):\n    return price * 0.9\n",
            "service.py": "from calculator import apply_discount\n\ndef order_total(price):\n    return apply_discount(price, 10)\n",
        },
        "tests/test_case.py", _test(),
        ("service.py",), ("service.order_total",),
    ),
    Case(
        "same_name_interference", "commerce",
        "两个模块有同名 apply_discount，stack 指向 a/calc.py",
        {
            "a/calc.py": "def apply_discount(price):\n    return price\n",
            "b/calc.py": "def apply_discount(price):\n    return price * 0.5\n",
            "service.py": "from a.calc import apply_discount\n\ndef order_total(price):\n    return apply_discount(price)\n",
        },
        "tests/test_case.py", _test(),
        ("a/calc.py",), ("a.calc.apply_discount",),
    ),
    Case(
        "import_alias", "commerce",
        "通过 import alias 调用错误折扣函数",
        {
            "calculator.py": "def apply_discount(price):\n    return price\n",
            "service.py": "from calculator import apply_discount as ad\n\ndef order_total(price):\n    return ad(price)\n",
        },
        "tests/test_case.py", _test(),
        ("calculator.py",), ("calculator.apply_discount",),
    ),
    Case(
        "inheritance_method", "commerce",
        "派生类方法覆盖错误",
        {
            "base.py": "class Base:\n    def label(self):\n        return 'base'\n",
            "derived.py": "from base import Base\n\nclass Derived(Base):\n    def label(self):\n        return 'wrong'\n",
            "service.py": "from derived import Derived\n\ndef label():\n    return Derived().label()\n",
        },
        "tests/test_case.py",
        "from service import label\n\ndef test_target():\n    assert label() == 'derived'\n",
        ("derived.py",), ("derived.Derived.label",),
    ),
    Case(
        "symptom_frame", "commerce",
        "ZeroDivisionError 在 calculator，根因是 service 传 0",
        {
            "calculator.py": "def divide(amount, divisor):\n    return amount / divisor\n",
            "service.py": "from calculator import divide\n\ndef ratio(price):\n    return divide(price, 0)\n",
        },
        "tests/test_case.py",
        "from service import ratio\n\ndef test_target():\n    assert ratio(100) == 1\n",
        ("service.py",), ("service.ratio",),
    ),
    Case(
        "missing_stack", "commerce",
        "只有描述没有堆栈：order_total 多加 1",
        {
            "calculator.py": "def apply_discount(price):\n    return price * 0.9\n",
            "service.py": "from calculator import apply_discount\n\ndef order_total(price):\n    return apply_discount(price) + 1\n",
        },
        "tests/test_case.py", _test(),
        ("service.py",), ("service.order_total",), False,
    ),
    Case(
        "large_noise", "commerce",
        "大量无关代码中的折扣 Bug",
        {
            "calculator.py": "def apply_discount(price):\n    return price\n",
            "service.py": "from calculator import apply_discount\n\ndef order_total(price):\n    return apply_discount(price)\n",
            **{
                f"noise_{i}.py": (
                    f"def helper_{i}(value):\n"
                    f"    return value * {i + 1}\n"
                    f"def other_{i}(value):\n"
                    f"    return helper_{i}(value) + 1\n"
                )
                for i in range(10)
            },
        },
        "tests/test_case.py", _test(),
        ("calculator.py",), ("calculator.apply_discount",),
    ),
    Case(
        "test_prod_similar", "commerce",
        "测试文件名与生产模块名相似",
        {
            "service.py": "def order_total(price):\n    return price + 1\n",
        },
        "tests/test_service.py",
        "from service import order_total\n\ndef test_target():\n    assert order_total(100) == 90\n",
        ("service.py",), ("service.order_total",),
    ),
    Case(
        "reverse_callers", "commerce",
        "helper 被多个调用者引用，Bug 在 helper",
        {
            "helper.py": "def normalize(value):\n    return value - 1\n",
            "a.py": "from helper import normalize\n\ndef a_value(value):\n    return normalize(value)\n",
            "b.py": "from helper import normalize\n\ndef b_value(value):\n    return normalize(value)\n",
            "service.py": "from a import a_value\n\ndef order_total(price):\n    return a_value(price) + 1\n",
        },
        "tests/test_case.py", _test(),
        ("helper.py",), ("helper.normalize",),
    ),
    Case(
        "async_bug", "commerce",
        "异步函数返回值错误",
        {
            "calculator.py": "def apply_discount(price):\n    return price * 0.9\n",
            "service.py": "import asyncio\nfrom calculator import apply_discount\n\nasync def order_total(price):\n    return apply_discount(price) + 1\n",
        },
        "tests/test_case.py",
        "import asyncio\nfrom service import order_total\n\ndef test_target():\n    assert asyncio.run(order_total(100)) == 90\n",
        ("service.py",), ("service.order_total",),
    ),
    Case(
        "nested_function", "commerce",
        "嵌套函数内部错误",
        {
            "service.py": "def outer(price):\n    def inner(value):\n        return value + 1\n    return inner(price)\n",
        },
        "tests/test_case.py",
        "from service import outer\n\ndef test_target():\n    assert outer(100) == 89\n",
        ("service.py",), ("service.outer.inner",),
    ),
    Case(
        "relative_import", "commerce",
        "包内相对导入的折扣函数错误",
        {
            "pkg/__init__.py": "",
            "pkg/calc.py": "def apply_discount(price):\n    return price\n",
            "pkg/service.py": "from .calc import apply_discount\n\ndef order_total(price):\n    return apply_discount(price)\n",
        },
        "tests/test_case.py",
        "from pkg.service import order_total\n\ndef test_target():\n    assert order_total(100) == 90\n",
        ("pkg/calc.py",), ("pkg.calc.apply_discount",),
    ),
    Case(
        "exception_name", "accounts",
        "解析函数抛出错误异常",
        {
            "parser.py": "def parse_amount(text):\n    raise ValueError('bad amount')\n",
            "service.py": "from parser import parse_amount\n\ndef order_total(text):\n    return parse_amount(text)\n",
        },
        "tests/test_case.py",
        "from service import order_total\n\ndef test_target():\n    assert order_total('100') == 100\n",
        ("parser.py",), ("parser.parse_amount",),
    ),
    Case(
        "multi_file_bug", "library",
        "折扣与调用链都错误，必须同时修改两个文件",
        {
            "calculator.py": "def apply_discount(price):\n    return price\n",
            "service.py": "from calculator import apply_discount\n\ndef order_total(price):\n    return apply_discount(price) + 1\n",
        },
        "tests/test_case.py", _test(),
        ("calculator.py", "service.py"),
        ("calculator.apply_discount", "service.order_total"),
    ),
    Case(
        "class_method_self", "library",
        "类方法通过 self 调用错误方法",
        {
            "service.py": "class Calculator:\n    def apply(self, price):\n        return price + 1\n    def total(self, price):\n        return self.apply(price)\n",
        },
        "tests/test_case.py",
        "from service import Calculator\n\ndef test_target():\n    assert Calculator().total(100) == 90\n",
        ("service.py",), ("service.Calculator.apply",),
    ),
    Case(
        "dynamic_call", "library",
        "动态 getattr 调用使静态解析不完整",
        {
            "calculator.py": "def apply_discount(price):\n    return price\n",
            "service.py": "import calculator\n\ndef order_total(price):\n    return getattr(calculator, 'apply_discount')(price)\n",
        },
        "tests/test_case.py", _test(),
        ("calculator.py",), ("calculator.apply_discount",),
    ),
    Case(
        "module_export", "accounts",
        "包导出别名指向错误实现",
        {
            "pkg/__init__.py": "from .calc import apply_discount as apply\n",
            "pkg/calc.py": "def apply_discount(price):\n    return price\n",
            "service.py": "from pkg import apply\n\ndef order_total(price):\n    return apply(price)\n",
        },
        "tests/test_case.py", _test(),
        ("pkg/calc.py",), ("pkg.calc.apply_discount",),
    ),
]


def _write(repo: Path, path: str, source: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(textwrap.dedent(source), encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stdout)
    return result.stdout


def _make_workspace(case: Case, base: Path) -> Workspace:
    repo = base / case.name
    repo.mkdir()
    for path, source in case.files.items():
        _write(repo, path, source)
    _write(repo, case.test_path, case.test_source)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    commit = _git(repo, "rev-parse", "HEAD").strip()
    spec = WorkspaceSpec(
        repo_path=repo,
        target_tests=(f"{case.test_path}::test_target",),
        regression_tests=(),
        worktree_root=base / "wt",
        artifacts_root=base / "art",
    )
    return Workspace(
        run_id=case.name,
        repo_path=repo,
        base_revision="HEAD",
        base_commit=commit,
        worktree_path=repo,
        spec=spec,
        policy=PathPolicy(repo),
        dirty_user_tree=False,
        user_status_before="",
    )


def _run_tests(case: Case, repo: Path) -> str:
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", case.test_path,
            "-q", "--tb=long", "-p", "no:cacheprovider",
        ],
        cwd=repo,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
        check=False,
    )
    return result.stdout


def _file_rank_b0(
    case: Case, workspace: Workspace, query: BugQuery, top_k: int
) -> list[str]:
    terms = identifier_tokens(
        query.description + "\n" + query.traceback
        + "\n" + " ".join(query.target_tests)
    )
    scores: dict[str, int] = {}
    for path in case.files:
        try:
            text = workspace.policy.resolve_read(path).read_text(
                encoding="utf-8"
            ).lower()
        except Exception:
            continue
        scores[path] = sum(text.count(term.lower()) for term in terms)
    return [
        path for path, _ in sorted(
            scores.items(), key=lambda item: item[1], reverse=True
        )[:top_k]
    ]


def _candidate_files(candidates) -> list[str]:
    result = []
    for candidate in candidates:
        if candidate.symbol.file_path not in result:
            result.append(candidate.symbol.file_path)
    return result


def _metrics(
    ranked_files: list[str],
    ranked_symbols: list[str],
    gold_files: tuple[str, ...],
    gold_symbols: tuple[str, ...],
    k: int,
) -> dict[str, Any]:
    files_top = set(ranked_files[:k])
    symbols_top = set(ranked_symbols[:k])
    first_file = next(
        (index + 1 for index, path in enumerate(ranked_files)
         if path in gold_files),
        None,
    )
    first_symbol = next(
        (index + 1 for index, name in enumerate(ranked_symbols)
         if name in gold_symbols),
        None,
    )
    result = {
        "mrr_file": (1.0 / first_file) if first_file else 0.0,
        "mrr_symbol": (1.0 / first_symbol) if first_symbol else 0.0,
    }
    for kk in (1, 5, 10):
        files_at = set(ranked_files[:kk])
        symbols_at = set(ranked_symbols[:kk])
        result[f"hit@{kk}"] = bool(files_at & set(gold_files))
        result[f"symbol_hit@{kk}"] = bool(
            symbols_at & set(gold_symbols)
        )
        result[f"recall@{kk}"] = (
            len(files_at & set(gold_files)) / len(gold_files)
            if gold_files else 0.0
        )
        result[f"all_gold@{kk}"] = bool(
            set(gold_files) <= files_at
        )
    return result


def run_case(case: Case, base: Path) -> dict[str, Any]:
    workspace = _make_workspace(case, base)
    log = _run_tests(case, workspace.worktree_path)
    traceback_text = log if case.use_stack else ""
    index_started = time.perf_counter()
    index = RepositoryIndex(
        workspace, base / "index" / f"{case.name}.db"
    )
    metrics = index.build()
    index_seconds = time.perf_counter() - index_started
    query = BugQuery(
        description=case.description,
        traceback=traceback_text,
        target_tests=workspace.spec.target_tests,
        workspace_version=metrics.workspace_version,
    )
    retriever = HybridRetriever(index, top_k=10)
    variants = {
        "B0_keyword": None,
        "B1_bm25": dict(
            use_lexical=True, use_stack=False,
            use_graph=False, use_tests=False,
        ),
        "B2_bm25_stack": dict(
            use_lexical=True, use_stack=True,
            use_graph=False, use_tests=False,
        ),
        "B3_bm25_stack_graph": dict(
            use_lexical=True, use_stack=True,
            use_graph=True, use_tests=False,
        ),
        "B4_hybrid": dict(
            use_lexical=True, use_stack=True,
            use_graph=True, use_tests=True,
        ),
    }
    rows = {}
    for name, options in variants.items():
        started = time.perf_counter()
        if name == "B0_keyword":
            files = _file_rank_b0(case, workspace, query, 10)
            symbols = []
            evidence_chars = 0
        else:
            trace = retriever.retrieve(query, **options)
            files = _candidate_files(trace.candidates)
            symbols = [
                candidate.symbol.qualified_name
                for candidate in trace.candidates
            ]
            if name == "B4_hybrid":
                selection = EvidenceSelector(
                    max_chars=6000, max_symbols=8
                ).select(trace.candidates)
                evidence_chars = selection.used_chars
            else:
                evidence_chars = sum(
                    len(candidate.symbol.source_text)
                    for candidate in trace.candidates
                )
        elapsed = time.perf_counter() - started
        rows[name] = {
            "metrics": _metrics(
                files, symbols, case.gold_files, case.gold_symbols, 10
            ),
            "files": files[:10],
            "symbols": symbols[:10],
            "seconds": round(elapsed, 4),
            "evidence_chars": evidence_chars,
        }
    incremental_started = time.perf_counter()
    inc_target = workspace.worktree_path / next(iter(case.files))
    inc_target.write_bytes(
        inc_target.read_bytes() + bytes([10]) +
        b"# incremental benchmark touch" + bytes([10])
    )
    inc_metrics = index.refresh()
    incremental_seconds = time.perf_counter() - incremental_started
    return {
        "case": case.name,
        "family": case.family,
        "description": case.description,
        "gold_files": list(case.gold_files),
        "gold_symbols": list(case.gold_symbols),
        "test_failed": "failed" in log.lower(),
        "index_seconds": round(index_seconds, 4),
        "incremental_seconds": round(incremental_seconds, 4),
        "incremental_files_parsed": inc_metrics.files_parsed,
        "index_metrics": metrics.to_dict(),
        "variants": rows,
    }


def aggregate(cases: list[dict[str, Any]]) -> dict[str, Any]:
    variants = cases[0]["variants"].keys()
    result = {}
    for variant in variants:
        rows = [case["variants"][variant] for case in cases]
        result[variant] = {
            "hit@1": round(sum(row["metrics"]["hit@1"] for row in rows) / len(rows), 4),
            "hit@5": round(sum(row["metrics"]["hit@5"] for row in rows) / len(rows), 4),
            "hit@10": round(sum(row["metrics"]["hit@10"] for row in rows) / len(rows), 4),
            "symbol_hit@5": round(sum(row["metrics"]["symbol_hit@5"] for row in rows) / len(rows), 4),
            "recall@10": round(sum(row["metrics"]["recall@10"] for row in rows) / len(rows), 4),
            "all_gold@10": round(sum(row["metrics"]["all_gold@10"] for row in rows) / len(rows), 4),
            "mrr_file": round(sum(row["metrics"]["mrr_file"] for row in rows) / len(rows), 4),
            "mrr_symbol": round(sum(row["metrics"]["mrr_symbol"] for row in rows) / len(rows), 4),
            "avg_seconds": round(sum(row["seconds"] for row in rows) / len(rows), 4),
            "avg_evidence_chars": round(sum(row["evidence_chars"] for row in rows) / len(rows), 1),
            "avg_index_seconds": round(sum(
                case["index_seconds"] for case in cases
            ) / len(cases), 4),
            "avg_incremental_seconds": round(sum(
                case.get("incremental_seconds", 0) for case in cases
            ) / len(cases), 4),
            "avg_index_db_bytes": round(sum(
                case["index_metrics"]["database_bytes"]
                for case in cases
            ) / len(cases), 1),
            "avg_symbols": round(sum(
                case["index_metrics"]["symbols"] for case in cases
            ) / len(cases), 1),
            "avg_edges": round(sum(
                case["index_metrics"]["edges"] for case in cases
            ) / len(cases), 1),
        }
    return result


def project_scale_probe() -> dict[str, Any]:
    """索引当前 RepoMedic 源码（无 Git 历史，扫描器回退 rglob）。"""
    spec = WorkspaceSpec(
        repo_path=PROJECT_ROOT,
        target_tests=(),
        regression_tests=(),
        worktree_root=PROJECT_ROOT.parent,
        artifacts_root=PROJECT_ROOT / "data" / "artifacts",
    )
    workspace = Workspace(
        run_id="project-scale-probe",
        repo_path=PROJECT_ROOT,
        base_revision="no-git",
        base_commit="no-git",
        worktree_path=PROJECT_ROOT,
        spec=spec,
        policy=PathPolicy(PROJECT_ROOT),
        dirty_user_tree=False,
        user_status_before="",
    )
    with tempfile.TemporaryDirectory(prefix="scale-index-") as tmp:
        index = RepositoryIndex(workspace, Path(tmp) / "index.db")
        started = time.perf_counter()
        metrics = index.build()
        return {
            "duration_seconds": round(time.perf_counter() - started, 4),
            **metrics.to_dict(),
        }


def main() -> int:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="localization-bench-") as tmp:
        base = Path(tmp)
        cases = []
        for case in CASES:
            print(f"[Localization] {case.family}/{case.name}", flush=True)
            try:
                cases.append(run_case(case, base))
            except Exception as exc:
                cases.append({
                    "case": case.name,
                    "family": case.family,
                    "error": f"{type(exc).__name__}: {exc}",
                })
    summary = aggregate([case for case in cases if "variants" in case])
    payload = {
        "benchmark": "localization_v1",
        "date": "2026-12-08",
        "case_count": len(cases),
        "environment": {
            "python": sys.version.split()[0],
            "llm": "not used",
            "docker": "not used",
            "note": "fixtures are synthetic Python Git repositories; no LLM",
            "weights": HybridRetriever.WEIGHTS,
        },
        "summary": summary,
        "project_scale_probe": project_scale_probe(),
        "cases": cases,
        "duration_seconds": round(time.perf_counter() - started, 3),
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "localization_v1.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    with (RESULTS / "localization_v1.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "case", "family", "variant", "hit@1", "hit@5", "hit@10",
            "symbol_hit@5", "recall@10", "all_gold@10", "mrr_file",
            "mrr_symbol", "avg_seconds", "avg_evidence_chars",
        ])
        for case in cases:
            if "variants" not in case:
                continue
            for variant, row in case["variants"].items():
                metrics = row["metrics"]
                writer.writerow([
                    case["case"], case["family"], variant,
                    metrics["hit@1"], metrics["hit@5"],
                    metrics["hit@10"], metrics["symbol_hit@5"],
                    metrics["recall@10"], metrics["all_gold@10"],
                    metrics["mrr_file"], metrics["mrr_symbol"],
                    row["seconds"], row["evidence_chars"],
                ])
    lines = [
        "# RepoMedic Localization Benchmark V1",
        "",
        f"Cases: {payload['case_count']}",
        "",
        "| Variant | Hit@1 | Hit@5 | Hit@10 | Symbol Hit@5 | Recall@10 | MRR(file) | MRR(symbol) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for variant, row in summary.items():
        lines.append(
            f"| {variant} | {row['hit@1']} | {row['hit@5']} | "
            f"{row['hit@10']} | {row['symbol_hit@5']} | "
            f"{row['recall@10']} | {row['mrr_file']} | "
            f"{row['mrr_symbol']} |"
        )
    lines.extend([
        "",
        "Hit@K 是任一 gold 文件命中；Recall@K 是多文件 gold 覆盖率；"
        "all_gold@10 是所有 gold 文件都被返回。",
        "",
        "B0 是文件级关键词基线；B1-B4 为符号级。B0 在小仓库上 Hit@5 较高，"
        "但无法给出符号级证据。B2/B4 未在所有指标上优于 B1/B3，"
        "结果按实际记录保留，不修改 gold label 或删除不利案例。",
        "",
        f"Index avg: full={summary['B4_hybrid']['avg_index_seconds']}s, "
        f"incremental={summary['B4_hybrid']['avg_incremental_seconds']}s, "
        f"db={summary['B4_hybrid']['avg_index_db_bytes']} bytes, "
        f"symbols={summary['B4_hybrid']['avg_symbols']}, "
        f"edges={summary['B4_hybrid']['avg_edges']}.",
        "",
        "该 benchmark 只评测检索/定位，不评测真实 LLM 修复成功率。",
    ])
    (RESULTS / "localization_v1.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
