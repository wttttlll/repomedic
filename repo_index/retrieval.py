"""Hybrid graph-guided code retrieval with explainable ranking."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .graph import DependencyGraph
from .indexer import RepositoryIndex
from .lexical import identifier_tokens, search_symbols
from .models import (
    BugQuery,
    RetrievalCandidate,
    Symbol,
    TracebackInfo,
)
from .stack_trace import parse_traceback


@dataclass
class RetrievalTrace:
    query: BugQuery
    traceback: TracebackInfo
    terms: tuple[str, ...]
    candidates: list[RetrievalCandidate]
    unresolved: list[dict[str, Any]]
    duration_seconds: float
    fallback_reason: str | None = None
    workspace_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": {
                "description": self.query.description,
                "target_tests": list(self.query.target_tests),
                "workspace_version": self.query.workspace_version,
            },
            "traceback": {
                "exception_type": self.traceback.exception_type,
                "message": self.traceback.message,
                "frames": [
                    {
                        "file_path": frame.file_path,
                        "line": frame.line,
                        "function": frame.function,
                        "in_repository": frame.in_repository,
                    }
                    for frame in self.traceback.frames
                ],
                "test_ids": list(self.traceback.test_ids),
            },
            "terms": list(self.terms),
            "candidates": [
                candidate.to_dict() for candidate in self.candidates
            ],
            "unresolved": self.unresolved,
            "duration_seconds": round(self.duration_seconds, 4),
            "fallback_reason": self.fallback_reason,
            "workspace_version": self.workspace_version,
        }


class HybridRetriever:
    WEIGHTS = {
        "lexical": 0.38,
        "traceback": 0.30,
        "graph": 0.15,
        "test_reference": 0.10,
        "exact_symbol": 0.07,
    }

    def __init__(
        self,
        index: RepositoryIndex,
        graph: DependencyGraph | None = None,
        *,
        top_k: int = 20,
    ):
        self.index = index
        self.graph = graph or DependencyGraph(index.store)
        self.top_k = top_k
        self.last_trace: RetrievalTrace | None = None

    def retrieve(
        self,
        query: BugQuery,
        *,
        use_lexical: bool = True,
        use_stack: bool = True,
        use_graph: bool = True,
        use_tests: bool = True,
    ) -> RetrievalTrace:
        started = time.perf_counter()
        self.index.ensure_current()
        known_files = {
            item["path"] for item in self.index.store.list_files()
        }
        trace = parse_traceback(
            query.traceback,
            workspace_root=Path(self.index.workspace.worktree_path),
            known_files=known_files,
        )
        test_symbols = self.index.target_test_symbols(
            query.target_tests
        )
        test_source_terms = identifier_tokens(
            " ".join(
                symbol.source_text for symbol in test_symbols
            )
        )
        terms = identifier_tokens(
            " ".join([
                query.description,
                trace.exception_type,
                trace.message,
                trace.assertion,
                " ".join(query.target_tests),
                " ".join(frame.function for frame in trace.frames),
                " ".join(Path(frame.file_path).stem for frame in trace.frames),
            ])
            + " " + " ".join(test_source_terms)
        )
        terms = list(dict.fromkeys(terms))[:80]
        candidates: dict[str, RetrievalCandidate] = {}

        def is_test_symbol(symbol: Symbol) -> bool:
            parts = Path(symbol.file_path).parts
            name = Path(symbol.file_path).name
            return (
                any(part in {"tests", "test", "testing"} for part in parts)
                or name.startswith("test_")
                or name.endswith("_test.py")
            )

        def add(symbol: Symbol, scores: dict[str, float], reason: str):
            if symbol.kind == "module" or is_test_symbol(symbol):
                return
            current = candidates.get(symbol.symbol_id)
            if current is None:
                current = RetrievalCandidate(
                    symbol=symbol,
                    score=0.0,
                    workspace_version=self.index.workspace_version,
                )
                candidates[symbol.symbol_id] = current
            for key, value in scores.items():
                current.score_breakdown[key] = max(
                    current.score_breakdown.get(key, 0.0), value
                )
            if reason not in current.reasons:
                current.reasons.append(reason)

        # 1) FTS5 BM25.
        try:
            lexical_hits = (
                search_symbols(
                    self.index.store,
                    terms,
                    limit=max(50, self.top_k * 5),
                ) if use_lexical else []
            )
        except Exception as exc:
            lexical_hits = []
            self.last_trace = None
            fallback = f"BM25 失败，降级文件探索：{exc}"
        else:
            fallback = None
        for hit in lexical_hits:
            symbol = self.index.store.get_symbol(hit.symbol_id)
            if symbol is None:
                continue
            add(
                symbol,
                {"lexical": hit.normalized},
                "BM25 匹配: " + ", ".join(hit.matched_terms[:5]),
            )

        # 2) Stack frames -> exact symbols.
        stack_ids: list[str] = []
        for frame in (trace.frames if use_stack else ()):
            if not frame.in_repository:
                continue
            symbol = self.index.symbol_at(frame.file_path, frame.line)
            if symbol is None:
                continue
            stack_ids.append(symbol.symbol_id)
            # 越靠近异常发生点权重越高；但不会假定最后帧就是根因。
            add(
                symbol,
                {"traceback": 1.0, "exact_symbol": 1.0},
                f"堆栈帧 {frame.file_path}:{frame.line} in {frame.function}",
            )
            if symbol.kind != "module":
                add(
                    symbol,
                    {"traceback": 0.7},
                    "堆栈所在函数",
                )

        # 3) Target tests -> static TEST_REFERENCES targets.
        test_symbols = test_symbols if use_tests else []
        test_ids = [symbol.symbol_id for symbol in test_symbols]
        test_targets: set[str] = set()
        for symbol in test_symbols:
            for edge in self.index.store.neighbors(
                symbol.symbol_id,
                direction="out",
                relations={"TEST_REFERENCES", "CALLS"},
                limit=100,
            ):
                target = self.index.store.get_symbol(
                    edge["target_symbol_id"]
                )
                if target is None:
                    continue
                test_targets.add(target.symbol_id)
                add(
                    target,
                    {"test_reference": 1.0},
                    "目标测试静态引用: "
                    + edge["relation_type"],
                )

        # 4) Graph expansion from stack and test targets.
        seeds = list(dict.fromkeys(stack_ids + list(test_targets)))
        expansion = None
        if seeds and use_graph:
            expansion = self.graph.expand(
                seeds,
                depth=2,
                max_nodes=160,
                relations={
                    "CALLS", "IMPORTS", "INHERITS",
                    "REFERENCES", "TEST_REFERENCES",
                },
                direction="both",
            )
            for symbol_id, distance in expansion.distances.items():
                symbol = self.index.store.get_symbol(symbol_id)
                if symbol is None:
                    continue
                edge_confidence = expansion.confidence.get(symbol_id, 1.0)
                graph_score = (
                    (1.0 / (1.0 + distance)) * edge_confidence
                )
                if distance > 0:
                    add(
                        symbol,
                        {"graph": graph_score},
                        "依赖图 "
                        f"{distance} 跳: "
                        + " -> ".join(
                            expansion.relations.get(symbol_id, [])
                        ),
                    )
                current = candidates.get(symbol_id)
                if current is not None:
                    current.graph_paths.append(
                        expansion.paths.get(symbol_id, [])
                    )

        # 5) Exact symbol names from traceback/description.
        exact_names = {
            frame.function for frame in (
                trace.frames if use_stack else ()
            )
            if frame.in_repository
        }
        for name in list(exact_names)[:20]:
            for symbol in self.index.store.find_by_name(name, limit=10):
                add(
                    symbol,
                    {"exact_symbol": 1.0},
                    "精确函数名: " + name,
                )

        if not candidates and fallback is None:
            fallback = "未命中符号索引；保留文件探索工具"
        for candidate in candidates.values():
            breakdown = candidate.score_breakdown
            candidate.score = sum(
                self.WEIGHTS[key] * breakdown.get(key, 0.0)
                for key in self.WEIGHTS
            )
        ranked = sorted(
            candidates.values(),
            key=lambda item: item.score,
            reverse=True,
        )[: self.top_k]
        trace_result = RetrievalTrace(
            query=query,
            traceback=trace,
            terms=tuple(terms),
            candidates=ranked,
            unresolved=self.index.unresolved()[:100],
            duration_seconds=time.perf_counter() - started,
            fallback_reason=fallback,
            workspace_version=self.index.workspace_version,
        )
        self.last_trace = trace_result
        return trace_result

    def locate(
        self,
        description: str,
        traceback_text: str,
        *,
        target_tests: tuple[str, ...] = (),
    ) -> RetrievalTrace:
        return self.retrieve(BugQuery(
            description=description,
            traceback=traceback_text,
            target_tests=target_tests,
            workspace_version=self.index.workspace_version,
        ))
