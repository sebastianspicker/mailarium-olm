"""Ingestion runs, resumable checkpoints, and per-message ingest state."""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import UTC, datetime

from ..locking import ArchiveRepository, archive_repository
from ..session import ArchiveSession
from ..sql import sql_in_placeholders as _sql_in_placeholders
from .custody import CustodyRepository, compute_content_hash

logger = logging.getLogger(__name__)


def _int_value(value: object) -> int:
    """Coerce a database value to integer while preserving a caller default."""
    return int(value) if isinstance(value, int | float | str) else 0


def _ingest_state_rows(
    rows: list[dict[str, object]],
    *,
    email_first: bool,
) -> list[tuple[object, ...]]:
    """Build pending or completed ingest-ledger rows from one canonical projection."""
    projected: list[tuple[object, ...]] = []
    for row in rows:
        email_uid = str(row.get("email_uid") or "")
        if not email_uid:
            continue
        state = (
            _int_value(row.get("body_chunk_count")),
            _int_value(row.get("attachment_chunk_count")),
            _int_value(row.get("image_chunk_count")),
            _int_value(row.get("vector_chunk_count")),
            str(row.get("attachment_status") or "not_requested"),
            str(row.get("image_status") or "not_requested"),
        )
        projected.append((email_uid, *state) if email_first else (*state, email_uid))
    return projected


@archive_repository
class IngestLedgerRepository(ArchiveRepository):
    """Track ingestion runs, resumable checkpoints, and per-message vector/attachment state."""

    def __init__(self, session: ArchiveSession, *, custody: CustodyRepository) -> None:
        super().__init__(session)
        self._custody = custody

    # ------------------------------------------------------------------
    # Ingestion runs and checkpoints
    # ------------------------------------------------------------------

    def record_ingestion_start(
        self,
        olm_path: str,
        olm_sha256: str | None = None,
        file_size_bytes: int | None = None,
        custodian: str = "system",
    ) -> int:
        """Record the start of an ingestion run. Returns run ID."""
        cur = self.conn.execute(
            """INSERT INTO ingestion_runs(olm_path, started_at, olm_sha256, file_size_bytes, custodian)
               VALUES(?, ?, ?, ?, ?)""",
            (
                olm_path,
                datetime.now(UTC).isoformat(),
                olm_sha256,
                file_size_bytes,
                custodian,
            ),
        )
        self.conn.commit()
        run_id = cur.lastrowid
        if run_id is None:  # pragma: no cover - INSERT always sets lastrowid
            msg = "Failed to obtain lastrowid after INSERT"
            raise RuntimeError(msg)

        self._custody.log_custody_event(
            "ingest_start",
            target_type="ingestion_run",
            target_id=str(run_id),
            details={
                "olm_path": olm_path,
                "olm_sha256": olm_sha256,
                "file_size_bytes": file_size_bytes,
            },
            content_hash=olm_sha256,
            actor=custodian,
        )
        return run_id

    def record_ingestion_complete(self, run_id: int, stats: dict) -> None:
        """Record the completion of an ingestion run."""
        self.conn.execute(
            "UPDATE ingestion_runs SET completed_at=?, emails_parsed=?, emails_inserted=?, status='completed' WHERE id=?",
            (
                datetime.now(UTC).isoformat(),
                stats.get("emails_parsed", 0),
                stats.get("emails_inserted", 0),
                run_id,
            ),
        )
        self.conn.commit()

    def record_ingestion_failure(self, run_id: int, *, error_message: str, stats: dict | None = None) -> None:
        """Record that an ingestion run failed instead of leaving it as running."""
        stats = stats or {}
        self.conn.execute(
            "UPDATE ingestion_runs SET completed_at=?, emails_parsed=?, emails_inserted=?, status='failed' WHERE id=?",
            (
                datetime.now(UTC).isoformat(),
                stats.get("emails_parsed", 0),
                stats.get("emails_inserted", 0),
                run_id,
            ),
        )
        self.conn.commit()
        self._custody.log_custody_event(
            "ingest_failed",
            target_type="ingestion_run",
            target_id=str(run_id),
            details={
                "error_message": error_message,
                "emails_parsed": stats.get("emails_parsed", 0),
                "emails_inserted": stats.get("emails_inserted", 0),
            },
        )
        # The counters stay as committed: these stats count parsed messages, also those that were never stored.
        self.conn.execute(
            "UPDATE ingest_checkpoints SET status='failed', updated_at=datetime('now') WHERE run_id = ?",
            (run_id,),
        )
        self.conn.commit()

    def update_ingest_checkpoint(
        self,
        *,
        run_id: int,
        olm_path: str,
        last_batch_ordinal: int,
        emails_parsed: int,
        emails_inserted: int,
        last_email_uid: str,
        status: str = "running",
        commit: bool = True,
        skip_locked: bool = False,
    ) -> bool:
        """Upsert resumable ingest checkpoint state for one run."""
        started = time.monotonic()
        external_transaction = self.conn.in_transaction
        try:
            self.conn.execute(
                """
                INSERT INTO ingest_checkpoints(
                    run_id,
                    olm_path,
                    last_batch_ordinal,
                    emails_parsed,
                    emails_inserted,
                    last_email_uid,
                    status,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(run_id) DO UPDATE SET
                    olm_path=excluded.olm_path,
                    last_batch_ordinal=excluded.last_batch_ordinal,
                    emails_parsed=excluded.emails_parsed,
                    emails_inserted=excluded.emails_inserted,
                    last_email_uid=excluded.last_email_uid,
                    status=excluded.status,
                    updated_at=datetime('now')
                """,
                (
                    run_id,
                    olm_path,
                    int(last_batch_ordinal or 0),
                    int(emails_parsed or 0),
                    int(emails_inserted or 0),
                    str(last_email_uid or ""),
                    str(status or "running"),
                ),
            )
            if commit:
                self.conn.commit()
            return True
        except sqlite3.OperationalError as exc:
            if skip_locked and "locked" in str(exc).lower():
                logger.debug(
                    "Skipping ingest checkpoint update for run %s after %.3fs because SQLite is locked "
                    "(status=%s, batch=%s, parsed=%s, inserted=%s)",
                    run_id,
                    time.monotonic() - started,
                    status,
                    last_batch_ordinal,
                    emails_parsed,
                    emails_inserted,
                    exc_info=True,
                )
                if not external_transaction:
                    self.conn.rollback()
                return False
            raise

    def latest_ingest_checkpoint(self, *, olm_path: str, file_size_bytes: int) -> dict | None:
        """Return the checkpoint of the newest run for one OLM path if that run is unfinished and read the same file size.

        A failed checkpoint without a batch comes from a release that counted messages it had not stored; resuming
        there would skip them.
        """
        row = self.conn.execute(
            """
            SELECT checkpoint.*
            FROM ingest_checkpoints AS checkpoint
            JOIN ingestion_runs AS run ON run.id = checkpoint.run_id
            WHERE run.id = (SELECT MAX(id) FROM ingestion_runs WHERE olm_path = ?)
              AND run.status IN ('running', 'failed')
              AND checkpoint.status IN ('running', 'failed')
              AND NOT (checkpoint.status = 'failed' AND checkpoint.last_batch_ordinal = 0 AND checkpoint.last_email_uid = '')
              AND run.file_size_bytes = ?
            """,
            (olm_path, file_size_bytes),
        ).fetchone()
        return dict(row) if row else None

    def clear_ingest_checkpoint(self, run_id: int, *, commit: bool = True) -> None:
        """Mark one checkpoint as completed and non-resumable."""
        self.conn.execute(
            "UPDATE ingest_checkpoints SET status='completed', updated_at=datetime('now') WHERE run_id = ?",
            (run_id,),
        )
        if commit:
            self.conn.commit()

    # ------------------------------------------------------------------
    # Per-message ingest state
    # ------------------------------------------------------------------

    def record_body_fingerprint(self, email_uid: str, body_text: str, *, commit: bool = True) -> None:
        """Store the length and content hash that belong to a rewritten message body."""
        self.conn.execute(
            "UPDATE emails SET body_length = ?, content_sha256 = ? WHERE uid = ?",
            (len(body_text), compute_content_hash(body_text) if body_text else None, email_uid),
        )
        if commit:
            self.conn.commit()

    def mark_ingest_batch_pending(
        self,
        rows: list[dict[str, object]],
        *,
        commit: bool = True,
    ) -> None:
        """Mark one batch as pending vector completion in the ingest ledger."""
        if not rows:
            return
        self.conn.executemany(
            """INSERT INTO email_ingest_state(
                   email_uid, body_chunk_count, attachment_chunk_count, image_chunk_count,
                   vector_chunk_count, vector_status, attachment_status, image_status,
                   last_error, updated_at
               ) VALUES(?, ?, ?, ?, ?, 'pending', ?, ?, '', datetime('now'))
               ON CONFLICT(email_uid) DO UPDATE SET
                   body_chunk_count=excluded.body_chunk_count,
                   attachment_chunk_count=excluded.attachment_chunk_count,
                   image_chunk_count=excluded.image_chunk_count,
                   vector_chunk_count=excluded.vector_chunk_count,
                   vector_status='pending',
                   attachment_status=excluded.attachment_status,
                   image_status=excluded.image_status,
                   last_error='',
                   updated_at=datetime('now')""",
            _ingest_state_rows(rows, email_first=True),
        )
        if commit:
            self.conn.commit()

    def mark_ingest_batch_completed(
        self,
        rows: list[dict[str, object]],
        *,
        commit: bool = True,
    ) -> None:
        """Mark one batch as fully persisted to the vector store."""
        if not rows:
            return
        self.conn.executemany(
            """UPDATE email_ingest_state
               SET body_chunk_count = ?,
                   attachment_chunk_count = ?,
                   image_chunk_count = ?,
                   vector_chunk_count = ?,
                   vector_status = 'completed',
                   attachment_status = ?,
                   image_status = ?,
                   last_error = '',
                   updated_at = datetime('now')
               WHERE email_uid = ?""",
            _ingest_state_rows(rows, email_first=False),
        )
        if commit:
            self.conn.commit()

    def mark_ingest_batch_failed(
        self,
        email_uids: list[str],
        *,
        error_message: str,
        commit: bool = True,
    ) -> None:
        """Persist a failed vector-write state for one batch."""
        if not email_uids:
            return
        self.conn.executemany(
            """UPDATE email_ingest_state
               SET vector_status = 'failed',
                   last_error = ?,
                   updated_at = datetime('now')
               WHERE email_uid = ?""",
            [(error_message, uid) for uid in email_uids if uid],
        )
        if commit:
            self.conn.commit()

    def mark_vectors_completed(self, email_uids: list[str], *, commit: bool = True) -> None:
        """Mark messages whose text vectors were rebuilt outside a normal ingest batch as complete.

        Image vectors are not rebuilt from stored text: a message that lost them counts as not
        requested, so the next ingest with image embedding restores them.
        """
        self.conn.executemany(
            """UPDATE email_ingest_state AS state
               SET vector_status = 'completed',
                   vector_chunk_count = (SELECT COUNT(*) FROM vector_chunks WHERE email_uid = state.email_uid),
                   image_status = CASE
                       WHEN image_chunk_count > 0 AND NOT EXISTS(
                           SELECT 1 FROM vector_chunks WHERE email_uid = state.email_uid AND embedding_space = 'image'
                       ) THEN 'not_requested' ELSE image_status END,
                   last_error = '',
                   updated_at = datetime('now')
               WHERE email_uid = ?""",
            [(uid,) for uid in email_uids],
        )
        if commit:
            self.conn.commit()

    def mark_images_completed(self, rows: list[dict[str, object]], *, commit: bool = True) -> None:
        """Record image vectors added to already stored messages without touching their other states."""
        self.conn.executemany(
            """UPDATE email_ingest_state
               SET image_status = ?, image_chunk_count = ?,
                   vector_chunk_count = body_chunk_count + attachment_chunk_count + ?,
                   updated_at = datetime('now')
               WHERE email_uid = ?""",
            [(row["image_status"], row["image_chunk_count"], row["image_chunk_count"], row["email_uid"]) for row in rows],
        )
        if commit:
            self.conn.commit()

    def degraded_attachment_ingest_uids(self) -> set[str]:
        """Return messages whose ingest ledger records degraded or unsupported attachment extraction."""
        rows = self.conn.execute(
            "SELECT email_uid FROM email_ingest_state WHERE attachment_status IN ('degraded', 'unsupported')"
        ).fetchall()
        return {str(row["email_uid"]) for row in rows if str(row["email_uid"] or "")}

    def ingest_states(self, email_uids: list[str]) -> dict[str, dict[str, str]]:
        """Return the recorded vector, attachment, and image status for each selected message that has a ledger row."""
        selected = [str(uid) for uid in dict.fromkeys(email_uids) if str(uid or "")]
        if not selected:
            return {}
        rows = self.conn.execute(
            "SELECT email_uid, vector_status, attachment_status, image_status FROM email_ingest_state "
            f"WHERE email_uid IN ({_sql_in_placeholders(selected)})",  # nosec B608
            selected,
        ).fetchall()
        columns = ("vector_status", "attachment_status", "image_status")
        return {str(row["email_uid"]): {column: str(row[column] or "") for column in columns} for row in rows}

    def ingest_state_chunk_counts(self, email_uid: str) -> sqlite3.Row | None:
        """Return the recorded body and image chunk counts for one message, if any."""
        return self.conn.execute(
            "SELECT body_chunk_count, image_chunk_count FROM email_ingest_state WHERE email_uid = ?",
            (email_uid,),
        ).fetchone()

    def completed_ingest_uids(
        self,
        *,
        attachment_required: bool = False,
    ) -> set[str]:
        """Return UIDs whose relational and vector ingest state is complete enough to skip."""
        conditions = ["state.vector_status = 'completed'"]
        if attachment_required:
            conditions.append("(state.attachment_status = 'completed' OR emails.has_attachments = 0)")
        rows = self.conn.execute(
            "SELECT state.email_uid "
            "FROM email_ingest_state AS state "
            "JOIN emails ON emails.uid = state.email_uid "
            f"WHERE {' AND '.join(conditions)}",  # nosec B608
        ).fetchall()
        return {str(row["email_uid"]) for row in rows if str(row["email_uid"] or "")}
