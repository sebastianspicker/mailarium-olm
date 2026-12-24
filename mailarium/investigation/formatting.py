"""Investigation-specific presentation and report-formatting helpers."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mailarium.archive.repositories.evidence_queries import quote_span
from mailarium.model.html_text import looks_like_html
from mailarium.platform.design import FONT, FONT_MONO, LIGHT, css_tokens, wordmark_svg
from mailarium.platform.repo_paths import PathPolicyError, validate_new_output_path

if TYPE_CHECKING:
    from jinja2 import Environment

_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


def resolve_body_for_render(email_dict: Mapping[str, Any], render_mode: str = "retrieval") -> tuple[str, str]:
    """Resolve the body text and provenance for a requested render mode."""
    mode = "forensic" if render_mode == "forensic" else "retrieval"
    if mode == "forensic":
        forensic_text = (email_dict.get("forensic_body_text") or "").strip()
        if forensic_text:
            return forensic_text, str(email_dict.get("forensic_body_source") or "forensic_body_text")
    return (email_dict.get("body_text") or ""), str(email_dict.get("normalized_body_source") or "body_text")


def weak_message_semantics(email_dict: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a consistent answer-facing explanation for weak message bodies."""
    body_kind = str(email_dict.get("body_kind") or "")
    body_empty_reason = str(email_dict.get("body_empty_reason") or "")
    recovery_strategy = str(email_dict.get("recovery_strategy") or "")
    recovery_confidence = float(email_dict.get("recovery_confidence") or 0.0)

    definitions = {
        "image_only": (
            "Image-only message",
            "The message matched, but no recoverable body text was found beyond image-backed content.",
            "content",
        ),
        "source_shell_only": (
            "Source-shell message",
            "The message matched, but only source-shell structure or metadata was recoverable, not visible authored text.",
            "content",
        ),
        "metadata_only_reply": (
            "Metadata-only reply",
            "The reply matched, but only reply metadata was recoverable; no authored reply body text was found.",
            "content",
        ),
        "true_blank": (
            "Blank message",
            "The message matched, but no recoverable body text was present in the export surfaces.",
            "empty",
        ),
    }
    definition = definitions.get(body_empty_reason)
    if definition is None:
        return None
    label, explanation, default_kind = definition
    return {
        "is_weak": True,
        "code": body_empty_reason,
        "label": label,
        "explanation": explanation,
        "body_kind": body_kind or default_kind,
        "body_empty_reason": body_empty_reason,
        "recovery_strategy": recovery_strategy,
        "recovery_confidence": recovery_confidence,
    }


def format_date(iso_date: str | None) -> str:
    """Convert ISO date string to human-readable format.

    '2024-01-15T10:30:00' → 'January 15, 2024, 10:30 AM'
    '2024-01-15' → 'January 15, 2024'
    Falls back to the original string on parse failure.
    """
    if not iso_date:
        return ""
    for fmt in (
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(iso_date.strip(), fmt)
            if dt.hour or dt.minute:
                return dt.strftime("%B %d, %Y, %I:%M %p").replace(" 0", " ")
            return dt.strftime("%B %d, %Y").replace(" 0", " ")
        except ValueError:
            continue
    return iso_date


def format_file_size(size_bytes: int | None) -> str:
    """Format file size in human-readable units."""
    if size_bytes is None or size_bytes < 0:
        return ""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


# Zero-width joiners shape emoji and some scripts, so they are escaped only next to an ASCII character or an edge.
_INVISIBLE_JOINER_RE = re.compile(r"(?:(?<![^\x00-\x7f])[\u200c\u200d]|[\u200c\u200d](?![^\x00-\x7f]))")


def visible_controls(text: str | None) -> str:
    """Show direction overrides and other invisible control characters of a header field as ``[U+202E]``."""

    def escaped(character: str) -> str:
        return f"[U+{ord(character):04X}]"

    def show(character: str) -> str:
        hidden = unicodedata.category(character) in {"Cc", "Cf", "Zl", "Zp"} and character not in "\t\n\r\u200c\u200d"
        return escaped(character) if hidden else character

    joined = _INVISIBLE_JOINER_RE.sub(lambda match: escaped(match.group()), str(text or ""))
    return "".join(show(character) for character in joined)


def split_passages(text: str, quotes: Iterable[str]) -> list[tuple[str, bool]]:
    """Cut stored text into consecutive parts and flag those that a quote covers; joined, the parts equal the text."""
    parts: list[tuple[str, bool]] = []
    end = 0
    for start, stop in sorted(span for quote in quotes if (span := quote_span(text, quote))):
        if start > end:
            parts.append((text[end:start], False))
        if stop > end:
            parts.append((text[max(start, end) : stop], True))
            end = stop
    parts.append((text[end:], False))
    return [part for part in parts if part[0]]


def template_environment() -> Environment:
    """Return the escaping template environment shared by every HTML export."""
    from jinja2 import Environment, FileSystemLoader

    environment = Environment(loader=FileSystemLoader(str(_TEMPLATE_DIR)), autoescape=True)
    environment.filters["visible"] = visible_controls
    environment.filters["passages"] = split_passages
    environment.globals.update(tokens=css_tokens("light"), font=FONT, mono=FONT_MONO, wordmark=wordmark_svg(ink=LIGHT["ink"]))
    return environment


# Regex to strip HTML tags (handles multi-line tags)
_HTML_TAG_RE = re.compile(r"<[^>]+>", re.DOTALL)
# Collapse runs of whitespace (but preserve paragraph breaks)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def strip_html_tags(text: str | None) -> str:
    """Strip HTML tags from text, returning clean plain text.

    Handles common HTML email patterns: converts <br> and block elements
    to newlines, strips all remaining tags, and decodes HTML entities.
    """
    if not text:
        return ""
    if not looks_like_html(text):
        return text
    # Quick check: if there are no HTML tags or entities, return as-is
    if "<" not in text and "&" not in text:
        return text
    # Text with entities but no tags - just decode entities
    if "<" not in text:
        return unescape(text)
    # Remove <style>...</style> and <script>...</script> blocks including their text content
    result = re.sub(r"<(style|script)[^>]*>.*?</\1>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # Strip HTML comment fragments (<!--[if gte mso 9]-->, <!-- ... -->)
    result = re.sub(r"<!--[\s\S]*?-->", "", result)
    # Replace <br>, <br/>, <br /> with newlines
    result = re.sub(r"<br\s*/?>", "\n", result, flags=re.IGNORECASE)
    # Replace block-level closing tags with newlines for readability
    result = re.sub(
        r"</(?:p|div|tr|li|h[1-6]|blockquote|pre|table|thead|tbody|tfoot)>",
        "\n",
        result,
        flags=re.IGNORECASE,
    )
    result = _HTML_TAG_RE.sub("", result)
    # Decode HTML entities (&amp; → &, &lt; → <, &#8230; → …, etc.)
    result = unescape(result)
    result = _MULTI_BLANK_RE.sub("\n\n", result)
    return result.strip()


def render_html_or_pdf(html: str, output_path: str, fmt: str) -> tuple[Path, bytes, dict[str, Any]]:
    """Return the validated new path, the bytes to write there and the result to report, without writing anything.

    If ``fmt`` is ``"pdf"`` but WeasyPrint is not installed or cannot load its
    native libraries, falls back to HTML and includes a ``note`` key in the result.
    """
    output = validate_new_output_path(output_path)
    if fmt.lower() != "pdf":
        return output, html.encode("utf-8"), {"output_path": output_path, "format": fmt}
    try:
        from weasyprint import HTML as WeasyprintHTML
    except (ImportError, OSError) as error:
        missing = isinstance(error, ImportError)
        problem = "is not installed" if missing else "cannot load its native libraries"
        fallback_output_path = str(output.with_suffix(".html"))
        try:
            output = validate_new_output_path(fallback_output_path)
        except PathPolicyError as exc:
            raise PathPolicyError(f"PDF export needs WeasyPrint, which {problem}, so it falls back to HTML. {exc}") from exc
        note = (
            "weasyprint not installed; saved as HTML. Install with: pip install weasyprint"
            if missing
            else f"weasyprint cannot load its native libraries; saved as HTML. {error}"
        )
        return output, html.encode("utf-8"), {"output_path": fallback_output_path, "format": "html", "note": note}
    return output, WeasyprintHTML(string=html).write_pdf(), {"output_path": output_path, "format": "pdf"}


def write_html_or_pdf(html: str, output_path: str, fmt: str) -> dict[str, Any]:
    """Write HTML content to disk as HTML or PDF.

    Returns:
        ``{"output_path": str, "format": str}`` (plus optional ``"note"`` when a PDF fell back to HTML).
    """
    output, data, result = render_html_or_pdf(html, output_path, fmt)
    write_new_file(output, data)
    return result


def write_new_file(output: Path, data: bytes) -> None:
    """Create a file with its parent directories; an existing file is never overwritten.

    When writing fails, the unfinished file goes, so that nobody takes it for a complete one.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    stream = output.open("xb")  # fails if the file exists, so what is removed below was created here
    try:
        with stream:
            stream.write(data)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
