"""In-memory inverted index for provider-neutral learned sparse vectors."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Set
from typing import TYPE_CHECKING

import numpy as np

from .inverted_index import InvertedIndex, best_documents

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

logger = logging.getLogger(__name__)


class SparseIndex:
    """In-memory inverted index built from SQLite-stored sparse vectors.

    Supports dot-product scoring against query sparse vectors and needs about
    eight bytes per stored token weight.

    Thread-safe: concurrent MCP calls may trigger searches while a rebuild
    is in progress.  ``build_from_*`` publishes a complete snapshot in one
    assignment, so searches never see a half-built index.
    """

    def __init__(self) -> None:
        """Start without a snapshot until the first build."""
        self._snapshot: tuple[InvertedIndex[int], list[str]] | None = None

    @property
    def is_built(self) -> bool:
        """Report whether an index snapshot is ready for searching."""
        return self._snapshot is not None

    @property
    def doc_count(self) -> int:
        """Return the number of documents in the active index snapshot."""
        return len(self._snapshot[1]) if self._snapshot is not None else 0

    def build_from_db(
        self,
        db: ArchiveDatabase,
        *,
        model_id: str | None = None,
        model_revision: str | None = None,
    ) -> None:
        """Stream stored sparse vectors from SQLite into a fresh in-memory index."""
        # Stream directly from SQLite to avoid materializing the sparse corpus
        # and the inverted index in memory at the same time.
        self.build_from_iterable(
            db.sparse.iter_sparse_vectors(
                model_id=model_id,
                model_revision=model_revision,
            )
        )

    def build_from_iterable(self, vectors: Iterable[tuple[str, dict[int, float]]]) -> None:
        """Build the sparse index from a streaming iterable without materializing the corpus."""
        chunk_ids: list[str] = []

        def weights() -> Iterator[dict[int, float]]:
            for chunk_id, vector in vectors:
                chunk_ids.append(chunk_id)
                yield {token_id: weight for token_id, weight in vector.items() if weight > 0}

        index: InvertedIndex[int] = InvertedIndex(weights())
        self._snapshot = (index, chunk_ids)
        logger.info("Sparse index built: %d documents, %d unique tokens", len(chunk_ids), index.term_count)

    def search(
        self,
        query_sparse: dict[int, float],
        top_k: int = 10,
        allowed_ids: Set[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Search using dot-product scoring against query sparse vector.

        Args:
            query_sparse: Query sparse vector {token_id: weight}.
            top_k: Number of results to return.
            allowed_ids: Chunk IDs that may be returned (default: all).

        Returns:
            List of (chunk_id, score) tuples, highest score first.
        """
        snapshot = self._snapshot
        if snapshot is None or not query_sparse or top_k <= 0:
            return []
        index, chunk_ids = snapshot
        scores = np.zeros(len(chunk_ids))
        for token_id, query_weight in query_sparse.items():
            if query_weight > 0 and (entry := index.postings(token_id)) is not None:
                _position, documents, document_weights = entry
                scores[documents] += query_weight * document_weights.astype(np.float64)
        return [(chunk_ids[i], score) for i, score in best_documents(scores, top_k, chunk_ids, allowed_ids)]
