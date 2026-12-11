"""Identifier-aware tokenization and FTS5 BM25 queries."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .store import IndexStore


_CAMEL = re.compile(
    r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+"
)
_NON_WORD = re.compile(r"[^A-Za-z0-9_]+")
_STOP = {
    "the", "and", "or", "a", "an", "to", "of", "in", "on", "for",
    "with", "is", "are", "was", "were", "be", "this", "that", "it",
    "def", "class", "return", "import", "from", "self", "none",
}


def identifier_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in re.split(r"[\s_/\\.:()\[\]{},;'\"=+\-*<>!?]+", text):
        if not raw:
            continue
        camel = [part.lower() for part in _CAMEL.findall(raw)]
        if camel:
            tokens.extend(camel)
        lower = raw.lower()
        if lower and lower not in camel:
            tokens.append(lower)
    return [
        token for token in tokens
        if len(token) >= 2 and token not in _STOP
    ]


def _fts_quote(term: str) -> str:
    cleaned = _NON_WORD.sub("", term)
    if not cleaned:
        return ""
    return '"' + cleaned.replace('"', '""') + '"'


def build_fts_query(terms: list[str]) -> str:
    unique = []
    for term in terms:
        quoted = _fts_quote(term)
        if quoted and quoted not in unique:
            unique.append(quoted)
    if not unique:
        return ""
    return " OR ".join(unique[:40])


@dataclass(frozen=True)
class LexicalHit:
    symbol_id: str
    score: float
    normalized: float
    matched_terms: tuple[str, ...]


def search_symbols(
    store: IndexStore,
    terms: list[str],
    *,
    limit: int = 50,
    path_prefix: str | None = None,
    kinds: set[str] | None = None,
) -> list[LexicalHit]:
    query = build_fts_query(terms)
    if not query:
        return []
    rows = store.search_fts(
        query, limit=limit, path_prefix=path_prefix, kinds=kinds
    )
    if not rows:
        return []
    best = max(row["score"] for row in rows) or 1.0
    matched = tuple(dict.fromkeys(terms))[:20]
    return [
        LexicalHit(
            symbol_id=row["symbol_id"],
            score=float(row["score"]),
            normalized=max(0.0, float(row["score"]) / best),
            matched_terms=matched,
        )
        for row in rows
    ]


def exact_symbol_hits(
    store: IndexStore, names: list[str], limit: int = 10
):
    hits = []
    for name in dict.fromkeys(names):
        if not name:
            continue
        for symbol in store.find_symbols(
            qualified_name=name, limit=limit
        ):
            hits.append(symbol)
        if len(hits) >= limit:
            break
    return hits[:limit]
