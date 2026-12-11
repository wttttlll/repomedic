"""SQLite-backed repository index with FTS5 BM25 and graph adjacency."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .models import Edge, ParsedFile, Symbol


SCHEMA_VERSION = 1


class IndexStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.fts_enabled = False
        self._initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self.path, timeout=10, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def _initialize(self) -> None:
        with self.transaction() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS index_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            row = conn.execute(
                "SELECT value FROM index_metadata "
                "WHERE key='schema_version'"
            ).fetchone()
            if row is not None and int(row["value"]) != SCHEMA_VERSION:
                for table in (
                    "symbols_fts", "unresolved_references", "edges",
                    "symbols", "files", "repositories",
                ):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
            self._create_tables(conn)
            conn.execute(
                "INSERT OR REPLACE INTO index_metadata "
                "(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS repositories (
                workspace_key TEXT PRIMARY KEY,
                root TEXT NOT NULL,
                base_commit TEXT NOT NULL,
                workspace_version TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY,
                module_name TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                parse_json TEXT NOT NULL,
                parse_error TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS symbols (
                symbol_id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                qualified_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                signature TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                parent_id TEXT,
                module_name TEXT NOT NULL,
                docstring TEXT NOT NULL DEFAULT '',
                source_text TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_symbols_file
            ON symbols(file_path)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_symbols_qualified
            ON symbols(qualified_name)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS edges (
                source_symbol_id TEXT NOT NULL,
                target_symbol_id TEXT NOT NULL,
                relation_type TEXT NOT NULL,
                source_file TEXT NOT NULL,
                source_line INTEGER NOT NULL,
                confidence REAL NOT NULL,
                resolution_method TEXT NOT NULL,
                PRIMARY KEY (
                    source_symbol_id, target_symbol_id,
                    relation_type, source_file, source_line
                )
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_edges_source
            ON edges(source_symbol_id, relation_type)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_edges_target
            ON edges(target_symbol_id, relation_type)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS unresolved_references (
                source_symbol_id TEXT NOT NULL,
                expression TEXT NOT NULL,
                file_path TEXT NOT NULL,
                line INTEGER NOT NULL,
                reason TEXT NOT NULL
            )
        """)
        try:
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts
                USING fts5(
                    symbol_id UNINDEXED,
                    file_path UNINDEXED,
                    name,
                    qualified_name,
                    signature,
                    docstring,
                    source,
                    tokenize = 'unicode61'
                )
            """)
            self.fts_enabled = True
        except sqlite3.OperationalError:
            self.fts_enabled = False

    # ------------------------------------------------------------- metadata
    def set_metadata(self, key: str, value: Any) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO index_metadata (key, value) "
                "VALUES (?, ?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def get_metadata(self, key: str) -> Any:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM index_metadata WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return row["value"]

    def set_repository(
        self,
        *,
        workspace_key: str,
        root: str,
        base_commit: str,
        workspace_version: str,
    ) -> None:
        with self.transaction() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO repositories
                (workspace_key, root, base_commit, workspace_version)
                VALUES (?, ?, ?, ?)
            """, (workspace_key, root, base_commit, workspace_version))

    # ------------------------------------------------------------- files
    def file_hash(self, path: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT content_hash FROM files WHERE path = ?",
                (path,),
            ).fetchone()
        return row["content_hash"] if row else None

    def file_record(self, path: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM files WHERE path = ?", (path,)
            ).fetchone()
        return dict(row) if row else None

    def list_files(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM files").fetchall()
        return [dict(row) for row in rows]

    def replace_file(self, parsed: ParsedFile) -> None:
        with self.transaction() as conn:
            self._replace_file(conn, parsed)

    def _replace_file(
        self, conn: sqlite3.Connection, parsed: ParsedFile
    ) -> None:
        conn.execute(
            "DELETE FROM symbols WHERE file_path = ?",
            (parsed.file_path,),
        )
        if self.fts_enabled:
            conn.execute(
                "DELETE FROM symbols_fts WHERE file_path = ?",
                (parsed.file_path,),
            )
        conn.execute(
            "INSERT OR REPLACE INTO files "
            "(path, module_name, content_hash, parse_json, parse_error) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                parsed.file_path,
                parsed.module_name,
                parsed.content_hash,
                json.dumps(
                    parsed.to_dict(), ensure_ascii=False
                ),
                parsed.parse_error,
            ),
        )
        for symbol in parsed.symbols:
            conn.execute("""
                INSERT OR REPLACE INTO symbols
                (symbol_id, file_path, qualified_name, kind,
                 start_line, end_line, signature, content_hash,
                 parent_id, module_name, docstring, source_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                symbol.symbol_id,
                symbol.file_path,
                symbol.qualified_name,
                symbol.kind,
                symbol.start_line,
                symbol.end_line,
                symbol.signature,
                symbol.content_hash,
                symbol.parent_id,
                symbol.module_name,
                symbol.docstring,
                symbol.source_text[:100000],
            ))
            if self.fts_enabled:
                conn.execute("""
                    INSERT INTO symbols_fts
                    (symbol_id, file_path, name, qualified_name,
                     signature, docstring, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    symbol.symbol_id,
                    symbol.file_path,
                    symbol.name,
                    symbol.qualified_name,
                    symbol.signature,
                    symbol.docstring,
                    symbol.source_text,
                ))

    def delete_file(self, path: str) -> None:
        with self.transaction() as conn:
            self._delete_file(conn, path)

    def _delete_file(self, conn: sqlite3.Connection, path: str) -> None:
        conn.execute("DELETE FROM symbols WHERE file_path = ?", (path,))
        if self.fts_enabled:
            conn.execute(
                "DELETE FROM symbols_fts WHERE file_path = ?", (path,)
            )
        conn.execute("DELETE FROM files WHERE path = ?", (path,))

    # ------------------------------------------------------------- graph
    def replace_resolution(self, edges, unresolved) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM edges")
            conn.execute("DELETE FROM unresolved_references")
            conn.executemany(
                "INSERT OR IGNORE INTO edges "
                "(source_symbol_id, target_symbol_id, relation_type, "
                "source_file, source_line, confidence, resolution_method) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        edge.source_symbol_id,
                        edge.target_symbol_id,
                        edge.relation_type,
                        edge.source_file,
                        edge.source_line,
                        edge.confidence,
                        edge.resolution_method,
                    )
                    for edge in edges
                ],
            )
            conn.executemany(
                "INSERT INTO unresolved_references "
                "(source_symbol_id, expression, file_path, line, reason) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        item.source_symbol_id,
                        item.expression,
                        item.file_path,
                        item.line,
                        item.reason,
                    )
                    for item in unresolved
                ],
            )

    def neighbors(
        self,
        symbol_id: str,
        *,
        direction: str = "both",
        relations: set[str] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if direction in {"out", "both"}:
            clauses.append("source_symbol_id = ?")
            params.append(symbol_id)
        if direction in {"in", "both"}:
            clauses.append("target_symbol_id = ?")
            params.append(symbol_id)
        if not clauses:
            return []
        sql = "SELECT * FROM edges WHERE (" + " OR ".join(
            clauses
        ) + ")"
        if relations:
            placeholders = ",".join("?" for _ in relations)
            sql += f" AND relation_type IN ({placeholders})"
            params.extend(sorted(relations))
        sql += " LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- symbols
    def get_symbol(self, symbol_id: str) -> Symbol | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM symbols WHERE symbol_id = ?",
                (symbol_id,),
            ).fetchone()
        return self._row_to_symbol(row) if row else None

    def find_symbols(
        self,
        *,
        qualified_name: str | None = None,
        path: str | None = None,
        kinds: set[str] | None = None,
        limit: int = 50,
    ) -> list[Symbol]:
        clauses = []
        params: list[Any] = []
        if qualified_name:
            clauses.append("qualified_name = ?")
            params.append(qualified_name)
        if path:
            clauses.append("file_path = ?")
            params.append(path)
        if kinds:
            clauses.append(
                "kind IN (" + ",".join("?" for _ in kinds) + ")"
            )
            params.extend(sorted(kinds))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM symbols " + where + " LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_symbol(row) for row in rows]

    def find_by_name(self, name: str, limit: int = 20) -> list[Symbol]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM symbols WHERE qualified_name = ? "
                "OR qualified_name LIKE ? LIMIT ?",
                (name, f"%.{name}", limit),
            ).fetchall()
        return [self._row_to_symbol(row) for row in rows]

    @staticmethod
    def _row_to_symbol(row: sqlite3.Row) -> Symbol:
        return Symbol(
            symbol_id=row["symbol_id"],
            file_path=row["file_path"],
            qualified_name=row["qualified_name"],
            kind=row["kind"],
            start_line=int(row["start_line"]),
            end_line=int(row["end_line"]),
            signature=row["signature"],
            content_hash=row["content_hash"],
            parent_id=row["parent_id"],
            module_name=row["module_name"],
            docstring=row["docstring"],
            source_text=row["source_text"],
        )

    # ------------------------------------------------------------- search
    def search_fts(
        self,
        match: str,
        *,
        limit: int = 50,
        path_prefix: str | None = None,
        kinds: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not self.fts_enabled:
            return self._fallback_search(
                match, limit=limit, path_prefix=path_prefix, kinds=kinds
            )
        sql = """
            SELECT f.symbol_id, bm25(symbols_fts) AS rank
            FROM symbols_fts f
            JOIN symbols s ON s.symbol_id = f.symbol_id
            WHERE symbols_fts MATCH ?
        """
        params: list[Any] = [match]
        if path_prefix:
            sql += " AND s.file_path LIKE ?"
            params.append(path_prefix.rstrip("/") + "%")
        if kinds:
            sql += " AND s.kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(sorted(kinds))
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)
        try:
            with self.connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
        # FTS5 bm25(): smaller (more negative) is better.
        return [
            {"symbol_id": row["symbol_id"], "score": -float(row["rank"])}
            for row in rows
        ]

    def _fallback_search(
        self,
        match: str,
        *,
        limit: int,
        path_prefix: str | None,
        kinds: set[str] | None,
    ) -> list[dict[str, Any]]:
        terms = [
            term for term in match.replace('"', " ").split()
            if term
        ]
        if not terms:
            return []
        sql = "SELECT * FROM symbols WHERE (" + " OR ".join(
            "lower(source_text) LIKE ?" for _ in terms
        ) + ")"
        params: list[Any] = [f"%{term.lower()}%" for term in terms]
        if path_prefix:
            sql += " AND file_path LIKE ?"
            params.append(path_prefix.rstrip("/") + "%")
        if kinds:
            sql += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(sorted(kinds))
        sql += " LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "symbol_id": row["symbol_id"],
                "score": float(
                    sum(
                        row["source_text"].lower().count(term.lower())
                        for term in terms
                    )
                ),
            }
            for row in rows
        ]

    def counts(self) -> dict[str, int]:
        with self.connect() as conn:
            return {
                table: conn.execute(
                    f"SELECT COUNT(*) AS c FROM {table}"
                ).fetchone()["c"]
                for table in (
                    "files", "symbols", "edges",
                    "unresolved_references",
                )
            }

    def database_size(self) -> int:
        try:
            return Path(self.path).stat().st_size
        except OSError:
            return 0
