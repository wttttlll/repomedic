"""Read-only Agent tools for the repository index (index refresh is durable)."""
from __future__ import annotations

import json
from typing import Any

from .evidence import EvidenceSelector
from .graph import DependencyGraph
from .indexer import RepositoryIndex
from .lexical import identifier_tokens, search_symbols
from .models import BugQuery
from .retrieval import HybridRetriever
from .store import IndexStore


class RepositoryIndexTools:
    def __init__(
        self,
        index: RepositoryIndex,
        *,
        retriever: HybridRetriever | None = None,
    ):
        self.index = index
        self.graph = DependencyGraph(index.store)
        self.retriever = retriever or HybridRetriever(
            index, self.graph
        )
        self.last_localization: dict[str, Any] | None = None

    def execute(self, name: str, args: dict) -> str:
        handler = {
            "search_symbols": self.search_symbols,
            "read_symbol": self.read_symbol,
            "find_references": self.find_references,
            "get_dependencies": self.get_dependencies,
            "locate_bug": self.locate_bug,
        }.get(name)
        if handler is None:
            raise ValueError(f"未知索引工具：{name}")
        return json.dumps(handler(args), ensure_ascii=False)

    def _ensure(self) -> dict[str, Any] | None:
        try:
            metrics = self.index.ensure_current()
            return {"status": "OK", **metrics.to_dict()}
        except Exception as exc:
            return {
                "status": "DEGRADED",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def search_symbols(self, args: dict) -> dict[str, Any]:
        allowed = {"query", "path", "kind", "limit"}
        if not set(args).issubset(allowed) or not isinstance(
            args.get("query"), str
        ):
            raise ValueError("search_symbols 需要 query")
        status = self._ensure()
        if status and status["status"] == "DEGRADED":
            return status
        terms = identifier_tokens(args["query"])
        limit = int(args.get("limit", 20))
        if not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1..100")
        kinds = {args["kind"]} if args.get("kind") else None
        path = args.get("path")
        hits = search_symbols(
            self.index.store, terms, limit=limit,
            path_prefix=path, kinds=kinds,
        )
        results = []
        for hit in hits:
            symbol = self.index.store.get_symbol(hit.symbol_id)
            if symbol is None:
                continue
            results.append({
                **symbol.to_dict(),
                "score": round(hit.normalized, 4),
                "matched_terms": list(hit.matched_terms),
            })
        return {
            "query": args["query"],
            "results": results,
            "index_status": status,
        }

    def _symbol_from_args(self, args: dict):
        symbol_id = args.get("symbol_id")
        if isinstance(symbol_id, str) and symbol_id:
            symbol = self.index.store.get_symbol(symbol_id)
            if symbol is not None:
                return symbol
        qualified = args.get("qualified_name")
        if isinstance(qualified, str) and qualified:
            matches = self.index.store.find_by_name(qualified, limit=20)
            if len(matches) == 1:
                return matches[0]
            if matches:
                exact = [
                    item for item in matches
                    if item.qualified_name == qualified
                ]
                if len(exact) == 1:
                    return exact[0]
        path = args.get("path")
        if isinstance(path, str) and path:
            if path.endswith(".py"):
                symbols = self.index.symbols_in_file(path)
            else:
                symbols = self.index.store.find_by_name(path, limit=20)
            if len(symbols) == 1:
                return symbols[0]
        return None

    def read_symbol(self, args: dict) -> dict[str, Any]:
        allowed = {
            "symbol_id", "qualified_name", "path",
            "start_line", "end_line", "max_chars",
        }
        if not set(args).issubset(allowed):
            raise ValueError("read_symbol 参数不正确")
        status = self._ensure()
        if status and status["status"] == "DEGRADED":
            return status
        symbol = self._symbol_from_args(args)
        if symbol is None:
            return {"status": "NOT_FOUND", "args": args}
        lines = symbol.source_text.splitlines()
        start = int(args.get("start_line", symbol.start_line))
        end = int(args.get("end_line", symbol.end_line))
        start = max(1, start - symbol.start_line + 1)
        end = min(len(lines), end - symbol.start_line + 1)
        content = "\n".join(lines[start - 1:end])
        max_chars = int(args.get("max_chars", 20000))
        if not 100 <= max_chars <= 100000:
            raise ValueError("max_chars 必须在 100..100000")
        truncated = len(content) > max_chars
        return {
            **symbol.to_dict(),
            "requested_line_range": [
                symbol.start_line + start - 1,
                symbol.start_line + end - 1,
            ],
            "content": content[:max_chars],
            "truncated": truncated,
            "content_hash": symbol.content_hash,
        }

    def find_references(self, args: dict) -> dict[str, Any]:
        allowed = {
            "symbol_id", "qualified_name", "path",
            "depth", "max_nodes", "relations",
        }
        if not set(args).issubset(allowed):
            raise ValueError("find_references 参数不正确")
        status = self._ensure()
        if status and status["status"] == "DEGRADED":
            return status
        symbol_id = args.get("symbol_id")
        symbol = (
            self.index.store.get_symbol(symbol_id)
            if isinstance(symbol_id, str) else None
        )
        if symbol is None:
            symbol = self._symbol_from_args(args)
        if symbol is None:
            return {"status": "NOT_FOUND", "args": args}
        expansion = self.graph.expand(
            [symbol.symbol_id],
            depth=min(int(args.get("depth", 1)), 2),
            max_nodes=min(int(args.get("max_nodes", 80)), 200),
            relations=set(args["relations"])
            if isinstance(args.get("relations"), list) else None,
            direction="in",
        )
        return {
            "symbol": symbol.to_dict(),
            "references": self._expansion_dict(expansion, symbol.symbol_id),
        }

    def get_dependencies(self, args: dict) -> dict[str, Any]:
        allowed = {
            "symbol_id", "qualified_name", "path",
            "depth", "max_nodes", "relations",
        }
        if not set(args).issubset(allowed):
            raise ValueError("get_dependencies 参数不正确")
        status = self._ensure()
        if status and status["status"] == "DEGRADED":
            return status
        symbol = (
            self.index.store.get_symbol(args.get("symbol_id"))
            if isinstance(args.get("symbol_id"), str) else None
        )
        if symbol is None:
            symbol = self._symbol_from_args(args)
        if symbol is None:
            return {"status": "NOT_FOUND", "args": args}
        expansion = self.graph.expand(
            [symbol.symbol_id],
            depth=min(int(args.get("depth", 1)), 2),
            max_nodes=min(int(args.get("max_nodes", 80)), 200),
            relations=set(args["relations"])
            if isinstance(args.get("relations"), list) else None,
            direction="out",
        )
        return {
            "symbol": symbol.to_dict(),
            "dependencies": self._expansion_dict(
                expansion, symbol.symbol_id
            ),
        }

    def _expansion_dict(self, expansion, root_id: str):
        result = []
        for symbol_id, distance in expansion.distances.items():
            if symbol_id == root_id:
                continue
            symbol = self.index.store.get_symbol(symbol_id)
            if symbol is None:
                continue
            result.append({
                **symbol.to_dict(),
                "distance": distance,
                "confidence": expansion.confidence.get(symbol_id, 1.0),
                "path": [
                    (self.index.store.get_symbol(step) or symbol).qualified_name
                    for step in expansion.paths.get(symbol_id, [])
                ],
                "relations": expansion.relations.get(symbol_id, []),
            })
        result.sort(key=lambda item: (item["distance"], item["qualified_name"]))
        return result

    def locate_bug(self, args: dict) -> dict[str, Any]:
        allowed = {
            "description", "traceback", "target_tests",
            "max_chars", "top_k",
        }
        if not set(args).issubset(allowed) or not isinstance(
            args.get("description"), str
        ):
            raise ValueError("locate_bug 需要 description")
        status = self._ensure()
        if status and status["status"] == "DEGRADED":
            return {
                **status,
                "fallback": "使用 list_tree/search_code/read_file 自行探索",
            }
        targets = args.get("target_tests")
        if not isinstance(targets, list):
            targets = []
        trace = self.retriever.retrieve(
            BugQuery(
                description=args["description"],
                traceback=str(args.get("traceback", "")),
                target_tests=tuple(str(item) for item in targets),
                workspace_version=self.index.workspace_version,
            )
        )
        selection = EvidenceSelector(
            max_chars=min(int(args.get("max_chars", 6000)), 20000),
            max_symbols=8,
        ).select(trace.candidates)
        result = trace.to_dict()
        result["evidence"] = selection.to_dict()
        result["index_status"] = status
        self.last_localization = result
        return result
