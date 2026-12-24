"""Rebuild text chunks from stored messages, identical to the chunks an ingest creates."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase


def stored_text_chunks(email_db: ArchiveDatabase, uid: str) -> list[Any]:
    """Rebuild all text chunks of one stored email; an empty body yields only attachment-text chunks."""
    email_dict = email_db.queries.get_email_for_reembed(uid)
    if email_dict is not None:
        return stored_message_chunks(uid, email_dict)
    return stored_attachment_chunks(email_db, uid)


def stored_attachment_chunks(email_db: ArchiveDatabase, uid: str) -> list[Any]:
    """Rebuild only the attachment-text chunks of one stored email."""
    email_dict = email_db.queries.get_email_for_reembed(uid, require_body=False)
    return _stored_attachment_chunks(uid, email_dict) if email_dict is not None else []


def stored_message_chunks(uid: str, email_dict: dict[str, Any]) -> list[Any]:
    """Rebuild body, quoted-context, and attachment-text chunks from one stored email."""
    from .chunker import _chunk_forensic_email_surface, chunk_email

    return [
        *chunk_email(email_dict),
        *_chunk_forensic_email_surface(email_dict),
        *_stored_attachment_chunks(uid, email_dict),
    ]


def _stored_attachment_chunks(uid: str, email_dict: dict[str, Any]) -> list[Any]:
    """Rebuild ingest-identical attachment-text chunks from every stored attachment row that carries text."""
    from mailarium.model.attachment_surfaces import primary_surface_payload

    from .attachments.processing import _apply_chunk_locators, _attachment_parent_metadata
    from .chunker import chunk_attachment

    parent_metadata = _attachment_parent_metadata(SimpleNamespace(uid=uid), email_dict)
    chunks: list[Any] = []
    for position, attachment in enumerate(email_dict.get("attachments") or []):
        text = str(attachment.get("extracted_text") or "")
        # OLM ingest stores text only for strong_text rows; EWS sync chunks any stored text, unlabelled or not.
        if not text.strip():
            continue
        locator_index = (attachment.get("text_locator") or {}).get("attachment_index")
        surface = primary_surface_payload(attachment.get("surfaces"))
        surface_locator = dict(surface.get("locator") or {}) if isinstance(surface.get("locator"), dict) else {}
        attachment_chunks = chunk_attachment(
            email_uid=uid,
            filename=str(attachment.get("name") or ""),
            text=text,
            normalized_text=str(attachment.get("normalized_text") or ""),
            parent_metadata=parent_metadata,
            att_index=locator_index if isinstance(locator_index, int) else position,
            attachment_id=str(attachment.get("attachment_id") or ""),
            content_sha256=str(attachment.get("content_sha256") or ""),
            extraction_state=str(attachment.get("extraction_state") or ""),
            evidence_strength=str(attachment.get("evidence_strength") or "strong_text"),
            ocr_used=bool(attachment.get("ocr_used")),
            failure_reason=None,
            surface_id=str(surface.get("surface_id") or ""),
            surface_kind=str(surface.get("surface_kind") or "verbatim"),
            surface_origin_kind=str(surface.get("origin_kind") or "native"),
            surface_locator=surface_locator,
            surface_ocr_confidence=float(surface.get("ocr_confidence") or 0.0),
        )
        _apply_chunk_locators(attachment_chunks, text, surface_locator)
        chunks.extend(attachment_chunks)
    return chunks
