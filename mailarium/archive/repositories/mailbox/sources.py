"""Mailbox source identities and synchronization-cursor repository."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from mailarium.model.mailbox_models import MailboxMessageRecord

from ...locking import archive_repository
from .rows import (
    _complete_refresh_cursor,
    _copy_remote_identity,
    _ensure_identity_destination_folder,
    _move_remote_identity,
    _record_identity_history,
    _redacted,
    _remote_identity_metadata,
    _stale_refresh_rows,
    _stamp,
    _tombstone_refresh_rows,
    _validated_refresh_cursor,
)
from .session import MailboxSessionRepository


@archive_repository
class MailboxSourceRepository(MailboxSessionRepository):
    """Source identities, identity history, and synchronization cursors."""

    @staticmethod
    def _current_sync_generation(
        cur: sqlite3.Cursor,
        account_id: str,
        folder_id: str,
    ) -> int:
        row = cur.execute(
            "SELECT generation FROM mailbox_sync_cursors WHERE account_id=? AND scope='items' AND folder_id=?",
            (account_id, folder_id),
        ).fetchone()
        return 0 if row is None else int(row["generation"])

    def upsert_message(
        self,
        record: MailboxMessageRecord,
        *,
        display_name: str = "",
        stamp_current_generation: bool = False,
    ) -> None:
        """Persist one mailbox source record and its identity-history observation."""
        observed = _stamp()
        account_statement = "INSERT OR IGNORE INTO mailbox_accounts(account_id, source, created_at) VALUES(?,?,?)"
        folder_statement = (
            "INSERT OR IGNORE INTO mailbox_folders("
            "account_id,folder_id,source,display_name,selected,created_at) "
            "VALUES(?,?,?,?,0,?)"
        )
        source_statement = """
            INSERT INTO email_sources(
                account_id,folder_id,source,source_identity,canonical_email_uid,
                remote_item_id,change_key,is_tombstone,canonical_preexisting,
                metadata_json,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id,source,remote_item_id) DO UPDATE SET
                folder_id=excluded.folder_id,
                source_identity=excluded.source_identity,
                canonical_email_uid=excluded.canonical_email_uid,
                change_key=excluded.change_key,
                is_tombstone=excluded.is_tombstone,
                canonical_preexisting=MAX(
                    email_sources.canonical_preexisting,
                    excluded.canonical_preexisting
                ),
                metadata_json=excluded.metadata_json,
                updated_at=excluded.updated_at
        """
        history_statement = (
            "INSERT INTO email_source_identity_history("
            "account_id,folder_id,source,source_identity,change_key,is_tombstone,observed_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT("
            "account_id,folder_id,source,source_identity,change_key,is_tombstone,observed_at) DO NOTHING"
        )
        remote_item_id = record.remote_item_id or record.source_identity
        metadata = dict(record.metadata)
        with self._write() as cur:
            if stamp_current_generation:
                metadata["sync_generation"] = self._current_sync_generation(
                    cur,
                    record.account_id,
                    record.folder_id,
                )
            cur.execute(
                account_statement,
                (record.account_id, record.source, observed),
            )
            cur.execute(
                folder_statement,
                (
                    record.account_id,
                    record.folder_id,
                    record.source,
                    display_name,
                    observed,
                ),
            )
            cur.execute(
                source_statement,
                (
                    record.account_id,
                    record.folder_id,
                    record.source,
                    record.source_identity,
                    record.canonical_email_uid or remote_item_id,
                    remote_item_id,
                    record.change_key,
                    int(record.is_tombstone),
                    int(bool(metadata.get("canonical_preexisting", False))),
                    _redacted(metadata),
                    observed,
                ),
            )
            cur.execute(
                history_statement,
                (
                    record.account_id,
                    record.folder_id,
                    record.source,
                    record.source_identity,
                    record.change_key,
                    int(record.is_tombstone),
                    observed,
                ),
            )

    upsert_source = upsert_message

    def finalize_source_projection(self, record: MailboxMessageRecord) -> None:
        """Refresh a pending source row without recording a second observation."""
        remote_item_id = record.remote_item_id or record.source_identity
        metadata = dict(record.metadata)
        with self._write() as cur:
            row = cur.execute(
                "SELECT canonical_preexisting,metadata_json FROM email_sources "
                "WHERE account_id=? AND source=? AND remote_item_id=?",
                (record.account_id, record.source, remote_item_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("pending mailbox source disappeared before projection completion")
            previous_metadata = json.loads(row["metadata_json"])
            if not previous_metadata.get("projection_pending"):
                raise RuntimeError("mailbox source is not pending projection completion")
            cur.execute(
                """
                UPDATE email_sources SET
                    folder_id=?, source_identity=?, canonical_email_uid=?, change_key=?,
                    is_tombstone=?, canonical_preexisting=?, metadata_json=?, updated_at=?
                WHERE account_id=? AND source=? AND remote_item_id=?
                """,
                (
                    record.folder_id,
                    record.source_identity,
                    record.canonical_email_uid or remote_item_id,
                    record.change_key,
                    int(record.is_tombstone),
                    max(
                        int(row["canonical_preexisting"]),
                        int(bool(metadata.get("canonical_preexisting", False))),
                    ),
                    _redacted(metadata),
                    _stamp(),
                    record.account_id,
                    record.source,
                    remote_item_id,
                ),
            )

    def record_remote_identity_change(
        self,
        *,
        account_id: str,
        source: str,
        old_remote_item_id: str,
        new_remote_item_id: str,
        new_change_key: str,
        destination_folder_id: str,
        copy: bool = False,
        metadata_updates: Mapping[str, Any] | None = None,
    ) -> None:
        """Persist an EWS move/copy identity result while retaining the old identity."""
        with self._write() as cur:
            row = cur.execute(
                "SELECT * FROM email_sources WHERE account_id=? AND source=? AND remote_item_id=?",
                (account_id, source, old_remote_item_id),
            ).fetchone()
            if row is None:
                raise KeyError(old_remote_item_id)
            metadata_json = _remote_identity_metadata(
                row,
                self._current_sync_generation(cur, account_id, destination_folder_id),
                metadata_updates,
            )
            _ensure_identity_destination_folder(cur, account_id, destination_folder_id, source)
            _record_identity_history(cur, account_id, source, old_remote_item_id, row)
            if copy:
                _copy_remote_identity(
                    cur, row, account_id, destination_folder_id, source, new_remote_item_id, new_change_key, metadata_json
                )
            else:
                _move_remote_identity(
                    cur,
                    account_id,
                    destination_folder_id,
                    source,
                    old_remote_item_id,
                    new_remote_item_id,
                    new_change_key,
                    metadata_json,
                )

    def stamp_generation(self, account_id: str, source: str, remote_item_ids: Iterable[str], generation: int) -> None:
        """Record that the server still lists these known items, without storing anything else about them."""
        with self._write() as cur:
            for remote_item_id in remote_item_ids:
                key = (account_id, source, remote_item_id)
                row = cur.execute(
                    "SELECT * FROM email_sources WHERE account_id=? AND source=? AND remote_item_id=? AND is_tombstone=0", key
                ).fetchone()
                if row is not None:
                    cur.execute(
                        "UPDATE email_sources SET metadata_json=? WHERE account_id=? AND source=? AND remote_item_id=?",
                        (_remote_identity_metadata(row, generation), *key),
                    )

    def items_with_postponed_content(
        self, account_id: str, folder_id: str, *, max_bytes: int, limit: int
    ) -> dict[str, frozenset[str]]:
        """Map live EWS items to their attachments that an earlier sync postponed and that now fit *max_bytes*."""
        rows = self.conn.execute(
            "SELECT s.remote_item_id AS remote_item_id, a.name AS name FROM email_sources s "
            "JOIN attachments a ON a.email_uid=s.canonical_email_uid "
            "WHERE s.account_id=? AND s.folder_id=? AND s.source='ews' AND s.is_tombstone=0 "
            "AND a.failure_reason='attachment_content_exceeds_sync_budget' AND a.size<=? ORDER BY s.remote_item_id LIMIT ?",
            (account_id, folder_id, max_bytes, limit),
        )
        waiting: dict[str, set[str]] = {}
        for row in rows:
            waiting.setdefault(str(row["remote_item_id"]), set()).add(str(row["name"]))
        return {item_id: frozenset(names) for item_id, names in waiting.items()}

    def tombstone_source(
        self,
        *,
        account_id: str,
        folder_id: str,
        source: str,
        source_identity: str,
        change_key: str = "",
    ) -> None:
        """Record a deleted source identity while retaining its canonical mail linkage."""
        existing = self.conn.execute(
            "SELECT * FROM email_sources WHERE account_id=? AND source=? "
            "AND (remote_item_id=? OR source_identity=?) ORDER BY "
            "CASE WHEN remote_item_id=? THEN 0 ELSE 1 END LIMIT 1",
            (account_id, source, source_identity, source_identity, source_identity),
        ).fetchone()
        metadata = json.loads(existing["metadata_json"]) if existing is not None else {}
        if existing is not None:
            metadata["canonical_preexisting"] = bool(existing["canonical_preexisting"])
        self.upsert_message(
            MailboxMessageRecord(
                account_id,
                folder_id,
                source,
                str(existing["source_identity"] if existing is not None else source_identity),
                canonical_email_uid=str(existing["canonical_email_uid"] if existing is not None else ""),
                remote_item_id=str(existing["remote_item_id"] if existing is not None else source_identity),
                change_key=change_key,
                is_tombstone=True,
                metadata=metadata,
            )
        )

    def list_sources(
        self,
        account_id: str,
        folder_id: str,
        *,
        include_tombstones: bool = False,
    ) -> list[dict[str, Any]]:
        """List account-folder source records, optionally including tombstones."""
        query = "SELECT * FROM email_sources WHERE account_id=? AND folder_id=?"
        args: tuple[Any, ...] = (account_id, folder_id)
        if not include_tombstones:
            query += " AND is_tombstone=0"
        rows = self.conn.execute(query + " ORDER BY source,source_identity", args)
        return [{**dict(row), "metadata": json.loads(row["metadata_json"])} for row in rows]

    def canonical_email_uid_for_remote_item(self, account_id: str, source: str, remote_item_id: str) -> str:
        """Return the canonical message UID already linked to one remote item, or an empty string."""
        row = self.conn.execute(
            "SELECT canonical_email_uid FROM email_sources WHERE account_id=? AND source=? AND remote_item_id=?",
            (account_id, source, remote_item_id),
        ).fetchone()
        return str(row[0]) if row is not None and row[0] else ""

    def projection_marker(self, account_id: str, source: str, remote_item_id: str) -> sqlite3.Row | None:
        """Return the canonical-origin flag and metadata recorded for one remote item, if any."""
        return self.conn.execute(
            "SELECT canonical_preexisting,metadata_json FROM email_sources WHERE account_id=? AND source=? AND remote_item_id=?",
            (account_id, source, remote_item_id),
        ).fetchone()

    def sources_for_canonical_email(self, canonical_email_uid: str) -> list[sqlite3.Row]:
        """Return every source row, including tombstones, linked to one canonical message."""
        return self.conn.execute(
            "SELECT account_id,source,remote_item_id,folder_id,is_tombstone,"
            "canonical_preexisting FROM email_sources WHERE canonical_email_uid=?",
            (canonical_email_uid,),
        ).fetchall()

    def active_source(self, account_id: str, folder_id: str, source: str, remote_item_id: str) -> sqlite3.Row | None:
        """Return the live (non-tombstoned) source row for one remote item in one folder, if any."""
        return self.conn.execute(
            "SELECT * FROM email_sources WHERE account_id=? AND folder_id=? AND source=? AND remote_item_id=? AND is_tombstone=0",
            (account_id, folder_id, source, remote_item_id),
        ).fetchone()

    def target_message(self, account_id: str, remote_item_id: str) -> dict[str, Any] | None:
        """Describe the archived message behind one EWS item, or return None when the archive has none."""
        row = self.conn.execute(
            "SELECT e.uid,e.subject,e.sender_name,e.sender_email,e.date,e.body_text FROM email_sources s "
            "JOIN emails e ON e.uid=s.canonical_email_uid "
            "WHERE s.account_id=? AND s.source='ews' AND s.remote_item_id=? ORDER BY s.is_tombstone LIMIT 1",
            (account_id, remote_item_id),
        ).fetchone()
        if row is None:
            return None
        recipients: dict[str, list[str]] = {"to": [], "cc": [], "bcc": []}
        for value in self.conn.execute("SELECT type,address FROM recipients WHERE email_uid=? ORDER BY address", (row["uid"],)):
            recipients.setdefault(str(value["type"]), []).append(str(value["address"]))
        names = self.conn.execute("SELECT name FROM attachments WHERE email_uid=? ORDER BY name", (row["uid"],))
        return {**dict(row), **recipients, "attachments": [str(value["name"] or "unnamed") for value in names]}

    def has_remote_item(self, account_id: str, source: str, remote_item_id: str) -> bool:
        """Return whether any source row, live or tombstoned, records one remote item."""
        row = self.conn.execute(
            "SELECT 1 FROM email_sources WHERE account_id=? AND source=? AND remote_item_id=?",
            (account_id, source, remote_item_id),
        ).fetchone()
        return row is not None

    def advance_cursor(
        self,
        account_id: str,
        folder_id: str,
        cursor_value: str,
        *,
        scope: str = "items",
        expected_generation: int | None = None,
        expected_cursor_value: str | None = None,
        completed: bool = False,
    ) -> int:
        """Advance a cursor by compare-and-set within its active synchronization generation."""
        select_statement = (
            "SELECT generation,cursor_value,state FROM mailbox_sync_cursors WHERE account_id=? AND scope=? AND folder_id=?"
        )
        update_statement = (
            "UPDATE mailbox_sync_cursors SET "
            "cursor_value=?,state=?,completed_at=?,updated_at=? "
            "WHERE account_id=? AND scope=? AND folder_id=? AND generation=?"
        )
        with self._write() as cur:
            row = cur.execute(
                select_statement,
                (account_id, scope, folder_id),
            ).fetchone()
            generation = int(row["generation"]) if row else 0
            if expected_generation is not None and expected_generation != generation:
                raise RuntimeError("cursor generation conflict")
            if row is None:
                raise RuntimeError("cursor generation not started")
            if expected_cursor_value is not None and str(row["cursor_value"]) != expected_cursor_value:
                raise RuntimeError("cursor watermark conflict")
            next_state = "completed" if completed else str(row["state"] or "active")
            cur.execute(
                update_statement,
                (
                    cursor_value,
                    next_state,
                    _stamp() if completed else None,
                    _stamp(),
                    account_id,
                    scope,
                    folder_id,
                    generation,
                ),
            )
            return generation

    def cursor(
        self,
        account_id: str,
        folder_id: str,
        *,
        scope: str = "items",
    ) -> tuple[int, str]:
        """Return the current generation and watermark for one synchronization scope."""
        row = self.conn.execute(
            "SELECT generation,cursor_value FROM mailbox_sync_cursors WHERE account_id=? AND scope=? AND folder_id=?",
            (account_id, scope, folder_id),
        ).fetchone()
        return (0, "") if row is None else (int(row["generation"]), str(row["cursor_value"]))

    get_cursor = cursor

    def cursor_state(
        self,
        account_id: str,
        folder_id: str,
        *,
        scope: str = "items",
    ) -> str:
        """Return the lifecycle state for one synchronization cursor."""
        row = self.conn.execute(
            "SELECT state FROM mailbox_sync_cursors WHERE account_id=? AND scope=? AND folder_id=?",
            (account_id, scope, folder_id),
        ).fetchone()
        return "idle" if row is None else str(row["state"])

    def start_cursor_generation(
        self,
        account_id: str,
        folder_id: str,
        *,
        scope: str = "items",
        expected_generation: int | None = None,
    ) -> int:
        """Start a new full-refresh generation after an optional generation check."""
        select_statement = "SELECT generation FROM mailbox_sync_cursors WHERE account_id=? AND scope=? AND folder_id=?"
        insert_statement = (
            "INSERT INTO mailbox_sync_cursors("
            "account_id,scope,folder_id,generation,cursor_value,state,completed_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_id,scope,folder_id) DO UPDATE SET "
            "generation=excluded.generation,cursor_value='',state='full_refresh',completed_at=NULL,"
            "updated_at=excluded.updated_at"
        )
        with self._write() as cur:
            row = cur.execute(
                select_statement,
                (account_id, scope, folder_id),
            ).fetchone()
            current_generation = int(row["generation"]) if row else 0
            if expected_generation is not None and current_generation != expected_generation:
                raise RuntimeError("cursor generation conflict")
            generation = current_generation + 1
            cur.execute(
                insert_statement,
                (
                    account_id,
                    scope,
                    folder_id,
                    generation,
                    "",
                    "full_refresh",
                    None,
                    _stamp(),
                ),
            )
            return generation

    def complete_full_refresh(
        self,
        account_id: str,
        folder_id: str,
        cursor_value: str,
        *,
        generation: int,
        expected_cursor_value: str,
        scope: str = "items",
    ) -> int:
        """Atomically tombstone stale rows and complete the current generation."""
        observed = _stamp()
        with self._write() as cur:
            _validated_refresh_cursor(cur, account_id, folder_id, scope, generation, expected_cursor_value)
            stale = _stale_refresh_rows(cur, account_id, folder_id, generation)
            _tombstone_refresh_rows(cur, stale, account_id, folder_id, observed)
            _complete_refresh_cursor(
                cur,
                account_id,
                folder_id,
                cursor_value,
                scope,
                generation,
                expected_cursor_value,
                observed,
            )
            return len(stale)

    commit_cursor = advance_cursor
