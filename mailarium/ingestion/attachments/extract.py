"""Extract text content from common attachment file types."""

from __future__ import annotations

import importlib
import logging
import os
import shutil
import subprocess  # nosec B404
import tempfile
from functools import lru_cache
from pathlib import Path

from mailarium.model.attachment_identity import DEFAULT_ATTACHMENT_OCR_LANG
from mailarium.model.attachment_profiles import OCR_PAGES_CUT_MARKER, attachment_format_profile, pages_without_text
from mailarium.platform.settings import env_int

from .text import (
    _ARCHIVE_INVENTORY_HEADER,
    _ARCHIVE_TEXT_HEADER,
    _dispatch_extension,
    _docx_extractor,
    _extract_html,
    _extract_legacy_binary_office,
    _extract_opendocument,
    _extract_plain_text,
    _extract_rtf,
    _extract_text_with_dispatch,
    _optional_extract,
    _pdf_extractor,
    _pptx_extractor,
    _storable_text,
    _truncate,
    _xlsx_extractor,
    is_image_attachment,
)

logger = logging.getLogger(__name__)

_image_embedder = None


def _run_ocr_process(
    command: list[str], *, timeout_seconds: int, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[str]:
    """Run an OCR subprocess command with safety checks."""
    executable = Path(command[0]).name if command else ""
    if executable not in {"tesseract", "pdftoppm"}:
        raise ValueError(f"Unsupported OCR executable: {executable!r}")
    result = subprocess.run(  # nosemgrep
        command,
        check=False,
        capture_output=True,
        input=input_bytes,
        timeout=timeout_seconds,
    )
    # tesseract can emit non-UTF-8 bytes on stderr; must not abort ingest
    stdout, stderr = (stream.decode("utf-8", errors="replace") for stream in (result.stdout, result.stderr))
    return subprocess.CompletedProcess(command, result.returncode, stdout, stderr)


def _get_image_embedder():
    """Get or create the singleton image embedder instance."""
    global _image_embedder
    if _image_embedder is None:
        from mailarium.platform.settings import get_settings
        from mailarium.retrieval.image_embedder import ImageEmbedder

        settings = get_settings()
        _image_embedder = ImageEmbedder(
            model_name=settings.image_embedding_model,
            model_revision=settings.image_embedding_model_revision,
            device=settings.device,
            load_mode=settings.embedding_load_mode,
        )
    return _image_embedder


def extract_image_embedding(filename: str, content: bytes) -> list[float] | None:
    """Extract an embedding vector from an image attachment.

    Args:
        filename: The name of the attachment file.
        content: The raw bytes of the attachment.

    Returns:
        A list of float values representing the image embedding, or None if
        extraction fails or the file is not an image.
    """
    if not is_image_attachment(filename) or not content:
        return None
    try:
        embedder = _get_image_embedder()
        if not embedder.is_available:
            return None
        return embedder.encode_image(content, filename=filename)
    except RuntimeError, ValueError, OSError:
        return None


def _extract_pdf(content: bytes, failure_recorder=None) -> str | None:
    """Extract text from a PDF attachment.

    Args:
        content: The raw bytes of the PDF file.
        failure_recorder: Optional callable to record extraction failures.

    Returns:
        The extracted text as a string, or None if extraction fails.
    """
    return _optional_extract(content, _pdf_library(), "PdfReader", _pdf_extractor, "PDF", failure_recorder=failure_recorder)


def _pdf_library() -> str:
    """Name the PDF library to use: pypdf, or its discontinued predecessor when only that one is installed."""
    for name in ("pypdf", "PyPDF2"):
        try:
            importlib.import_module(name)
        except ImportError:
            continue
        return name
    return "pypdf"


def _extract_docx(content: bytes, failure_recorder=None) -> str | None:
    """Extract text from a DOCX attachment.

    Args:
        content: The raw bytes of the DOCX file.
        failure_recorder: Optional callable to record extraction failures.

    Returns:
        The extracted text as a string, or None if extraction fails.
    """
    return _optional_extract(content, "docx", "Document", _docx_extractor, "DOCX", failure_recorder=failure_recorder)


def _extract_xlsx(content: bytes, failure_recorder=None) -> str | None:
    """Extract text from an XLSX attachment.

    Args:
        content: The raw bytes of the XLSX file.
        failure_recorder: Optional callable to record extraction failures.

    Returns:
        The extracted text as a string, or None if extraction fails.
    """
    return _optional_extract(content, "openpyxl", "load_workbook", _xlsx_extractor, "XLSX", failure_recorder=failure_recorder)


def _extract_pptx(content: bytes, failure_recorder=None) -> str | None:
    """Extract text from a PPTX attachment.

    Args:
        content: The raw bytes of the PPTX file.
        failure_recorder: Optional callable to record extraction failures.

    Returns:
        The extracted text as a string, or None if extraction fails.
    """
    return _optional_extract(content, "pptx", "Presentation", _pptx_extractor, "PPTX", failure_recorder=failure_recorder)


def extract_text(filename: str, content: bytes, *, mime_type: str | None = None) -> str | None:
    """Extract text from an attachment file.

    Args:
        filename: The name of the attachment file.
        content: The raw bytes of the attachment.
        mime_type: Optional MIME type of the attachment.

    Returns:
        The extracted text as a string, or None if extraction fails.
    """
    text, _failure_reason = extract_text_with_reason(filename, content, mime_type=mime_type)
    return text


def extract_text_with_reason(filename: str, content: bytes, *, mime_type: str | None = None) -> tuple[str | None, str | None]:
    """Extract text from an attachment file with failure reason.

    Args:
        filename: The name of the attachment file.
        content: The raw bytes of the attachment.
        mime_type: Optional MIME type of the attachment.

    Returns:
        A tuple of (extracted_text, failure_reason) where extracted_text is the
        text content or None, and failure_reason is a string describing the
        failure or None if successful.
    """
    failure_reason: str | None = None

    def record_failure(reason: str) -> None:
        nonlocal failure_reason
        if not failure_reason:
            failure_reason = reason

    try:
        text = _extract_text_with_dispatch(
            filename,
            content,
            mime_type=mime_type,
            extractors={
                "plain": _extract_plain_text,
                "rtf": _extract_rtf,
                "html": _extract_html,
                "pdf": lambda data: _extract_pdf(data, failure_recorder=record_failure),
                "docx": lambda data: _extract_docx(data, failure_recorder=record_failure),
                "xlsx": lambda data: _extract_xlsx(data, failure_recorder=record_failure),
                "opendocument": lambda data: _extract_opendocument(data, failure_recorder=record_failure),
                "legacy_office": lambda data, label: _extract_legacy_binary_office(data, format_label=label),
                "pptx": lambda data: _extract_pptx(data, failure_recorder=record_failure),
            },
            failure_recorder=record_failure,
        )
    except Exception as exc:  # attachment bytes are untrusted: a malformed file must not stop the run
        logger.debug("Failed to extract attachment text.", exc_info=True)
        label = _dispatch_extension(filename, mime_type).lstrip(".").upper() or "UNKNOWN"
        record_failure(f"text_extraction_failed:{label}:{type(exc).__name__}")
        return None, failure_reason
    return _storable_text(text) if text else text, failure_reason


def image_ocr_available() -> bool:
    """Return whether the local Tesseract OCR binary is available."""
    return bool(shutil.which("tesseract"))


def pdf_ocr_available() -> bool:
    """Return whether local PDF OCR tooling is available."""
    return image_ocr_available() and bool(shutil.which("pdftoppm"))


def attachment_ocr_available_for(filename: str, *, mime_type: str | None = None) -> bool:
    """Return whether OCR is available for this specific attachment format."""
    ext = _dispatch_extension(filename, mime_type)
    if ext == ".pdf":
        return pdf_ocr_available()
    if is_image_attachment(filename, mime_type):
        return image_ocr_available()
    return False


def attachment_supports_ocr(filename: str, *, mime_type: str | None = None) -> bool:
    """Check if an attachment format supports OCR extraction.

    Args:
        filename: The name of the attachment file.
        mime_type: Optional MIME type of the attachment.

    Returns:
        True if the attachment format supports OCR (PDF or image formats),
        False otherwise.
    """
    ext = _dispatch_extension(filename, mime_type)
    return bool(ext == ".pdf" or is_image_attachment(filename, mime_type))


def _write_temporary_attachment(content: bytes, *, suffix: str) -> str:
    """Materialize attachment bytes so external extractors can consume a path."""
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
        temp_file.write(content)
        return temp_file.name


def _safe_unlink(path: str, *, message: str) -> None:
    """Delete a temporary path without masking the primary extraction result."""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        logger.debug(message, exc_info=True)


def _ocr_psm() -> str:
    """Read and bound the configured Tesseract page-segmentation mode."""
    value = str(os.environ.get("ATTACHMENT_OCR_PSM", "6")).strip()
    return "6" if not value or not value.isdigit() else str(max(0, min(13, int(value))))


def _configured_ocr_language() -> str:
    """Read a safe Tesseract language value or use the package default."""
    language = str(os.environ.get("ATTACHMENT_OCR_LANG", DEFAULT_ATTACHMENT_OCR_LANG) or "").strip()
    return DEFAULT_ATTACHMENT_OCR_LANG if not language or " " in language else language


def ocr_language() -> str:
    """Return the language value OCR runs with: the configured languages that Tesseract has installed."""
    language = _configured_ocr_language()
    tesseract_path = shutil.which("tesseract")
    return _usable_ocr_language(language, tesseract_path) if tesseract_path else language


@lru_cache(maxsize=16)
def _usable_ocr_language(language: str, tesseract_path: str) -> str:
    """Drop languages that are not installed, warning once. Without any usable one the setting stays, and OCR fails."""
    installed = _installed_ocr_languages(tesseract_path)
    requested = language.split("+")
    missing = [name for name in requested if name not in installed]
    if not installed or not missing:
        return language
    usable = "+".join(name for name in requested if name in installed)
    logger.warning(
        "Tesseract language data is not installed for %s; %s.",
        ", ".join(missing),
        f"OCR uses {usable} only, which misreads other languages" if usable else "OCR cannot run",
    )
    return usable or language


@lru_cache(maxsize=4)
def _installed_ocr_languages(tesseract_path: str) -> frozenset[str]:
    """Ask Tesseract once per process for its installed languages; an empty set means that it did not say."""
    try:
        result = _run_ocr_process([tesseract_path, "--list-langs"], timeout_seconds=30)
    except OSError, subprocess.SubprocessError:
        return frozenset()
    if result.returncode != 0:
        return frozenset()
    lines = [line.strip() for line in f"{result.stdout}\n{result.stderr}".splitlines()]
    return frozenset(line for line in lines if line and " " not in line)


def _pdf_ocr_max_pages() -> int:
    """Read and bound the number of PDF pages eligible for OCR."""
    return env_int("ATTACHMENT_PDF_OCR_MAX_PAGES", 5, min_value=1, max_value=50)


def _ocr_image(tesseract_path: str, content: bytes, *, timeout_seconds: int) -> str | None:
    """Run Tesseract for one image and return text when it succeeds.

    The image goes through stdin: Tesseract's image library rewrites paths below /tmp and then misses the file.
    """
    command = [tesseract_path, "stdin", "stdout", "--psm", _ocr_psm()]
    command.extend(["-l", ocr_language()])
    result = _run_ocr_process(command, timeout_seconds=timeout_seconds, input_bytes=content)
    if result.returncode != 0:
        return None
    return _truncate(str(result.stdout or "").strip()) or None


def extract_image_text_ocr(
    filename: str, content: bytes, *, mime_type: str | None = None, timeout_seconds: int = 30
) -> str | None:
    """Best-effort OCR for image attachments using the local Tesseract binary."""
    if not is_image_attachment(filename, mime_type) or not content or not image_ocr_available():
        return None
    tesseract_path = shutil.which("tesseract")
    if not tesseract_path:
        return None
    try:
        return _ocr_image(tesseract_path, content, timeout_seconds=timeout_seconds)
    except OSError, subprocess.SubprocessError:
        return None


def _extract_rendered_pdf_page_text(temp_dir: str, *, max_pages: int, timeout_seconds: int) -> str | None:
    """OCR rendered PDF pages in their existing lexicographic filename order, marking pages beyond the limit."""
    page_texts: list[str] = []
    unread: list[int] = []
    page_paths = sorted(Path(temp_dir).glob("page-*.png"))
    for number, page_path in enumerate(page_paths[:max_pages], start=1):
        page_text = extract_image_text_ocr(page_path.name, page_path.read_bytes(), timeout_seconds=timeout_seconds)
        if page_text:
            page_texts.append(page_text)
        else:
            unread.append(number)
    joined = "\n\n".join(page_texts).strip()
    if not joined:
        return None
    text = _truncate(joined)
    if unread:
        text = f"{text}\n\n{pages_without_text(unread)}"
    return f"{text}\n\n{OCR_PAGES_CUT_MARKER}" if len(page_paths) > max_pages else text


def extract_pdf_text_ocr(filename: str, content: bytes, *, mime_type: str | None = None, timeout_seconds: int = 90) -> str | None:
    """Best-effort OCR for scanned PDFs using pdftoppm plus Tesseract."""
    if _dispatch_extension(filename, mime_type) != ".pdf" or not content or not pdf_ocr_available():
        return None
    temp_pdf = ""
    temp_dir = ""
    try:
        temp_dir = tempfile.mkdtemp(prefix="pdf-ocr-")
        temp_pdf = _write_temporary_attachment(content, suffix=".pdf")
        output_prefix = str(Path(temp_dir) / "page")
        pdftoppm_path = shutil.which("pdftoppm")
        if not pdftoppm_path:
            return None
        max_pages = _pdf_ocr_max_pages()
        render = _run_ocr_process(
            # One page past the limit shows whether the document goes on.
            [pdftoppm_path, "-f", "1", "-l", str(max_pages + 1), "-png", temp_pdf, output_prefix],
            timeout_seconds=timeout_seconds,
        )
        if render.returncode != 0:
            return None
        return _extract_rendered_pdf_page_text(temp_dir, max_pages=max_pages, timeout_seconds=timeout_seconds)
    except OSError, subprocess.SubprocessError, ValueError:
        return None
    finally:
        _safe_unlink(temp_pdf, message="Failed to unlink temp PDF")
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


def extract_attachment_text_ocr(
    filename: str, content: bytes, *, mime_type: str | None = None, timeout_seconds: int = 90
) -> str | None:
    """Best-effort OCR for supported attachment types."""
    ext = _dispatch_extension(filename, mime_type)
    if ext == ".pdf":
        text = extract_pdf_text_ocr(filename, content, mime_type=mime_type, timeout_seconds=timeout_seconds)
    else:
        text = extract_image_text_ocr(filename, content, mime_type=mime_type, timeout_seconds=min(timeout_seconds, 30))
    return _storable_text(text) if text else text


def classify_text_extraction_state(filename: str, text: str, *, ocr_used: bool = False) -> str:
    """Return a normalized extraction-state label for extracted attachment text."""
    if ocr_used:
        return "ocr_text_extracted"
    compact = str(text or "").strip()
    ext = _dispatch_extension(filename)
    if ext == ".zip":
        if compact.startswith(_ARCHIVE_TEXT_HEADER):
            return "archive_contents_extracted"
        if compact.startswith(_ARCHIVE_INVENTORY_HEADER):
            return "archive_inventory_extracted"
    return "text_extracted"


__all__ = [
    "_ARCHIVE_INVENTORY_HEADER",
    "_ARCHIVE_TEXT_HEADER",
    "_dispatch_extension",
    "_docx_extractor",
    "_extract_docx",
    "_extract_html",
    "_extract_legacy_binary_office",
    "_extract_opendocument",
    "_extract_pdf",
    "_extract_plain_text",
    "_extract_pptx",
    "_extract_text_with_dispatch",
    "_extract_xlsx",
    "_get_image_embedder",
    "_image_embedder",
    "_optional_extract",
    "_pdf_extractor",
    "_pptx_extractor",
    "_truncate",
    "_xlsx_extractor",
    "attachment_format_profile",
    "attachment_ocr_available_for",
    "attachment_supports_ocr",
    "classify_text_extraction_state",
    "extract_attachment_text_ocr",
    "extract_image_embedding",
    "extract_image_text_ocr",
    "extract_pdf_text_ocr",
    "extract_text",
    "extract_text_with_reason",
    "image_ocr_available",
    "is_image_attachment",
    "ocr_language",
    "pdf_ocr_available",
]
