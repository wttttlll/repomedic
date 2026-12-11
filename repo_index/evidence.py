"""Budgeted code evidence selection with overlap deduplication."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .models import CodeEvidence, RetrievalCandidate


_STACK_LINE = re.compile(r":(\d+)\b")


@dataclass
class EvidenceSelection:
    items: list[CodeEvidence]
    used_chars: int
    estimated_tokens: int
    skipped: list[str]

    def to_dict(self) -> dict:
        return {
            "items": [item.to_dict() for item in self.items],
            "used_chars": self.used_chars,
            "estimated_tokens": self.estimated_tokens,
            "budget_note": "estimated_tokens = chars / 4; not real tokenizer",
            "skipped": self.skipped,
        }


class EvidenceSelector:
    def __init__(self, *, max_chars: int = 6000, max_symbols: int = 8):
        self.max_chars = max_chars
        self.max_symbols = max_symbols

    def select(
        self, candidates: list[RetrievalCandidate]
    ) -> EvidenceSelection:
        selected: list[CodeEvidence] = []
        used = 0
        skipped: list[str] = []
        seen_hashes: set[str] = set()
        ranges: dict[str, list[tuple[int, int]]] = {}

        for candidate in candidates:
            if len(selected) >= self.max_symbols or used >= self.max_chars:
                break
            symbol = candidate.symbol
            if symbol.kind == "module":
                skipped.append(f"{symbol.qualified_name}: 模块级索引")
                continue
            if symbol.content_hash in seen_hashes:
                skipped.append(f"{symbol.qualified_name}: 重复内容")
                continue
            if any(
                not (symbol.end_line < start or symbol.start_line > end)
                for start, end in ranges.get(symbol.file_path, [])
            ):
                skipped.append(f"{symbol.qualified_name}: 重叠范围")
                continue

            content = symbol.source_text
            if not content:
                skipped.append(f"{symbol.qualified_name}: 无源码")
                continue
            available = self.max_chars - used
            if len(content) > available:
                line = self._stack_line(candidate)
                if line is not None:
                    lines = content.splitlines()
                    start = max(0, line - symbol.start_line - 12)
                    end = min(
                        len(lines),
                        line - symbol.start_line + 24,
                    )
                    content = "\n".join(lines[start:end])
                    if len(content) > available:
                        content = content[:available]
                    content = (
                        f"# [{symbol.file_path}:{symbol.start_line} "
                        "stack-focused excerpt]\n" + content
                    )
                else:
                    content = content[: max(0, available)]
                if not content:
                    continue
            if len(content) > available:
                continue
            selected.append(CodeEvidence(
                symbol_id=symbol.symbol_id,
                file_path=symbol.file_path,
                qualified_name=symbol.qualified_name,
                start_line=symbol.start_line,
                end_line=symbol.end_line,
                content=content,
                content_hash=symbol.content_hash,
                workspace_version=candidate.workspace_version,
                score=candidate.score,
                reasons=list(candidate.reasons),
                estimated_tokens=math.ceil(len(content) / 4),
            ))
            used += len(content)
            seen_hashes.add(symbol.content_hash)
            ranges.setdefault(symbol.file_path, []).append(
                (symbol.start_line, symbol.end_line)
            )
        return EvidenceSelection(
            items=selected,
            used_chars=used,
            estimated_tokens=math.ceil(used / 4),
            skipped=skipped,
        )

    @staticmethod
    def _stack_line(candidate: RetrievalCandidate) -> int | None:
        for reason in candidate.reasons:
            if "堆栈帧" in reason:
                match = _STACK_LINE.search(reason)
                if match:
                    return int(match.group(1))
        return None
