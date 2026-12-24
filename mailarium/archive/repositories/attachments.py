"""Attachment rows, searchable surfaces, statistics, and attachment search."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from mailarium.model.attachment_profiles import is_document_name
from mailarium.model.attachment_record_semantics import enrich_attachment_record
from mailarium.model.attachment_surfaces import build_attachment_surfaces

from ..locking import ArchiveRepository, archive_repository
from ..sql import escape_like as _escape_like
from .message_rows import merge_stored_attachments


def _attachment_filter_conditions(
    filename: str | None,
    extension: str | None,
    mime_type: str | None,
) -> tuple[list[str], list]:
    """Build WHERE conditions and params for attachment filename/extension/mime filters."""
    conditions: list[str] = []
    params: list = []
    if filename:
        conditions.append("a.name LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(filename)}%")
    if extension:
        ext = extension if extension.startswith(".") else f".{extension}"
        conditions.append("LOWER(a.name) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(ext.lower())}")
    if mime_type:
        conditions.append("a.mime_type LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(mime_type)}%")
    return conditions, params


def _json_object(raw: object) -> dict:
    """Decode a JSON object, returning an empty mapping for malformed values."""
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _attachment_payload(row: sqlite3.Row) -> dict:
    """Combine an attachment row with the searchable surfaces derived from it."""
    attachment = dict(row)
    attachment["text_locator"] = _json_object(attachment.get("text_locator_json"))
    attachment_id = str(attachment.get("attachment_id") or "")
    attachment["surfaces"] = build_attachment_surfaces(
        attachment_id=attachment_id,
        extracted_text=str(attachment.get("extracted_text") or ""),
        normalized_text=str(attachment.get("normalized_text") or ""),
        text_locator=attachment.get("text_locator") or {},
        extraction_state=str(attachment.get("extraction_state") or ""),
        evidence_strength=str(attachment.get("evidence_strength") or ""),
        ocr_used=bool(attachment.get("ocr_used")),
        ocr_confidence=float(attachment.get("ocr_confidence") or 0.0),
    )
    return enrich_attachment_record(attachment)


@archive_repository
class AttachmentRepository(ArchiveRepository):
    """Attachment queries: per-email, stats, browse, and search."""

    def attachments_for_email(self, uid: str) -> list[dict]:
        """Get all attachments for a specific email."""
        rows = self.conn.execute(
            "SELECT name, attachment_id, mime_type, size, content_sha256, content_id, is_inline, extraction_state, "
            "evidence_strength, ocr_used, ocr_engine, ocr_lang, ocr_confidence, failure_reason, text_preview, "
            "extracted_text, normalized_text, text_normalization_version, locator_version, text_source_path, "
            "text_locator_json "
            "FROM attachments WHERE email_uid = ? ORDER BY id",
            (uid,),
        ).fetchall()
        return [_attachment_payload(row) for row in rows]

    def merged_with_stored(self, uid: str, attachments: list[dict]) -> list[tuple[dict, bool]]:
        """Return the rows an update would store, each with a flag that tells whether it keeps the stored extraction."""
        return merge_stored_attachments(attachments, self.attachments_for_email(uid))

    def attachment_owner_uids(self) -> set[str]:
        """Return every message UID that owns at least one attachment row."""
        rows = self.conn.execute("SELECT DISTINCT email_uid FROM attachments").fetchall()
        return {str(row["email_uid"]) for row in rows if str(row["email_uid"] or "")}

    def unresolved_payload_targets(self) -> list[dict]:
        """Return emails with a file attachment whose OLM payload was unresolved, for a read-only EWS fetch.

        A file attachment is one that is not inline, or is inline but named like a document (a PDF with a
        Content-ID is still a document). Each entry carries ``email_uid``, ``message_key`` (the SHA-256 of the
        Message-ID that ``email_identity_fingerprint`` looks up, empty without a Message-ID) and every file
        attachment as ``attachment_index``, ``name`` and ``unresolved``. The index is the row's rank by insertion
        id among all of the email's rows: rows are inserted in ``email.attachments`` order, the OLM parser's order.
        """
        rows = self.conn.execute(
            "SELECT e.uid AS email_uid, COALESCE(e.message_id, '') AS message_id, a.name, a.is_inline, "
            "a.failure_reason, ROW_NUMBER() OVER (PARTITION BY a.email_uid ORDER BY a.id) - 1 AS attachment_index "
            "FROM attachments a JOIN emails e ON e.uid = a.email_uid "
            "WHERE a.email_uid IN (SELECT email_uid FROM attachments "
            "WHERE failure_reason = 'attachment_payload_unresolved') "
            "ORDER BY a.email_uid, a.id"
        ).fetchall()
        targets: dict[str, dict] = {}
        for row in rows:
            message_id = str(row["message_id"])
            target = targets.setdefault(
                str(row["email_uid"]),
                {
                    "email_uid": str(row["email_uid"]),
                    "message_key": hashlib.sha256(message_id.encode()).hexdigest() if message_id else "",
                    "attachments": [],
                },
            )
            if not row["is_inline"] or is_document_name(row["name"]):
                target["attachments"].append(
                    {
                        "attachment_index": int(row["attachment_index"]),
                        "name": str(row["name"] or ""),
                        "unresolved": row["failure_reason"] == "attachment_payload_unresolved",
                    }
                )
        return [target for target in targets.values() if any(a["unresolved"] for a in target["attachments"])]

    def attachment_stats(self) -> dict:
        """Aggregate attachment statistics: counts, sizes, type distribution."""
        row = self.conn.execute("SELECT COUNT(*) AS total, COALESCE(SUM(size), 0) AS total_size FROM attachments").fetchone()
        total_attachments = row["total"]
        total_size = row["total_size"]

        emails_with = self.conn.execute("SELECT COUNT(DISTINCT email_uid) AS cnt FROM attachments").fetchone()["cnt"]

        # Extension distribution - compute in Python for correct last-dot handling
        all_att_rows = self.conn.execute("SELECT name, COALESCE(size, 0) AS size FROM attachments").fetchall()
        ext_agg: dict[str, dict] = {}
        for r in all_att_rows:
            name = r["name"] or ""
            dot_pos = name.rfind(".")
            ext = name[dot_pos:].lower() if dot_pos > 0 else ""
            if ext not in ext_agg:
                ext_agg[ext] = {"count": 0, "total_size": 0}
            ext_agg[ext]["count"] += 1
            ext_agg[ext]["total_size"] += r["size"]
        by_extension = sorted(
            [{"extension": ext, "count": v["count"], "total_size": v["total_size"]} for ext, v in ext_agg.items()],
            key=lambda x: x["count"],
            reverse=True,
        )[:30]

        # Top filenames
        top_rows = self.conn.execute(
            "SELECT name, COUNT(*) AS cnt FROM attachments GROUP BY name ORDER BY cnt DESC LIMIT 20"
        ).fetchall()
        top_filenames = [{"name": r["name"], "count": r["cnt"]} for r in top_rows]

        return {
            "total_attachments": total_attachments,
            "total_size_bytes": total_size,
            "emails_with_attachments": emails_with,
            "by_extension": by_extension,
            "top_filenames": top_filenames,
        }

    def list_attachments(
        self,
        *,
        filename: str | None = None,
        extension: str | None = None,
        mime_type: str | None = None,
        sender: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """Browse attachments with optional filters. Joins with emails table."""
        from_clause = " FROM attachments a JOIN emails e ON a.email_uid = e.uid"
        conditions, params = _attachment_filter_conditions(filename, extension, mime_type)
        if sender:
            conditions.append("(e.sender_email LIKE ? ESCAPE '\\' OR e.sender_name LIKE ? ESCAPE '\\')")
            params.extend([f"%{_escape_like(sender)}%", f"%{_escape_like(sender)}%"])
        where_clause = (" WHERE " + " AND ".join(conditions)) if conditions else ""

        total = self.conn.execute("SELECT COUNT(*) AS cnt" + from_clause + where_clause, params).fetchone()["cnt"]

        rows = self.conn.execute(
            "SELECT a.name, a.mime_type, a.size, a.is_inline,"
            " a.email_uid, e.subject, e.sender_email, e.date"
            + from_clause
            + where_clause
            + " ORDER BY e.date DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return {
            "attachments": [dict(r) for r in rows],
            "total": total,
            "offset": offset,
            "limit": limit,
        }

    def search_emails_by_attachment(
        self,
        *,
        filename: str | None = None,
        extension: str | None = None,
        mime_type: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Find emails with matching attachments. Returns email rows + matching_attachments."""
        query = (
            "SELECT e.uid, e.subject, e.sender_email, e.sender_name, e.date, e.folder,"
            " GROUP_CONCAT(a.name, ', ') AS matching_attachments,"
            " COUNT(a.id) AS match_count"
            " FROM emails e JOIN attachments a ON e.uid = a.email_uid"
        )
        conditions, params = _attachment_filter_conditions(filename, extension, mime_type)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " GROUP BY e.uid ORDER BY e.date DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]
