"""Embedding and SQLite-authoritative vector storage."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

from mailarium.model.chunks import EmailChunk

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase
from mailarium.archive.vectors import (
    get_stored_chunk_ids,
    get_vector_collection,
    get_vector_ids_for_uids,
    iter_vector_ids,
    to_builtin_list,
)
from mailarium.platform.settings import resolve_runtime_settings

from .multi_vector_embedder import MultiVectorEmbedder, MultiVectorResult

logger = logging.getLogger(__name__)


def _new_chunks(chunks: list[EmailChunk], existing: set[str], skip_existing_check: bool) -> list[EmailChunk]:
    """Keep first-seen chunks that are not already stored."""
    seen: set[str] = set()
    selected: list[EmailChunk] = []
    for chunk in chunks:
        if chunk.chunk_id in seen:
            continue
        seen.add(chunk.chunk_id)
        if skip_existing_check or chunk.chunk_id not in existing:
            selected.append(chunk)
    return selected


def _chunk_storage_rows(
    chunks: list[EmailChunk],
    encoded_embeddings: list[list[float]],
) -> list[tuple[EmailChunk, list[float]]]:
    """Pair each chunk with its existing or newly encoded vector."""
    needs_encoding = [chunk for chunk in chunks if chunk.embedding is None]
    pre_embedded = [chunk for chunk in chunks if chunk.embedding is not None]
    all_chunks = needs_encoding + pre_embedded
    embeddings = encoded_embeddings + [chunk.embedding for chunk in pre_embedded]
    return [(chunk, embedding) for chunk, embedding in zip(all_chunks, embeddings, strict=True) if embedding is not None]


def _embedding_space(chunk: EmailChunk) -> str:
    """Route image chunks into their own incompatible vector space."""
    metadata = chunk.metadata if isinstance(chunk.metadata, dict) else {}
    kind = str(metadata.get("chunk_type") or metadata.get("kind") or "").lower()
    state = str(metadata.get("extraction_state") or "").lower()
    return "image" if kind == "image" or state == "image_embedding_only" else "text"


def _collection_values(
    rows: list[tuple[EmailChunk, list[float]]],
    embedding_space: str,
) -> tuple[list[str], list[list[float]], list[str], list[dict]]:
    """Normalize collection query results to a plain list regardless of backend type."""
    selected = [(chunk, embedding) for chunk, embedding in rows if _embedding_space(chunk) == embedding_space]
    return (
        [chunk.chunk_id for chunk, _embedding in selected],
        [embedding for _chunk, embedding in selected],
        [chunk.text for chunk, _embedding in selected],
        [chunk.metadata for chunk, _embedding in selected],
    )


def _store_chunk_batches(
    collection: object,
    values: tuple[list[str], list[list[float]], list[str], list[dict]],
    batch_size: int,
    use_upsert: bool,
    existing: set[str],
) -> int:
    """Persist prepared vectors in bounded batches and update the ID cache."""
    all_ids, all_embeddings, all_texts, all_metadatas = values
    write = getattr(collection, "upsert" if use_upsert else "add")
    for batch_start in range(0, len(all_ids), batch_size):
        batch_end = batch_start + batch_size
        write(
            ids=all_ids[batch_start:batch_end],
            embeddings=all_embeddings[batch_start:batch_end],
            documents=all_texts[batch_start:batch_end],
            metadatas=all_metadatas[batch_start:batch_end],
        )
        existing.update(all_ids[batch_start:batch_end])
    return len(all_ids)


def _log_add_progress(added: int, elapsed: float, encode_time: float, write_time: float) -> None:
    """Log one add operation with its stable timing fields."""
    rate = added / elapsed if elapsed > 0 else 0
    logger.info(
        "Stored %s chunks (%.1fs total: encode=%.1fs, vector_store=%.1fs, %.0f chunks/s)",
        added,
        elapsed,
        encode_time,
        write_time,
        rate,
    )


def _log_embedding_start(show_progress: bool, skip_existing_check: bool, new_count: int, total_count: int) -> None:
    """Log the selected deduplication strategy without affecting write behavior."""
    if show_progress and not skip_existing_check:
        logger.info("Embedding %s new chunks (%s already stored).", new_count, total_count - new_count)
    elif show_progress:
        logger.info("Embedding %s chunks with SQLite-ledger/upsert dedupe.", new_count)


def _encode_new_chunks(
    embedder: MultiVectorEmbedder, chunks: list[EmailChunk]
) -> tuple[list[EmailChunk], list[list[float]], MultiVectorResult | None, float]:
    """Encode only chunks lacking vectors and report the elapsed encode time."""
    needs_encoding = [chunk for chunk in chunks if chunk.embedding is None]
    started = time.monotonic()
    result = embedder.encode_all([chunk.text for chunk in needs_encoding]) if needs_encoding else None
    embeddings = to_builtin_list(result.dense) if result is not None else []
    return needs_encoding, embeddings, result, time.monotonic() - started


class EmailEmbedder:
    """Manages embedding and storage of email chunks."""

    def __init__(
        self,
        database: ArchiveDatabase,
        vector_index_path: str | None = None,
        model_name: str | None = None,
        sqlite_path: str | None = None,
        model_revision: str | None = None,
    ):
        """Configure vector storage over a caller-owned archive database."""
        self.settings = resolve_runtime_settings(
            vector_index_path=vector_index_path,
            embedding_model=model_name,
            sqlite_path=sqlite_path,
            embedding_model_revision=model_revision,
        )

        self.vector_index_path = self.settings.vector_index_path
        self.sqlite_path = self.settings.sqlite_path
        self.model_name = self.settings.embedding_model

        self._embedder: MultiVectorEmbedder | None = None
        self._existing_ids_cache: set[str] | None = None
        self._sparse_db: ArchiveDatabase | None = database
        self.sparse_store_failures = 0
        self.sparse_vectors_stored = 0
        self._pre_encoded_sparse: dict[str, dict[int, float]] = {}

        self.collection = get_vector_collection(
            database=database,
            vector_index_path=self.vector_index_path,
            embedding_space="text",
            model_id=self.model_name,
            model_revision=self.settings.embedding_model_revision,
        )
        self.image_collection = get_vector_collection(
            database=database,
            vector_index_path=self.vector_index_path,
            embedding_space="image",
            model_id=self.settings.image_embedding_model,
            model_revision=self.settings.image_embedding_model_revision,
        )

    @property
    def embedder(self) -> MultiVectorEmbedder:
        """Lazy-loaded multi-vector embedder."""
        if self._embedder is None:
            batch_size = self.settings.embedding_batch_size
            self._embedder = MultiVectorEmbedder(
                model_name=self.model_name,
                device=self.settings.device,
                sparse_enabled=self.settings.sparse_enabled,
                sparse_model=self.settings.sparse_model,
                sparse_model_revision=self.settings.sparse_model_revision,
                batch_size=batch_size,
                load_mode=self.settings.embedding_load_mode,
                model_revision=self.settings.embedding_model_revision,
            )
        return self._embedder

    def close(self) -> None:
        """Release derived resources without closing the caller-owned archive."""
        self._sparse_db = None
        self.collection.close()
        self.image_collection.close()

    def get_existing_ids(self, refresh: bool = False) -> set[str]:
        """Get all known chunk IDs, cached for current embedder lifecycle."""
        if self._existing_ids_cache is None or refresh:
            self._existing_ids_cache = set()
            if self.collection.count():
                self._existing_ids_cache.update(iter_vector_ids(self.collection))
            if self.image_collection.count():
                self._existing_ids_cache.update(iter_vector_ids(self.image_collection))
        return self._existing_ids_cache

    def _stored_among(self, chunk_ids: list[str]) -> set[str]:
        """Return the known IDs, asking the archive only about these chunks unless all IDs are loaded already."""
        if self._existing_ids_cache is not None:
            return self._existing_ids_cache
        if self._sparse_db is None:
            raise RuntimeError("EmailEmbedder is closed")
        return get_stored_chunk_ids(self._sparse_db, chunk_ids)

    def get_ids_for_uids(self, uids: Sequence[str]) -> set[str]:
        """Return stored chunk IDs only for the selected canonical email UIDs."""
        database = self._sparse_db
        if database is None:
            raise RuntimeError("EmailEmbedder is closed")
        return get_vector_ids_for_uids(database, uids)

    def forget_existing_ids(self, ids: Sequence[str]) -> None:
        """Discard deleted IDs from an initialized lifecycle deduplication cache."""
        if self._existing_ids_cache is not None:
            self._existing_ids_cache.difference_update(str(chunk_id) for chunk_id in ids)

    def warmup(self) -> None:
        """Force model load and run a test encode to ensure GPU readiness.

        Call this before starting a long ingestion run so that HuggingFace
        downloads and model loading happen upfront, not inside the first batch.
        """
        self.embedder.warmup()

    def checkpoint(self) -> None:
        """Flush committed vector changes into both derived USearch files."""
        self.collection.checkpoint()
        self.image_collection.checkpoint()

    @contextmanager
    def defer_checkpoints(self) -> Iterator[None]:
        """Give one bounded operation ownership of final derived-index publication."""
        with ExitStack() as stack:
            stack.enter_context(self.collection.defer_checkpoints())
            stack.enter_context(self.image_collection.defer_checkpoints())
            yield

    def _touch_collection_revision(self) -> None:
        """Checkpoint committed writes; active SQLite transactions defer safely."""
        self.checkpoint()

    def encode_chunks(self, chunks: list[EmailChunk]) -> None:
        """Encode chunks lacking vectors ahead of add_chunks so writers can encode outside transactions."""
        needs_encoding, embeddings, result, _elapsed = _encode_new_chunks(self.embedder, chunks)
        for chunk, embedding in zip(needs_encoding, embeddings, strict=True):
            chunk.embedding = embedding
        if not needs_encoding:
            return  # chunks already carry vectors from an earlier call; keep their sparse entries
        # Replaced per encoding call: sparse vectors of chunks never added (dedupe discards) do not accumulate.
        self._pre_encoded_sparse = {}
        if result is not None and result.sparse is not None:
            self._pre_encoded_sparse = dict(zip((chunk.chunk_id for chunk in needs_encoding), result.sparse, strict=True))

    def add_chunks(
        self,
        chunks: list[EmailChunk],
        show_progress: bool = True,
        batch_size: int = 500,
        *,
        skip_existing_check: bool = False,
    ) -> int:
        """Embed and store chunks and return the number of inserted rows.

        Encoding is performed in a single pass for maximum GPU throughput.
        Storage writes use ``batch_size`` for bounded SQLite operations.
        """
        with self.defer_checkpoints():
            return self._add_chunks(
                chunks,
                show_progress=show_progress,
                batch_size=batch_size,
                skip_existing_check=skip_existing_check,
            )

    def _add_chunks(
        self,
        chunks: list[EmailChunk],
        *,
        show_progress: bool,
        batch_size: int,
        skip_existing_check: bool,
    ) -> int:
        """Implement one add operation under its caller's checkpoint boundary."""
        if batch_size <= 0:
            raise ValueError("batch_size must be a positive integer.")

        if not chunks:
            return 0

        existing = set() if skip_existing_check else self._stored_among([chunk.chunk_id for chunk in chunks])
        new_chunks = _new_chunks(chunks, existing, skip_existing_check)

        if not new_chunks:
            if show_progress:
                logger.info("All %s chunks already in database, skipping.", len(chunks))
            return 0

        _log_embedding_start(show_progress, skip_existing_check, len(new_chunks), len(chunks))

        t_start = time.monotonic()

        # ── Encode ALL chunks in one pass (maximises GPU throughput) ────
        needs_encoding, encoded_embeddings, result, dt_encode = _encode_new_chunks(self.embedder, new_chunks)

        # ── Store canonical rows in SQLite, separated by vector space ──
        t_write_start = time.monotonic()
        rows = _chunk_storage_rows(new_chunks, encoded_embeddings)
        added = 0
        for embedding_space, collection in (("text", self.collection), ("image", self.image_collection)):
            values = _collection_values(rows, embedding_space)
            if values[0]:
                added += _store_chunk_batches(collection, values, batch_size, skip_existing_check, existing)
        dt_write = time.monotonic() - t_write_start

        sparse = result.sparse if result is not None else None
        sparse_rows = list(zip([c.chunk_id for c in needs_encoding], sparse, strict=True)) if sparse is not None else []
        pre_encoded = self._pre_encoded_sparse
        sparse_rows += [(c.chunk_id, pre_encoded.pop(c.chunk_id)) for c in new_chunks if c.chunk_id in pre_encoded]
        if sparse_rows:
            self.sparse_vectors_stored += self._store_sparse(
                [chunk_id for chunk_id, _vector in sparse_rows],
                [vector for _chunk_id, vector in sparse_rows],
            )
        self._touch_collection_revision()

        if show_progress:
            elapsed = time.monotonic() - t_start
            _log_add_progress(added, elapsed, dt_encode, dt_write)

        return added

    def _store_sparse(self, ids: list[str], sparse_vectors: list[dict[int, float]]) -> int:
        """Persist learned sparse vectors with encoder provenance."""
        try:
            db = self._sparse_db
            if db is None:
                raise RuntimeError("EmailEmbedder is closed")
            inserted = db.sparse.insert_sparse_batch(
                ids,
                sparse_vectors,
                model_id=self.settings.sparse_model,
                model_revision=self.settings.sparse_model_revision,
            )
            logger.debug("Stored %d sparse vectors in SQLite.", inserted)
            return int(inserted)
        except Exception:
            self.sparse_store_failures += 1
            logger.warning("Failed to store sparse vectors", exc_info=True)
            return 0

    def upsert_chunks(
        self,
        chunks: list[EmailChunk],
        batch_size: int = 100,
    ) -> int:
        """Re-embed and upsert chunks, preserving separate embedding spaces."""
        with self.defer_checkpoints():
            return self._upsert_chunks(chunks, batch_size=batch_size)

    def _upsert_chunks(self, chunks: list[EmailChunk], *, batch_size: int) -> int:
        """Implement one upsert operation under its caller's checkpoint boundary."""
        if not chunks:
            return 0

        needs_encoding, encoded_embeddings, result, _elapsed = _encode_new_chunks(self.embedder, chunks)
        rows = _chunk_storage_rows(chunks, encoded_embeddings)
        ids = [chunk.chunk_id for chunk in chunks]
        for embedding_space, collection in (("text", self.collection), ("image", self.image_collection)):
            values = _collection_values(rows, embedding_space)
            if not values[0]:
                continue
            _store_chunk_batches(collection, values, batch_size, True, set())

        if result is not None and result.sparse is not None:
            self.sparse_vectors_stored += self._store_sparse(
                [chunk.chunk_id for chunk in needs_encoding],
                result.sparse,
            )

        if self._existing_ids_cache is not None:
            self._existing_ids_cache.update(ids)
        self._touch_collection_revision()
        return len(chunks)

    def count(self) -> int:
        """Total number of chunks in the database."""
        return self.collection.count() + self.image_collection.count()
