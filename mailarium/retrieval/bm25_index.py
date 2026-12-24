"""BM25 keyword index for hybrid search."""

from __future__ import annotations

import logging
import math
import re
from array import array
from collections import Counter
from collections.abc import Iterable, Iterator, Set
from functools import lru_cache
from typing import Any

import numpy as np

from .inverted_index import InvertedIndex, best_documents
from .query_planning import _ASCII_FALLBACK_MAP

logger = logging.getLogger(__name__)

# Okapi parameters: term-frequency saturation, length normalization, and the floor for negative idf values.
_K1 = 1.5
_B = 0.75
_EPSILON = 0.25

_GERMAN_COMPOUND_MAP: dict[str, tuple[str, ...]] = {
    "stufenvorweggewährung": ("stufen", "vorweg", "gewaehrung"),
    "stufenvorweggewaehrung": ("stufen", "vorweg", "gewaehrung"),
    "schwerbehindertenvertretung": ("schwerbehinderten", "vertretung", "sbv"),
    "wiedereingliederung": ("wieder", "eingliederung"),
    "leidensgerechter": ("leidens", "gerechter"),
}


def _tokenize(text: str) -> list[str]:
    """Unicode-aware whitespace + punctuation tokenizer with lowercasing."""
    if not text:
        return []
    return re.findall(r"\w+", text.lower(), flags=re.UNICODE)


@lru_cache(maxsize=65_536)
def _morph_variants(token: str) -> tuple[str, ...]:
    """Return conservative, distinct lemma/decompound variants for German retrieval."""
    lowered = str(token or "").strip().lower()
    if not lowered:
        return ()
    variants: list[str] = []
    ascii_variant = lowered.translate(_ASCII_FALLBACK_MAP)
    if ascii_variant != lowered:
        variants.append(ascii_variant)

    compound_parts = _GERMAN_COMPOUND_MAP.get(lowered) or _GERMAN_COMPOUND_MAP.get(ascii_variant)
    if compound_parts:
        variants.extend(compound_parts)

    for suffix in ("ungen", "ung", "ern", "ern", "en", "er", "es", "e", "n"):
        if len(lowered) > len(suffix) + 4 and lowered.endswith(suffix):
            variants.append(lowered[: -len(suffix)])
            break
    return tuple(dict.fromkeys(item for item in variants if item and item != lowered))


def _tokenize_with_morphology(text: str) -> list[str]:
    """Tokenize and append the distinct morphology variants of every occurrence, so repeated terms keep their weight."""
    merged: list[str] = []
    for token in _tokenize(text):
        merged.append(token)
        merged.extend(_morph_variants(token))
    return merged


class _BM25Corpus:
    """One immutable corpus snapshot scored with the Okapi formula and idf floor of the ``rank_bm25`` package."""

    def __init__(self, documents: Iterable[tuple[str, str]]) -> None:
        """Tokenize ``(chunk_id, text)`` pairs into compact postings and term statistics."""
        self.chunk_ids: list[str] = []
        lengths = array("i")

        def term_counts() -> Iterator[Counter[str]]:
            for chunk_id, text in documents:
                tokens = _tokenize_with_morphology(text)
                self.chunk_ids.append(chunk_id)
                lengths.append(len(tokens))
                yield Counter(tokens)

        self.index: InvertedIndex[str] = InvertedIndex(term_counts(), integral=True)
        self.token_count = sum(lengths)
        average_length = self.token_count / len(lengths) if self.token_count else 1.0
        self._length_norm = _K1 * (1 - _B + _B * np.asarray(lengths) / average_length)
        self._idf = _inverse_document_frequencies(self.index.document_frequencies(), len(lengths))

    def scores(self, terms: list[str]) -> np.ndarray:
        """Return every document's BM25 score for the query terms."""
        scores = np.zeros(len(self.chunk_ids))
        for term in terms:
            if (entry := self.index.postings(term)) is not None:
                position, documents, counts = entry
                scores[documents] += self._idf[position] * (counts * (_K1 + 1) / (counts + self._length_norm[documents]))
        return scores

    def overlaps(self, terms: set[str]) -> np.ndarray:
        """Return how many of the query terms each document contains."""
        overlaps = np.zeros(len(self.chunk_ids), dtype=np.int64)
        for term in terms:
            if (entry := self.index.postings(term)) is not None:
                overlaps[entry[1]] += 1
        return overlaps


def _inverse_document_frequencies(frequencies: list[int], document_count: int) -> list[float]:
    """Return each term's idf, replacing negative values by a share of the average."""
    by_frequency = {count: math.log(document_count - count + 0.5) - math.log(count + 0.5) for count in sorted(set(frequencies))}
    idf = [by_frequency[count] for count in frequencies]
    if not idf:
        return idf
    # A plain running total keeps the floor identical to rank_bm25; sum() would round differently.
    total = 0.0
    for value in idf:
        total += value
    floor = _EPSILON * (total / len(idf))
    return [floor if value < 0 else value for value in idf]


class BM25Index:
    """In-memory BM25 keyword index built from a USearch vector index collection.

    Provides complementary keyword-based retrieval for hybrid search.
    The index is built lazily on first query and cached in memory.
    Rebuilds prepare a new corpus snapshot and publish it in one assignment,
    so concurrent searches never see an index from one corpus with ids
    from another.
    """

    def __init__(self) -> None:
        self._corpus: _BM25Corpus | None = None

    @property
    def is_built(self) -> bool:
        """Return whether BM25 statistics have been built for the indexed corpus."""
        return self._corpus is not None

    def build_from_documents(self, chunk_ids: list[str], documents: list[str]) -> None:
        """Build the BM25 index from pre-fetched documents.

        Args:
            chunk_ids: Parallel list of chunk IDs.
            documents: Parallel list of document texts.
        """
        self._build(zip(chunk_ids, documents, strict=True))

    def build_from_collection(self, collection: Any) -> None:
        """Build the BM25 index from a USearch vector index collection, holding one page of texts at a time."""
        self._build(_collection_documents(collection))

    def _build(self, documents: Iterable[tuple[str, str]]) -> None:
        corpus = _BM25Corpus(documents)
        self._corpus = corpus
        logger.info("BM25 index built with %d documents", len(corpus.chunk_ids))

    def search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        """Search the BM25 index.

        Args:
            query: Text query to search for.
            top_k: Number of results to return.

        Returns:
            List of (chunk_id, bm25_score) tuples, highest score first.
        """
        rows, _diagnostics = self.search_with_diagnostics(query, top_k=top_k)
        return rows

    def search_with_diagnostics(
        self, query: str, top_k: int = 10, *, allowed_ids: Set[str] | None = None
    ) -> tuple[list[tuple[str, float]], dict[str, Any]]:
        """Search BM25, optionally among ``allowed_ids`` only, and report raw-vs-morphology diagnostics for the hits."""
        corpus = self._corpus
        if corpus is None or not corpus.chunk_ids:
            return [], {"status": "empty_index"}
        if top_k <= 0:
            return [], {"status": "invalid_top_k"}

        raw_tokens = _tokenize(query)
        morph_tokens = list(dict.fromkeys(_tokenize_with_morphology(query)))
        if not morph_tokens:
            return [], {"status": "empty_query"}
        scores = corpus.scores(morph_tokens)
        if not (scores > 0).any():
            scores = corpus.overlaps(set(morph_tokens)) * 1e-6
        ranked = best_documents(scores, top_k, corpus.chunk_ids, allowed_ids)
        # Raw tokens are a subset of each document's morph tokens, so raw matches are read from the same postings.
        raw_overlaps = corpus.overlaps(set(raw_tokens))
        raw_hit_count = sum(1 for i, _score in ranked if raw_overlaps[i])
        diagnostics = {
            "status": "ok",
            "raw_query_tokens": raw_tokens,
            "morph_query_tokens": morph_tokens,
            "raw_hit_count": raw_hit_count,
            "morph_hit_count": len(ranked),
            "morph_only_hit_count": len(ranked) - raw_hit_count,
            "token_path_stats": {"morph_token_count": corpus.token_count, "doc_count": len(corpus.chunk_ids)},
        }
        return [(corpus.chunk_ids[i], score) for i, score in ranked], diagnostics


def _collection_documents(collection: Any, page_size: int = 5000) -> Iterator[tuple[str, str]]:
    """Yield every chunk ID and text of the collection page by page."""
    after = 0
    while rows := collection.rows_after(after, page_size, column="document"):
        yield from ((str(row["chunk_id"]), str(row["document"] or "")) for row in rows)
        after = int(rows[-1]["vector_id"])


def reciprocal_rank_fusion(
    semantic_ids: list[str],
    bm25_ids: list[str],
    k: int = 60,
    *,
    semantic_weight: float = 1.0,
    keyword_weight: float = 1.0,
) -> list[str]:
    """Merge two ranked lists using weighted Reciprocal Rank Fusion (RRF).

    RRF score = sum(weight / (k + rank)) across ranked lists.
    Higher k values smooth out the contribution of lower-ranked items.

    Args:
        semantic_ids: Chunk IDs from semantic search (best first).
        bm25_ids: Chunk IDs from BM25 search (best first).
        k: RRF constant (default: 60, standard value).
        semantic_weight: Relative contribution of dense semantic ranking.
        keyword_weight: Relative contribution of sparse/BM25 ranking.

    Returns:
        Merged list of chunk IDs sorted by fused score (best first).
    """
    if k < 1:
        k = 60
    if not math.isfinite(semantic_weight) or semantic_weight < 0:
        raise ValueError("semantic_weight must be a finite non-negative number")
    if not math.isfinite(keyword_weight) or keyword_weight < 0:
        raise ValueError("keyword_weight must be a finite non-negative number")
    if semantic_weight == 0 and keyword_weight == 0:
        raise ValueError("at least one fusion weight must be positive")

    scores: dict[str, float] = {}

    for rank, chunk_id in enumerate(semantic_ids):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + semantic_weight / (k + rank + 1)

    for rank, chunk_id in enumerate(bm25_ids):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + keyword_weight / (k + rank + 1)

    fused = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    return [chunk_id for chunk_id, _ in fused]
