"""Cross-encoder reranking for improved search precision."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from .offline_loading import offline_model_load

if TYPE_CHECKING:
    from .models import SearchResult


_DEFAULT_MODEL = "BAAI/bge-reranker-v2-m3"


class CrossEncoderReranker:
    """Re-score search results using a cross-encoder model.

    The cross-encoder jointly encodes query + document pairs, producing
    much more accurate relevance scores than bi-encoder dot products.
    """

    def __init__(self, model_name: str | None = None, *, local_files_only: bool = False):
        """Record the configured model name and defer loading its reranking backend."""
        self.model_name = model_name or _DEFAULT_MODEL
        self.local_files_only = local_files_only
        self._model: Any | None = None
        self._load_lock = threading.Lock()

    @property
    def model(self) -> Any:
        """Lazy-load cross-encoder model, once for all threads."""
        with self._load_lock:
            if self._model is None:
                from sentence_transformers import CrossEncoder

                with offline_model_load(self.local_files_only):
                    self._model = CrossEncoder(self.model_name, local_files_only=self.local_files_only)
            return self._model

    def rerank(
        self,
        query: str,
        results: list[SearchResult],
        top_k: int | None = None,
    ) -> list[SearchResult]:
        """Re-rank results by cross-encoder relevance score.

        Args:
            query: The original search query.
            results: Candidate results from the initial retrieval.
            top_k: Number of top results to return (default: all).

        Returns:
            Re-ranked list of SearchResult objects, sorted by descending
            cross-encoder score. The ``distance`` field is updated to
            ``1 - sigmoid(ce_score)`` so that existing score logic works.
        """
        if not results:
            return []

        import torch

        pairs = [(query, r.text) for r in results]
        # The library applies the model's own activation by default, which is usually a sigmoid already.
        scores = self.model.predict(pairs, activation_fn=torch.nn.Identity())

        # Convert raw logits to 0-1 via sigmoid, then invert to distance
        import math

        scored = []
        for result, raw_score in zip(results, scores, strict=True):
            clamped = max(-500.0, min(500.0, float(raw_score)))
            sigmoid_score = 1.0 / (1.0 + math.exp(-clamped))
            distance = 1.0 - sigmoid_score
            scored.append((result, distance))

        scored.sort(key=lambda x: x[1])  # Lower distance = more relevant

        limit = top_k if top_k is not None else len(scored)
        reranked = []
        for result, distance in scored[:limit]:
            from .models import SearchResult as SearchResultModel

            reranked.append(
                SearchResultModel(
                    chunk_id=result.chunk_id,
                    text=result.text,
                    # Every reranked row now carries the same cross-encoder scale, so pre-rerank calibration no longer applies.
                    metadata={**result.metadata, "score_calibration": "calibrated", "reranked": True},
                    distance=distance,
                )
            )

        return reranked
