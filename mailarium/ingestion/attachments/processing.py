"""Attachment extraction, evidence projection, and chunk emission for ingestion."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from typing import Any

from mailarium.model.attachment_identity import (
    ATTACHMENT_TEXT_NORMALIZATION_VERSION,
    ensure_attachment_identity,
    normalize_attachment_search_text,
)
from mailarium.model.attachment_profiles import TEXT_CUT_MARKER, dispatch_extension
from mailarium.model.attachment_surfaces import build_attachment_surfaces, primary_surface_payload

from ..context import IngestRuntime
from .extract import attachment_format_profile, attachment_ocr_available_for, attachment_supports_ocr, ocr_language


def _normalize_unprocessed_attachments(
    email,
    *,
    extraction_requested: bool,
) -> None:
    """Mark unprocessed attachment metadata rows as explicit payload failures."""
    if not extraction_requested:
        return
    attachments = getattr(email, "attachments", None) or []
    if not attachments or not bool(getattr(email, "has_attachments", False)):
        return
    payload_extraction_failed = bool(getattr(email, "_attachment_payload_extraction_failed", False))
    default_reason = "attachment_payload_extraction_failed" if payload_extraction_failed else "attachment_payload_unavailable"
    for att_i, attachment in enumerate(attachments):
        if not isinstance(attachment, dict):
            continue
        state = str(attachment.get("extraction_state") or "").strip()
        # "content_recovered" is the parser's note that bytes exist; left over, no extraction ever used them.
        if state and state != "content_recovered":
            continue
        filename = str(attachment.get("name") or f"attachment-{att_i}")
        attachment_id, content_sha256 = ensure_attachment_identity(attachment)
        _set_attachment_evidence(
            email,
            att_index=att_i,
            extraction_state="extraction_failed",
            evidence_strength="weak_reference",
            ocr_used=False,
            ocr_engine="",
            ocr_lang="",
            ocr_confidence=0.0,
            failure_reason=default_reason,
            text_preview="",
            extracted_text="",
            normalized_text="",
            text_normalization_version=0,
            text_source_path="",
            text_locator=_mailbox_attachment_locator(
                email_uid=str(getattr(email, "uid", "") or ""),
                att_index=att_i,
                filename=filename,
                extraction_state="extraction_failed",
                attachment_id=attachment_id,
                content_sha256=content_sha256,
            ),
            attachment_id=attachment_id,
            content_sha256=content_sha256,
            locator_version=2,
        )


def _has_payload_failure(row: Any) -> bool:
    """Return whether the parser recorded that an attachment has no payload in the export."""
    return (
        isinstance(row, dict)
        and row.get("extraction_state") in {"extraction_failed", "binary_only"}
        and bool(row.get("failure_reason"))
    )


def _indexed_attachment_contents(email: Any) -> list[tuple[int, str, bytes]]:
    """Pair each extracted payload with its true position in ``email.attachments``.

    ``attachment_contents`` omits attachments without a payload, so its own position is not the attachment
    index. Payloads match metadata rows by name in order, so duplicate names pair up first-to-first. Rows that the
    parser already marked as having no payload are left out.
    """
    attachments = getattr(email, "attachments", None) or []
    used = {index for index, row in enumerate(attachments) if _has_payload_failure(row)}
    indexed: list[tuple[int, str, bytes]] = []
    unmatched = 0
    for filename, content in getattr(email, "attachment_contents", None) or []:
        index = next(
            (i for i, row in enumerate(attachments) if i not in used and isinstance(row, dict) and row.get("name") == filename),
            None,
        )
        if index is None:
            # A payload without a metadata row gets a position past the rows, so it never overwrites another row.
            index = len(attachments) + unmatched
            unmatched += 1
        used.add(index)
        indexed.append((index, filename, content))
    return indexed


def _attachments_safe_for_stale_cleanup(email: Any) -> bool:
    """Return whether attachment payload extraction completed well enough for broad stale cleanup."""
    if bool(getattr(email, "_attachment_payload_extraction_failed", False)):
        return False
    attachments = getattr(email, "attachments", None) or []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue
        state = str(attachment.get("extraction_state") or "").strip().lower()
        reason = str(attachment.get("failure_reason") or "").strip().lower()
        if state == "extraction_failed" and reason in {
            "attachment_payload_unavailable",
            "attachment_payload_extraction_failed",
            # Its chunks may come from content recovered outside the export (an attachment overlay).
            "attachment_payload_unresolved",
        }:
            return False
    return True


def _set_attachment_evidence(
    email,
    *,
    att_index: int,
    **evidence: Any,
) -> None:
    """Persist attachment evidence semantics on the parsed email object."""
    attachments = getattr(email, "attachments", None) or []
    if 0 <= att_index < len(attachments):
        attachment = attachments[att_index]
        values = _attachment_evidence_values(evidence)
        attachment.update(values)
        attachment["surfaces"] = build_attachment_surfaces(
            attachment_id=attachment["attachment_id"],
            extracted_text=attachment["extracted_text"],
            normalized_text=attachment["normalized_text"],
            text_locator=attachment.get("text_locator") or {},
            extraction_state=attachment["extraction_state"],
            evidence_strength=attachment["evidence_strength"],
            ocr_used=bool(attachment["ocr_used"]),
            ocr_confidence=float(attachment["ocr_confidence"] or 0.0),
            surfaces=attachment.get("surfaces"),
        )


def _attachment_evidence_values(evidence: dict[str, Any]) -> dict[str, Any]:
    """Derive evidence strength, OCR use, and extraction state for an attachment."""
    defaults: dict[str, Any] = {
        "extraction_state": "",
        "evidence_strength": "",
        "ocr_used": False,
        "ocr_engine": "",
        "ocr_lang": "",
        "ocr_confidence": 0.0,
        "failure_reason": None,
        "text_preview": "",
        "extracted_text": "",
        "normalized_text": "",
        "text_normalization_version": 0,
        "text_source_path": "",
        "text_locator": {},
        "attachment_id": "",
        "content_sha256": "",
        "locator_version": 1,
    }
    values = defaults | evidence
    values["ocr_used"] = bool(values["ocr_used"])
    values["ocr_confidence"] = float(values["ocr_confidence"] or 0.0)
    values["text_normalization_version"] = int(values["text_normalization_version"] or 0)
    values["text_locator"] = dict(values["text_locator"] or {})
    values["attachment_id"] = str(values["attachment_id"] or "")
    values["content_sha256"] = str(values["content_sha256"] or "")
    values["locator_version"] = int(values["locator_version"] or 1)
    return values


def _attachment_text_preview(text: str, *, max_chars: int = 280) -> str:
    """Return a compact persisted preview for extracted attachment text."""
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def _mailbox_attachment_locator(
    *,
    email_uid: str,
    att_index: int,
    filename: str,
    extraction_state: str,
    attachment_id: str = "",
    content_sha256: str = "",
    extracted_text: str = "",
) -> dict[str, Any]:
    """Create a locator dictionary for a mailbox attachment.

    Extracts metadata from attachment text such as page numbers, sheet names,
    cell ranges, and archive member paths.

    Args:
        email_uid: The unique identifier of the parent email.
        att_index: The attachment index within the email.
        filename: The attachment filename.
        extraction_state: The state of text extraction (e.g., 'text_extracted', 'ocr_text_extracted').
        attachment_id: Optional attachment identifier.
        content_sha256: Optional SHA256 hash of attachment content.
        extracted_text: The extracted text from the attachment.

    Returns:
        A dictionary containing locator metadata for the attachment.
    """
    return {
        "kind": "mailbox_attachment",
        "locator_version": 2,
        "email_uid": email_uid,
        "attachment_index": att_index,
        "filename": filename,
        "attachment_id": str(attachment_id or ""),
        "content_sha256": str(content_sha256 or ""),
        "extraction_state": extraction_state,
        **_attachment_locator_details(extracted_text),
    }


_PAGE_MARKER_RE = re.compile(r"\[Page\s+(\d+)\]", re.IGNORECASE)
_SHEET_MARKER_RE = re.compile(r"\[Sheet:\s*([^\]]+)\]", re.IGNORECASE)
_MEMBER_MARKER_RE = re.compile(r"\[Member:\s*([^\]]+)\]", re.IGNORECASE)
_CELL_RANGE_RE = re.compile(r"\b([A-Z]{1,4}\d{1,7}\s*:\s*[A-Z]{1,4}\d{1,7})\b", re.IGNORECASE)


def _attachment_locator_details(extracted_text: str) -> dict[str, Any]:
    """Name the first page, sheet, cell range, and archive member marked in the text, and the last page.

    The page count stays empty when the text was cut, because the last marker is then not the last page.
    """
    text = str(extracted_text or "")
    pages = [int(match) for match in _PAGE_MARKER_RE.findall(text)]
    return {
        "page_number": min(pages) if pages else None,
        "page_count": max(pages) if pages and TEXT_CUT_MARKER not in text else None,
        "sheet_name": _first_marker(_SHEET_MARKER_RE, text),
        "cell_range": _first_marker(_CELL_RANGE_RE, text).replace(" ", ""),
        "archive_member_path": _first_marker(_MEMBER_MARKER_RE, text),
    }


def _first_marker(pattern: re.Pattern[str], text: str) -> str:
    """Return the value of the first marker in the text, or an empty string."""
    match = pattern.search(text)
    return str(match.group(1) if match else "").strip()


def _apply_chunk_locators(chunks: list[Any], text: str, locator: dict[str, Any]) -> None:
    """Point each chunk's locator to the page, sheet, and archive member where the chunk starts."""
    markers = {
        name: [(match.start(), match.group(1).strip()) for match in pattern.finditer(text)]
        for name, pattern in (
            ("archive_member_path", _MEMBER_MARKER_RE),
            ("page_number", _PAGE_MARKER_RE),
            ("sheet_name", _SHEET_MARKER_RE),
        )
    }
    if not any(markers.values()):
        return
    for chunk in chunks:
        start, end = int(chunk.metadata["char_start"]), int(chunk.metadata["char_end"])
        member_start, member = _marker_for_span(markers["archive_member_path"], start, end)
        _page_start, page = _marker_for_span(markers["page_number"], start, end, after=member_start)
        _sheet_start, sheet = _marker_for_span(markers["sheet_name"], start, end, after=member_start)
        chunk_locator = locator | {
            "page_number": int(page) if page else None,
            "sheet_name": sheet,
            "cell_range": _first_marker(_CELL_RANGE_RE, text[start:end]).replace(" ", ""),
            "archive_member_path": member,
        }
        chunk.metadata["surface_locator_json"] = json.dumps(chunk_locator, ensure_ascii=False, sort_keys=True)


def _marker_for_span(markers: list[tuple[int, str]], start: int, end: int, *, after: int = 0) -> tuple[int, str]:
    """Return the last marker at or before *start*, else the first one inside the span.

    Markers before *after* belong to an earlier archive member. An empty span lies in the normalized search text
    behind the extracted text, whose positions are unknown.
    """
    if start >= end:
        return 0, ""
    usable = [marker for marker in markers if after <= marker[0] < end]
    before = [marker for marker in usable if marker[0] <= start]
    return before[-1] if before else next(iter(usable), (0, ""))


def _is_locator_rich(locator: dict[str, Any]) -> bool:
    """Check if a locator dictionary contains meaningful metadata.

    Args:
        locator: A dictionary containing locator metadata.

    Returns:
        True if any of page_number, sheet_name, cell_range, or archive_member_path
        contain non-empty/non-zero values.
    """
    for key in ("page_number", "sheet_name", "cell_range", "archive_member_path"):
        value = locator.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, int) and value > 0:
            return True
    return False


def _looks_like_weak_language_signal(text: str) -> bool:
    """Determine if extracted text appears to be a weak language signal.

    Text is considered weak if it has fewer than 4 tokens total, or fewer than
    3 alphabetic tokens.

    Args:
        text: The text to evaluate.

    Returns:
        True if the text appears to be a weak language signal.
    """
    tokens = [token for token in re.split(r"\s+", str(text or "").strip()) if token]
    if len(tokens) < 4:
        return True
    alpha_tokens = [token for token in tokens if re.search(r"[A-Za-zÄÖÜäöüß]", token)]
    return len(alpha_tokens) < 3


def _textless_attachment_state_with_ocr(
    *,
    filename: str,
    mime_type: str,
    ocr_attempted: bool,
    ocr_available: bool,
) -> tuple[str, str]:
    """Determine attachment state for textless attachments considering OCR availability.

    Args:
        filename: The attachment filename.
        mime_type: The MIME type of the attachment.
        ocr_attempted: Whether OCR was attempted on the attachment.
        ocr_available: Whether OCR is available for this attachment type.

    Returns:
        A tuple of (extraction_state, failure_reason) for the attachment.
    """
    profile = attachment_format_profile(
        filename=filename,
        mime_type=mime_type,
        extraction_state="binary_only",
        evidence_strength="weak_reference",
        ocr_used=False,
        text_available=False,
    )
    if attachment_supports_ocr(filename, mime_type=mime_type):
        if ocr_attempted and ocr_available:
            return "ocr_failed", "ocr_failed"
        return "binary_only", "no_text_extracted_ocr_not_available"
    support_level = str(profile.get("support_level") or "")
    if support_level == "unsupported":
        return "unsupported", str(profile.get("degrade_reason") or "unsupported_format")
    return "binary_only", "no_text_extracted"


def _attachment_surface(runtime: IngestRuntime, email: Any, att_index: int) -> dict[str, Any]:
    """Create a normalized attachment surface from extraction output."""
    attachments = getattr(email, "attachments", None) or []
    record = attachments[att_index] if 0 <= att_index < len(attachments) else {}
    surfaces = record.get("surfaces") if isinstance(record, dict) else []
    for surface in surfaces if isinstance(surfaces, list) else []:
        if isinstance(surface, dict):
            kind = str(surface.get("surface_kind") or "reference_only")
            runtime.surface_mix[kind] = runtime.surface_mix.get(kind, 0) + 1
    primary = primary_surface_payload(surfaces)
    locator = primary.get("locator") if isinstance(primary, dict) else {}
    runtime.counters.locator_rich += int(isinstance(locator, dict) and _is_locator_rich(locator))
    return primary


def _record_attachment_identity(runtime: IngestRuntime, content_sha256: str) -> None:
    """Store stable attachment identity fields on the email and surface metadata."""
    runtime.counters.attachments_seen += 1
    if not content_sha256:
        return
    if content_sha256 in runtime.content_hashes:
        runtime.counters.duplicate_content += 1
    else:
        runtime.content_hashes.add(content_sha256)


def _image_chunk_metadata(
    email: Any,
    email_dict: dict[str, Any],
    filename: str,
    att_index: int,
    identity: tuple[str, str],
    surface: dict[str, Any],
    text_found: bool,
) -> dict[str, Any]:
    """Build locator and extraction metadata for an image embedding chunk."""
    locator = surface.get("locator") if isinstance(surface.get("locator"), dict) else {}
    return _attachment_parent_metadata(email, email_dict) | {
        "chunk_type": "image",
        "candidate_kind": "attachment",
        "is_attachment": "True",
        "filename": filename,
        "attachment_name": filename,
        "attachment_filename": filename,
        "attachment_type": filename.rsplit(".", 1)[-1].lower() if "." in filename else "",
        "attachment_id": identity[0],
        "content_sha256": identity[1],
        "extraction_state": "image_embedding_only",
        "evidence_strength": "weak_reference",
        "ocr_used": "False",
        "failure_reason": "" if text_found else "no_text_extracted",
        "source_scope": "attachment_text",
        "segment_ordinal": str(att_index),
        "surface_id": str(surface.get("surface_id") or ""),
        "surface_kind": str(surface.get("surface_kind") or "reference_only"),
        "origin_kind": str(surface.get("origin_kind") or "reference"),
        "surface_locator_json": json.dumps(locator, ensure_ascii=False),
    }


def _image_embedding(runtime: IngestRuntime, filename: str, content: bytes, mime_type: str) -> list[float] | None:
    """Embed a supported image when image embedding is enabled."""
    if not (runtime.image_embedder and runtime.image_matcher and runtime.embedder and runtime.image_matcher(filename, mime_type)):
        return None
    # The embedder recognizes images by name, so an image known by MIME type only gets its extension here.
    name = filename if runtime.image_matcher(filename) else f"{filename}{dispatch_extension(filename, mime_type)}"
    return runtime.image_embedder(name, content) or None


def _queue_image_chunk(
    runtime: IngestRuntime,
    email: Any,
    email_dict: dict[str, Any],
    att_index: int,
    filename: str,
    identity: tuple[str, str],
    surface: dict[str, Any],
    embedding: list[float],
    text_found: bool,
) -> None:
    """Queue the image vector of an attachment next to any text chunks."""
    from mailarium.model.chunks import EmailChunk

    runtime.pending_chunks.append(
        EmailChunk(
            uid=email.uid,
            chunk_id=f"{email.uid}__img_{att_index}",
            text=f"[Image attachment: {filename}]",
            metadata=_image_chunk_metadata(email, email_dict, filename, att_index, identity, surface, text_found),
            embedding=embedding,
        )
    )
    runtime.counters.chunks += 1
    runtime.counters.image_embeddings += 1


type _ExtractionResult = tuple[str | None, str | None, bool]


class _ExtractionCache:
    """Remember the extraction results of recent payloads, bounded by entries and by total characters."""

    def __init__(self, max_entries: int = 1000, max_chars: int = 5_000_000) -> None:
        self.max_entries = max_entries
        self.max_chars = max_chars
        self._results: OrderedDict[tuple[str, str], _ExtractionResult] = OrderedDict()
        self._chars = 0

    def get(self, key: tuple[str, str]) -> _ExtractionResult | None:
        """Return a stored result and mark it as recently used."""
        if key in self._results:
            self._results.move_to_end(key)
        return self._results.get(key)

    def put(self, key: tuple[str, str], result: _ExtractionResult) -> None:
        """Store a result under a new key and drop the least recently used ones beyond the limits."""
        self._results[key] = result
        self._chars += len(result[0] or "")
        while len(self._results) > self.max_entries or self._chars > self.max_chars:
            _key, (text, _reason, _ocr_used) = self._results.popitem(last=False)
            self._chars -= len(text or "")


def _extraction_cache(runtime: Any) -> _ExtractionCache:
    """Return the cache that belongs to one ingest or reprocessing run."""
    cache = getattr(runtime, "_extraction_cache", None)
    if cache is None:
        cache = runtime._extraction_cache = _ExtractionCache()
    return cache


def _extract_attachment_text(
    runtime: IngestRuntime,
    filename: str,
    content: bytes,
    mime_type: str,
    content_sha256: str = "",
) -> _ExtractionResult:
    """Return text, failure reason, and OCR use, extracting identical content only once per run."""
    cache = _extraction_cache(runtime)
    key = (content_sha256, dispatch_extension(filename, mime_type))
    result = cache.get(key) if content_sha256 else None
    if result is None:
        result = _run_attachment_extractors(runtime, filename, content, mime_type)
        if content_sha256:
            cache.put(key, result)
    return result


def _run_attachment_extractors(runtime: IngestRuntime, filename: str, content: bytes, mime_type: str) -> _ExtractionResult:
    """Run text extraction, then OCR when it found nothing."""
    text, failure_reason = runtime.attachment_extractor(filename, content, mime_type=mime_type)
    ocr_used = False
    if not text and runtime.attachment_ocr_extractor:
        ocr_text = runtime.attachment_ocr_extractor(filename, content, mime_type=mime_type)
        if ocr_text:
            text, ocr_used = ocr_text, True
    return text, failure_reason, ocr_used


def _persist_attachment_text(
    runtime: IngestRuntime,
    email: Any,
    att_index: int,
    filename: str,
    identity: tuple[str, str],
    text: str,
    ocr_used: bool,
) -> tuple[str, str, dict[str, Any]]:
    """Persist attachment text while preserving the invariants of email ingestion."""
    state = runtime.classify_text_state(filename, text, ocr_used=ocr_used)
    normalized = _set_extracted_attachment_text_evidence(
        email,
        att_index=att_index,
        filename=filename,
        attachment_id=identity[0],
        content_sha256=identity[1],
        text=text,
        state=state,
        ocr_used=ocr_used,
    )
    runtime.counters.weak_language += int(_looks_like_weak_language_signal(text))
    runtime.counters.ocr_only += int(ocr_used and state == "ocr_text_extracted")
    return normalized, state, _attachment_surface(runtime, email, att_index)


def _set_extracted_attachment_text_evidence(
    email: Any,
    *,
    att_index: int,
    filename: str,
    attachment_id: str,
    content_sha256: str,
    text: str,
    state: str,
    ocr_used: bool,
) -> str:
    """Persist extracted text and its provenance on an attachment, then return normalized text."""
    normalized = normalize_attachment_search_text(text)
    _set_attachment_evidence(
        email,
        att_index=att_index,
        extraction_state=state,
        evidence_strength="strong_text",
        ocr_used=ocr_used,
        ocr_engine="tesseract" if ocr_used else "",
        ocr_lang=ocr_language() if ocr_used else "",
        failure_reason=None,
        text_preview=_attachment_text_preview(text),
        extracted_text=text,
        normalized_text=normalized,
        text_normalization_version=ATTACHMENT_TEXT_NORMALIZATION_VERSION if normalized else 0,
        text_source_path=f"attachment://{email.uid}/{att_index}/{filename}",
        text_locator=_mailbox_attachment_locator(
            email_uid=email.uid,
            att_index=att_index,
            filename=filename,
            extraction_state=state,
            attachment_id=attachment_id,
            content_sha256=content_sha256,
            extracted_text=text,
        ),
        attachment_id=attachment_id,
        content_sha256=content_sha256,
        locator_version=2,
    )
    return normalized


def _attachment_parent_metadata(email: Any, email_dict: dict[str, Any]) -> dict[str, Any]:
    """Collect email and attachment identity fields shared by attachment chunks."""
    return {
        "uid": email.uid,
        "subject": email_dict.get("subject", ""),
        "sender_name": email_dict.get("sender_name", ""),
        "sender_email": email_dict.get("sender_email", ""),
        "date": email_dict.get("date", ""),
        "folder": email_dict.get("folder", ""),
    }


def _chunk_attachment_text(
    runtime: IngestRuntime,
    email: Any,
    email_dict: dict[str, Any],
    att_index: int,
    filename: str,
    identity: tuple[str, str],
    text: str,
    normalized: str,
    state: str,
    ocr_used: bool,
    surface: dict[str, Any],
) -> list[Any]:
    """Split extracted attachment text and attach parent provenance metadata."""
    locator = surface.get("locator") if isinstance(surface.get("locator"), dict) else {}
    chunks = runtime.dependencies.chunk_attachment(
        email_uid=email.uid,
        filename=filename,
        text=text,
        normalized_text=normalized,
        parent_metadata=_attachment_parent_metadata(email, email_dict),
        att_index=att_index,
        attachment_id=identity[0],
        content_sha256=identity[1],
        extraction_state=state,
        evidence_strength="strong_text",
        ocr_used=ocr_used,
        failure_reason=None,
        surface_id=str(surface.get("surface_id") or ""),
        surface_kind=str(surface.get("surface_kind") or "verbatim"),
        surface_origin_kind=str(surface.get("origin_kind") or "native"),
        surface_locator=locator,
        surface_ocr_confidence=float(surface.get("ocr_confidence") or 0.0),
    )
    _apply_chunk_locators(chunks, text, locator or {})
    return chunks


def _persist_attachment_failure(
    runtime: IngestRuntime,
    email: Any,
    att_index: int,
    filename: str,
    mime_type: str,
    identity: tuple[str, str],
    extraction_reason: str | None,
    image_embedded: bool,
) -> dict[str, Any]:
    """Persist attachment failure while preserving the invariants of email ingestion."""
    if extraction_reason:
        state, reason = "extraction_failed", extraction_reason
    else:
        state, reason = _textless_attachment_state_with_ocr(
            filename=filename,
            mime_type=mime_type,
            ocr_attempted=bool(runtime.attachment_ocr_extractor),
            ocr_available=attachment_ocr_available_for(filename, mime_type=mime_type),
        )
    if image_embedded:
        state = "image_embedding_only"
    _set_attachment_evidence(
        email,
        att_index=att_index,
        extraction_state=state,
        evidence_strength="weak_reference",
        ocr_used=False,
        failure_reason=reason,
        text_locator=_mailbox_attachment_locator(
            email_uid=email.uid,
            att_index=att_index,
            filename=filename,
            extraction_state=state,
            attachment_id=identity[0],
            content_sha256=identity[1],
        ),
        attachment_id=identity[0],
        content_sha256=identity[1],
        locator_version=2,
    )
    surface = _attachment_surface(runtime, email, att_index)
    if image_embedded:
        return surface
    profile = attachment_format_profile(
        filename=filename,
        mime_type=mime_type,
        extraction_state=state,
        evidence_strength="weak_reference",
        ocr_used=False,
        text_available=False,
    )
    key = str(profile.get("format_id") or filename.rsplit(".", 1)[-1].lower() or "unknown")
    runtime.format_failures[key] = runtime.format_failures.get(key, 0) + 1
    return surface


def _process_attachment(
    runtime: IngestRuntime,
    email: Any,
    email_dict: dict[str, Any],
    att_index: int,
    filename: str,
    content: bytes,
) -> tuple[int, int]:
    """Embed images, extract text, record the outcome, and queue the resulting attachment chunks."""
    attachments = getattr(email, "attachments", None) or []
    metadata = attachments[att_index] if 0 <= att_index < len(attachments) else {}
    mime_type = str((metadata or {}).get("mime_type") or "")
    identity = ensure_attachment_identity(metadata, content_bytes=content)
    _record_attachment_identity(runtime, identity[1])
    embedding = _image_embedding(runtime, filename, content, mime_type)
    text, extraction_reason, ocr_used = _extract_attachment_text(runtime, filename, content, mime_type, identity[1])
    chunks: list[Any] = []
    if text:
        normalized, state, surface = _persist_attachment_text(runtime, email, att_index, filename, identity, text, ocr_used)
        chunks = _chunk_attachment_text(
            runtime, email, email_dict, att_index, filename, identity, text, normalized, state, ocr_used, surface
        )
    else:
        surface = _persist_attachment_failure(
            runtime, email, att_index, filename, mime_type, identity, extraction_reason, embedding is not None
        )
    runtime.counters.chunks += len(chunks)
    runtime.counters.attachment_chunks += len(chunks)
    if runtime.embedder:
        runtime.pending_chunks.extend(chunks)
    if embedding is not None:
        _queue_image_chunk(runtime, email, email_dict, att_index, filename, identity, surface, embedding, bool(text))
    return len(chunks), int(embedding is not None)
