"""Run bounded embedding and persistence batches with rollback and checkpoint support."""

from __future__ import annotations

import logging
import os
import queue
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mailarium.ingestion.records import ParsedMessage
from mailarium.model.chunks import EmailChunk

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase
    from mailarium.retrieval.embedder import EmailEmbedder

logger = logging.getLogger(__name__)

_SENTINEL = object()
EXCHANGE_ENTITY_EXTRACTOR_KEY = "exchange_metadata"
EXCHANGE_ENTITY_EXTRACTION_VERSION = "1"
_ENRICHABLE_ATTACHMENT_STATUSES = frozenset({"", "not_requested", "pending"})
_WRITE_LOCK_WAIT_SECONDS = 60.0
_WRITE_LOCK_RETRY_SECONDS = 1.0


@dataclass
class _BatchState:
    """Mutable state shared by the bounded ingest batch stages."""

    ingest_rows: list[dict[str, object]]
    inserted_ingest_rows: list[dict[str, object]] = field(default_factory=list)
    new_chunks: list[EmailChunk] = field(default_factory=list)
    batch_chunk_ids: list[str] = field(default_factory=list)
    entity_enriched_emails: list[ParsedMessage] = field(default_factory=list)
    # Stored messages without complete vectors (text chunks rebuilt from SQLite), without a ledger row, or without images.
    restored_chunks: dict[str, list[EmailChunk]] = field(default_factory=dict)
    unrecorded_uids: set[str] = field(default_factory=set)
    image_uids: set[str] = field(default_factory=set)
    email_commit_pending: bool = False
    relational_transaction_open: bool = False


def _attachment_completion_status(email: ParsedMessage) -> str:
    """Derive attachment completion from requested extraction and chunk outcomes."""
    attachment_requested = bool(getattr(email, "_ingest_attachment_requested", False))
    if not attachment_requested:
        return "not_requested"
    attachments = getattr(email, "attachments", None) or []
    if not attachments or not bool(getattr(email, "has_attachments", False)):
        return "completed"
    normalized_states = {str(att.get("extraction_state") or "").strip().lower() for att in attachments if isinstance(att, dict)}
    return _attachment_extraction_outcome(
        normalized_states,
        has_weak_reference=any(
            str(att.get("evidence_strength") or "").strip().lower() == "weak_reference"
            for att in attachments
            if isinstance(att, dict)
        ),
    )


def _attachment_extraction_outcome(states: set[str], *, has_weak_reference: bool) -> str:
    """Map normalized attachment extraction states to the durable ingest status."""
    if "unsupported" in states:
        return "unsupported"
    degraded_states = {
        "binary_only",
        "image_embedding_only",
        "ocr_failed",
        "extraction_failed",
        "archive_inventory_extracted",
        "sidecar_text_extracted",
    }
    if states & degraded_states or has_weak_reference:
        return "degraded"
    return "pending"


def _image_completion_status(email: ParsedMessage) -> str:
    """Derive image completion from request state and generated image chunks."""
    from .attachments.text import is_image_attachment

    image_requested = bool(getattr(email, "_ingest_image_requested", False))
    if not image_requested:
        return "not_requested"
    attachments = getattr(email, "attachments", None) or []
    if not attachments or not bool(getattr(email, "has_attachments", False)):
        return "completed"
    image_chunk_count = int(getattr(email, "_ingest_image_chunk_count", 0) or 0)
    if image_chunk_count > 0:
        return "pending"
    # An image whose text was read by OCR carries that state, so the state alone does not reveal a missing image vector.
    has_image = any(
        str(att.get("extraction_state") or "").strip().lower() == "image_embedding_only"
        or is_image_attachment(str(att.get("name") or ""), str(att.get("mime_type") or "") or None)
        for att in attachments
        if isinstance(att, dict)
    )
    return "degraded" if has_image else "completed"


def _ingest_state_rows(emails: list[ParsedMessage]) -> list[dict[str, object]]:
    """Build completion-ledger rows from per-email chunk counters."""
    rows: list[dict[str, object]] = []
    for email in emails:
        email_uid = str(getattr(email, "uid", "") or "")
        if not email_uid:
            continue
        rows.append(
            {
                "email_uid": email_uid,
                "body_chunk_count": int(getattr(email, "_ingest_body_chunk_count", 0) or 0),
                "attachment_chunk_count": int(getattr(email, "_ingest_attachment_chunk_count", 0) or 0),
                "image_chunk_count": int(getattr(email, "_ingest_image_chunk_count", 0) or 0),
                "vector_chunk_count": (
                    int(getattr(email, "_ingest_body_chunk_count", 0) or 0)
                    + int(getattr(email, "_ingest_attachment_chunk_count", 0) or 0)
                    + int(getattr(email, "_ingest_image_chunk_count", 0) or 0)
                ),
                "attachment_status": _attachment_completion_status(email),
                "image_status": _image_completion_status(email),
            }
        )
    return rows


def _completed_ingest_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Convert processed emails into final ingest-state rows."""
    completed_rows: list[dict[str, object]] = []
    for row in rows:
        completed = dict(row)
        if str(completed.get("attachment_status") or "") == "pending":
            completed["attachment_status"] = "completed"
        if str(completed.get("image_status") or "") == "pending":
            completed["image_status"] = "completed"
        completed_rows.append(completed)
    return completed_rows


def _image_ingest_rows(state: _BatchState) -> list[dict[str, object]]:
    """Return the completed image state of stored messages that only gained image vectors."""
    recorded = {str(row["email_uid"]) for row in state.inserted_ingest_rows}
    rows = [row for row in state.ingest_rows if row["email_uid"] in state.image_uids and row["email_uid"] not in recorded]
    return _completed_ingest_rows(rows)


def _has_ledger_work(state: _BatchState) -> bool:
    """Return whether the batch changes the ingest state of any message."""
    return bool(state.inserted_ingest_rows or state.restored_chunks or state.image_uids)


def _is_attachment_chunk(chunk: Any) -> bool:
    """Return whether a chunk carries attachment or image content rather than body text."""
    chunk_id = _chunk_id(chunk)
    return "__att_" in chunk_id or "__img_" in chunk_id


def _chunk_batches(chunks: list[EmailChunk], *, max_chunks: int) -> list[list[EmailChunk]]:
    """Split one batch into bounded chunk sub-batches for embedding throughput."""
    bounded = max(int(max_chunks), 1)
    return [chunks[index : index + bounded] for index in range(0, len(chunks), bounded)]


def _chunk_uid(chunk: Any) -> str:
    """Return the parent email UID carried by a chunk."""
    if isinstance(chunk, dict):
        metadata = chunk.get("metadata")
        if isinstance(metadata, dict) and metadata.get("uid"):
            return str(metadata.get("uid") or "")
        direct_uid = str(chunk.get("uid") or "")
        if direct_uid:
            return direct_uid
        chunk_id = str(chunk.get("chunk_id") or "")
        if "__" in chunk_id:
            return chunk_id.split("__", 1)[0]
        return ""
    return str(getattr(chunk, "uid", "") or "")


def _chunk_id(chunk: Any) -> str:
    """Return the stable chunk identifier used by vector and sparse indexes."""
    if isinstance(chunk, dict):
        return str(chunk.get("chunk_id") or "")
    return str(getattr(chunk, "chunk_id", "") or "")


class _EmbedPipeline:
    """Background thread that embeds and writes batches while parsing continues."""

    def __init__(
        self,
        embedder: EmailEmbedder | None,
        email_db: ArchiveDatabase | None,
        entity_extractor_fn: Callable[[str, str], list[Any]] | None,
        batch_size: int,
        ingestion_run_id: int | None = None,
        entity_extractor_key: str = "",
        entity_extraction_version: str = "",
    ) -> None:
        """Prepare the bounded producer-consumer pipeline without starting its worker thread."""
        self._embedder = embedder
        self._email_db = email_db
        self._entity_extractor_fn = entity_extractor_fn
        self._entity_extractor_key = str(entity_extractor_key or "")
        self._entity_extraction_version = str(entity_extraction_version or "")
        self._batch_size = batch_size
        self._ingestion_run_id = ingestion_run_id
        self._queue: queue.Queue = queue.Queue(maxsize=4)
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

        self._cooldown = float(os.environ.get("INGEST_BATCH_COOLDOWN", "0"))
        self._wal_checkpoint_interval = int(os.environ.get("INGEST_WAL_CHECKPOINT_INTERVAL", "10"))
        self._clock: Callable[[], float] = time.monotonic
        self._sleep: Callable[[float], None] = time.sleep

        self.committed_parsed = 0
        self.chunks_added = 0
        self.sqlite_inserted = 0
        self.batches_written = 0
        self.embed_seconds = 0.0
        self.write_seconds = 0.0
        self.sqlite_seconds = 0.0
        self.entity_seconds = 0.0
        self.analytics_seconds = 0.0

    def start(self) -> None:
        """Start the background consumer before producers submit ingest batches."""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(self, chunks: list[EmailChunk], emails: list[ParsedMessage], parsed_through: int | None = None) -> None:
        """Enqueue a batch for the consumer. Blocks if queue is full."""
        if not chunks and not emails:
            return
        if self._error is not None:
            raise self._error
        self._queue.put((chunks, emails, parsed_through))

    def finish(self) -> None:
        """Signal end-of-input and wait for consumer to drain."""
        if self._error is None:
            self._queue.put(_SENTINEL)
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._error is not None:
            raise self._error

    def abort(self) -> BaseException | None:
        """Discard queued batches and stop after the current one, without raising consumer failures."""
        if self._thread is not None:
            if self._error is None:
                logger.warning("Stopping ingest: finishing the current batch.")
                self._discard_queued_batches()
                self._queue.put(_SENTINEL)
            self._thread.join()
            self._thread = None
        return self._error

    def _run(self) -> None:
        """Consumer loop - runs in background thread."""
        defer_checkpoints = getattr(self._embedder, "defer_checkpoints", None)
        checkpoint_context = defer_checkpoints() if callable(defer_checkpoints) else nullcontext()
        all_stored = False
        try:
            with checkpoint_context:
                while True:
                    item = self._queue.get()
                    if item is _SENTINEL:
                        break
                    chunks, emails, parsed_through = item
                    self._process_batch(chunks, emails)
                    if parsed_through is not None:
                        self.committed_parsed = parsed_through
                all_stored = True
        except BaseException as exc:
            if all_stored and isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc):
                # Every message and vector is stored; the index is derived, and the next search or job publishes it.
                logger.warning("The vector index could not be published because the archive is in use: %s", exc)
                return
            self._error = exc
            self._discard_queued_batches()

    def _discard_queued_batches(self) -> None:
        """Discard pending batches, so that nothing more is processed and producers cannot block."""
        while True:
            try:
                item = self._queue.get_nowait()
                if item is _SENTINEL:
                    break
            except queue.Empty:
                break

    def _cleanup_vector_batch(self, chunk_ids: list[str]) -> None:
        """Remove partially written vector and sparse data after a batch failure."""
        filtered_ids = [chunk_id for chunk_id in chunk_ids if chunk_id]
        if not filtered_ids:
            return

        self._cleanup_sparse_vectors(filtered_ids)
        if self._embedder is None:
            return
        self._cleanup_dense_vectors(filtered_ids)
        self._refresh_embedder_cache(filtered_ids)

    def _cleanup_sparse_vectors(self, chunk_ids: list[str]) -> None:
        """Delete sparse vectors for a failed batch and commit the sparse index."""
        if self._email_db is not None:
            try:
                self._email_db.sparse.delete_sparse_by_chunk_ids(chunk_ids)
            except Exception:
                logger.warning("Failed to remove sparse vectors for failed ingest batch", exc_info=True)

    def _cleanup_dense_vectors(self, chunk_ids: list[str]) -> None:
        """Delete dense vectors for a failed batch when the backend supports deletion."""
        try:
            for collection_name in ("collection", "image_collection"):
                collection = getattr(self._embedder, collection_name, None)
                delete = getattr(collection, "delete", None) if collection is not None else None
                if callable(delete):
                    delete(ids=chunk_ids)
        except Exception:
            logger.warning("Failed to remove dense vectors for failed ingest batch", exc_info=True)

    def _refresh_embedder_cache(self, chunk_ids: list[str]) -> None:
        """Refresh cached vector identifiers after cleanup to prevent stale deduplication."""
        try:
            get_existing_ids = getattr(self._embedder, "get_existing_ids", None)
            if callable(get_existing_ids):
                cached_ids = get_existing_ids(refresh=False)
                if isinstance(cached_ids, set):
                    cached_ids.difference_update(chunk_ids)
            touch_revision = getattr(self._embedder, "_touch_collection_revision", None)
            if callable(touch_revision):
                touch_revision()
        except Exception:
            logger.debug("Failed to refresh embedder cache after failed ingest cleanup", exc_info=True)

    def _mark_batch_failed(self, email_uids: list[str], *, error_message: str) -> None:
        """Persist failed ingest-state rows without hiding the original exception."""
        if self._email_db is None or not email_uids:
            return
        try:
            self._email_db.ingest_ledger.mark_ingest_batch_failed(email_uids, error_message=error_message)
        except Exception:
            logger.warning("Failed to persist ingest-batch failure state", exc_info=True)

    def _process_batch(self, chunks: list[EmailChunk], emails: list[ParsedMessage]) -> None:
        """Persist one queued batch across relational, sparse, and dense stores."""
        operation_context = self._email_db.operation() if self._email_db is not None else nullcontext()
        with operation_context:
            state = _BatchState(
                ingest_rows=_ingest_state_rows(emails),
                new_chunks=list(chunks),
                # With a database, ids are set once new chunks are known so an early failure cannot delete stored vectors.
                batch_chunk_ids=[] if self._email_db is not None else [_chunk_id(chunk) for chunk in chunks if _chunk_id(chunk)],
            )
            try:
                self._plan_stored_messages(emails, state)
                self._pre_encode_chunks(chunks, state)
                new_emails, dt_sqlite = self._persist_relational_batch(chunks, emails, state)
                dt_entity, dt_analytics = self._persist_batch_metadata(new_emails)
                dt_enrichment = self._persist_entity_enrichment(state.entity_enriched_emails)
                self.write_seconds += dt_sqlite + dt_entity + dt_analytics + dt_enrichment
                self._complete_relational_only_batch(state)
                self._embed_batch_chunks(state)
            except Exception as exc:
                self._rollback_failed_batch(state, exc)
                raise
            self._apply_batch_maintenance()

    def _plan_stored_messages(self, emails: list[ParsedMessage], state: _BatchState) -> None:
        """Find stored messages without complete vectors or without the requested image vectors.

        Text chunks come from the stored text, not from the export: a stored body may be more complete.
        """
        if self._email_db is None or not callable(getattr(self._embedder, "get_ids_for_uids", None)):
            return
        from .stored_chunks import stored_text_chunks

        stored = sorted(self._email_db.messages.stored_uids([email.uid for email in emails]))
        ledger = self._email_db.ingest_ledger.ingest_states(stored)
        unrecorded = [uid for uid in stored if uid not in ledger]
        indexed = {chunk_id.split("__", 1)[0] for chunk_id in self._stored_chunk_ids(unrecorded)}
        state.unrecorded_uids = set(unrecorded) - indexed
        for uid in stored:
            if uid in state.unrecorded_uids or ledger.get(uid, {}).get("vector_status", "completed") != "completed":
                state.restored_chunks[uid] = stored_text_chunks(self._email_db, uid)
        state.image_uids = {
            email.uid
            for email in emails
            if email.uid in ledger
            and getattr(email, "_ingest_image_requested", False)
            and (email.uid in state.restored_chunks or ledger[email.uid]["image_status"] in {"", "not_requested"})
        }

    def _pre_encode_chunks(self, chunks: list[EmailChunk], state: _BatchState) -> None:
        """Encode chunks that will likely be stored before the write lock, so MCP writers are not blocked."""
        encode_chunks = getattr(self._embedder, "encode_chunks", None)
        if not callable(encode_chunks) or self._email_db is None:
            return
        uids = [_chunk_uid(chunk) for chunk in chunks]
        stored = self._email_db.messages.stored_uids(uids)
        ledger = self._email_db.ingest_ledger.ingest_states([uid for uid in uids if uid in stored])
        enrichable = {
            uid for uid in stored if ledger.get(uid, {}).get("attachment_status", "") in _ENRICHABLE_ATTACHMENT_STATUSES
        }
        # Chunks the transaction then dedupes keep an unused vector, and misses encode in add_chunks.
        encode_chunks(
            [
                chunk
                for chunk, uid in zip(chunks, uids, strict=True)
                if isinstance(chunk, EmailChunk)
                and (uid not in stored or self._is_batch_chunk(chunk, set(), enrichable, state.image_uids))
            ]
            + [chunk for restored in state.restored_chunks.values() for chunk in restored]
        )

    def _persist_relational_batch(
        self,
        chunks: list[EmailChunk],
        emails: list[ParsedMessage],
        state: _BatchState,
    ) -> tuple[list[ParsedMessage], float]:
        """Write email metadata and enrichment rows within one database transaction."""
        if not self._email_db or not emails:
            return [], 0.0
        started = time.monotonic()
        inserted_uids = self._insert_emails_for_batch(emails, chunks, state)
        self.sqlite_inserted += len(inserted_uids)
        stored_emails = [email for email in emails if email.uid not in inserted_uids]
        attachment_uids = self._enrich_stored_attachments(stored_emails)
        state.entity_enriched_emails = self._entity_enrichment_candidates(stored_emails, attachment_uids)
        ledger_uids = inserted_uids | attachment_uids | state.unrecorded_uids
        state.inserted_ingest_rows = [row for row in state.ingest_rows if str(row.get("email_uid") or "") in ledger_uids]
        self._mark_batch_pending(state)
        first_by_uid: dict[str, ParsedMessage] = {}
        for email in emails:
            first_by_uid.setdefault(email.uid, email)
        new_emails = [email for uid, email in first_by_uid.items() if uid in inserted_uids]
        state.new_chunks = [
            chunk for chunk in chunks if self._is_batch_chunk(chunk, inserted_uids, attachment_uids, state.image_uids)
        ]
        state.new_chunks += self._restored_batch_chunks(state, attachment_uids)
        self._reconcile_attachment_chunks(state, emails, attachment_uids)
        state.batch_chunk_ids = self._removable_chunk_ids(state.new_chunks)
        self._log_deduplicated_batch(emails, chunks, new_emails, state.new_chunks)
        elapsed = time.monotonic() - started
        self.sqlite_seconds += elapsed
        state.email_commit_pending = _has_ledger_work(state)
        return new_emails, elapsed

    def _insert_emails_for_batch(
        self,
        emails: list[ParsedMessage],
        chunks: list[EmailChunk],
        state: _BatchState,
    ) -> set[str]:
        """Insert new emails and return the subset eligible for downstream enrichment."""
        assert self._email_db is not None
        logger.debug(
            "Opening SQLite ingest transaction (run_id=%s, emails=%s, chunks=%s)",
            self._ingestion_run_id,
            len(emails),
            len(chunks),
        )
        self._begin_batch_write()
        state.relational_transaction_open = True
        return self._email_db.messages.insert_emails_batch(
            emails,  # type: ignore[arg-type]
            ingestion_run_id=self._ingestion_run_id,
            commit=False,
        )

    def _begin_batch_write(self) -> None:
        """Take the write lock, retrying for a bounded time while another process writes to the archive."""
        assert self._email_db is not None
        deadline = self._clock() + _WRITE_LOCK_WAIT_SECONDS
        waiting = False
        while True:
            try:
                return self._email_db.begin_immediate()
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or self._clock() >= deadline:
                    raise
            if not waiting:
                logger.warning("Another process is writing to the archive; waiting up to %.0f s.", _WRITE_LOCK_WAIT_SECONDS)
                waiting = True
            self._sleep(_WRITE_LOCK_RETRY_SECONDS)

    @staticmethod
    def _is_batch_chunk(chunk: EmailChunk, inserted_uids: set[str], attachment_uids: set[str], image_uids: set[str]) -> bool:
        """Keep chunks of new emails and only attachment or image chunks of enriched stored emails."""
        chunk_uid = _chunk_uid(chunk)
        if chunk_uid in inserted_uids:
            return True
        if chunk_uid in image_uids and "__img_" in _chunk_id(chunk):
            return True
        return chunk_uid in attachment_uids and _is_attachment_chunk(chunk)

    @staticmethod
    def _restored_batch_chunks(state: _BatchState, attachment_uids: set[str]) -> list[EmailChunk]:
        """Return the rebuilt text chunks; attachments extracted again in this run bring their own chunks."""
        return [
            chunk
            for uid, chunks in state.restored_chunks.items()
            for chunk in chunks
            if uid not in attachment_uids or not _is_attachment_chunk(chunk)
        ]

    def _reconcile_attachment_chunks(self, state: _BatchState, emails: list[ParsedMessage], attachment_uids: set[str]) -> None:
        """Match attachment chunks to the replaced attachment rows, which may keep text this run could not extract."""
        if self._email_db is None or self._embedder is None or not attachment_uids:
            return
        from .attachments.processing import _attachments_safe_for_stale_cleanup
        from .stored_chunks import stored_attachment_chunks

        existing = {chunk_id for chunk_id in self._stored_chunk_ids(attachment_uids) if "__att_" in chunk_id}
        stored_chunks = [chunk for uid in sorted(attachment_uids) for chunk in stored_attachment_chunks(self._email_db, uid)]
        current = {_chunk_id(chunk) for chunk in state.new_chunks}
        state.new_chunks += [chunk for chunk in stored_chunks if chunk.chunk_id not in existing | current]
        current.update(chunk.chunk_id for chunk in stored_chunks)
        unsafe_uids = {email.uid for email in emails if not _attachments_safe_for_stale_cleanup(email)}
        obsolete = [chunk_id for chunk_id in sorted(existing - current) if chunk_id.split("__", 1)[0] not in unsafe_uids]
        if obsolete:
            self._embedder.collection.delete(ids=obsolete)
            self._email_db.sparse.delete_sparse_by_chunk_ids(obsolete, commit=False)
            self._embedder.forget_existing_ids(obsolete)

    def _removable_chunk_ids(self, chunks: list[EmailChunk]) -> list[str]:
        """Return the chunk ids this batch creates; ids stored earlier must survive a failed batch."""
        existing = self._stored_chunk_ids({_chunk_uid(chunk) for chunk in chunks})
        return [chunk_id for chunk in chunks if (chunk_id := _chunk_id(chunk)) and chunk_id not in existing]

    def _stored_chunk_ids(self, uids: Collection[str]) -> set[str]:
        """Return the chunk ids already stored for these messages; empty for an embedder without a vector store."""
        lookup = getattr(self._embedder, "get_ids_for_uids", None)
        return lookup(sorted(uids)) if uids and callable(lookup) else set()

    def _enrich_stored_attachments(self, stored_emails: list[ParsedMessage]) -> set[str]:
        """Persist re-extracted attachments for stored emails whose attachments were never extracted."""
        assert self._email_db is not None
        candidates = [
            email
            for email in stored_emails
            if getattr(email, "_ingest_attachment_requested", False)
            and getattr(email, "has_attachments", False)
            and getattr(email, "attachments", None)
        ]
        if not candidates:
            return set()
        ledger = self._email_db.ingest_ledger.ingest_states([email.uid for email in candidates])
        enriched: set[str] = set()
        for email in candidates:
            enrichable = ledger.get(email.uid, {}).get("attachment_status", "") in _ENRICHABLE_ATTACHMENT_STATUSES
            if enrichable and not self._would_lose_attachment_text(email):
                self._email_db.messages.update_v7_metadata(email, commit=False)
                enriched.add(email.uid)
        return enriched

    def _would_lose_attachment_text(self, email: ParsedMessage) -> bool:
        """Return whether this run extracted nothing from attachments whose stored rows already carry text."""
        if getattr(email, "_ingest_attachment_chunk_count", 0) or getattr(email, "_ingest_image_chunk_count", 0):
            return False
        assert self._email_db is not None
        return any(row.get("extracted_text") for row in self._email_db.attachments.attachments_for_email(email.uid))

    def _entity_enrichment_candidates(self, stored_emails: list[ParsedMessage], attachment_uids: set[str]) -> list[ParsedMessage]:
        """Select stored emails that lack entities from the active extractor or gained attachment text."""
        if self._email_db is None or not self._entity_extractor_fn or not stored_emails:
            return []
        extracted = self._email_db.entities.email_uids_with_extractor(
            self._entity_extractor_key,
            [email.uid for email in stored_emails],
        )
        return [email for email in stored_emails if email.uid not in extracted or email.uid in attachment_uids]

    def _persist_entity_enrichment(self, emails: list[ParsedMessage]) -> float:
        """Add extracted entities to stored emails without repeating first-insert metadata work."""
        if not emails:
            return 0.0
        started = time.monotonic()
        self._persist_extracted_entities(emails, idempotent=True)
        elapsed = time.monotonic() - started
        self.entity_seconds += elapsed
        return elapsed

    def _mark_batch_pending(self, state: _BatchState) -> None:
        """Record pending ingest state before vector writes begin."""
        if self._email_db is None or not state.inserted_ingest_rows:
            return
        self._email_db.ingest_ledger.mark_ingest_batch_pending(state.inserted_ingest_rows, commit=False)

    @staticmethod
    def _log_deduplicated_batch(
        emails: list[ParsedMessage], chunks: list[EmailChunk], new_emails: list[ParsedMessage], new_chunks: list[EmailChunk]
    ) -> None:
        """Log how many emails and chunks were skipped as already indexed."""
        if len(new_emails) < len(emails):
            logger.debug("Skipped %d already-inserted emails for entity/analytics processing", len(emails) - len(new_emails))
        if len(new_chunks) < len(chunks):
            logger.debug("Skipped %d already-indexed email chunks for vector persistence", len(chunks) - len(new_chunks))

    def _persist_batch_metadata(self, emails: list[ParsedMessage]) -> tuple[float, float]:
        """Persist events, entities, and communication metadata for new emails."""
        entity_started = time.monotonic()
        self._persist_events(emails)
        self._persist_extracted_entities(emails)
        self._persist_exchange_entities(emails)
        entity_elapsed = time.monotonic() - entity_started
        self.entity_seconds += entity_elapsed
        analytics_started = time.monotonic()
        self._compute_analytics(emails, commit=False)
        analytics_elapsed = time.monotonic() - analytics_started
        self.analytics_seconds += analytics_elapsed
        return entity_elapsed, analytics_elapsed

    def _persist_events(self, emails: list[ParsedMessage]) -> None:
        """Extract and persist calendar-like events for a batch of emails."""
        if self._email_db is None:
            return
        from mailarium.ingestion.enrichment.event_extractor import extract_event_rows_from_email

        event_rows = [row for email in emails for row in extract_event_rows_from_email(email)]
        if event_rows:
            self._email_db.events.upsert_event_records(event_rows, commit=False)

    def _persist_extracted_entities(self, emails: list[ParsedMessage], *, idempotent: bool = False) -> None:
        """Extract body entities and persist their occurrences and canonical rows."""
        if not self._email_db or not self._entity_extractor_fn:
            return
        entities_repo = self._email_db.entities
        insert_mentions = entities_repo.insert_entities_batch_idempotent if idempotent else entities_repo.insert_entities_batch
        from mailarium.ingestion.enrichment.language_analytics import select_entity_text_from_email

        from .enrichment.entity_occurrence_extractor import extract_entity_occurrence_rows_from_email

        for email in emails:
            entity_text, _source = select_entity_text_from_email(email)
            has_text = self._has_entity_surface(email) and entity_text
            entities = self._entity_extractor_fn(entity_text, email.sender_email) if has_text else []
            normalized_entities = [(entity.text, entity.entity_type, entity.normalized_form) for entity in entities]
            if not normalized_entities:
                entities_repo.mark_without_entities(email.uid, self._entity_extractor_key)
                continue
            insert_mentions(
                email.uid,
                normalized_entities,
                extractor_key=self._entity_extractor_key,
                extraction_version=self._entity_extraction_version,
                commit=False,
            )
            self._persist_entity_occurrences(email, normalized_entities, extract_entity_occurrence_rows_from_email)

    @staticmethod
    def _has_entity_surface(email: ParsedMessage) -> bool:
        body_fields = ("forensic_body_text", "clean_body", "raw_body_text")
        attachment_fields = ("extracted_text", "text_preview")
        if any(str(getattr(email, field, "") or "").strip() for field in body_fields):
            return True
        return any(
            str((attachment or {}).get(key) or "").strip()
            for attachment in (getattr(email, "attachments", None) or [])
            if isinstance(attachment, dict)
            for key in attachment_fields
        )

    def _persist_entity_occurrences(
        self,
        email: ParsedMessage,
        entities: list[tuple[str, str, str]],
        extractor: Callable,
    ) -> None:
        """Write provenance-aware entity occurrences for each email."""
        if self._email_db is None:
            return
        occurrence_rows = extractor(email, entities)
        if occurrence_rows:
            self._email_db.entities.insert_entity_occurrences(
                email.uid,
                occurrence_rows,
                extractor_key=self._entity_extractor_key,
                extraction_version=self._entity_extraction_version,
                commit=False,
            )

    def _persist_exchange_entities(self, emails: list[ParsedMessage]) -> None:
        """Persist sender and recipient entities derived from Exchange metadata."""
        if not self._email_db:
            return
        for email in emails:
            entities = _exchange_entities_from_email(email)
            if entities:
                self._email_db.entities.insert_entities_batch(
                    email.uid,
                    entities,
                    extractor_key=EXCHANGE_ENTITY_EXTRACTOR_KEY,
                    extraction_version=EXCHANGE_ENTITY_EXTRACTION_VERSION,
                    commit=False,
                )

    def _complete_relational_only_batch(self, state: _BatchState) -> None:
        """Commit batches that contain no vector chunks and mark them complete."""
        if not _has_ledger_work(state) or (self._embedder and state.new_chunks):
            self._commit_empty_transaction(state)
            return
        assert self._email_db is not None
        self._record_batch_completion(state)
        logger.debug(
            "Committing SQLite ingest transaction without vector write (run_id=%s, emails=%s)",
            self._ingestion_run_id,
            len(state.inserted_ingest_rows),
        )
        self._email_db.commit()
        state.relational_transaction_open = False
        state.email_commit_pending = False

    def _record_batch_completion(self, state: _BatchState) -> None:
        """Mark new, restored, and image-enriched messages complete inside the open transaction."""
        assert self._email_db is not None
        ledger = self._email_db.ingest_ledger
        ledger.mark_ingest_batch_completed(_completed_ingest_rows(state.inserted_ingest_rows), commit=False)
        if state.restored_chunks:
            ledger.mark_vectors_completed(list(state.restored_chunks), commit=False)
        if image_rows := _image_ingest_rows(state):
            ledger.mark_images_completed(image_rows, commit=False)

    def _commit_empty_transaction(self, state: _BatchState) -> None:
        """Commit metadata-only work when no pending ingest rows exist."""
        if self._email_db is None or not state.relational_transaction_open or state.new_chunks:
            return
        logger.debug("Committing empty SQLite ingest transaction after dedupe (run_id=%s)", self._ingestion_run_id)
        self._email_db.commit()
        state.relational_transaction_open = False
        state.email_commit_pending = False

    def _embed_batch_chunks(self, state: _BatchState) -> None:
        """Write chunk vectors and return sparse, dense, and timing counts."""
        if not self._embedder or not state.new_chunks:
            return
        started = time.monotonic()
        added = sum(self._add_chunk_group(group) for group in _chunk_batches(state.new_chunks, max_chunks=self._batch_size))
        elapsed = time.monotonic() - started
        self.chunks_added += added
        self.batches_written += 1
        self.embed_seconds += elapsed
        self._complete_vector_batch(state)
        rate = len(state.new_chunks) / elapsed if elapsed > 0 else 0
        logger.info(
            "Batch %d: %d chunks embedded in %.1fs (%.0f chunks/s)",
            self.batches_written,
            len(state.new_chunks),
            elapsed,
            rate,
        )

    def _add_chunk_group(self, chunk_group: list[EmailChunk]) -> int:
        """Submit one chunk group to the embedder and accumulate write counts."""
        assert self._embedder is not None
        return self._embedder.add_chunks(chunk_group, batch_size=self._batch_size, skip_existing_check=True)

    def _complete_vector_batch(self, state: _BatchState) -> None:
        """Mark ingest state complete after all vector writes succeed."""
        if self._email_db is None or not _has_ledger_work(state):
            return
        if state.email_commit_pending:
            self._record_batch_completion(state)
            self._email_db.commit()
            state.relational_transaction_open = False
        state.email_commit_pending = False
        checkpoint = getattr(self._embedder, "checkpoint", None)
        if callable(checkpoint):
            checkpoint()

    def _rollback_failed_batch(self, state: _BatchState, exc: Exception) -> None:
        """Roll back relational state and delete vectors written by a failed batch."""
        if state.relational_transaction_open:
            assert self._email_db is not None
            logger.debug(
                "Rolling back SQLite ingest transaction after batch failure (run_id=%s)",
                self._ingestion_run_id,
                exc_info=True,
            )
            self._email_db.rollback()
        self._cleanup_vector_batch(state.batch_chunk_ids)
        email_uids = [str(row.get("email_uid") or "") for row in state.inserted_ingest_rows if str(row.get("email_uid") or "")]
        self._mark_batch_failed(email_uids, error_message=str(exc))

    def _apply_batch_maintenance(self) -> None:
        """Run scheduled checkpoints and optional cooldown after a successful batch."""
        wal_due = self._wal_checkpoint_interval > 0 and self._email_db and self.batches_written > 0
        if wal_due and self.batches_written % self._wal_checkpoint_interval == 0:
            self._checkpoint_wal()
        if self._cooldown > 0:
            time.sleep(self._cooldown)

    def _checkpoint_wal(self) -> None:
        """Run a passive WAL checkpoint on the email SQLite database."""
        try:
            if self._email_db is not None:
                self._email_db.checkpoint_wal_passive()
            logger.debug("SQLite WAL checkpoint completed (batch %d)", self.batches_written)
        except Exception:
            logger.debug("WAL checkpoint failed (non-critical)", exc_info=True)

    def _compute_analytics(self, emails: list[ParsedMessage], *, commit: bool = True) -> None:
        """Detect language and sentiment for emails in this batch."""
        if not self._email_db:
            return
        from mailarium.ingestion.enrichment.language_analytics import (
            build_analytics_update_row,
            build_surface_language_rows_from_email,
            select_analytics_text_from_email,
        )

        rows: list[tuple[object, ...]] = []
        surface_rows: list[tuple[object, ...]] = []
        for email in emails:
            body, source = select_analytics_text_from_email(email)
            if not body:
                continue
            rows.append(build_analytics_update_row(uid=email.uid, text=body, source=source))
            surface_rows.extend(build_surface_language_rows_from_email(email))
        if rows:
            self._email_db.analytics.update_analytics_batch(rows, commit=commit)
        if surface_rows:
            self._email_db.analytics.upsert_language_surface_analytics(surface_rows, commit=commit)


def _exchange_entities_from_email(email: ParsedMessage) -> list[tuple[str, str, str]]:
    """Extract entity tuples from Exchange-extracted fields on a ParsedMessage object."""
    entities: list[tuple[str, str, str]] = []

    for link in getattr(email, "exchange_extracted_links", []):
        url = link.get("url", "").strip()
        if url:
            entities.append((url, "url", url.lower()))

    for address in getattr(email, "exchange_extracted_emails", []):
        address = address.strip()
        if address:
            entities.append((address, "email", address.lower()))

    for contact in getattr(email, "exchange_extracted_contacts", []):
        contact = contact.strip()
        if contact:
            entities.append((contact, "person", contact.lower()))

    for meeting in getattr(email, "exchange_extracted_meetings", []):
        subject = meeting.get("subject", "").strip()
        if subject:
            entities.append((subject, "event", subject.lower()))

    return entities
