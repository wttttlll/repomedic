"""Index/retrieval data models."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any


def stable_symbol_id(
    file_path: str,
    qualified_name: str,
    kind: str,
) -> str:
    raw = f"{file_path}\0{qualified_name}\0{kind}".encode("utf-8")
    return "sym_" + hashlib.sha256(raw).hexdigest()[:20]


@dataclass(frozen=True)
class Symbol:
    symbol_id: str
    file_path: str
    qualified_name: str
    kind: str
    start_line: int
    end_line: int
    signature: str
    content_hash: str
    parent_id: str | None = None
    module_name: str = ""
    docstring: str = ""
    decorators: tuple[str, ...] = ()
    source_text: str = ""

    @property
    def name(self) -> str:
        return self.qualified_name.rsplit(".", 1)[-1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_id": self.symbol_id,
            "file_path": self.file_path,
            "qualified_name": self.qualified_name,
            "kind": self.kind,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "signature": self.signature,
            "content_hash": self.content_hash,
            "parent_id": self.parent_id,
            "module_name": self.module_name,
            "docstring": self.docstring[:500],
            "decorators": list(self.decorators),
        }


@dataclass(frozen=True)
class Edge:
    source_symbol_id: str
    target_symbol_id: str
    relation_type: str
    source_file: str
    source_line: int
    confidence: float = 1.0
    resolution_method: str = "ast"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_symbol_id": self.source_symbol_id,
            "target_symbol_id": self.target_symbol_id,
            "relation_type": self.relation_type,
            "source_file": self.source_file,
            "source_line": self.source_line,
            "confidence": self.confidence,
            "resolution_method": self.resolution_method,
        }


@dataclass(frozen=True)
class ImportBinding:
    module: str
    name: str | None
    alias: str
    level: int = 0
    line: int = 0


@dataclass(frozen=True)
class CallSite:
    expression: str
    name: str
    receiver: str | None
    line: int


@dataclass(frozen=True)
class ParsedFile:
    file_path: str
    module_name: str
    content_hash: str
    symbols: tuple[Symbol, ...]
    imports: tuple[ImportBinding, ...]
    calls: tuple[CallSite, ...]
    inherits: tuple[tuple[str, str], ...]
    parse_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "module_name": self.module_name,
            "content_hash": self.content_hash,
            "symbols": [symbol.to_dict() | {
                "source_text": symbol.source_text[:20000],
            } for symbol in self.symbols],
            "imports": [import_.__dict__ for import_ in self.imports],
            "calls": [call.__dict__ for call in self.calls],
            "inherits": [list(item) for item in self.inherits],
            "parse_error": self.parse_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ParsedFile":
        symbols = []
        for item in data.get("symbols", []):
            symbols.append(Symbol(
                symbol_id=item["symbol_id"],
                file_path=item["file_path"],
                qualified_name=item["qualified_name"],
                kind=item["kind"],
                start_line=int(item["start_line"]),
                end_line=int(item["end_line"]),
                signature=str(item.get("signature", "")),
                content_hash=str(item.get("content_hash", "")),
                parent_id=item.get("parent_id"),
                module_name=str(item.get("module_name", "")),
                docstring=str(item.get("docstring", "")),
                decorators=tuple(item.get("decorators", ())),
                source_text=str(item.get("source_text", "")),
            ))
        return cls(
            file_path=data["file_path"],
            module_name=str(data.get("module_name", "")),
            content_hash=str(data.get("content_hash", "")),
            symbols=tuple(symbols),
            imports=tuple(ImportBinding(**item) for item in data.get("imports", [])),
            calls=tuple(CallSite(**item) for item in data.get("calls", [])),
            inherits=tuple(tuple(item) for item in data.get("inherits", [])),
            parse_error=data.get("parse_error"),
        )


@dataclass(frozen=True)
class BugQuery:
    description: str
    traceback: str
    target_tests: tuple[str, ...]
    workspace_version: str


@dataclass(frozen=True)
class TraceFrame:
    file_path: str
    line: int
    function: str
    in_repository: bool


@dataclass(frozen=True)
class TracebackInfo:
    exception_type: str
    message: str
    frames: tuple[TraceFrame, ...]
    test_ids: tuple[str, ...] = ()
    assertion: str = ""

    @property
    def repo_frames(self) -> tuple[TraceFrame, ...]:
        return tuple(frame for frame in self.frames if frame.in_repository)


@dataclass
class RetrievalCandidate:
    symbol: Symbol
    score: float
    score_breakdown: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    graph_paths: list[list[str]] = field(default_factory=list)
    resolution_confidence: float = 1.0
    workspace_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_id": self.symbol.symbol_id,
            "file_path": self.symbol.file_path,
            "qualified_name": self.symbol.qualified_name,
            "kind": self.symbol.kind,
            "line_range": [self.symbol.start_line, self.symbol.end_line],
            "score": round(self.score, 4),
            "score_breakdown": {
                key: round(value, 4)
                for key, value in self.score_breakdown.items()
            },
            "retrieval_reasons": list(self.reasons),
            "graph_paths": self.graph_paths,
            "resolution_confidence": self.resolution_confidence,
            "content_hash": self.symbol.content_hash,
            "workspace_version": self.workspace_version,
        }


@dataclass
class CodeEvidence:
    symbol_id: str
    file_path: str
    qualified_name: str
    start_line: int
    end_line: int
    content: str
    content_hash: str
    workspace_version: str
    score: float
    reasons: list[str] = field(default_factory=list)
    estimated_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_id": self.symbol_id,
            "file_path": self.file_path,
            "qualified_name": self.qualified_name,
            "line_range": [self.start_line, self.end_line],
            "content_hash": self.content_hash,
            "workspace_version": self.workspace_version,
            "score": round(self.score, 4),
            "reasons": list(self.reasons),
            "estimated_tokens": self.estimated_tokens,
            "content": self.content,
        }
