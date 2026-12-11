"""Incremental repository indexer (scan -> parse -> resolve -> SQLite)."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workspace.manager import Workspace

from .models import ParsedFile, Symbol
from .parser_python import parse_python_file
from .resolver import Resolver
from .scanner import ScanResult, scan_workspace
from .store import IndexStore


@dataclass
class IndexMetrics:
    duration_seconds: float = 0.0
    files_scanned: int = 0
    files_parsed: int = 0
    files_skipped: int = 0
    files_deleted: int = 0
    symbols: int = 0
    edges: int = 0
    unresolved: int = 0
    database_bytes: int = 0
    warnings: list[str] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)
    workspace_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration_seconds": round(self.duration_seconds, 4),
            "files_scanned": self.files_scanned,
            "files_parsed": self.files_parsed,
            "files_skipped": self.files_skipped,
            "files_deleted": self.files_deleted,
            "symbols": self.symbols,
            "edges": self.edges,
            "unresolved": self.unresolved,
            "database_bytes": self.database_bytes,
            "warnings": list(self.warnings),
            "parse_errors": list(self.parse_errors),
            "workspace_version": self.workspace_version,
        }


class RepositoryIndex:
    def __init__(
        self,
        workspace: Workspace,
        db_path: str | Path | None = None,
        *,
        max_files: int = 3000,
        max_file_bytes: int = 512 * 1024,
    ):
        self.workspace = workspace
        self.db_path = Path(
            db_path
            or (Path(workspace.worktree_path).parent /
                f".repo-index-{workspace.run_id}.sqlite3")
        )
        self.store = IndexStore(self.db_path)
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.last_metrics: IndexMetrics | None = None
        self.last_error: str | None = None

    @property
    def workspace_version(self) -> str:
        value = self.store.get_metadata("workspace_version")
        return str(value or "")

    def scan(self) -> ScanResult:
        return scan_workspace(
            self.workspace,
            max_files=self.max_files,
            max_file_bytes=self.max_file_bytes,
        )

    def build(self, *, force: bool = False) -> IndexMetrics:
        started = time.perf_counter()
        metrics = IndexMetrics()
        scan = self.scan()
        metrics.workspace_version = scan.workspace_version
        metrics.files_scanned = len(scan.files)
        metrics.warnings.extend(scan.warnings)
        metrics.files_skipped = len(scan.skipped)
        previous_version = self.store.get_metadata("workspace_version")
        if (
            not force
            and previous_version == scan.workspace_version
            and self.store.counts()["files"] == len(scan.files)
        ):
            metrics.duration_seconds = time.perf_counter() - started
            metrics.symbols = self.store.counts()["symbols"]
            metrics.edges = self.store.counts()["edges"]
            metrics.unresolved = self.store.counts()[
                "unresolved_references"
            ]
            metrics.database_bytes = self.store.database_size()
            self.last_metrics = metrics
            return metrics

        existing = {
            item["path"]: item for item in self.store.list_files()
        }
        scanned = {item.relative_path: item for item in scan.files}
        parsed: dict[str, ParsedFile] = {}
        to_parse: list = []
        for path, item in scanned.items():
            old = existing.get(path)
            if (
                not force
                and old is not None
                and old["content_hash"] == item.content_hash
            ):
                try:
                    parsed[path] = ParsedFile.from_dict(
                        json.loads(old["parse_json"])
                    )
                    continue
                except (TypeError, ValueError, KeyError):
                    pass
            to_parse.append(item)
        for path in existing:
            if path not in scanned:
                self.store.delete_file(path)
                metrics.files_deleted += 1

        for item in to_parse:
            result = parse_python_file(
                item.relative_path, item.source, item.content_hash
            )
            parsed[item.relative_path] = result
            self.store.replace_file(result)
            metrics.files_parsed += 1
            if result.parse_error:
                metrics.parse_errors.append(
                    f"{item.relative_path}: {result.parse_error}"
                )

        try:
            resolution = Resolver(parsed).resolve()
            self.store.replace_resolution(
                resolution.edges, resolution.unresolved
            )
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.store.set_metadata("index_error", self.last_error)
            raise
        self.store.set_repository(
            workspace_key=str(self.workspace.repo_path),
            root=str(self.workspace.worktree_path),
            base_commit=self.workspace.base_commit,
            workspace_version=scan.workspace_version,
        )
        self.store.set_metadata(
            "workspace_version", scan.workspace_version
        )
        self.store.set_metadata(
            "last_metrics", metrics.to_dict()
        )
        self.store.set_metadata("index_error", None)
        counts = self.store.counts()
        metrics.symbols = counts["symbols"]
        metrics.edges = counts["edges"]
        metrics.unresolved = counts["unresolved_references"]
        metrics.database_bytes = self.store.database_size()
        metrics.duration_seconds = time.perf_counter() - started
        self.last_metrics = metrics
        self.last_error = None
        return metrics

    def ensure_current(self) -> IndexMetrics:
        scan_version = self.scan().workspace_version
        if self.store.get_metadata("workspace_version") == scan_version:
            counts = self.store.counts()
            metrics = IndexMetrics(
                workspace_version=scan_version,
                files_scanned=counts["files"],
                symbols=counts["symbols"],
                edges=counts["edges"],
                unresolved=counts["unresolved_references"],
                database_bytes=self.store.database_size(),
            )
            self.last_metrics = metrics
            return metrics
        return self.build()

    def refresh(self) -> IndexMetrics:
        return self.build()

    # ------------------------------------------------------------- queries
    def symbol(self, symbol_id: str) -> Symbol | None:
        self.ensure_current()
        return self.store.get_symbol(symbol_id)

    def symbols_in_file(self, file_path: str) -> list[Symbol]:
        self.ensure_current()
        return self.store.find_symbols(path=file_path, limit=1000)

    def symbol_at(self, file_path: str, line: int) -> Symbol | None:
        self.ensure_current()
        candidates = [
            symbol for symbol in self.store.find_symbols(
                path=file_path, limit=1000
            )
            if symbol.kind != "module"
            and symbol.start_line <= line <= symbol.end_line
        ]
        if not candidates:
            modules = self.store.find_symbols(
                path=file_path, limit=1
            )
            return modules[0] if modules else None
        return min(
            candidates,
            key=lambda item: item.end_line - item.start_line,
        )

    def target_test_symbols(
        self, targets: tuple[str, ...]
    ) -> list[Symbol]:
        self.ensure_current()
        symbols: list[Symbol] = []
        for target in targets:
            path = target.split("::", 1)[0].rstrip("/")
            name = target.split("::", 1)[1] if "::" in target else ""
            if path.endswith(".py"):
                candidates = self.store.find_symbols(path=path, limit=500)
            else:
                candidates = [
                    item
                    for item in self.store.find_symbols(limit=1000)
                    if item.file_path.startswith(path)
                ]
            for symbol in candidates:
                if not name or symbol.name == name:
                    symbols.append(symbol)
        return symbols

    def all_symbols(self, limit: int = 2000) -> list[Symbol]:
        self.ensure_current()
        return self.store.find_symbols(limit=limit)

    def unresolved(self) -> list[dict[str, Any]]:
        self.ensure_current()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM unresolved_references LIMIT 1000"
            ).fetchall()
        return [dict(row) for row in rows]
