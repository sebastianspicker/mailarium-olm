"""SQLite-authoritative vector storage with an optional USearch accelerator."""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np

from .database import ArchiveDatabase
from .usearch_loader import import_index

DEFAULT_PAGE_SIZE = 1000
_OVERFETCH_MULTIPLIER = 4
# Vectors held in memory at once while storage is scanned.
_SCAN_BLOCK_ROWS = 2000
_READ_PUBLICATION_RETRY_SECONDS = 60.0
# A journal touching more than this share of the rows is published by a full index build.
_INCREMENTAL_JOURNAL_SHARE = 0.2
_INDEX_EXPANSION = 128
_SAFE_METADATA_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# shortcut: a writer silent this long is treated as dead; raise it if one embedding batch can take longer.
_STALE_JOURNAL_MINUTES = 10
_INSERT_VECTOR_ROW_SQL = """INSERT INTO vector_chunks(
       chunk_id, email_uid, embedding_space, kind, document,
       metadata_json, content_sha256, model_id, model_revision, updated_at
   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
   ON CONFLICT(chunk_id, embedding_space) DO NOTHING
   RETURNING vector_id"""
_UPSERT_VECTOR_ROW_SQL = """INSERT INTO vector_chunks(
       chunk_id, email_uid, embedding_space, kind, document,
       metadata_json, content_sha256, model_id, model_revision, updated_at
   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
   ON CONFLICT(chunk_id, embedding_space) DO UPDATE SET
       email_uid=excluded.email_uid,
       kind=excluded.kind,
       document=excluded.document,
       metadata_json=excluded.metadata_json,
       content_sha256=excluded.content_sha256,
       model_id=excluded.model_id,
       model_revision=excluded.model_revision,
       updated_at=datetime('now')
   RETURNING vector_id"""

logger = logging.getLogger(__name__)


def _operation_context(operation: Callable[[], AbstractContextManager[None]]) -> AbstractContextManager[None]:
    """Open a verified database-operation context-manager factory."""
    return operation()


@dataclass(frozen=True)
class VectorRecord:
    """Canonical vector row persisted in SQLite."""

    vector_id: int
    chunk_id: str
    email_uid: str
    embedding_space: str
    kind: str
    document: str
    metadata: dict[str, Any]
    embedding: np.ndarray


@dataclass(frozen=True)
class VectorHit:
    """One hydrated vector-search result."""

    chunk_id: str
    document: str
    metadata: dict[str, Any]
    distance: float


@dataclass(frozen=True)
class _StorageSnapshot:
    """One cached view of canonical vector and derived-index state."""

    revision: tuple[int, int]
    item_count: int
    min_model_id: str
    max_model_id: str
    min_model_revision: str
    max_model_revision: str
    pending_sequence: int
    index_state: tuple[Any, ...] | None

    @property
    def has_pending_operations(self) -> bool:
        """Return whether committed journal work still awaits a checkpoint."""
        return self.pending_sequence > 0


def to_builtin_list(value: Any) -> list[list[float]]:
    """Convert array-like query results to nested Python lists."""
    if hasattr(value, "tolist"):
        return value.tolist()
    return value


class SQLiteVectorCollection:
    """Collection-like facade backed by SQLite and accelerated by USearch.

    SQLite owns IDs, documents, metadata, and float32 vectors.  The USearch
    file is derived state and can always be rebuilt from the database.
    """

    def __init__(
        self,
        *,
        database: ArchiveDatabase,
        vector_index_path: str,
        embedding_space: str = "text",
        model_id: str = "",
        model_revision: str = "",
    ) -> None:
        """Configure explicitly bound SQLite storage and its rebuildable accelerator.

        Raises:
            ValueError: If ``embedding_space`` is empty.
        """
        if not embedding_space:
            raise ValueError("embedding_space must not be empty")
        self.vector_index_path = Path(vector_index_path)
        self.embedding_space = embedding_space
        self.model_id = model_id
        self.model_revision = model_revision
        self._database: ArchiveDatabase | None = database
        self._index: Any | None = None
        self._index_dimensions: int | None = None
        self._cached_index_state: tuple[Any, ...] | None = None
        self._cached_storage_snapshot: _StorageSnapshot | None = None
        self._cached_file_validation: tuple[str, tuple[int, int, int, int, int]] | None = None
        self._accelerator_error: str = ""
        self._checkpoint_deferral_depth = 0
        self._checkpoint_pending = False
        self._generation_scanned = False
        self._read_publication_after = 0.0  # a search that found the archive busy does not try again before
        self._lock = threading.RLock()

    @property
    def metadata(self) -> dict[str, Any]:
        """Report durable index revision, status, item count, and checksum for the embedding space."""
        row = (
            self._connection()
            .execute(
                """SELECT applied_seq, item_count, file_sha256, status, updated_at
               FROM vector_index_state
              WHERE embedding_space = ?""",
                (self.embedding_space,),
            )
            .fetchone()
        )
        if row is None:
            pending = self._pending_sequence()
            return {
                "backend": "usearch",
                "embedding_space": self.embedding_space,
                "index_revision": str(pending),
                "status": "pending" if pending else "empty",
            }
        return {
            "backend": "usearch",
            "embedding_space": self.embedding_space,
            "index_revision": str(row["applied_seq"]),
            "item_count": int(row["item_count"]),
            "file_sha256": str(row["file_sha256"] or ""),
            "status": str(row["status"]),
            "updated_at": str(row["updated_at"] or ""),
        }

    def close(self) -> None:
        """Release derived resources without closing the caller-owned archive."""
        with self._lock:
            self._database = None
            self._index = None
            self._cached_index_state = None
            self._cached_storage_snapshot = None
            self._cached_file_validation = None

    def count(self) -> int:
        """Count vectors only after confirming the active embedding generation is consistent."""
        with self._database_operation():
            snapshot = self._storage_snapshot()
            self._assert_active_generation(snapshot)
            return snapshot.item_count

    def add(
        self,
        *,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Sequence[str],
        metadatas: Sequence[Mapping[str, Any]],
    ) -> None:
        """Insert new vectors and reject duplicate chunk IDs."""
        self._write_rows(
            ids=ids,
            embeddings=embeddings,
            documents=documents,
            metadatas=metadatas,
            replace=False,
        )

    def upsert(
        self,
        *,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Sequence[str],
        metadatas: Sequence[Mapping[str, Any]],
    ) -> None:
        """Insert or replace vectors while retaining stable integer keys."""
        self._write_rows(
            ids=ids,
            embeddings=embeddings,
            documents=documents,
            metadatas=metadatas,
            replace=True,
        )

    def delete(self, *, ids: Sequence[str]) -> None:
        """Delete explicit chunk IDs from canonical storage and journal the change."""
        filtered = [str(chunk_id) for chunk_id in ids if str(chunk_id)]
        if not filtered:
            return
        with self._database_operation(), self._lock:
            conn = self._connection()
            self._assert_writable_generation()
            external_transaction = conn.in_transaction
            encoded_ids = json.dumps(filtered)
            rows = conn.execute(
                """SELECT vector_id FROM vector_chunks
                   WHERE embedding_space = ?
                     AND chunk_id IN (SELECT value FROM json_each(?))""",
                (self.embedding_space, encoded_ids),
            ).fetchall()
            vector_ids = [int(row["vector_id"]) for row in rows]
            if not vector_ids:
                return
            conn.executemany(
                "INSERT INTO vector_index_ops(embedding_space, operation, vector_id) VALUES(?, 'delete', ?)",
                [(self.embedding_space, vector_id) for vector_id in vector_ids],
            )
            conn.execute(
                """DELETE FROM vector_chunks
                   WHERE embedding_space = ?
                     AND chunk_id IN (SELECT value FROM json_each(?))""",
                (self.embedding_space, encoded_ids),
            )
            if not external_transaction:
                conn.commit()
                self.checkpoint()

    def reset(self) -> int:
        """Clear this embedding space without deleting relational email data."""
        with self._database_operation(), self._lock:
            conn = self._connection()
            rows = conn.execute(
                "SELECT vector_id FROM vector_chunks WHERE embedding_space = ?",
                (self.embedding_space,),
            ).fetchall()
            vector_ids = [int(row["vector_id"]) for row in rows]
            conn.executemany(
                "INSERT INTO vector_index_ops(embedding_space, operation, vector_id) VALUES(?, 'delete', ?)",
                [(self.embedding_space, vector_id) for vector_id in vector_ids],
            )
            conn.execute(
                "DELETE FROM vector_chunks WHERE embedding_space = ?",
                (self.embedding_space,),
            )
            conn.commit()
            self.checkpoint()
            return len(vector_ids)

    def get(
        self,
        *,
        ids: Sequence[str] | None = None,
        include: Sequence[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        where: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hydrate canonical rows using the established collection response shape."""
        requested = set(include or ())
        # Filtering must precede pagination: applying SQL LIMIT first can
        # make a later matching row invisible to callers, so only fully SQL-filtered reads page in SQL.
        metadata_filter = _sql_metadata_filter(where)
        paged = metadata_filter.complete and limit is not None
        with self._database_operation():
            self._assert_active_generation()
            records = self._select_records(
                ids=ids,
                metadata_filter=metadata_filter,
                limit=limit if paged else None,
                offset=offset if paged else 0,
                with_embeddings="embeddings" in requested,
            )
        if not paged:
            records = [record for record in records if _metadata_matches(record.metadata, where)]
            start = max(int(offset), 0)
            stop = None if limit is None else start + max(int(limit), 0)
            records = records[start:stop]
        payload: dict[str, Any] = {"ids": [record.chunk_id for record in records]}
        if "documents" in requested:
            payload["documents"] = [record.document for record in records]
        if "metadatas" in requested:
            payload["metadatas"] = [record.metadata for record in records]
        if "embeddings" in requested:
            payload["embeddings"] = [record.embedding.tolist() for record in records]
        return payload

    def rows_after(
        self, vector_id: int, limit: int, *, column: Literal["", "metadata_json", "document"] = ""
    ) -> list[sqlite3.Row]:
        """Return the next vector and chunk IDs behind ``vector_id``, so rows deleted meanwhile shift no page.

        The first page checks the stored model of the whole space; a parallel ingest would repeat that for every page.
        """
        extra_column = f", {column}" if column else ""
        with self._database_operation():
            if vector_id <= 0:
                self._assert_active_generation()
            return (
                self._connection()
                .execute(
                    f"""SELECT vector_id, chunk_id{extra_column} FROM vector_chunks
                         WHERE embedding_space = ? AND vector_id > ? ORDER BY vector_id LIMIT ?""",  # nosec B608
                    (self.embedding_space, vector_id, limit),
                )
                .fetchall()
            )

    def query(
        self,
        *,
        query_embeddings: Sequence[Sequence[float]],
        n_results: int,
        include: Sequence[str] | None = None,
        where: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Search vectors, hydrate from SQLite, and exact-rerank candidates."""
        query = _validated_query_vector(query_embeddings, n_results)
        if query is None:
            return _empty_query_result(include)
        with self._database_operation(), self._lock:
            snapshot = self._storage_snapshot()
            self._assert_active_generation(snapshot)
            records = self._candidate_records(query, n_results, where, snapshot)
        hits = _exact_hits(query, records, n_results)
        return _query_result(hits, include)

    @contextmanager
    def defer_checkpoints(self) -> Iterator[None]:
        """Coalesce derived-index publication while preserving canonical commits."""
        with self._lock:
            self._checkpoint_deferral_depth += 1
        original_error: BaseException | None = None
        try:
            yield
        except BaseException as exc:
            original_error = exc
            raise
        finally:
            with self._lock:
                self._checkpoint_deferral_depth -= 1
                publish = self._checkpoint_deferral_depth == 0 and self._checkpoint_pending
                if publish:
                    self._checkpoint_pending = False
            if publish:
                try:
                    self._checkpoint_now()
                except Exception:
                    if original_error is None:
                        raise
                    logger.warning(
                        "Vector checkpoint failed while preserving an earlier operation error",
                        exc_info=True,
                    )

    def checkpoint(self) -> None:
        """Update and atomically persist the derived USearch accelerator.

        The journalled changes are applied to a copy of the published index; the
        index is built anew when that is not possible or too much has changed.
        A snapshot is tagged with the highest journal sequence it observed.  It
        is published only while that sequence is still current, so a concurrent
        writer can never have its newer operation deleted by this checkpoint.
        """
        with self._lock:
            if self._checkpoint_deferral_depth:
                self._checkpoint_pending = True
                return
        self._checkpoint_now()

    def _publish_for_reading(self) -> None:
        """Publish the index for a search, unless another process is busy: exact search answers without it."""
        with self._lock:
            if self._checkpoint_deferral_depth:
                self._checkpoint_pending = True
                return
        if time.monotonic() < self._read_publication_after:
            return
        try:
            self._checkpoint_now(wait=False)
        except (BlockingIOError, sqlite3.OperationalError) as exc:
            if isinstance(exc, sqlite3.OperationalError) and "locked" not in str(exc):
                raise
            self._read_publication_after = time.monotonic() + _READ_PUBLICATION_RETRY_SECONDS
            logger.warning("Another process is using the archive; searching %s vectors without an index", self.embedding_space)

    def _checkpoint_now(self, *, wait: bool = True) -> None:
        """Publish one checkpoint immediately, bypassing bounded-job deferral."""
        with self._database_operation(), self._lock, self._checkpoint_file_lock(wait=wait):
            conn = self._connection()
            if conn.in_transaction:
                return
            # Staging happens under the file lock, so any matching temp file is a leftover from a killed process.
            for stale in self.vector_index_path.glob(f".{glob.escape(self.embedding_space)}.usearch.*.tmp"):
                stale.unlink(missing_ok=True)
            for _attempt in range(2):
                item_count, applied_seq, dimensions, index = self._checkpoint_snapshot(conn)
                # Save and hash outside the write lock so writers only wait for the rename and state update.
                staged = self._stage_index_file(index) if index is not None else None
                try:
                    # This transaction excludes writers through the file publish and
                    # state update.  If the snapshot is stale, release it and retry.
                    conn.execute("BEGIN IMMEDIATE")
                    current_seq = self._pending_sequence()
                    if current_seq != applied_seq:
                        conn.rollback()
                        continue
                    status = self._publish_checkpoint(
                        conn,
                        item_count=item_count,
                        applied_seq=applied_seq,
                        dimensions=dimensions,
                        index=index,
                        staged=staged,
                    )
                finally:
                    if staged is not None:
                        staged[0].unlink(missing_ok=True)
                if status == "usearch_unavailable":
                    logger.warning(
                        "USearch is unavailable; using exact SQLite vector search for %s vectors",
                        self.embedding_space,
                    )
                return
            logger.info("Vector checkpoint for %s deferred because its snapshot became stale", self.embedding_space)

    def _checkpoint_snapshot(
        self,
        conn: sqlite3.Connection,
    ) -> tuple[int, int, int, Any | None]:
        """Read one durable vector snapshot and derive its optional accelerator within one read transaction."""
        conn.execute("BEGIN")
        try:
            snapshot = self._storage_snapshot()
            self._assert_active_generation(snapshot)
            applied_seq = self._pending_sequence()
            item_count, dimensions = self._uniform_dimensions()
            try:
                index = self._updated_index(snapshot, applied_seq, item_count) if item_count else None
                if index is None and item_count:
                    index = _build_usearch_index(self._vector_blocks(dimensions), dimensions)
            except ImportError as exc:
                index = None
                self._accelerator_error = str(exc)
        finally:
            conn.rollback()
        return item_count, applied_seq, dimensions, index

    def _uniform_dimensions(self) -> tuple[int, int]:
        """Return the row count and shared vector width, or reject mixed dimensions in this space."""
        row = (
            self._connection()
            .execute(
                """SELECT COUNT(*), COALESCE(MIN(dv.dimensions), 0), COALESCE(MAX(dv.dimensions), 0)
                     FROM vector_chunks AS vc
                     JOIN dense_vectors AS dv ON dv.vector_id = vc.vector_id
                    WHERE vc.embedding_space = ?""",
                (self.embedding_space,),
            )
            .fetchone()
        )
        if row[1] != row[2]:
            raise ValueError(f"Mixed vector dimensions in embedding space {self.embedding_space!r}")
        return int(row[0]), int(row[1])

    def _updated_index(self, snapshot: _StorageSnapshot, applied_seq: int, item_count: int) -> Any | None:
        """Apply the journal to a private copy of the published index, or return None when a full build is due."""
        state = snapshot.index_state
        if state is None or not self._index_state_matches_storage(self._index_file, snapshot):
            return None
        published_seq, dimensions, published_count = state[:3]
        # Repeated changes slowly lower recall, so build anew each time as many changes as rows have accumulated.
        if applied_seq // item_count > published_seq // max(published_count, 1):
            return None
        changed = self._journalled_ids()
        if changed.size > item_count * _INCREMENTAL_JOURNAL_SHARE:
            return None
        try:
            index = self._restored_index()
            if changed.size:
                index.remove(changed)
            for ids, vectors in self._vector_blocks(dimensions, pending_only=True):
                index.add(ids.astype(np.uint64), vectors, copy=True)
            if len(index) == item_count:
                return index
            logger.warning("Updated USearch index does not match storage; building it anew")
        except ImportError:
            raise
        except Exception:
            logger.warning("USearch index update failed; building it anew", exc_info=True)
        return None

    def _journalled_ids(self) -> np.ndarray:
        """Return the distinct vector IDs changed since the last published index."""
        rows = self._connection().execute(
            "SELECT DISTINCT vector_id FROM vector_index_ops WHERE embedding_space = ?",
            (self.embedding_space,),
        )
        return np.fromiter((row[0] for row in rows), dtype=np.uint64)

    def _publish_checkpoint(
        self,
        conn: sqlite3.Connection,
        *,
        item_count: int,
        applied_seq: int,
        dimensions: int,
        index: Any | None,
        staged: tuple[Path, str] | None,
    ) -> str:
        """Publish a current snapshot and consume its journal rows atomically."""
        try:
            file_sha256, status = self._publish_index_file(item_count, index, dimensions, staged)
            self._record_state(
                dimensions=dimensions,
                applied_seq=applied_seq,
                item_count=item_count,
                file_sha256=file_sha256,
                status=status,
            )
            conn.execute(
                "DELETE FROM vector_index_ops WHERE embedding_space = ? AND sequence <= ?",
                (self.embedding_space, applied_seq),
            )
            conn.commit()
            self._invalidate_storage_snapshot()
            if index is not None and self._index is index:
                self._cached_index_state = self._storage_snapshot(force=True).index_state
        except Exception:
            conn.rollback()
            raise
        return status

    def _publish_index_file(
        self,
        item_count: int,
        index: Any | None,
        dimensions: int,
        staged: tuple[Path, str] | None,
    ) -> tuple[str, str]:
        """Replace derived index state for one already-validated snapshot and its staged file."""
        if not item_count:
            self._remove_index_file()
            self._index = None
            self._index_dimensions = None
            self._cached_index_state = None
            return "", "healthy"
        if index is None or staged is None:
            return "", "usearch_unavailable"
        temporary, file_sha256 = staged
        self._replace_index_file(temporary)
        self._index = index
        self._index_dimensions = dimensions
        self._accelerator_error = ""
        return file_sha256, "healthy"

    def verify(self) -> dict[str, Any]:
        """Validate the derived file checksum against recorded state."""
        state = self.metadata
        expected = str(state.get("file_sha256") or "")
        path = self._index_file
        actual = _sha256_file(path) if path.exists() else ""
        healthy = state.get("status") in {"healthy", "usearch_unavailable"} and (
            state.get("status") == "usearch_unavailable" or expected == actual
        )
        return {
            **state,
            "path": str(path),
            "actual_sha256": actual,
            "healthy": bool(healthy),
            "accelerator_error": self._accelerator_error,
        }

    def _write_rows(
        self,
        *,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Sequence[str],
        metadatas: Sequence[Mapping[str, Any]],
        replace: bool,
    ) -> None:
        """Validate parallel inputs, persist vector rows transactionally, and checkpoint owned transactions."""
        _validate_parallel_rows(ids, embeddings, documents, metadatas)
        if not ids:
            return
        with self._database_operation(), self._lock:
            conn = self._connection()
            self._assert_writable_generation()
            external_transaction = conn.in_transaction
            try:
                for chunk_id, embedding_value, document, metadata_value in zip(
                    ids,
                    embeddings,
                    documents,
                    metadatas,
                    strict=True,
                ):
                    metadata = dict(metadata_value)
                    embedding = np.asarray(embedding_value, dtype=np.float32)
                    if embedding.ndim != 1 or embedding.size == 0 or not np.isfinite(embedding).all():
                        raise ValueError(f"Embedding for {chunk_id!r} must be a non-empty, finite 1-D vector")
                    self._write_record(
                        conn,
                        chunk_id=str(chunk_id),
                        document=str(document or ""),
                        metadata=metadata,
                        embedding=embedding,
                        replace=replace,
                    )
                self._invalidate_storage_snapshot()
                if not external_transaction:
                    conn.commit()
                    self.checkpoint()
            except Exception:
                self._invalidate_storage_snapshot()
                if not external_transaction:
                    conn.rollback()
                raise

    def _write_record(
        self,
        conn: sqlite3.Connection,
        *,
        chunk_id: str,
        document: str,
        metadata: dict[str, Any],
        embedding: np.ndarray,
        replace: bool,
    ) -> None:
        """Upsert chunk metadata and float32 vector bytes, then journal the accelerator update."""
        email_uid = str(metadata.get("uid") or metadata.get("email_uid") or _email_uid_from_chunk_id(chunk_id))
        kind = str(metadata.get("chunk_type") or metadata.get("kind") or self.embedding_space)
        metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        content_sha256 = hashlib.sha256(document.encode("utf-8")).hexdigest()
        statement = _UPSERT_VECTOR_ROW_SQL if replace else _INSERT_VECTOR_ROW_SQL
        row = conn.execute(
            statement,
            (
                chunk_id,
                email_uid,
                self.embedding_space,
                kind,
                document,
                metadata_json,
                content_sha256,
                self.model_id,
                self.model_revision,
            ),
        ).fetchone()
        if row is None:
            raise ValueError(f"Vector already exists for chunk {chunk_id!r}")
        vector_id = int(row["vector_id"])
        vector_blob = embedding.astype("<f4", copy=False).tobytes()
        vector_sha256 = hashlib.sha256(vector_blob).hexdigest()
        conn.execute(
            """INSERT INTO dense_vectors(vector_id, dimensions, vector_f32, vector_sha256)
               VALUES(?, ?, ?, ?)
               ON CONFLICT(vector_id) DO UPDATE SET
                   dimensions=excluded.dimensions,
                   vector_f32=excluded.vector_f32,
                   vector_sha256=excluded.vector_sha256""",
            (vector_id, int(embedding.size), vector_blob, vector_sha256),
        )
        conn.execute(
            "INSERT INTO vector_index_ops(embedding_space, operation, vector_id) VALUES(?, 'upsert', ?)",
            (self.embedding_space, vector_id),
        )

    def _candidate_records(
        self,
        query: np.ndarray,
        n_results: int,
        where: Mapping[str, Any] | None,
        snapshot: _StorageSnapshot,
    ) -> list[VectorRecord]:
        """Query USearch with overfetch and fall back to exact SQLite filtering when needed."""
        snapshot = self._ensure_index(snapshot)
        if self._index is None or self._index_dimensions != int(query.size):
            return self._exact_records(query, n_results, where)
        requested = min(max(n_results * _OVERFETCH_MULTIPLIER, n_results), snapshot.item_count)
        try:
            matches = self._index.search(query, requested)
            vector_ids = [int(key) for key in matches.keys]
        except Exception:
            logger.warning("USearch query failed; using exact SQLite scan", exc_info=True)
            return self._exact_records(query, n_results, where)
        if snapshot.has_pending_operations:
            # Rows written since the last published index, which ANN cannot find yet.
            pending = self._exact_top_ids(query, n_results, where, pending_only=True)
            vector_ids = list(dict.fromkeys([*vector_ids, *pending]))
        records = self._select_records(vector_ids=vector_ids)
        filtered = [record for record in records if _metadata_matches(record.metadata, where)]
        if len(filtered) >= min(n_results, snapshot.item_count):
            return filtered
        return self._exact_records(query, n_results, where)

    def _recent_journal_activity(self) -> bool:
        """Return whether the newest pending journal write is recent enough that its writer may still publish it."""
        row = (
            self._connection()
            .execute(
                "SELECT created_at > datetime('now', ?) FROM vector_index_ops "
                "WHERE embedding_space = ? ORDER BY sequence DESC LIMIT 1",
                (f"-{_STALE_JOURNAL_MINUTES} minutes", self.embedding_space),
            )
            .fetchone()
        )
        return bool(row and row[0])

    def _exact_records(self, query: np.ndarray, n_results: int, where: Mapping[str, Any] | None) -> list[VectorRecord]:
        """Return the nearest canonical records that satisfy one metadata predicate, without an index."""
        return self._select_records(vector_ids=self._exact_top_ids(query, n_results, where))

    def _exact_top_ids(
        self,
        query: np.ndarray,
        n_results: int,
        where: Mapping[str, Any] | None,
        *,
        pending_only: bool = False,
    ) -> list[int]:
        """Return the nearest vector IDs in rank order while holding one block of vectors at a time."""
        query_norm = float(np.linalg.norm(query))
        if query_norm <= 1e-12:
            return []
        best_ids = np.empty(0, dtype=np.int64)
        best_distances = np.empty(0, dtype=np.float64)
        for ids, vectors in self._vector_blocks(int(query.size), where=where, pending_only=pending_only):
            best_ids = np.concatenate((best_ids, ids))
            best_distances = np.concatenate((best_distances, _cosine_distances(query, query_norm, vectors)))
            order = np.lexsort((best_ids, best_distances))[:n_results]
            best_ids, best_distances = best_ids[order], best_distances[order]
        return [int(vector_id) for vector_id in best_ids]

    def _vector_blocks(
        self,
        dimensions: int,
        *,
        where: Mapping[str, Any] | None = None,
        pending_only: bool = False,
    ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """Yield bounded blocks of vector IDs and float32 vectors of one width, in vector-ID order."""
        metadata_filter = _sql_metadata_filter(where)
        clauses = ["vc.embedding_space = ?", "dv.dimensions = ?", *metadata_filter.clauses]
        params: list[Any] = [self.embedding_space, dimensions, *metadata_filter.params]
        if pending_only:
            clauses.append(
                "vc.vector_id IN (SELECT vector_id FROM vector_index_ops WHERE embedding_space = ? AND operation = 'upsert')"
            )
            params.append(self.embedding_space)
        metadata_column = "NULL" if metadata_filter.complete else "vc.metadata_json"
        cursor = self._connection().execute(
            f"""SELECT vc.vector_id, dv.vector_f32, {metadata_column}
                  FROM vector_chunks AS vc
                  JOIN dense_vectors AS dv ON dv.vector_id = vc.vector_id
                 WHERE {" AND ".join(clauses)}
              ORDER BY vc.vector_id""",  # nosec B608
            params,
        )
        while rows := cursor.fetchmany(_SCAN_BLOCK_ROWS):
            if not metadata_filter.complete:
                rows = [row for row in rows if _metadata_matches(_decoded_metadata(row[2]), where)]
            if rows:
                ids = np.fromiter((row[0] for row in rows), dtype=np.int64, count=len(rows))
                yield ids, np.frombuffer(b"".join(row[1] for row in rows), dtype="<f4").reshape(len(rows), dimensions)

    def _ensure_index(self, snapshot: _StorageSnapshot) -> _StorageSnapshot:
        """Restore or keep the published USearch accelerator; rebuild it only when no writer has pending work.

        While journal operations are pending, a writer owns publication, so reads never checkpoint.
        They search the last published index when it still matches storage, otherwise exact-scan.
        """
        if self._accelerator_error:
            return snapshot
        self._assert_active_generation(snapshot)
        if snapshot.has_pending_operations and not self._recent_journal_activity():
            # The writer that deferred these operations is gone (crash or kill); publish them once.
            self._publish_for_reading()
            snapshot = self._storage_snapshot(force=True)
        path = self._index_file
        state = snapshot.index_state
        if self._index is not None:
            # Deleted rows drop out in _select_records, rows written since the last publish join the
            # candidates from the journal (_exact_top_ids), and _exact_hits re-scores from SQLite.
            if self._cached_index_state == state and self._index_state_matches_storage(path, snapshot):
                return snapshot
            # Another process may have checkpointed after this collection loaded
            # its accelerator. The journal can already be empty, so state, not
            # pending operations, is the authority for invalidating this cache.
            self._index = None
            self._index_dimensions = None
            self._cached_index_state = None
        if not self._index_state_matches_storage(path, snapshot):
            if snapshot.has_pending_operations:
                return snapshot
            self._publish_for_reading()
            return self._storage_snapshot(force=True)
        return self._restore_index(snapshot)

    def _restored_index(self) -> Any:
        """Load a new in-memory copy of the published USearch file."""
        index = import_index().restore(str(self._index_file), view=False)
        if index is None:
            raise RuntimeError("USearch index restore returned no index")
        # The file does not store these, and the defaults find fewer true neighbours.
        index.expansion_add = _INDEX_EXPANSION
        index.expansion_search = _INDEX_EXPANSION
        return index

    def _restore_index(self, snapshot: _StorageSnapshot) -> _StorageSnapshot:
        """Load the published USearch file, rebuilding it after a failure only when no writer has pending work."""
        try:
            index = self._restored_index()
            self._index = index
            self._index_dimensions = int(index.ndim)
            self._cached_index_state = snapshot.index_state
        except ImportError as exc:
            self._accelerator_error = str(exc)
        except Exception:
            logger.warning("USearch index restore failed; using exact SQLite search until it is rebuilt", exc_info=True)
            self._index = None
            self._index_dimensions = None
            self._cached_index_state = None
            if not snapshot.has_pending_operations:
                self._publish_for_reading()
                snapshot = self._storage_snapshot(force=True)
        return snapshot

    def _select_records(
        self,
        *,
        ids: Sequence[str] | None = None,
        vector_ids: Sequence[int] | None = None,
        metadata_filter: _SQLMetadataFilter | None = None,
        limit: int | None = None,
        offset: int = 0,
        with_embeddings: bool = True,
    ) -> list[VectorRecord]:
        """Load vector records by chunk or vector ID while preserving accelerator rank order.

        Without ``with_embeddings`` the vector blobs are not read and records carry empty embeddings.
        """
        where_parts = ["vc.embedding_space = ?"]
        params: list[Any] = [self.embedding_space]
        # ID lists travel as one JSON parameter so large lists stay below SQLite's variable limit.
        if ids is not None:
            filtered_ids = [str(chunk_id) for chunk_id in ids if str(chunk_id)]
            if not filtered_ids:
                return []
            where_parts.append("vc.chunk_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(filtered_ids))
        if vector_ids is not None:
            filtered_vector_ids = [int(vector_id) for vector_id in vector_ids]
            if not filtered_vector_ids:
                return []
            where_parts.append("vc.vector_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(filtered_vector_ids))
        if metadata_filter is not None:
            where_parts.extend(metadata_filter.clauses)
            params.extend(metadata_filter.params)
        vector_columns = "dv.dimensions, dv.vector_f32" if with_embeddings else "0 AS dimensions, X'' AS vector_f32"
        sql = f"""SELECT vc.vector_id, vc.chunk_id, vc.email_uid, vc.embedding_space,
                         vc.kind, vc.document, vc.metadata_json,
                         {vector_columns}
                    FROM vector_chunks AS vc
                    JOIN dense_vectors AS dv ON dv.vector_id = vc.vector_id
                   WHERE {" AND ".join(where_parts)}
                ORDER BY vc.vector_id"""
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((max(int(limit), 0), max(int(offset), 0)))
        rows = self._connection().execute(sql, params).fetchall()
        records = [_record_from_row(row) for row in rows]
        if vector_ids is not None:
            rank = {int(vector_id): index for index, vector_id in enumerate(vector_ids)}
            records.sort(key=lambda record: rank.get(record.vector_id, len(rank)))
        return records

    def _connection(self) -> sqlite3.Connection:
        """Return the connection from the explicitly bound archive database."""
        if self._database is None:
            raise RuntimeError("SQLiteVectorCollection is closed")
        return self._database.conn

    @contextmanager
    def _database_operation(self) -> Iterator[None]:
        """Cooperate with the explicitly bound archive operation lock."""
        if self._database is None:
            raise RuntimeError("SQLiteVectorCollection is closed")
        with _operation_context(self._database.operation):
            yield

    @contextmanager
    def _checkpoint_file_lock(self, *, wait: bool) -> Iterator[None]:
        """Serialize checkpoint publication across processes for one index file; without *wait* a held lock raises."""
        import fcntl

        self.vector_index_path.mkdir(parents=True, exist_ok=True)
        lock_path = self.vector_index_path / f".{self.embedding_space}.usearch.lock"
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _assert_active_generation(self, snapshot: _StorageSnapshot | None = None) -> None:
        """Reject mixed or mismatched embeddings instead of searching them together."""
        snapshot = snapshot or self._storage_snapshot()
        expected = (self.model_id, self.model_revision)
        generation_matches = snapshot.item_count == 0 or (
            snapshot.min_model_id == snapshot.max_model_id == expected[0]
            and snapshot.min_model_revision == snapshot.max_model_revision == expected[1]
        )
        if not generation_matches:
            raise self._generation_mismatch()

    def _generation_mismatch(self) -> ValueError:
        """Describe stored vectors that this collection's model did not produce."""
        return ValueError(
            f"Embedding generation mismatch in space {self.embedding_space!r}; "
            "reset and re-embed this space before reading or writing it"
        )

    def _assert_writable_generation(self) -> None:
        """Check the stored model before a write without scanning the space for every batch.

        The first write scans everything.  Since each writer matches the rows it finds, the oldest and
        newest row then stand for the space; reads and index publication still scan it completely.
        """
        if not self._generation_scanned:
            self._assert_active_generation()
            self._generation_scanned = True
            return
        for direction in ("ASC", "DESC"):
            row = (
                self._connection()
                .execute(
                    f"""SELECT COALESCE(model_id, ''), COALESCE(model_revision, '') FROM vector_chunks
                         WHERE embedding_space = ? ORDER BY vector_id {direction} LIMIT 1""",  # nosec B608
                    (self.embedding_space,),
                )
                .fetchone()
            )
            if row is not None and tuple(row) != (self.model_id, self.model_revision):
                raise self._generation_mismatch()

    def _index_state_matches_storage(self, path: Path, snapshot: _StorageSnapshot) -> bool:
        """Verify index status, model generation, checksum, and item count against SQLite.

        While journal operations are pending the live row count is expected to differ from the
        published one, so only the published file's identity is checked.
        """
        state = snapshot.index_state
        if state is None:
            return False
        _applied_seq, _dimensions, item_count, file_sha256, status, model_id, model_revision = state
        if status != "healthy" or not path.exists():
            return False
        if (model_id, model_revision) != (self.model_id, self.model_revision):
            return False
        if item_count != snapshot.item_count and not snapshot.has_pending_operations:
            return False
        return self._index_file_matches_checksum(path, file_sha256)

    def _index_file_matches_checksum(self, path: Path, expected: str) -> bool:
        """Reuse a checksum only while the exact on-disk file identity is unchanged."""
        try:
            stat = path.stat()
        except FileNotFoundError:
            self._cached_file_validation = None
            return False
        signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        cached = (expected, signature)
        if self._cached_file_validation == cached:
            return True
        if _sha256_file(path) != expected:
            self._cached_file_validation = None
            return False
        self._cached_file_validation = cached
        return True

    def _storage_snapshot(self, *, force: bool = False) -> _StorageSnapshot:
        """Load vector count, generation, journal, and index state in one SQL statement."""
        conn = self._connection()
        revision = (int(conn.execute("PRAGMA data_version").fetchone()[0]), int(conn.total_changes))
        cached = self._cached_storage_snapshot
        if not force and not conn.in_transaction and cached is not None and cached.revision == revision:
            return cached
        row = conn.execute(
            """WITH vector_stats AS (
                   SELECT COUNT(*) AS item_count,
                          MIN(COALESCE(model_id, '')) AS min_model_id,
                          MAX(COALESCE(model_id, '')) AS max_model_id,
                          MIN(COALESCE(model_revision, '')) AS min_model_revision,
                          MAX(COALESCE(model_revision, '')) AS max_model_revision
                     FROM vector_chunks
                    WHERE embedding_space = ?
               ), pending AS (
                   SELECT COALESCE(MAX(sequence), 0) AS pending_sequence
                     FROM vector_index_ops
                    WHERE embedding_space = ?
               )
               SELECT vector_stats.*, pending.pending_sequence,
                      state.embedding_space AS state_exists,
                      state.applied_seq, state.dimensions, state.item_count AS state_item_count,
                      state.file_sha256, state.status, state.model_id, state.model_revision
                 FROM vector_stats CROSS JOIN pending
                 LEFT JOIN vector_index_state AS state ON state.embedding_space = ?""",
            (self.embedding_space, self.embedding_space, self.embedding_space),
        ).fetchone()
        assert row is not None
        state = None
        if row["state_exists"] is not None:
            state = (
                int(row["applied_seq"]),
                int(row["dimensions"]),
                int(row["state_item_count"]),
                str(row["file_sha256"] or ""),
                str(row["status"]),
                str(row["model_id"] or ""),
                str(row["model_revision"] or ""),
            )
        snapshot = _StorageSnapshot(
            revision=revision,
            item_count=int(row["item_count"]),
            min_model_id=str(row["min_model_id"] or ""),
            max_model_id=str(row["max_model_id"] or ""),
            min_model_revision=str(row["min_model_revision"] or ""),
            max_model_revision=str(row["max_model_revision"] or ""),
            pending_sequence=int(row["pending_sequence"]),
            index_state=state,
        )
        if not conn.in_transaction:
            self._cached_storage_snapshot = snapshot
        return snapshot

    def _invalidate_storage_snapshot(self) -> None:
        """Invalidate locally cached SQLite and file consistency evidence."""
        self._cached_storage_snapshot = None
        self._cached_file_validation = None

    @property
    def _index_file(self) -> Path:
        return self.vector_index_path / f"{self.embedding_space}.usearch"

    def _pending_sequence(self) -> int:
        """Return the newest unapplied journal sequence or last applied sequence."""
        row = (
            self._connection()
            .execute(
                "SELECT COALESCE(MAX(sequence), 0) AS sequence FROM vector_index_ops WHERE embedding_space = ?",
                (self.embedding_space,),
            )
            .fetchone()
        )
        if row and int(row["sequence"]):
            return int(row["sequence"])
        row = (
            self._connection()
            .execute(
                "SELECT COALESCE(MAX(applied_seq), 0) AS sequence FROM vector_index_state WHERE embedding_space = ?",
                (self.embedding_space,),
            )
            .fetchone()
        )
        return int(row["sequence"]) if row else 0

    def _stage_index_file(self, index: Any) -> tuple[Path, str]:
        """Save and fsync a temporary USearch file and return it with its checksum."""
        self.vector_index_path.mkdir(parents=True, exist_ok=True)
        target = self._index_file
        temporary = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            index.save(str(temporary))
            with temporary.open("rb") as handle:
                os.fsync(handle.fileno())
            return temporary, _sha256_file(temporary)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _replace_index_file(self, temporary: Path) -> None:
        """Atomically publish a staged USearch file so readers never see a half-written index."""
        target = self._index_file
        os.replace(temporary, target)
        directory_fd = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _remove_index_file(self) -> None:
        """Delete the derived accelerator file without failing when it is absent."""
        self._index_file.unlink(missing_ok=True)

    def _record_state(
        self,
        *,
        dimensions: int,
        applied_seq: int,
        item_count: int,
        file_sha256: str,
        status: str,
    ) -> None:
        """Upsert durable accelerator dimensions, revision, checksum, and health status."""
        self._connection().execute(
            """INSERT INTO vector_index_state(
                   embedding_space, backend, metric, dimensions, model_id,
                   model_revision, applied_seq, item_count, file_sha256, status, updated_at
               ) VALUES(?, 'usearch', 'cos', ?, ?, ?, ?, ?, ?, ?, datetime('now'))
               ON CONFLICT(embedding_space) DO UPDATE SET
                   backend='usearch',
                   metric='cos',
                   dimensions=excluded.dimensions,
                   model_id=excluded.model_id,
                   model_revision=excluded.model_revision,
                   applied_seq=excluded.applied_seq,
                   item_count=excluded.item_count,
                   file_sha256=excluded.file_sha256,
                   status=excluded.status,
                   updated_at=datetime('now')""",
            (
                self.embedding_space,
                dimensions,
                self.model_id,
                self.model_revision,
                applied_seq,
                item_count,
                file_sha256,
                status,
            ),
        )


def get_vector_collection(
    *,
    database: ArchiveDatabase,
    vector_index_path: str,
    embedding_space: str = "text",
    model_id: str = "",
    model_revision: str = "",
) -> SQLiteVectorCollection:
    """Create the canonical vector collection for one embedding space."""
    return SQLiteVectorCollection(
        database=database,
        vector_index_path=vector_index_path,
        embedding_space=embedding_space,
        model_id=model_id,
        model_revision=model_revision,
    )


def get_vector_ids_for_uids(database: ArchiveDatabase, uids: Sequence[str]) -> set[str]:
    """Return chunk IDs for selected email UIDs without scanning unrelated vectors."""
    selected = list(dict.fromkeys(str(uid) for uid in uids if str(uid)))
    if not selected:
        return set()
    with _operation_context(database.operation):
        rows = database.conn.execute(
            """SELECT chunk_id
                 FROM vector_chunks
                WHERE email_uid IN (SELECT value FROM json_each(?))
                ORDER BY vector_id""",
            (json.dumps(selected),),
        ).fetchall()
    return {str(row["chunk_id"]) for row in rows}


def get_stored_chunk_ids(database: ArchiveDatabase, chunk_ids: Sequence[str]) -> set[str]:
    """Return which of these chunks have a stored vector, without reading the rest of the archive."""
    with _operation_context(database.operation):
        rows = database.conn.execute(
            "SELECT chunk_id FROM vector_chunks WHERE chunk_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(chunk_ids)),),
        ).fetchall()
    return {str(row["chunk_id"]) for row in rows}


def iter_vector_ids(collection: SQLiteVectorCollection, page_size: int = DEFAULT_PAGE_SIZE) -> Iterator[str]:
    """Iterate all IDs in stable vector-ID order."""
    after = 0
    while rows := collection.rows_after(after, page_size):
        yield from (str(row["chunk_id"]) for row in rows)
        after = int(rows[-1]["vector_id"])


def iter_vector_metadatas(
    collection: SQLiteVectorCollection,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Iterator[dict[str, Any]]:
    """Iterate all metadata rows in stable vector-ID order."""
    after = 0
    while rows := collection.rows_after(after, page_size, column="metadata_json"):
        yield from (metadata for row in rows if (metadata := _decoded_metadata(row["metadata_json"])))
        after = int(rows[-1]["vector_id"])


def _validate_parallel_rows(
    ids: Sequence[str],
    embeddings: Sequence[Sequence[float]],
    documents: Sequence[str],
    metadatas: Sequence[Mapping[str, Any]],
) -> None:
    """Reject vector write batches whose IDs, vectors, documents, and metadata differ in length."""
    lengths = {len(ids), len(embeddings), len(documents), len(metadatas)}
    if len(lengths) != 1:
        raise ValueError("ids, embeddings, documents, and metadatas must have equal lengths")


def _record_from_row(row: sqlite3.Row) -> VectorRecord:
    """Decode one SQLite vector row into owned float32 data and safe metadata."""
    dimensions = int(row["dimensions"])
    embedding = np.frombuffer(row["vector_f32"], dtype="<f4", count=dimensions).copy()
    return VectorRecord(
        vector_id=int(row["vector_id"]),
        chunk_id=str(row["chunk_id"]),
        email_uid=str(row["email_uid"] or ""),
        embedding_space=str(row["embedding_space"]),
        kind=str(row["kind"] or ""),
        document=str(row["document"] or ""),
        metadata=_decoded_metadata(row["metadata_json"]),
        embedding=embedding,
    )


def _decoded_metadata(value: Any) -> dict[str, Any]:
    """Decode stored metadata JSON, reading malformed or non-object values as empty."""
    try:
        metadata = json.loads(str(value or "{}"))
    except json.JSONDecodeError:
        return {}
    return metadata if isinstance(metadata, dict) else {}


def _build_usearch_index(blocks: Iterable[tuple[np.ndarray, np.ndarray]], dimensions: int) -> Any:
    """Build a cosine USearch index keyed by stable database vector IDs from blocks of IDs and vectors."""
    Index = import_index()
    index = Index(
        ndim=dimensions,
        metric="cos",
        dtype="f32",
        connectivity=16,
        expansion_add=_INDEX_EXPANSION,
        expansion_search=_INDEX_EXPANSION,
    )
    for ids, vectors in blocks:
        index.add(ids.astype(np.uint64), vectors, copy=True)
    return index


def _cosine_distances(query: np.ndarray, query_norm: float, vectors: np.ndarray) -> np.ndarray:
    """Return the distances _exact_hits computes, with the same float32 rounding, for a block of vectors."""
    norms = np.sqrt(np.vecdot(vectors, vectors)).astype(np.float64)
    usable = norms > 1e-12
    divisors = np.where(usable, query_norm * norms, 1.0).astype(np.float32)
    similarities = np.where(usable, np.vecdot(vectors, query) / divisors, 0.0).astype(np.float64)
    return np.clip(1.0 - similarities, 0.0, 2.0)


def _exact_hits(query: np.ndarray, records: Sequence[VectorRecord], n_results: int) -> list[VectorHit]:
    """Rank records by bounded cosine distance when the accelerator is unavailable."""
    query_norm = float(np.linalg.norm(query))
    if query_norm <= 1e-12:
        return []
    scored: list[tuple[float, int, VectorRecord]] = []
    for record in records:
        if record.embedding.size != query.size:
            continue
        vector_norm = float(np.linalg.norm(record.embedding))
        similarity = 0.0 if vector_norm <= 1e-12 else float(np.dot(query, record.embedding) / (query_norm * vector_norm))
        distance = max(0.0, min(2.0, 1.0 - similarity))
        scored.append((distance, record.vector_id, record))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [
        VectorHit(
            chunk_id=record.chunk_id,
            document=record.document,
            metadata=record.metadata,
            distance=distance,
        )
        for distance, _vector_id, record in scored[:n_results]
    ]


@dataclass(frozen=True)
class _SQLMetadataFilter:
    """SQL clauses for the pushable part of a metadata predicate; complete when nothing is left for Python."""

    clauses: list[str]
    params: list[Any]
    complete: bool


def _sql_metadata_filter(where: Mapping[str, Any] | None) -> _SQLMetadataFilter:
    """Translate scalar equality and uid membership to SQL with the same match semantics as _metadata_matches."""
    clauses: list[str] = []
    params: list[Any] = []
    complete = True
    for key, expected in (where or {}).items():
        if (uids := _uid_membership(key, expected)) is not None:
            clauses.append("vc.email_uid IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(uids))
            # The column also holds uids derived from the chunk id, which the metadata filter does not match.
            clauses.append(
                "CASE WHEN json_valid(vc.metadata_json) AND json_type(vc.metadata_json, '$.uid') = 'text' "
                "THEN json_extract(vc.metadata_json, '$.uid') END = vc.email_uid"
            )
            continue
        # None matches missing keys in Python, and huge ints do not bind, so those stay in Python.
        scalar = isinstance(expected, str | float) or (isinstance(expected, int) and abs(expected) < 2**63)
        if not scalar or not _SAFE_METADATA_KEY.fullmatch(key):
            complete = False
            continue
        if key == "uid" and isinstance(expected, str) and expected:  # empty metadata uid falls back to the id prefix
            # The email_uid column equals a string metadata uid, so the indexed column narrows the scan.
            clauses.append("vc.email_uid = ?")
            params.append(expected)
        # Rows whose JSON Python cannot decode read as {}, so they must not match here either.
        # shortcut: metadata holding NaN/Infinity fails json_valid and never matches; use json_valid(x, 2) if that occurs.
        # json_extract returns objects/arrays as JSON text, which Python never equates with a scalar.
        clauses.append(
            f"CASE WHEN json_valid(vc.metadata_json) AND json_type(vc.metadata_json, '$.{key}') NOT IN ('object', 'array') "
            f"THEN json_extract(vc.metadata_json, '$.{key}') END = ?"
        )
        params.append(expected)
    return _SQLMetadataFilter(clauses, params, complete)


def _uid_membership(key: str, expected: Any) -> list[str] | None:
    """Return the uids of a ``{"uid": {"$in": ...}}`` condition, or None for any other condition."""
    if key != "uid" or not isinstance(expected, Mapping) or set(expected) != {"$in"}:
        return None
    values = expected["$in"]
    if isinstance(values, str) or not isinstance(values, Sequence | Set):
        return None
    uids = list(values)
    return uids if all(isinstance(uid, str) and uid for uid in uids) else None


def _metadata_matches(metadata: Mapping[str, Any], where: Mapping[str, Any] | None) -> bool:
    """Evaluate equality, logical, and operator metadata filters against one record."""
    if not where:
        return True
    for key, expected in where.items():
        if key in {"$and", "$or"}:
            if not _logical_metadata_matches(metadata, key, expected):
                return False
            continue
        if not _field_metadata_matches(metadata.get(key), expected):
            return False
    return True


def _logical_metadata_matches(metadata: Mapping[str, Any], operator: str, expected: Any) -> bool:
    """Evaluate a logical metadata predicate with the original short-circuit rules."""
    if not isinstance(expected, Sequence):
        return False
    matches = (isinstance(condition, Mapping) and _metadata_matches(metadata, condition) for condition in expected)
    return all(matches) if operator == "$and" else any(matches)


def _field_metadata_matches(actual: Any, expected: Any) -> bool:
    """Evaluate one direct or operator-based metadata field predicate."""
    if isinstance(expected, Mapping):
        return _operator_matches(actual, expected)
    return actual == expected


def _operator_matches(actual: Any, conditions: Mapping[str, Any]) -> bool:
    """Require every operator condition in a metadata predicate to pass."""
    return all(_operator_condition_matches(actual, operator, expected) for operator, expected in conditions.items())


def _operator_condition_matches(actual: Any, operator: str, expected: Any) -> bool:
    """Evaluate supported equality, membership, comparison, and containment operators."""
    if operator == "$eq":
        return actual == expected
    if operator == "$ne":
        return actual != expected
    if operator in {"$in", "$nin"}:
        return _sequence_operator_matches(actual, operator, expected)
    if operator in {"$gt", "$gte", "$lt", "$lte"}:
        return _comparison_operator_matches(actual, operator, expected)
    if operator == "$contains":
        return str(expected) in str(actual or "")
    return False


def _sequence_operator_matches(actual: Any, operator: str, expected: Any) -> bool:
    """Evaluate $in or $nin only when the expected operand is a non-string sequence or a set."""
    if not isinstance(expected, Sequence | Set) or isinstance(expected, str):
        return False
    # Lists and objects are never members of a set, and cannot be looked up in one.
    contained = not (isinstance(expected, Set) and isinstance(actual, list | dict)) and actual in expected
    return contained if operator == "$in" else not contained


def _comparison_operator_matches(actual: Any, operator: str, expected: Any) -> bool:
    """Evaluate ordered comparisons and treat incompatible types as non-matches."""
    try:
        comparisons = {
            "$gt": actual > expected,
            "$gte": actual >= expected,
            "$lt": actual < expected,
            "$lte": actual <= expected,
        }
    except TypeError:
        return False
    return bool(comparisons[operator])


def _email_uid_from_chunk_id(chunk_id: str) -> str:
    """Recover the parent email UID from the stable chunk-ID prefix."""
    return chunk_id.split("__", 1)[0]


def _sha256_file(path: Path) -> str:
    """Hash a file incrementally without loading it into memory."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _validated_query_vector(
    query_embeddings: Sequence[Sequence[float]],
    n_results: int,
) -> np.ndarray | None:
    """Validate the single-query contract and return a usable float32 vector."""
    if len(query_embeddings) > 1:
        raise ValueError("SQLiteVectorCollection supports exactly one query embedding")
    if not query_embeddings or n_results <= 0:
        return None
    query = np.asarray(query_embeddings[0], dtype=np.float32)
    if query.ndim != 1 or query.size == 0:
        return None
    if not np.isfinite(query).all():
        raise ValueError("Query embedding must be finite")
    return query


def _query_result(hits: Sequence[VectorHit], include: Sequence[str] | None) -> dict[str, Any]:
    """Project exact hits into the collection's nested query response shape."""
    requested = set(include or ("documents", "metadatas", "distances"))
    result: dict[str, Any] = {"ids": [[hit.chunk_id for hit in hits]]}
    if "documents" in requested:
        result["documents"] = [[hit.document for hit in hits]]
    if "metadatas" in requested:
        result["metadatas"] = [[hit.metadata for hit in hits]]
    if "distances" in requested:
        result["distances"] = [[hit.distance for hit in hits]]
    return result


def _empty_query_result(include: Sequence[str] | None) -> dict[str, Any]:
    """Return correctly nested empty fields for the requested collection query includes."""
    requested = set(include or ("documents", "metadatas", "distances"))
    payload: dict[str, Any] = {"ids": [[]]}
    for field in ("documents", "metadatas", "distances"):
        if field in requested:
            payload[field] = [[]]
    return payload
