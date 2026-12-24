"""Attachment source-format and extraction-quality profiles."""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"})

"""Image attachment extensions shared by ingestion and retrieval adapters."""


TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".csv",
        ".log",
        ".md",
        ".json",
        ".xml",
        ".yaml",
        ".yml",
        ".ini",
        ".cfg",
        ".conf",
        ".tsv",
        ".rst",
        ".ics",
        ".ical",
        ".vcs",
        ".rtf",
    }
)

SKIP_EXTENSIONS = frozenset(
    {
        ".msg",
        ".gz",
        ".tar",
        ".rar",
        ".7z",
        ".exe",
        ".dll",
        ".bin",
        ".dat",
        ".iso",
        ".gif",
        ".ico",
        ".svg",
        ".mp3",
        ".mp4",
        ".wav",
        ".avi",
        ".mov",
        ".mkv",
        ".flac",
        ".ppt",
    }
)

_MIME_EXTENSION_MAP = {
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "application/json": ".json",
    "text/xml": ".xml",
    "application/xml": ".xml",
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "text/calendar": ".ics",
    "application/ics": ".ics",
    "application/rtf": ".rtf",
    "text/rtf": ".rtf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.text": ".odt",
    "message/rfc822": ".eml",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/webp": ".webp",
}

_RICH_FORMAT_EXTENSIONS = frozenset(
    {".html", ".htm", ".pdf", ".docx", ".pptx", ".xlsx", ".xlsm", ".xls", ".ods", ".odt", ".doc", ".eml", ".zip"}
)
_KNOWN_EXTENSIONS = TEXT_EXTENSIONS | SKIP_EXTENSIONS | IMAGE_EXTENSIONS | _RICH_FORMAT_EXTENSIONS
_MIME_OVERRIDE_EXTENSIONS = frozenset({"", ".bin", ".dat"})


def is_document_name(name: str | None) -> bool:
    """True for a named file that is not a picture.

    Mail clients flag any attachment with a Content-ID as inline, so "inline" alone does not mean an embedded image.
    """
    text = str(name or "")
    return bool(PurePosixPath(text).suffix) and not (mimetypes.guess_type(text)[0] or "").startswith("image/")


_ARCHIVE_EXTENSIONS = frozenset({".zip", ".gz", ".tar", ".rar", ".7z"})
_TRANSCRIPT_TEXT_EXTENSIONS = frozenset(
    {".txt", ".md", ".log", ".json", ".xml", ".yaml", ".yml", ".rst", ".ini", ".cfg", ".conf"}
)
_HTML_EXTENSIONS = frozenset({".html", ".htm"})
_SPREADSHEET_EXTENSIONS = frozenset({".csv", ".tsv", ".xlsx", ".xls", ".xlsm", ".ods"})
_LEGACY_OFFICE_EXTENSIONS = frozenset({".doc", ".xls"})
_LEGACY_OFFICE_REASON = "legacy_binary_printable_text_only"
_CALENDAR_EXTENSIONS = frozenset({".ics", ".ical", ".vcs"})


@dataclass(frozen=True)
class _ProfileDefinition:
    """Immutable inputs used to build one stable format-profile payload."""

    format_id: str
    family: str
    label: str
    handling_mode: str
    support_level: str
    lossiness: str
    manual_review_required: bool
    degrade_reason: str = ""
    limitations: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        """Return the public dictionary representation expected by downstream code."""
        return {
            "format_id": self.format_id,
            "format_family": self.family,
            "format_label": self.label,
            "handling_mode": self.handling_mode,
            "support_level": self.support_level,
            "lossiness": self.lossiness,
            "manual_review_required": self.manual_review_required,
            "degrade_reason": self.degrade_reason,
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class _DegradableProfileDefinition:
    """Format-specific defaults and fallback details for degradable formats."""

    profile: _ProfileDefinition
    degraded_handling_mode: str
    fallback_reason: str
    fallback_limitation: str


@dataclass(frozen=True)
class _QualityInputs:
    """Normalized values used to select one extraction-quality update."""

    strength: str
    state: str
    ocr_used: bool
    manual_review_required: bool
    support_level: Any
    printable_text_only: bool = False


_DEGRADABLE_PROFILE_DEFINITIONS = {
    "docx": _DegradableProfileDefinition(
        _ProfileDefinition(
            "docx_document", "word_processing", "DOCX document", "native_docx_text_extraction", "supported", "low", False
        ),
        "reference_only_document",
        "docx_text_not_available",
        "The DOCX exists, but reliable extracted text is not currently available.",
    ),
    "portable": _DegradableProfileDefinition(
        _ProfileDefinition(
            "portable_word_processing_document",
            "word_processing",
            "Portable word-processing document",
            "document_text_extraction_or_plain_text_fallback",
            "degraded_supported",
            "medium",
            False,
            "legacy_or_portable_word_processor_structure_flattened",
            ("Richer layout and tracked-change context may be flattened during extraction.",),
        ),
        "reference_only_document",
        "portable_document_text_not_available",
        "The document exists, but reliable extracted text is not currently available.",
    ),
    "spreadsheet": _DegradableProfileDefinition(
        _ProfileDefinition(
            "spreadsheet_export",
            "spreadsheet",
            "Spreadsheet or time export",
            "flattened_tabular_text",
            "degraded_supported",
            "medium",
            False,
            "sheet_structure_flattened_to_text",
            ("Cell formulas, formatting, and workbook structure are flattened into plain text.",),
        ),
        "reference_only_spreadsheet",
        "spreadsheet_text_not_available",
        "Structured spreadsheet content could not be rendered into usable text.",
    ),
    "calendar": _DegradableProfileDefinition(
        _ProfileDefinition(
            "calendar_file",
            "calendar",
            "Calendar file",
            "calendar_text_flattened",
            "degraded_supported",
            "medium",
            False,
            "calendar_structure_flattened_to_text",
            ("Calendar fields remain readable, but recurrence and richer calendar semantics are flattened.",),
        ),
        "reference_only_calendar",
        "calendar_text_not_available",
        "Calendar metadata is not currently recoverable as reliable text.",
    ),
    "text": _DegradableProfileDefinition(
        _ProfileDefinition(
            "transcript_text_bundle",
            "text_bundle",
            "Transcript-like text bundle",
            "plain_text_ingestion",
            "supported",
            "low",
            False,
        ),
        "reference_only_document",
        "text_not_available",
        "The text file is listed, but its content is not currently available.",
    ),
    "html": _DegradableProfileDefinition(
        _ProfileDefinition(
            "html_document",
            "text_bundle",
            "HTML document",
            "html_text_extraction",
            "supported",
            "medium",
            False,
            "html_layout_flattened_to_text",
            ("Page layout, images, and styling are flattened to text.",),
        ),
        "reference_only_document",
        "html_text_not_available",
        "The HTML file is listed, but its content is not currently available.",
    ),
    "presentation": _DegradableProfileDefinition(
        _ProfileDefinition(
            "presentation_document",
            "presentation",
            "Presentation deck",
            "slide_text_extraction",
            "degraded_supported",
            "medium",
            False,
            "slide_layout_and_visual_context_flattened",
            ("Slide layout and visual emphasis are flattened to text.",),
        ),
        "reference_only_presentation",
        "presentation_text_not_available",
        "The presentation exists, but reliable extracted text is not currently available.",
    ),
}

_NATIVE_PDF_PROFILE = _ProfileDefinition(
    "pdf_document", "pdf", "PDF document", "native_pdf_text_extraction", "supported", "low", False
)
_SCANNED_PDF_PROFILE = _ProfileDefinition(
    "scanned_pdf",
    "pdf",
    "Scanned PDF",
    "ocr_recovered_text",
    "degraded_supported",
    "medium",
    True,
    "ocr_required_for_scanned_pdf",
    (
        "Text depends on OCR recovery rather than native PDF text.",
        "Fine wording and page placement should be checked against the original PDF.",
    ),
)
_SIDECAR_PDF_PROFILE = _ProfileDefinition(
    "pdf_sidecar_transcript",
    "pdf",
    "PDF with sidecar transcript",
    "sidecar_transcript_text",
    "degraded_supported",
    "medium",
    True,
    "pdf_text_recovered_from_sidecar_transcript",
    (
        "Text came from a sidecar transcript rather than direct PDF extraction.",
        "The sidecar transcript should be checked against the original PDF before exact wording is relied on.",
    ),
)
_OCR_POOR_PDF_PROFILE = _ProfileDefinition(
    "ocr_poor_pdf",
    "pdf",
    "OCR-poor PDF",
    "reference_only_after_ocr_failure",
    "reference_only",
    "high",
    True,
    "ocr_failed_for_pdf",
    (
        "No reliable extracted PDF text is available.",
        "The original PDF must be reviewed manually before it can support serious legal outputs.",
    ),
)


def _get_extension(filename: str) -> str:
    """Return the lowercase filename suffix used for format dispatch."""
    dot_pos = filename.rfind(".")
    if dot_pos == -1:
        return ""
    return filename[dot_pos:].lower()


def dispatch_extension(filename: str, mime_type: str | None = None) -> str:
    """Return the extension that decides how an attachment is extracted, recognized with OCR, and described.

    Args:
        filename: The filename to check.
        mime_type: Optional MIME type, used when the filename has no extension that names a known format.

    Returns:
        The determined extension string.
    """
    ext = _get_extension(filename)
    normalized_mime = str(mime_type or "").split(";", 1)[0].strip().lower()
    mime_ext = _MIME_EXTENSION_MAP.get(normalized_mime, "")
    if mime_ext and (ext in _MIME_OVERRIDE_EXTENSIONS or ext not in _KNOWN_EXTENSIONS):
        return mime_ext
    return ext


TEXT_CUT_MARKER = "[... content truncated ...]"
OCR_PAGES_CUT_MARKER = "[... OCR stopped at the page limit; later pages were not read ...]"
ARCHIVE_MEMBERS_CUT_MARKER = "[... archive member limit reached; members not read: {count} ...]"
PAGES_WITHOUT_TEXT_MARKER = "[... pages without readable text, possibly scans: {pages} ...]"
MEMBER_NOT_READ_MARKER = "(not read: {reason})"
_CUT_LIMITATIONS = (
    (TEXT_CUT_MARKER, "The text was cut at the extraction limit; the rest of the file is not searchable."),
    (OCR_PAGES_CUT_MARKER, "Only the first pages were read with OCR; later pages are not searchable."),
    (
        ARCHIVE_MEMBERS_CUT_MARKER.partition("{")[0],
        "Only the first archive members were read; later members are neither listed nor searchable.",
    ),
    (PAGES_WITHOUT_TEXT_MARKER.partition("{")[0], "Some pages gave no text, for example because they are scans."),
    (MEMBER_NOT_READ_MARKER.partition("{")[0], "Some archive members are listed but could not be read."),
)


def pages_without_text(pages: list[int]) -> str:
    """Return the marker that names pages whose text could not be read; long lists are cut."""
    shown = ", ".join(map(str, pages[:20])) + (f" and {len(pages) - 20} more" if len(pages) > 20 else "")
    return PAGES_WITHOUT_TEXT_MARKER.format(pages=shown)


def cut_limitations(extracted_text: str) -> list[str]:
    """Return a limitation for every extraction cut that is marked in the text."""
    return [limitation for marker, limitation in _CUT_LIMITATIONS if marker in extracted_text]


# "no_text" is what the Exchange sync stores.
_TEXTLESS_STATES = frozenset({"binary_only", "extraction_failed", "no_text", "unsupported"})


def _is_degraded(normalized_state: str, normalized_strength: str) -> bool:
    """Return True when the attachment has no usable extracted text."""
    return normalized_state in _TEXTLESS_STATES or normalized_strength in {"weak_reference", "reference_only"}


def _apply_degraded_reference(
    profile: dict[str, Any],
    *,
    handling_mode: str,
    degrade_reason: str,
    limitations: list[str],
) -> None:
    """Mark a format profile as degraded reference-only when text is unavailable."""
    profile.update(
        {
            "handling_mode": handling_mode,
            "support_level": "reference_only",
            "lossiness": "high",
            "manual_review_required": True,
            "degrade_reason": degrade_reason,
            "limitations": limitations,
        }
    )


def attachment_format_profile(
    *,
    filename: str,
    mime_type: str = "",
    extraction_state: str = "",
    evidence_strength: str = "",
    ocr_used: bool = False,
    text_available: bool = False,
) -> dict[str, Any]:
    """Return a stable source-format ingestion profile for one attachment."""
    ext = dispatch_extension(filename, mime_type)
    # A known extension decides alone, as it does during extraction.
    normalized_mime = "" if ext in _KNOWN_EXTENSIONS else str(mime_type or "").strip().lower()
    normalized_state = str(extraction_state or "").strip().lower()
    normalized_strength = str(evidence_strength or "").strip().lower()

    handler = _format_profile_handler(ext, normalized_mime)
    profile = handler(normalized_state, normalized_strength, ocr_used, text_available)
    if ext in _LEGACY_OFFICE_EXTENSIONS and profile["support_level"] == "degraded_supported":
        _apply_legacy_office_fallback(profile)
    return profile


def _apply_legacy_office_fallback(profile: dict[str, Any]) -> None:
    """Mark text that was filtered out of a binary Office file as incomplete."""
    limitation = "Only printable character runs were recovered from the binary file; words can be missing or out of order."
    profile["manual_review_required"] = True
    profile["degrade_reason"] = _LEGACY_OFFICE_REASON
    profile["limitations"] = [*profile["limitations"], limitation]


def _format_profile_handler(ext: str, mime_type: str):
    """Select the first format-profile builder matching extension or MIME type."""
    for matches, handler in _FORMAT_PROFILE_HANDLERS:
        if matches(ext, mime_type):
            return handler
    return _other_handler


def _is_pdf_format(ext: str, mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies a PDF attachment."""
    return ext == ".pdf" or "application/pdf" in mime_type


def _is_docx_format(ext: str, mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies a Word document."""
    return ext == ".docx" or "wordprocessingml.document" in mime_type


def _is_spreadsheet_format(ext: str, mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies a spreadsheet attachment."""
    return ext in _SPREADSHEET_EXTENSIONS or "spreadsheetml.sheet" in mime_type


def _is_calendar_format(ext: str, mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies an iCalendar attachment."""
    return ext in _CALENDAR_EXTENSIONS or "text/calendar" in mime_type


def _is_email_format(ext: str, mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies an embedded email."""
    return ext == ".eml" or "message/rfc822" in mime_type


def _is_image_format(ext: str, _mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies an image attachment."""
    return ext in IMAGE_EXTENSIONS


def _is_transcript_text_format(ext: str, _mime_type: str) -> bool:
    """Return whether an attachment is a transcript-style plain-text format."""
    return ext in _TRANSCRIPT_TEXT_EXTENSIONS


def _is_html_format(ext: str, _mime_type: str) -> bool:
    """Return whether an attachment is an HTML page."""
    return ext in _HTML_EXTENSIONS


def _is_archive_format(ext: str, _mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies an archive."""
    return ext in _ARCHIVE_EXTENSIONS


def _is_presentation_format(ext: str, _mime_type: str) -> bool:
    """Return whether an extension or MIME type identifies a presentation."""
    return ext == ".pptx"


def _docx_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return the DOCX capability profile for the observed extraction state."""
    return _degradable_profile("docx", state, strength)


def _pdf_handler(state: str, strength: str, ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return the PDF profile, distinguishing native text, OCR recovery, and failure."""
    return _pdf_profile(state, strength, ocr_used)


def _portable_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return the capability profile for portable word-processing formats."""
    return _degradable_profile("portable", state, strength)


def _spreadsheet_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return spreadsheet support details for the observed extraction state."""
    return _degradable_profile("spreadsheet", state, strength)


def _calendar_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return calendar support details, including structured-field expectations."""
    return _degradable_profile("calendar", state, strength)


def _image_handler(state: str, _strength: str, ocr_used: bool, text_available: bool) -> dict[str, Any]:
    """Return the image profile with OCR availability and review requirements."""
    return _image_profile(state, ocr_used, text_available)


def _text_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return the native-text profile for directly decodable attachments."""
    return _degradable_profile("text", state, strength)


def _html_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return the profile for HTML files converted to plain text."""
    return _degradable_profile("html", state, strength)


def _archive_handler(state: str, _strength: str, _ocr_used: bool, text_available: bool) -> dict[str, Any]:
    """Return the archive profile with member-level extraction limitations."""
    return _archive_profile(state, text_available)


def _email_handler(_state: str, _strength: str, _ocr_used: bool, text_available: bool) -> dict[str, Any]:
    """Return the embedded-email profile with message parsing limitations."""
    return _email_profile(text_available)


def _presentation_handler(state: str, strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return presentation support details and known extraction losses."""
    return _degradable_profile("presentation", state, strength)


def _other_handler(_state: str, _strength: str, _ocr_used: bool, _text_available: bool) -> dict[str, Any]:
    """Return an unsupported-format profile that requires manual review."""
    return _profile(
        _ProfileDefinition(
            "other_attachment",
            "other",
            "Other attachment",
            "unsupported_or_unclassified",
            "unsupported",
            "high",
            True,
            "unsupported_or_unclassified_format",
            ("This file type is not explicitly supported by the current extraction matrix.",),
        )
    )


def _profile(definition: _ProfileDefinition) -> dict[str, Any]:
    """Assemble the stable format-profile payload consumed by downstream evidence code."""
    return definition.to_payload()


def _is_portable_word_format(ext: str, mime_type: str) -> bool:
    """Return whether an attachment is a portable Word-compatible document."""
    return ext in {".doc", ".odt", ".rtf"} or any(
        marker in mime_type
        for marker in ("application/msword", "application/rtf", "application/vnd.oasis.opendocument.text", "text/rtf")
    )


_FORMAT_PROFILE_HANDLERS = (
    (_is_pdf_format, _pdf_handler),
    (_is_docx_format, _docx_handler),
    (_is_portable_word_format, _portable_handler),
    (_is_spreadsheet_format, _spreadsheet_handler),
    (_is_calendar_format, _calendar_handler),
    (_is_image_format, _image_handler),
    (_is_transcript_text_format, _text_handler),
    (_is_html_format, _html_handler),
    (_is_archive_format, _archive_handler),
    (_is_email_format, _email_handler),
    (_is_presentation_format, _presentation_handler),
)


def _pdf_profile(state: str, strength: str, ocr_used: bool) -> dict[str, Any]:
    """Classify PDF extraction quality from state, evidence strength, and OCR use."""
    profile = _profile(_NATIVE_PDF_PROFILE)
    if state == "ocr_text_extracted" or ocr_used:
        return _profile(_SCANNED_PDF_PROFILE)
    if state == "sidecar_text_extracted":
        return _profile(_SIDECAR_PDF_PROFILE)
    if state in {"ocr_failed", "ocr_failure"}:
        return _profile(_OCR_POOR_PDF_PROFILE)
    if _is_degraded(state, strength):
        _apply_degraded_reference(
            profile,
            handling_mode="reference_only_document",
            degrade_reason=state or "pdf_text_not_available",
            limitations=["The PDF is present, but the current pipeline did not recover reliable text."],
        )
    return profile


def _degradable_profile(kind: str, state: str, strength: str) -> dict[str, Any]:
    """Mark a supported format profile with explicit extraction limits and review guidance."""
    definition = _DEGRADABLE_PROFILE_DEFINITIONS[kind]
    profile = _profile(definition.profile)
    if _is_degraded(state, strength):
        _apply_degraded_reference(
            profile,
            handling_mode=definition.degraded_handling_mode,
            degrade_reason=state or definition.fallback_reason,
            limitations=[definition.fallback_limitation],
        )
    return profile


def _image_profile(state: str, ocr_used: bool, text_available: bool) -> dict[str, Any]:
    """Classify image extraction quality and whether OCR recovery is usable."""
    if text_available and (state == "ocr_text_extracted" or ocr_used):
        return _profile(
            _ProfileDefinition(
                "image_ocr_text",
                "image",
                "Image with OCR text",
                "ocr_recovered_text",
                "degraded_supported",
                "medium",
                True,
                "ocr_required_for_image",
                (
                    "Text depends on OCR recovery from the image.",
                    "Fine wording and visual layout should be checked against the original image.",
                ),
            )
        )
    if state == "sidecar_text_extracted" and text_available:
        return _profile(
            _ProfileDefinition(
                "image_sidecar_transcript",
                "image",
                "Image exhibit with sidecar transcript",
                "sidecar_transcript_text",
                "degraded_supported",
                "medium",
                True,
                "image_text_recovered_from_sidecar_transcript",
                (
                    "Text came from a sidecar transcript rather than direct OCR over the image.",
                    "Visual layout and emphasis still need to be checked against the original image.",
                ),
            )
        )
    return _profile(
        _ProfileDefinition(
            "image_only_exhibit",
            "image",
            "Screenshot or image-only exhibit",
            "image_embedding_or_reference_only",
            "reference_only",
            "high",
            True,
            state or "image_only_source",
            (
                "The current pipeline does not recover full authored text from images by default.",
                "Image-only exhibits need manual visual review before exact wording is relied on.",
            ),
        )
    )


def _archive_profile(state: str, text_available: bool) -> dict[str, Any]:
    """Describe archive extraction coverage and member-level limitations."""
    if state == "archive_contents_extracted" and text_available:
        return _profile(
            _ProfileDefinition(
                "archive_bundle_text_recovered",
                "archive",
                "Archive bundle with extracted member text",
                "archive_member_text_recovered",
                "degraded_supported",
                "medium",
                True,
                "archive_member_text_recovered",
                (
                    "Only safe and text-like archive members were extracted.",
                    "Nested or binary archive contents may still require manual review.",
                ),
            )
        )
    if state == "archive_inventory_extracted" and text_available:
        return _profile(
            _ProfileDefinition(
                "archive_inventory_bundle",
                "archive",
                "Archive bundle with member inventory",
                "archive_member_inventory_only",
                "degraded_supported",
                "high",
                True,
                "archive_contents_not_extracted_only_inventory_available",
                (
                    "Only the archive member inventory is available; archive contents were not unpacked into evidence text.",
                    "The original archive contents still need manual extraction or review before serious reliance.",
                ),
            )
        )
    return _profile(
        _ProfileDefinition(
            "archive_bundle",
            "archive",
            "Archive bundle",
            "unsupported_archive_container",
            "unsupported",
            "high",
            True,
            "archive_contents_not_extracted",
            ("Archive contents are not unpacked by the current attachment extraction path.",),
        )
    )


def _email_profile(text_available: bool) -> dict[str, Any]:
    """Describe embedded-email extraction coverage and MIME parsing limitations."""
    return _profile(
        _ProfileDefinition(
            "attached_email",
            "email",
            "Attached email message",
            "embedded_email_text_extraction",
            "degraded_supported" if text_available else "reference_only",
            "medium" if text_available else "high",
            not text_available,
            "" if text_available else "attached_email_text_not_available",
            () if text_available else ("The attached email exists, but its readable content could not be extracted.",),
        )
    )


def extraction_quality_profile(
    *,
    extraction_state: str,
    evidence_strength: str,
    ocr_used: bool,
    format_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized extraction-quality semantics for one attachment."""
    normalized_state = str(extraction_state or "").strip().lower()
    normalized_strength = str(evidence_strength or "").strip().lower()
    format_profile = format_profile if isinstance(format_profile, dict) else {}
    limitations = [str(item) for item in format_profile.get("limitations", []) if str(item).strip()]

    profile = _base_quality_profile(format_profile, limitations)
    profile.update(
        _quality_update_for(
            _QualityInputs(
                strength=normalized_strength,
                state=normalized_state,
                ocr_used=ocr_used,
                manual_review_required=profile["manual_review_required"],
                support_level=format_profile.get("support_level"),
                printable_text_only=format_profile.get("degrade_reason") == _LEGACY_OFFICE_REASON,
            )
        )
        or {}
    )
    return profile


def _is_native_text(strength: str, state: str, ocr_used: bool) -> bool:
    """Return whether extraction produced native, non-OCR text."""
    return strength == "strong_text" and state == "text_extracted" and not ocr_used


def _is_ocr_text(strength: str, state: str, ocr_used: bool) -> bool:
    """Return whether extraction produced text through OCR."""
    return strength == "strong_text" and (state == "ocr_text_extracted" or ocr_used)


def _quality_update_for(inputs: _QualityInputs) -> dict[str, Any] | None:
    """Return the first matching quality update in existing precedence order."""
    state_update = _state_quality_update(inputs.state)
    is_native_text = _is_native_text(inputs.strength, inputs.state, inputs.ocr_used)
    candidates = (
        (is_native_text and inputs.printable_text_only, _quality_update("printable_text_recovered", "medium", True)),
        (
            is_native_text,
            _quality_update("native_text_extracted", "high", inputs.manual_review_required),
        ),
        (_is_ocr_text(inputs.strength, inputs.state, inputs.ocr_used), _quality_update("ocr_text_recovered", "medium", True)),
        (state_update is not None, state_update),
        (inputs.support_level == "unsupported", _quality_update("unsupported_format", "low", True)),
    )
    return next((update for matches, update in candidates if matches), None)


def _state_quality_update(state: str) -> dict[str, Any] | None:
    """Convert a recognized extraction state into its quality-field update."""
    state_quality = _state_quality(state)
    return _quality_update(*state_quality) if state_quality else None


def _base_quality_profile(format_profile: dict[str, Any], limitations: list[str]) -> dict[str, Any]:
    """Initialize quality fields shared by every attachment profile."""
    return {
        "quality_label": "reference_only",
        "quality_rank": "low",
        "lossiness": str(format_profile.get("lossiness") or "high"),
        "visible_limitations": limitations,
        "manual_review_required": bool(format_profile.get("manual_review_required")),
    }


def _quality_update(label: str, rank: str, manual_review_required: bool) -> dict[str, Any]:
    """Return the quality-field overrides for one extraction outcome."""
    return {
        "quality_label": label,
        "quality_rank": rank,
        "manual_review_required": manual_review_required,
    }


def _state_quality(state: str) -> tuple[str, str, bool] | None:
    """Map an extraction state to normalized quality and review fields."""
    labels = {
        "sidecar_text_extracted": ("sidecar_text_recovered", "medium", True),
        "archive_inventory_extracted": ("archive_inventory_extracted", "low", True),
        "archive_contents_extracted": ("archive_contents_extracted", "medium", True),
        "binary_only": ("binary_reference_only", "low", True),
        "image_embedding_only": ("binary_reference_only", "low", True),
        "ocr_failed": ("ocr_failed", "low", True),
        "ocr_failure": ("ocr_failed", "low", True),
        "extraction_failed": ("extraction_failed", "low", True),
    }
    return labels.get(state)
