"""Compact term-to-document postings shared by the in-memory keyword indexes."""

from __future__ import annotations

from array import array
from collections.abc import Hashable, Iterable, Mapping
from typing import Any

import numpy as np


class InvertedIndex[TermT: Hashable]:
    """Hold each term's documents and values as slices of two NumPy arrays, in document order."""

    def __init__(self, documents: Iterable[Mapping[TermT, float]], *, integral: bool = False) -> None:
        """Consume the documents once; ``integral`` values are stored in the smallest fitting integer type."""
        self._term_ids: dict[TermT, int] = {}
        terms, values, sizes = array("i"), array("i" if integral else "f"), array("i")
        for document in documents:
            sizes.append(len(document))
            for term, value in document.items():
                terms.append(self._term_ids.setdefault(term, len(self._term_ids)))
                values.append(value)  # type: ignore[arg-type]
        term_column, value_column = np.asarray(terms), np.asarray(values)
        if integral and value_column.size:
            value_column = value_column.astype(np.min_scalar_type(int(value_column.max())))
        order = np.argsort(term_column, kind="stable")
        self.document_count = len(sizes)
        self._documents = np.repeat(np.arange(len(sizes), dtype=np.int32), np.asarray(sizes))[order]
        self._values = value_column[order]
        self._offsets = np.concatenate(([0], np.cumsum(np.bincount(term_column, minlength=len(self._term_ids)))))

    @property
    def term_count(self) -> int:
        """Return the number of distinct terms."""
        return len(self._term_ids)

    def document_frequencies(self) -> list[int]:
        """Return how many documents hold each term, in the order the terms first occurred."""
        return np.diff(self._offsets).tolist()

    def postings(self, term: TermT) -> tuple[int, np.ndarray, np.ndarray] | None:
        """Return the term's position, its documents, and its value in each of them, or None for an unknown term."""
        position = self._term_ids.get(term)
        if position is None:
            return None
        span = slice(self._offsets[position], self._offsets[position + 1])
        return position, self._documents[span], self._values[span]


def best_documents(scores: np.ndarray, top_k: int, chunk_ids: list[str], allowed_ids: Any = None) -> list[tuple[int, float]]:
    """Return up to ``top_k`` documents with a positive score, best first and in document order for equal scores."""
    matching = np.flatnonzero(scores > 0)
    ranked = matching[np.argsort(-scores[matching], kind="stable")]
    if allowed_ids is None:
        return [(int(i), float(scores[i])) for i in ranked[:top_k]]
    best: list[tuple[int, float]] = []
    for i in ranked:
        if len(best) >= top_k:
            break
        if chunk_ids[i] in allowed_ids:
            best.append((int(i), float(scores[i])))
    return best
