"""Read queries over canonical messages: counts, browsing, threads, segments, and corpus reads."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from typing import Any

from ..locking import ArchiveRepository, archive_repository
from ..session import ArchiveSession
from ..sql import sql_in_placeholders as _sql_in_placeholders
from .attachments import AttachmentRepository
from .browse import (
    BrowsePageRequest,
    emails_full_batch,
    hydrate_email,
    list_emails_page,
    recipients_for_uid,
    reembed_email_payload,
    related_thread_emails,
)

_MAX_PREFILTER_TERMS = 8


def _fold_text(value: object) -> str:
    """Collapse whitespace and fold case, umlaut composition, and sharp s for lexical matching."""
    return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().split())


def _segment_prefilter(terms: list[str]) -> list[str]:
    """Return LIKE patterns that every matching text satisfies, or none when reading all rows is as fast.

    SQLite folds only ASCII case, so everything else, and "ss" for a sharp s, becomes a wildcard.
    """
    if len(terms) > _MAX_PREFILTER_TERMS:
        return []
    return ["%" + re.sub(r"[^a-z0-9]+|ss", "%", term) + "%" for term in terms]


def _best_segment_rows(items: list[dict], limit: int) -> list[dict]:
    """Order rows by score, then newest message, then position in the message, and keep the first ``limit``."""
    items.sort(key=lambda item: (str(item.get("uid") or ""), int(item.get("ordinal") or 0)))
    items.sort(key=lambda item: (float(item.get("score") or 0.0), str(item.get("date") or "")), reverse=True)
    return items[:limit]


def _ranked_segment_row(item: dict, tokens: list[str], normalized_phrase: str) -> dict | None:
    """Return the highest-ranked segment row or no result."""
    haystack = _fold_text(item.get("segment_text"))
    if not haystack:
        return None
    matched_tokens = [token for token in tokens if token in haystack]
    phrase_match = normalized_phrase in haystack
    if not phrase_match and not matched_tokens:
        return None
    score = 0.35 + (0.4 if phrase_match else 0.0)
    if tokens:
        score += min(0.2, (len(matched_tokens) / len(tokens)) * 0.2)
    if str(item.get("segment_type") or "") == "quoted_reply":
        score += 0.05
    item["score"] = round(min(score, 0.99), 4)
    item["matched_tokens"] = matched_tokens
    return item


@dataclass(frozen=True, slots=True)
class ChunkMetadataPrefilter:
    """Cheap conditions that every wanted chunk's metadata meets; the caller's exact filter decides afterwards."""

    terms: tuple[str, ...] = ()
    folder_term: str = ""
    true_flags: tuple[str, ...] = ()
    date_from: str | None = None
    date_to: str | None = None
    min_priority: int | None = None
    uids: Collection[str] | None = None


def _contains_term_sql(column: str, term: str) -> tuple[str, list[Any]]:
    """Match a lower-case ASCII term as Python's ``str.lower`` does, which also maps two non-ASCII letters to i and k."""
    clauses = [f"instr(lower({column}), ?) > 0"]
    params: list[Any] = [term]
    for letter, special in (("i", "\N{LATIN CAPITAL LETTER I WITH DOT ABOVE}"), ("k", "\N{KELVIN SIGN}")):
        if letter in term:
            clauses.append(f"instr({column}, ?) > 0")
            params.append(special)
    return " OR ".join(clauses), params


def _chunk_prefilter_sql(prefilter: ChunkMetadataPrefilter) -> tuple[str, list[Any]]:
    """Build the WHERE clause that narrows chunk metadata before it is decoded."""
    clauses: list[str] = ["1 = 1"]
    params: list[Any] = []

    def add(clause: str, *values: Any) -> None:
        clauses.append(clause)
        params.extend(values)

    for term in prefilter.terms:
        clause, values = _contains_term_sql("metadata_json", term)
        add(f"({clause})", *values)
    if prefilter.folder_term:
        clause, values = _contains_term_sql("metadata_json", prefilter.folder_term)
        source_clause, source_values = _contains_term_sql("folder_id", prefilter.folder_term)
        # Synchronized messages carry their current folders in email_sources, not in the chunk metadata.
        add(
            f"({clause} OR email_uid IN (SELECT canonical_email_uid FROM email_sources WHERE {source_clause}))",  # nosec B608
            *values,
            *source_values,
        )
    field = "json_extract(CASE WHEN json_valid(metadata_json) THEN metadata_json END, '$.{}')"
    for flag in prefilter.true_flags:
        add(f"lower(CAST({field.format(flag)} AS TEXT)) IN ('true', '1', 'yes')")
    if prefilter.date_from:
        add(f"substr({field.format('date')}, 1, 10) >= ?", prefilter.date_from)
    if prefilter.date_to:
        add(f"substr({field.format('date')}, 1, 10) <= ?", prefilter.date_to)
    if prefilter.min_priority is not None:
        add(f"CAST(COALESCE({field.format('priority')}, 0) AS INTEGER) >= ?", prefilter.min_priority)
    if prefilter.uids is not None:
        add("email_uid IN (SELECT value FROM json_each(?))", json.dumps(list(prefilter.uids)))
    return " AND ".join(clauses), params


def _decoded_chunk_metadata(raw: str) -> dict[str, Any]:
    """Decode chunk metadata, reading anything but a JSON object as empty."""
    try:
        metadata = json.loads(raw)
    except ValueError:
        return {}
    return metadata if isinstance(metadata, dict) else {}


@archive_repository
class MessageQueryRepository(ArchiveRepository):
    """Read queries, full-body retrieval, browsing, and grouping over canonical messages."""

    def __init__(self, session: ArchiveSession, *, attachments: AttachmentRepository) -> None:
        super().__init__(session)
        self._attachments = attachments

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def email_count(self) -> int:
        """Return total number of emails in the database."""
        row = self.conn.execute("SELECT COUNT(*) AS c FROM emails").fetchone()
        return row["c"]

    def unique_sender_count(self) -> int:
        """Return count of distinct sender email addresses."""
        row = self.conn.execute("SELECT COUNT(DISTINCT LOWER(sender_email)) AS c FROM emails").fetchone()
        return row["c"]

    def date_range(self) -> tuple[str, str]:
        """Return (earliest_date, latest_date) across all emails."""
        row = self.conn.execute("SELECT MIN(NULLIF(date, '')) AS min_d, MAX(NULLIF(date, '')) AS max_d FROM emails").fetchone()
        return (row["min_d"] or "", row["max_d"] or "")

    def folder_counts(self) -> dict[str, int]:
        """Return effective-folder counts without duplicating canonical emails."""
        rows = self.conn.execute(
            "SELECT effective_folders.folder,COUNT(DISTINCT effective_folders.uid) AS c "
            "FROM ("
            "SELECT emails.uid,active_source.folder_id AS folder "
            "FROM emails JOIN email_sources active_source "
            "ON active_source.canonical_email_uid=emails.uid "
            "WHERE active_source.is_tombstone=0 "
            "UNION "
            "SELECT emails.uid,emails.folder AS folder FROM emails "
            "WHERE NOT EXISTS (SELECT 1 FROM email_sources mailbox_source "
            "WHERE mailbox_source.canonical_email_uid=emails.uid) "
            "OR EXISTS (SELECT 1 FROM email_sources mailbox_source "
            "WHERE mailbox_source.canonical_email_uid=emails.uid "
            "AND mailbox_source.canonical_preexisting=1)"
            ") AS effective_folders "
            "WHERE effective_folders.folder IS NOT NULL AND effective_folders.folder != '' "
            "GROUP BY effective_folders.folder ORDER BY c DESC,effective_folders.folder ASC"
        ).fetchall()
        return {r["folder"]: r["c"] for r in rows}

    def top_senders(self, limit: int = 30) -> list[dict]:
        """Return senders ranked by message count."""
        rows = self.conn.execute(
            """SELECT sender_email, sender_name, COUNT(*) AS message_count
               FROM emails
               GROUP BY LOWER(sender_email)
               ORDER BY message_count DESC, sender_email LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_message_segments(
        self,
        query: str,
        *,
        segment_types: tuple[str, ...] = ("quoted_reply", "forwarded_message"),
        limit: int = 20,
        keep: Callable[[list[dict]], list[dict]] | None = None,
    ) -> list[dict]:
        """Search persisted quoted/forwarded message segments with lexical matching.

        This is an additive retrieval lane for historical quoted context that is
        intentionally conservative and SQLite-backed. Results are scored
        synthetically from phrase and token overlap and are not meant to replace
        semantic retrieval. ``keep`` drops matches before ranking and limiting.
        Rows are read and ranked in batches; SQL only skips rows that cannot match.
        """
        compact_query = _fold_text(query)
        if not compact_query or not segment_types:
            return []

        tokens = [token for token in re.findall(r"[\w@.-]{4,}", compact_query) if token]
        segment_placeholders = _sql_in_placeholders(segment_types)
        patterns = _segment_prefilter(tokens or [compact_query])
        prefilter = f" AND ({' OR '.join(['ms.text LIKE ?'] * len(patterns))})" if patterns else ""
        cursor = self.conn.execute(
            "SELECT ms.email_uid AS uid, "
            "ms.ordinal, ms.segment_type, ms.depth, ms.text AS segment_text, "
            "ms.source_surface, e.subject, e.sender_email, e.sender_name, "
            "e.date, e.conversation_id, e.folder, e.email_type, e.has_attachments, "
            "e.attachment_count, e.detected_language, e.detected_language_confidence "
            "FROM message_segments ms "
            "JOIN emails e ON e.uid = ms.email_uid "
            f"WHERE ms.segment_type IN ({segment_placeholders}){prefilter}",  # nosec B608
            [*segment_types, *patterns],
        )
        best: list[dict] = []
        while rows := cursor.fetchmany(500):
            matches = [item for row in rows if (item := _ranked_segment_row(dict(row), tokens, compact_query))]
            if keep and matches:
                matches = keep(matches)
            best = _best_segment_rows([*best, *matches], limit)
        return best

    def matching_message_uids(
        self,
        prefilter: ChunkMetadataPrefilter,
        keep: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    ) -> set[str] | None:
        """Return the uids of the messages with an indexed chunk whose metadata passes ``keep``.

        Returns None when a matching chunk does not name its message, so the uids cannot describe every match.
        """
        where, params = _chunk_prefilter_sql(prefilter)
        cursor = self.conn.execute(f"SELECT email_uid, metadata_json FROM vector_chunks WHERE {where}", params)  # nosec B608
        found: set[str] = set()
        while rows := cursor.fetchmany(900):
            pending = [_decoded_chunk_metadata(row["metadata_json"]) for row in rows if row["email_uid"] not in found]
            for metadata in keep(pending):
                uid = metadata.get("uid")
                if not isinstance(uid, str) or not uid:
                    return None
                found.add(uid)
        return found

    # ------------------------------------------------------------------
    # Category / Calendar / Attachment queries (schema v7)
    # ------------------------------------------------------------------

    def category_counts(self) -> list[dict]:
        """Get category names with email counts."""
        rows = self.conn.execute(
            """SELECT category, COUNT(*) AS count
               FROM email_categories
               GROUP BY category
               ORDER BY count DESC"""
        ).fetchall()
        return [dict(r) for r in rows]

    def calendar_emails(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Get calendar/meeting emails, optionally filtered by date."""
        query = "SELECT uid, subject, sender_email, date, folder FROM emails WHERE is_calendar_message = 1"
        params: list = []
        if date_from:
            query += " AND SUBSTR(date, 1, 10) >= ?"
            params.append(date_from[:10])
        if date_to:
            query += " AND SUBSTR(date, 1, 10) <= ?"
            params.append(date_to[:10])
        query += " ORDER BY date DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def thread_by_topic(self, thread_topic: str, limit: int = 50) -> list[dict]:
        """Find all emails sharing a thread topic, without messages that were deleted in the mailbox."""
        rows = self.conn.execute(
            """SELECT uid, subject, sender_email, date, folder
               FROM emails
               WHERE thread_topic = ?
                 AND (NOT EXISTS (SELECT 1 FROM email_sources mailbox_source
                                   WHERE mailbox_source.canonical_email_uid = emails.uid)
                      OR EXISTS (SELECT 1 FROM email_sources mailbox_source
                                  WHERE mailbox_source.canonical_email_uid = emails.uid
                                    AND (mailbox_source.is_tombstone = 0 OR mailbox_source.canonical_preexisting = 1)))
               ORDER BY date ASC LIMIT ?""",
            (thread_topic, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Full-body retrieval (Phase: export & browse)
    # ------------------------------------------------------------------

    def get_email_full(self, uid: str) -> dict | None:
        """Return one complete email record, including body and attachment metadata."""
        row = self.conn.execute("SELECT * FROM emails WHERE uid = ?", (uid,)).fetchone()
        if not row:
            return None
        recipients = recipients_for_uid(self.conn, uid)
        return hydrate_email(dict(row), recipients, self._attachments.attachments_for_email(uid))

    def get_emails_full_batch(self, uids: list[str]) -> dict[str, dict]:
        """Return complete email records keyed by UID for batch export."""
        return emails_full_batch(self.conn, uids)

    def get_thread_emails(self, conversation_id: str) -> list[dict]:
        """Return messages that share an explicit conversation identifier, sorted by date.

        When no message carries that ``conversation_id``, the identifier is
        looked up as an inferred thread id (header-linked or inferred threads).
        """
        emails = related_thread_emails(self.conn, conversation_id, inferred=False)
        return emails or related_thread_emails(self.conn, conversation_id, inferred=True)

    def body_texts(self, uids: list[str]) -> dict[str, str]:
        """Return the stored body of each known message, keyed by UID."""
        rows = self.conn.execute(
            "SELECT uid, body_text FROM emails WHERE uid IN (SELECT value FROM json_each(?))", (json.dumps(uids),)
        )
        return {str(row["uid"]): str(row["body_text"] or "") for row in rows}

    def thread_senders(self, identifier: str, *, inferred: bool = False) -> list[dict]:
        """Return each sender of one thread with its message count and first and last date.

        Resolves the identifier like ``get_thread_emails`` without loading message bodies.
        """
        if not identifier:
            return []
        for column in ("inferred_thread_id",) if inferred else ("conversation_id", "inferred_thread_id"):
            rows = self.conn.execute(
                "SELECT sender_email, COUNT(*) AS message_count, MIN(NULLIF(date, '')) AS first_date, "
                f"MAX(NULLIF(date, '')) AS last_date FROM emails WHERE {column} = ? GROUP BY sender_email",  # nosec B608
                (identifier,),
            ).fetchall()
            if rows:
                return [dict(row) for row in rows]
        return []

    def get_inferred_thread_emails(self, inferred_thread_id: str) -> list[dict]:
        """Return messages grouped by the inferred thread identifier, sorted by date."""
        return related_thread_emails(self.conn, inferred_thread_id, inferred=True)

    def list_emails_paginated(
        self,
        offset: int = 0,
        limit: int = 20,
        sort_by: str = "date",
        sort_order: str = "DESC",
        folder: str | None = None,
        sender: str | None = None,
        category: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict:
        """List filtered email summaries with stable pagination and ordering."""
        return list_emails_page(
            self.conn,
            BrowsePageRequest(
                offset=offset,
                limit=limit,
                sort_by=sort_by,
                sort_order=sort_order,
                folder=folder,
                sender=sender,
                category=category,
                date_from=date_from,
                date_to=date_to,
            ),
        )

    # ------------------------------------------------------------------
    # Re-embed helper
    # ------------------------------------------------------------------

    def get_email_for_reembed(self, uid: str, *, require_body: bool = True) -> dict | None:
        """Return the stored email fields required to regenerate its embeddings.

        With ``require_body=False`` an email with an empty body is returned too, so its
        attachment text can still be re-embedded.
        """
        full = self.get_email_full(uid)
        if not full:
            return None
        body = full.get("body_text") or ""
        if require_body and not body.strip():
            return None
        return reembed_email_payload(full, body)

    # ------------------------------------------------------------------
    # Grouping
    # ------------------------------------------------------------------

    def emails_by_base_subject(self, min_group_size: int = 2) -> Iterator[tuple[str, list[tuple[str, str]]]]:
        """Group emails by base_subject for dedup comparison.

        Returns:
            (base_subject, [(uid, body_text), ...]) for every group with >= min_group_size emails.
            The bodies of one group are read when the iterator reaches it.
        """
        rows = self.conn.execute(
            """SELECT base_subject FROM emails
               WHERE base_subject IS NOT NULL AND base_subject != ''
               GROUP BY base_subject
               HAVING COUNT(*) >= ?
               ORDER BY base_subject""",
            (min_group_size,),
        ).fetchall()
        subjects = [row["base_subject"] for row in rows]
        return ((subject, self.emails_with_base_subject(subject)) for subject in subjects)

    def emails_with_base_subject(self, base_subject: str) -> list[tuple[str, str]]:
        """Return (uid, body_text) of one subject group, oldest first."""
        rows = self.conn.execute(
            "SELECT uid, body_text FROM emails WHERE base_subject = ? ORDER BY date", (base_subject,)
        ).fetchall()
        return [(row["uid"], row["body_text"] or "") for row in rows]

    # ------------------------------------------------------------------
    # Projection, segment, and corpus reads for feature services
    # ------------------------------------------------------------------

    def email_identity_fingerprint(self, uid: str) -> sqlite3.Row | None:
        """Return the sender, date, content hash, and body used to confirm cross-source identity."""
        return self.conn.execute(
            "SELECT sender_email,date,content_sha256,body_text,body_html,raw_body_text,raw_body_html FROM emails WHERE uid=?",
            (uid,),
        ).fetchone()

    def recipient_email_count(self, address: str) -> int:
        """Return how many stored messages were sent to one address, in To, Cc, or Bcc."""
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT email_uid) AS c FROM recipients WHERE LOWER(address) = LOWER(?)", (address,)
        ).fetchone()
        return row["c"]

    def has_mailbox_copy(self, uid: str) -> bool:
        """Return whether a mailbox synchronization has seen this message."""
        return self.conn.execute("SELECT 1 FROM email_sources WHERE canonical_email_uid=? LIMIT 1", (uid,)).fetchone() is not None

    def email_projection_state(self, uid: str) -> sqlite3.Row | None:
        """Return the stored content hash, source, folder, date, and body surfaces compared by mailbox projection."""
        return self.conn.execute(
            "SELECT content_sha256,raw_source,folder,date,raw_body_text,raw_body_html,forensic_body_text,"
            "TRIM(body_text)<>'' AS has_body FROM emails WHERE uid=?",
            (uid,),
        ).fetchone()

    def sender_email_count(self, sender_email: str) -> int:
        """Return how many stored messages were sent from one address."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM emails WHERE LOWER(sender_email) = LOWER(?)", (sender_email,)
        ).fetchone()
        return row["c"]

    def message_segments_for_email(self, uid: str, *, include_provenance: bool = False) -> list[dict]:
        """Return one message's persisted conversation segments in ordinal order."""
        if include_provenance:
            rows = self.conn.execute(
                """SELECT ordinal, segment_type, depth, text, source_surface, provenance_json
               FROM message_segments WHERE email_uid = ? ORDER BY ordinal ASC""",
                (uid,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT ordinal, segment_type, depth, text, source_surface
           FROM message_segments
           WHERE email_uid = ?
           ORDER BY ordinal ASC""",
                (uid,),
            ).fetchall()
        return [dict(row) for row in rows]

    def message_segments_for_emails(self, uids: list[str]) -> dict[str, list[dict]]:
        """Return ordered conversation segments for several messages, keyed by message UID."""
        if not uids:
            return {}
        placeholders = _sql_in_placeholders(uids)
        rows = self.conn.execute(
            "SELECT email_uid, ordinal, segment_type, depth, text, source_surface "
            f"FROM message_segments WHERE email_uid IN ({placeholders}) "  # nosec B608
            "ORDER BY email_uid ASC, ordinal ASC",
            uids,
        ).fetchall()
        by_uid: dict[str, list[dict]] = {}
        for row in rows:
            item = dict(row)
            by_uid.setdefault(str(item.pop("email_uid")), []).append(item)
        return by_uid

    def thread_topics_for_uids(self, uids: list[str]) -> dict[str, str]:
        """Return each listed message's thread topic, empty when unset."""
        if not uids:
            return {}
        placeholders = _sql_in_placeholders(uids)
        rows = self.conn.execute(
            f"SELECT uid, thread_topic FROM emails WHERE uid IN ({placeholders})",  # nosec B608
            uids,
        ).fetchall()
        return {row["uid"]: row["thread_topic"] or "" for row in rows}

    def archive_totals(self) -> sqlite3.Row | None:
        """Return the message count and raw earliest and latest dates across the archive."""
        return self.conn.execute("SELECT COUNT(*) as total, MIN(date) as earliest, MAX(date) as latest FROM emails").fetchone()

    def nonempty_body_texts(self) -> tuple[list[str], list[str]]:
        """Return parallel UID and body-text lists for messages with non-blank body text."""
        rows = self.conn.execute(
            "SELECT uid, COALESCE(body_text, '') FROM emails WHERE TRIM(COALESCE(body_text, '')) != ''"
        ).fetchall()
        return [str(r[0]) for r in rows], [str(r[1]) for r in rows]

    def training_email_rows(self) -> list[dict]:
        """Return the chronological thread, sender, subject, and body fields used for training triplets."""
        rows = self.conn.execute(
            "SELECT uid, conversation_id, sender_email, subject, body_text FROM emails ORDER BY date"
        ).fetchall()
        return [dict(row) for row in rows]

    def all_uids(self) -> set[str]:
        """Return all UIDs in the database."""
        rows = self.conn.execute("SELECT uid FROM emails").fetchall()
        return {r["uid"] for r in rows}

    def uids_missing_body(self) -> set[str]:
        """Return UIDs of emails where body_text is NULL, empty, or whitespace-only."""
        rows = self.conn.execute("SELECT uid FROM emails WHERE body_text IS NULL OR TRIM(body_text) = ''").fetchall()
        return {r["uid"] for r in rows}
