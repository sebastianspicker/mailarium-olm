"""Attachment text extraction helpers."""

from __future__ import annotations

import email
import html
import io
import logging
import re
import zipfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, cast

from mailarium.ingestion.olm.xml_helpers import _SAFE_ZIP_COMPRESSION
from mailarium.model.attachment_profiles import (
    ARCHIVE_MEMBERS_CUT_MARKER,
    IMAGE_EXTENSIONS,
    MEMBER_NOT_READ_MARKER,
    SKIP_EXTENSIONS,
    TEXT_CUT_MARKER,
    TEXT_EXTENSIONS,
    pages_without_text,
)
from mailarium.model.attachment_profiles import dispatch_extension as _dispatch_extension
from mailarium.model.rfc2822 import (
    BOUNDED_HEADER_POLICY,
    decode_mime_words,
    decode_text,
    extract_body_from_source,
    extract_header,
)

from .rtf import is_rtf, rtf_to_text

logger = logging.getLogger(__name__)

MAX_EXTRACTED_CHARS = 50_000

_ARCHIVE_TEXT_HEADER = "[Archive extracted member text]"
_ARCHIVE_INVENTORY_HEADER = "[Archive member inventory]"
_MAX_ARCHIVE_MEMBERS = 20
_MAX_ARCHIVE_MEMBER_BYTES = 2_000_000
_OOXML_LABELS = frozenset({"DOCX", "XLSX", "PPTX"})
_MAX_OOXML_TOTAL_BYTES = 200_000_000
_MAX_OOXML_MEMBER_BYTES = 50_000_000
_LEGACY_OFFICE_WINDOW_BYTES = 2_000_000


@dataclass(frozen=True)
class _OptionalExtractionRequest:
    """Immutable dependency and extractor details for one optional text path."""

    import_name: str
    import_from: str
    extractor: Callable[[Any, io.BytesIO], str | None]
    fmt_label: str


def is_image_attachment(filename: str, mime_type: str | None = None) -> bool:
    """Check if an attachment is a supported image format for OCR and embedding."""
    return _dispatch_extension(filename, mime_type) in IMAGE_EXTENSIONS


def _extract_text_with_dispatch(
    filename: str,
    content: bytes,
    *,
    mime_type: str | None = None,
    extractors: dict[str, Callable[..., str | None]],
    failure_recorder: Callable[[str], None] | None = None,
) -> str | None:
    """Shared routing matrix for attachment text extraction.

    Args:
        filename: The filename to extract text from.
        content: The raw bytes to extract text from.
        mime_type: Optional MIME type for extension dispatch override.
        extractors: Named extractors for the supported attachment formats.
        failure_recorder: Optional function to record failures of archive members.

    Returns:
        The extracted text, or None if no matching extractor found.
    """
    if not filename or not content:
        return None

    ext = _dispatch_extension(filename, mime_type)
    if ext == ".eml":
        return _extract_eml(content)
    if ext == ".zip":
        return _extract_zip_archive(content, extractors=extractors, failure_recorder=failure_recorder)
    return _extract_standard_attachment(ext, content, extractors=extractors)


def _extract_standard_attachment(
    ext: str,
    content: bytes,
    *,
    extractors: dict[str, Callable[..., str | None]],
) -> str | None:
    """Run the selected text extractor and normalize its success or failure result."""
    if ext in SKIP_EXTENSIONS or ext in IMAGE_EXTENSIONS:
        return None
    if ext in {".rtf", ".doc"} and is_rtf(content):
        return extractors["rtf"](content)
    if ext in TEXT_EXTENSIONS:
        return extractors["plain"](content)
    if ext in {".html", ".htm"}:
        return extractors["html"](content)
    if ext in {".ods", ".odt"}:
        return extractors["opendocument"](content)
    if ext in {".pdf", ".docx", ".pptx"}:
        return extractors[ext[1:]](content)
    if ext in {".xlsx", ".xlsm"}:
        return extractors["xlsx"](content)
    if ext in {".xls", ".doc"}:
        return extractors["legacy_office"](content, ext[1:].upper())
    return None


def _storable_text(text: str) -> str:
    """Join surrogate pairs and replace lone surrogates, which SQLite cannot store as UTF-8."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


def _truncate(text: str) -> str:
    """Truncate text to the maximum allowed length.

    Args:
        text: The text to truncate.

    Returns:
        The text truncated to MAX_EXTRACTED_CHARS with a truncation marker if needed.
    """
    if len(text) <= MAX_EXTRACTED_CHARS:
        return text
    return f"{text[:MAX_EXTRACTED_CHARS]}\n{TEXT_CUT_MARKER}"


def _collect_text(parts: Iterable[str], separator: str = "\n") -> str:
    """Join text parts, reading no further part once the character limit is exceeded."""
    collected: list[str] = []
    length = 0
    for part in parts:
        collected.append(part)
        length += len(part.strip())
        if length > MAX_EXTRACTED_CHARS:
            break
    return separator.join(collected).strip()


def _extract_plain_text(content: bytes) -> str | None:
    """Extract text from plain text content.

    Args:
        content: The raw bytes to decode and extract.

    Returns:
        The decoded and stripped text, truncated if necessary, or None if empty.
    """
    text = _decode_text_bytes(content)
    text = text.strip()
    return _truncate(text) if text else None


def _extract_rtf(content: bytes) -> str | None:
    """Extract text from an RTF document without its control words."""
    # Blank text does not count towards the limit elsewhere; the margin keeps a cut visible after stripping.
    text = rtf_to_text(content, max_chars=2 * MAX_EXTRACTED_CHARS).strip()
    return _truncate(text) if text else None


def _extract_html(content: bytes) -> str | None:
    """Extract text from HTML content.

    Args:
        content: The HTML bytes to convert.

    Returns:
        The converted and stripped text, truncated if necessary, or None if empty.
    """
    markup = _decode_text_bytes(content)

    from mailarium.model.html_text import html_to_text

    text = html_to_text(markup, strip_quoted=False).strip()
    return _truncate(text) if text else None


def _extract_eml(content: bytes) -> str | None:
    """Extract text from an EML (email) file.

    Args:
        content: The EML file bytes.

    Returns:
        The extracted email metadata and body text, or None if extraction fails.
    """
    raw_source = _decode_text_bytes(content)
    headers = _eml_headers(raw_source)
    if not any(headers.values()) and "\n" not in raw_source and "\r" not in raw_source:
        return None
    text = "\n".join(_eml_parts(headers, _eml_message(content), _eml_body(raw_source))).strip()
    return _truncate(text) if text else None


def _eml_headers(raw_source: str) -> dict[str, str]:
    """Render selected RFC message headers as searchable text."""
    return {name: decode_mime_words(extract_header(raw_source, name)) for name in ("Subject", "From", "Date")}


def _eml_message(content: bytes):
    """Parse an EML payload and combine headers, body, and attachment text."""
    try:
        return email.message_from_bytes(content, policy=cast(Any, BOUNDED_HEADER_POLICY))
    except ValueError, TypeError, AttributeError:
        logger.debug("Failed to parse .eml attachment.", exc_info=True)
        return None


def _eml_body(raw_source: str) -> str:
    """Extract the preferred readable body from a parsed email message."""
    body_text, body_html = extract_body_from_source(raw_source)
    if not body_text and body_html:
        return _extract_html(body_html.encode("utf-8", errors="ignore")) or ""
    return body_text


def _eml_parts(headers: dict[str, str], message: Any, body_text: str) -> list[str]:
    """Walk MIME parts and collect readable body and attachment content."""
    parts = [f"{name}: {value}" for name, value in headers.items() if value]
    if message and message.get_content_type():
        parts.append(f"Content-Type: {message.get_content_type()}")
    if body_text:
        parts.extend(["", body_text.strip()])
    return parts


def _looks_like_utf16(content: bytes) -> bool:
    """Check if byte content appears to be UTF-16 encoded.

    Args:
        content: The bytes to check.

    Returns:
        True if the content looks like UTF-16 (has BOM or high null byte density).
    """
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    if len(content) < 4:
        return False
    sample = content[:32]
    null_count = sum(1 for byte in sample if byte == 0)
    return null_count >= max(2, len(sample) // 4)


def _detected_utf16(content: bytes) -> list[str]:
    """Return the UTF-16 variant shown by a byte-order mark or by NULs on one side of the byte pairs, if any.

    ASCII text in UTF-16 is also valid UTF-8 with NULs, so it has to be recognized before UTF-8 is tried.
    """
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return ["utf-16"]
    if not _looks_like_utf16(content):
        return []
    even_nulls, odd_nulls = content[:32:2].count(0), content[1:32:2].count(0)
    if odd_nulls > 3 * even_nulls:
        return ["utf-16le"]
    return ["utf-16be"] if even_nulls > 3 * odd_nulls else []


def _decode_text_bytes(content: bytes) -> str:
    """Decode bytes to a string using appropriate encoding detection.

    Args:
        content: The bytes to decode.

    Returns:
        The decoded string, trying detected UTF-16, UTF-8, other UTF-16 variants, and cp1252.
    """
    for encoding in _detected_utf16(content):  # half a character at the end does not make it another encoding
        return content.decode(encoding, errors="ignore")
    for encoding in ("utf-8-sig", *(("utf-16", "utf-16le", "utf-16be") if _looks_like_utf16(content) else ())):
        try:
            decoded = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        if decoded.replace("\x00", "").strip():
            return decoded
    return decode_text(content.removeprefix(b"\xef\xbb\xbf"))


def _optional_extract(
    content: bytes,
    import_name: str,
    import_from: str,
    extractor: Callable[[Any, io.BytesIO], str | None],
    fmt_label: str,
    failure_recorder: Callable[[str], None] | None = None,
) -> str | None:
    """Optionally extract text using an external library.

    Args:
        content: The bytes to extract text from.
        import_name: The module name to import.
        import_from: The symbol to import from the module.
        extractor: The extraction function to call with the imported symbol and stream.
        fmt_label: The format label for logging.
        failure_recorder: Optional function to record failures.

    Returns:
        The extracted text, truncated if necessary, or None if extraction fails.
    """
    request = _OptionalExtractionRequest(import_name, import_from, extractor, fmt_label)
    return _optional_extract_request(content, request, failure_recorder)


def _ooxml_limit_failure(content: bytes) -> str:
    """Return why an Office container must not be opened, judged by its declared sizes, or an empty string."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
    except zipfile.BadZipFile:
        return ""  # the parser reports what is wrong with it
    if any(member.compress_type not in _SAFE_ZIP_COMPRESSION for member in members):
        return "attachment_zip_compression_unsupported"
    sizes = [member.file_size for member in members]
    if sum(sizes) > _MAX_OOXML_TOTAL_BYTES or max(sizes, default=0) > _MAX_OOXML_MEMBER_BYTES:
        return "attachment_expanded_size_exceeds_limit"
    return ""


def _optional_extract_request(
    content: bytes,
    request: _OptionalExtractionRequest,
    failure_recorder: Callable[[str], None] | None,
) -> str | None:
    """Run one immutable optional-extraction request and retain diagnostic semantics."""
    try:
        mod = __import__(request.import_name)
        imported = getattr(mod, request.import_from)
    except ImportError, AttributeError:
        logger.debug("%s not installed; skipping %s extraction.", request.import_name, request.fmt_label)
        if failure_recorder:
            failure_recorder(f"dependency_missing:{request.import_name}")
        return None
    try:
        if request.fmt_label in _OOXML_LABELS and (limit_failure := _ooxml_limit_failure(content)):
            if failure_recorder:
                failure_recorder(limit_failure)
            return None
        text = request.extractor(imported, io.BytesIO(content))
        if text:
            return _truncate(text)
        return None
    except Exception as exc:  # PDF/Office parsers raise their own Exception subclasses on broken files
        logger.debug("Failed to extract %s text from attachment.", request.fmt_label, exc_info=True)
        if failure_recorder:
            failure_recorder(f"text_extraction_failed:{request.fmt_label}:{type(exc).__name__}")
        return None


def _extract_zip_archive(
    content: bytes,
    *,
    extractors: dict[str, Callable[..., str | None]],
    failure_recorder: Callable[[str], None] | None = None,
) -> str | None:
    """Extract text from a ZIP archive by extracting text from its members.

    Args:
        content: The ZIP archive bytes.
        extractors: Named extractors for supported archive members.
        failure_recorder: Optional function to record members that could not be read.

    Returns:
        The extracted text from archive members, or None if extraction fails.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        logger.debug("Failed to parse ZIP attachment.", exc_info=True)
        return None

    inventory_lines: list[str] = []
    extracted_sections: list[str] = []
    with archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        for member in members[:_MAX_ARCHIVE_MEMBERS]:
            reason = _unread_member_reason(member)
            try:
                member_text = _archive_member_text(archive, member, extractors=extractors)
            except Exception as exc:  # one damaged member must not hide the readable ones
                logger.debug("Failed to extract ZIP member %s.", member.filename, exc_info=True)
                member_text = None
                reason = reason or "damaged"
                if failure_recorder:
                    failure_recorder(f"text_extraction_failed:ZIP_MEMBER:{type(exc).__name__}")
            note = f" {MEMBER_NOT_READ_MARKER.format(reason=reason)}" if reason else ""
            inventory_lines.append(f"{member.filename}{note}")
            if member_text:
                extracted_sections.append(f"[Member: {member.filename}]\n{member_text}")

    if not inventory_lines:
        return None
    lines = [_ARCHIVE_TEXT_HEADER if extracted_sections else _ARCHIVE_INVENTORY_HEADER]
    lines.extend(f"- {name}" for name in inventory_lines)
    if skipped := len(members) - len(inventory_lines):
        lines.append(ARCHIVE_MEMBERS_CUT_MARKER.format(count=skipped))
    if extracted_sections:
        lines.extend(["", *extracted_sections])
    return _truncate("\n".join(lines).strip())


def _unread_member_reason(member: zipfile.ZipInfo) -> str:
    """Return why a member of any type cannot be read, or an empty string."""
    if member.flag_bits & 0x1:
        return "encrypted"
    if member.file_size > _MAX_ARCHIVE_MEMBER_BYTES:
        return "too large"
    return "" if member.compress_type in _SAFE_ZIP_COMPRESSION else "unknown compression"


def _archive_member_text(
    archive: zipfile.ZipFile,
    member: zipfile.ZipInfo,
    *,
    extractors: dict[str, Callable[..., str | None]],
) -> str | None:
    """Decode one safe archive member when its type supports text extraction."""
    if member.file_size > _MAX_ARCHIVE_MEMBER_BYTES or member.compress_type not in _SAFE_ZIP_COMPRESSION:
        return None
    ext = _dispatch_extension(member.filename)
    if ext in SKIP_EXTENSIONS or ext in IMAGE_EXTENSIONS or ext in {".zip", ".gz", ".tar", ".rar", ".7z"}:
        return None
    with archive.open(member) as member_file:
        member_bytes = member_file.read(_MAX_ARCHIVE_MEMBER_BYTES + 1)
    if len(member_bytes) > _MAX_ARCHIVE_MEMBER_BYTES:
        return None
    return _extract_text_with_dispatch(member.filename, member_bytes, extractors=extractors)


def _pdf_extractor(pdf_reader_cls, stream):
    """Extract text from a PDF file using pypdf or PyPDF2.

    Args:
        pdf_reader_cls: The PdfReader class of the installed library.
        stream: A file-like object containing PDF data.

    Returns:
        The extracted text with page markers, or empty string.
    """
    reader = pdf_reader_cls(stream)
    empty: list[int] = []
    parts: list[str] = []
    length = 0
    for page_index, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        if not text.strip():
            empty.append(page_index)
        parts.append(f"[Page {page_index}]\n{text}")
        length += len(text)
        if length > MAX_EXTRACTED_CHARS:
            break
    if len(empty) == len(parts):  # a scan without a text layer; OCR may read it
        return ""
    if empty:
        parts.append(pages_without_text(empty))
    return "\n\n".join(parts).strip()


def _docx_extractor(document_cls, stream):
    """Extract text from a DOCX file using python-docx.

    Args:
        document_cls: The Document class from python-docx.
        stream: A file-like object containing DOCX data.

    Returns:
        The text of all non-empty paragraphs and table rows in document order. Forms keep their content in
        tables, so skipping tables would leave only the headings.
    """
    return _collect_text(_docx_lines(document_cls(stream)))


def _docx_lines(doc: Any) -> Iterator[str]:
    """Yield non-empty paragraphs and table rows in document order."""
    for block in doc.iter_inner_content():
        if not hasattr(block, "rows"):
            if block.text.strip():
                yield block.text
            continue
        for row in block.rows:
            cells: list[str] = []
            previous = None
            for cell in row.cells:  # a merged cell is returned once per grid column it spans
                element = getattr(cell, "_tc", cell)
                if element is not previous:
                    cells.append(" ".join(cell.text.split()))
                previous = element
            if any(cells):
                yield _row_text(cells)


def _row_text(cells: list[str]) -> str:
    """Join the cells of a table row; empty ones keep their place, except at the end."""
    return " | ".join(cells).rstrip(" |")


def _xlsx_extractor(load_workbook, stream):
    """Extract text from an XLSX file using openpyxl.

    Args:
        load_workbook: The load_workbook function from openpyxl.
        stream: A file-like object containing XLSX data.

    Returns:
        The extracted text with sheet and row markers.
    """
    wb = load_workbook(stream, read_only=True, data_only=True)
    try:
        return _collect_text(_xlsx_lines(wb))
    finally:
        wb.close()


def _xlsx_lines(wb: Any) -> Iterator[str]:
    """Yield a marker for each sheet followed by its non-empty rows."""
    for sheet in wb.sheetnames:
        yield f"[Sheet: {sheet}]"
        for row in wb[sheet].iter_rows(values_only=True):
            cells = [str(cell) if cell is not None else "" for cell in row]
            if any(c.strip() for c in cells):
                yield "\t".join(cells)


def _extract_opendocument(content: bytes, failure_recorder: Callable[[str], None] | None = None) -> str | None:
    """Extract text from an OpenDocument text or spreadsheet file.

    Args:
        content: The ODT or ODS file bytes.
        failure_recorder: Optional function to record why a document was not read.

    Returns:
        The extracted text from content.xml, or None if extraction fails.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            member = archive.getinfo("content.xml")
            unsafe = member.compress_type not in _SAFE_ZIP_COMPRESSION
            if unsafe or member.file_size > _MAX_ARCHIVE_MEMBER_BYTES:
                reason = "attachment_zip_compression_unsupported" if unsafe else "attachment_expanded_size_exceeds_limit"
                if failure_recorder:
                    failure_recorder(reason)
                return None
            with archive.open(member) as member_file:
                xml_text = member_file.read(_MAX_ARCHIVE_MEMBER_BYTES + 1)
    except KeyError, OSError, RuntimeError, zipfile.BadZipFile:
        logger.debug("Failed to extract OpenDocument content.xml.", exc_info=True)
        return None

    # Readable strings are XML text. Inline markup sits inside words, all other tags separate them.
    joined = re.sub(r"</?text:(?:span|a|bookmark|soft-page-break)\b[^<>]*>", "", _decode_text_bytes(xml_text))
    flattened = html.unescape(re.sub(r"<[^<>]+>", " ", joined))
    text = " ".join(flattened.split()).strip()
    return _truncate(text) if text else None


def _extract_legacy_binary_office(content: bytes, *, format_label: str) -> str | None:
    """Return a conservative printable-text fallback for legacy binary Office files.

    Args:
        content: The binary Office file bytes.
        format_label: The format label for logging (e.g., 'XLS', 'DOC').

    Returns:
        The extracted printable text, or None if no printable text found.
    """
    if content.startswith(b"PK\x03\x04"):  # a renamed ZIP container has no legacy text, only compressed bytes
        return None
    runs: dict[str, None] = {}
    length = 0
    for start in range(0, len(content), _LEGACY_OFFICE_WINDOW_BYTES):
        for run in _printable_runs(content[start : start + _LEGACY_OFFICE_WINDOW_BYTES]):
            length += 0 if run in runs else len(run)
            runs[run] = None
        if length > MAX_EXTRACTED_CHARS:
            break
    if not runs:
        logger.debug("No printable fallback text recovered from %s attachment.", format_label)
        return None
    return _truncate(" ".join(runs))


def _printable_runs(content: bytes) -> list[str]:
    """Return readable character runs found in any of the encodings a legacy Office file may use."""
    decoded_variants = [
        _decode_text_bytes(content),
        content.decode("utf-16le", errors="ignore"),
        content.decode("utf-16be", errors="ignore"),
    ]
    if _looks_like_utf16(content):  # the binary header does; the text behind it can still be 8-bit
        decoded_variants.append(content.decode("cp1252", errors="ignore"))
    candidates: list[str] = []
    for decoded in decoded_variants:
        normalized = " ".join(decoded.replace("\x00", " ").split())
        if normalized:
            candidates.append(normalized)
    printable_pattern = r"[A-Za-z0-9ÄÖÜäöüß@:/._%+\-(),]{4,}(?:\s+[A-Za-z0-9ÄÖÜäöüß@:/._%+\-(),]{2,})*"
    return [run.strip() for run in re.findall(printable_pattern, " ".join(candidates)) if run.strip()]


def _pptx_extractor(presentation_cls, stream):
    """Extract text from a PPTX file using python-pptx.

    Args:
        presentation_cls: The Presentation class from python-pptx.
        stream: A file-like object containing PPTX data.

    Returns:
        The extracted text with slide and shape markers.
    """
    prs = presentation_cls(stream)
    return _collect_text(line for slide_num, slide in enumerate(prs.slides, 1) for line in _pptx_slide_lines(slide_num, slide))


def _pptx_slide_lines(slide_num: int, slide: Any) -> list[str]:
    """Return the slide marker followed by readable text from its shapes."""
    lines = [f"[Slide {slide_num}]"]
    for shape in slide.shapes:
        lines.extend(_pptx_shape_lines(shape))
    return lines


def _pptx_shape_lines(shape: Any) -> list[str]:
    """Return the readable lines of a PPTX text shape, table, or shape group."""
    if hasattr(shape, "shapes"):
        return [line for member in shape.shapes for line in _pptx_shape_lines(member)]
    if getattr(shape, "has_table", False):
        rows = ([" ".join(cell.text.split()) for cell in row.cells] for row in shape.table.rows)
        return [_row_text(cells) for cells in rows if any(cells)]
    if not shape.has_text_frame:
        return []
    return [text for para in shape.text_frame.paragraphs if (text := para.text.strip())]
