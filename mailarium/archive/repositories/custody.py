"""Chain-of-custody audit trail and email provenance for the canonical archive."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import suppress

from ..locking import ArchiveRepository, archive_repository


class ExportNotLoggedError(RuntimeError):
    """A file was written, but its custody event could not be saved."""


def compute_content_hash(content: str) -> str:
    """SHA-256 hash of a content string."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _decode_event(row: sqlite3.Row) -> dict:
    """Return one custody row with its details decoded."""
    event = dict(row)
    if event.get("details"):
        with suppress(json.JSONDecodeError, TypeError):
            event["details"] = json.loads(event["details"])
    return event


@archive_repository
class CustodyRepository(ArchiveRepository):
    """Chain-of-custody audit trail and email provenance."""

    @staticmethod
    def compute_content_hash(content: str) -> str:
        """SHA-256 hash of a content string."""
        return compute_content_hash(content)

    def log_custody_event(
        self,
        action: str,
        target_type: str | None = None,
        target_id: str | None = None,
        details: dict | None = None,
        content_hash: str | None = None,
        actor: str = "system",
        commit: bool = True,
    ) -> int:
        """Record a chain-of-custody event. Returns event ID."""
        cur = self.conn.execute(
            """INSERT INTO custody_chain
               (action, actor, target_type, target_id, details, content_hash)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                action,
                actor,
                target_type,
                target_id,
                json.dumps(details) if details else None,
                content_hash,
            ),
        )
        if commit:
            self.conn.commit()
        lastrowid = cur.lastrowid
        assert lastrowid is not None
        return int(lastrowid)

    def log_file_export(
        self, action: str, output_path: str, write: Callable[[], None], *, details: dict, content_hash: str
    ) -> None:
        """Record the export of one file and write it; when writing fails, neither remains recorded.

        The event is inserted first, so a locked database stops the export before a file exists.
        """
        try:
            self.log_custody_event(
                action, target_type="export", target_id=output_path, details=details, content_hash=content_hash, commit=False
            )
            write()
        except Exception:
            self.conn.rollback()
            raise
        try:
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise ExportNotLoggedError(f"{output_path} was written, but its custody event could not be saved: {exc}") from exc

    def get_custody_chain(
        self,
        target_type: str | None = None,
        target_id: str | None = None,
        action: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Retrieve custody events with optional filters."""
        conditions: list[str] = []
        params: list = []

        if target_type:
            conditions.append("target_type = ?")
            params.append(target_type)
        if target_id:
            conditions.append("target_id = ?")
            params.append(target_id)
        if action:
            conditions.append("action = ?")
            params.append(action)

        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        query = f"SELECT * FROM custody_chain{where} ORDER BY timestamp DESC, id DESC LIMIT ?"
        rows = self.conn.execute(
            query,
            [*params, limit],
        ).fetchall()

        return [_decode_event(row) for row in rows]

    def custody_event_count(self) -> int:
        """Return how many events the whole log holds."""
        return int(self.conn.execute("SELECT COUNT(*) FROM custody_chain").fetchone()[0])

    def evidence_custody_events(self, evidence_ids: list[int], email_uids: list[str]) -> list[dict]:
        """Return every event on the given evidence and its source messages, plus all collection-wide checks and exports.

        Oldest first and without a limit, so that a document can state that the list is complete.
        """
        rows = self.conn.execute(
            """SELECT * FROM custody_chain
                WHERE (target_type = 'evidence' AND target_id IN (SELECT CAST(value AS TEXT) FROM json_each(?)))
                   OR (target_type = 'email' AND target_id IN (SELECT value FROM json_each(?)))
                   OR (action = 'verify' AND target_id IS NULL)
                   OR action IN ('export', 'dossier_generate')
                ORDER BY timestamp, id""",
            (json.dumps(evidence_ids), json.dumps(email_uids)),
        ).fetchall()
        return [_decode_event(row) for row in rows]

    def email_provenance(self, email_uid: str) -> dict:
        """Full provenance for an email: ingestion run or the reason why none is known, mailbox sources, custody events."""
        email_row = self.conn.execute(
            "SELECT uid, message_id, sender_email, date, subject, content_sha256, ingestion_run_id, raw_source "
            "FROM emails WHERE uid = ?",
            (email_uid,),
        ).fetchone()
        if not email_row:
            return {"error": f"Email not found: {email_uid}"}

        email = dict(email_row)
        from_exchange = email.pop("raw_source") == "ews"
        run_id = email["ingestion_run_id"]
        run_row = self.conn.execute("SELECT * FROM ingestion_runs WHERE id = ?", (run_id,)).fetchone()
        note = ""
        if run_row is None:
            if run_id is not None:
                note = f"Ingestion run {run_id} is recorded for this email, but the run itself is not stored."
            elif from_exchange:
                note = "This email came from an Exchange mailbox; a mailbox sync is not recorded as an ingestion run."
            else:
                note = "No ingestion run is recorded for this email."

        custody_events = self.get_custody_chain(
            target_type="email",
            target_id=email_uid,
        )

        return {
            "email": email,
            "ingestion_run": dict(run_row) if run_row else None,
            "ingestion_run_note": note,
            "mailbox_sources": self._mailbox_sources(email_uid),
            "custody_events": custody_events,
        }

    def _mailbox_sources(self, email_uid: str) -> list[dict]:
        """Return the mailbox items from which this email was synchronized."""
        rows = self.conn.execute(
            """SELECT s.source, s.account_id, a.mailbox_address, s.folder_id, f.display_name AS folder_name,
                      s.remote_item_id, s.is_tombstone, s.updated_at
                 FROM email_sources s
                 LEFT JOIN mailbox_accounts a ON a.account_id = s.account_id
                 LEFT JOIN mailbox_folders f ON f.account_id = s.account_id AND f.folder_id = s.folder_id
                WHERE s.canonical_email_uid = ?
                ORDER BY s.account_id, s.remote_item_id""",
            (email_uid,),
        ).fetchall()
        return [dict(row) for row in rows]
