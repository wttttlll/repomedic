"""SQLite adjacency graph traversal with limits and cycle detection."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .store import IndexStore


@dataclass
class GraphExpansion:
    distances: dict[str, int] = field(default_factory=dict)
    paths: dict[str, list[str]] = field(default_factory=dict)
    confidence: dict[str, float] = field(default_factory=dict)
    relations: dict[str, list[str]] = field(default_factory=dict)
    truncated: bool = False


class DependencyGraph:
    def __init__(self, store: IndexStore):
        self.store = store

    def expand(
        self,
        start_ids: list[str],
        *,
        depth: int = 2,
        max_nodes: int = 120,
        relations: set[str] | None = None,
        direction: str = "both",
    ) -> GraphExpansion:
        result = GraphExpansion()
        queue = deque()
        for symbol_id in start_ids:
            if not symbol_id:
                continue
            result.distances[symbol_id] = 0
            result.paths[symbol_id] = [symbol_id]
            result.confidence[symbol_id] = 1.0
            result.relations[symbol_id] = []
            queue.append(symbol_id)
        while queue:
            current = queue.popleft()
            distance = result.distances[current]
            if distance >= depth:
                continue
            edges = self.store.neighbors(
                current,
                direction=direction,
                relations=relations,
                limit=max_nodes,
            )
            for edge in edges:
                if edge["source_symbol_id"] == current:
                    neighbor = edge["target_symbol_id"]
                else:
                    neighbor = edge["source_symbol_id"]
                if neighbor in result.distances:
                    continue
                if len(result.distances) >= max_nodes:
                    result.truncated = True
                    return result
                result.distances[neighbor] = distance + 1
                result.paths[neighbor] = (
                    result.paths[current] + [neighbor]
                )
                result.confidence[neighbor] = min(
                    result.confidence[current],
                    float(edge["confidence"]),
                )
                result.relations[neighbor] = (
                    result.relations[current]
                    + [edge["relation_type"]]
                )
                queue.append(neighbor)
        return result

    def forward(self, symbol_id: str, **kwargs) -> GraphExpansion:
        return self.expand([symbol_id], direction="out", **kwargs)

    def reverse(self, symbol_id: str, **kwargs) -> GraphExpansion:
        return self.expand([symbol_id], direction="in", **kwargs)

    def has_cycle(self, start_id: str, max_depth: int = 8) -> bool:
        stack = [(start_id, 0, frozenset({start_id}))]
        while stack:
            current, depth, seen = stack.pop()
            if depth >= max_depth:
                continue
            for edge in self.store.neighbors(
                current, direction="out", limit=200
            ):
                neighbor = edge["target_symbol_id"]
                if neighbor in seen:
                    return True
                stack.append((
                    neighbor, depth + 1, seen | {neighbor}
                ))
        return False
