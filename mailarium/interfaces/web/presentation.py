"""Pure helper utilities for Streamlit web UI behavior."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from html import escape
from typing import Any

from mailarium.platform.sanitization import csv_safe_cell


def build_active_filter_labels(filters: Mapping[str, Any]) -> list[str]:
    """Convert active search filters into concise human-readable labels."""
    labels: list[str] = []

    sender_value = _normalize_optional_text(filters.get("sender"))
    subject_value = _normalize_optional_text(filters.get("subject"))
    folder_value = _normalize_optional_text(filters.get("folder"))
    cc_value = _normalize_optional_text(filters.get("cc"))
    to_value = _normalize_optional_text(filters.get("to"))
    bcc_value = _normalize_optional_text(filters.get("bcc"))

    text_labels = (
        ("Sender", sender_value),
        ("To", to_value),
        ("Subject", subject_value),
        ("Folder", folder_value),
        ("CC", cc_value),
        ("BCC", bcc_value),
    )
    labels.extend(f"{name}: {value}" for name, value in text_labels if value)
    if filters.get("has_attachments") is True:
        labels.append("Has attachments")
    priority = filters.get("priority")
    if priority is not None:
        labels.append(f"Priority ≥ {priority}")
    email_type = _normalize_optional_text(filters.get("email_type"))
    if email_type:
        labels.append(f"Type: {email_type}")
    date_from = _normalize_optional_text(filters.get("date_from"))
    if date_from:
        labels.append(f"From: {date_from}")
    date_to = _normalize_optional_text(filters.get("date_to"))
    if date_to:
        labels.append(f"To date: {date_to}")
    min_score = filters.get("min_score")
    if min_score is not None:
        labels.append(f"Min score: {min_score:.2f}")

    return labels


def sort_search_results(results: Iterable[Any], sort_by: str) -> list[Any]:
    """Sort search results by the specified criterion; relevance is the order the search engine ranked them in."""
    items = list(results)
    if sort_by == "date_desc":
        return sorted(items, key=_date_key, reverse=True)
    if sort_by == "date_asc":
        return sorted(items, key=_date_key)
    if sort_by == "sender_asc":
        return sorted(items, key=_sender_key)
    return items


def single_line_markup(markup: str) -> str:
    """Encode line breaks so stored text stays inside its HTML block.

    ``st.markdown`` ends an HTML block at a blank line and parses the rest as Markdown, which would
    load images named in mail text.
    """
    return markup.replace("\r\n", "&#10;").replace("\r", "&#10;").replace("\n", "&#10;")


def build_filter_chip_html(labels: list[str]) -> str:
    """Render safe chip HTML for active filter labels."""
    return "".join(f"<span class='filter-chip'>{escape(label)}</span>" for label in labels)


def build_export_payload(
    query: str,
    results: Iterable[Any],
    filters: dict[str, Any],
    sort_by: str,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Serialize results with query, filters, sort order, count, and a UTC generation timestamp."""
    serialized_results = [_serialize_result(result) for result in results]
    timestamp = generated_at or datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    return {
        "query": query,
        "count": len(serialized_results),
        "results": serialized_results,
        "filters": filters,
        "sort_by": sort_by,
        "generated_at": timestamp,
    }


def build_csv_export(results: list[Any]) -> str:
    """Serialize result summaries to formula-safe CSV text."""
    output = io.StringIO()
    fieldnames = ["date", "sender", "subject", "folder", "score", "text_preview"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for result in results:
        meta = result.metadata
        text = result.text or ""
        writer.writerow(
            {
                "date": str(meta.get("date", ""))[:10],
                "sender": csv_safe_cell(meta.get("sender_name") or meta.get("sender_email", "")),
                "subject": csv_safe_cell(meta.get("subject", "")),
                "folder": csv_safe_cell(meta.get("folder", "")),
                # A keyword-only hit has no measured similarity, only a placeholder.
                "score": "" if getattr(result, "score_calibration", "") == "synthetic" else f"{result.score:.2f}",
                "text_preview": csv_safe_cell(text[:300]),
            }
        )
    return output.getvalue()


def _serialize_result(result: Any) -> dict[str, Any]:
    """Serialize a search result to a dictionary for export."""
    if hasattr(result, "to_dict"):
        value = result.to_dict()
        if isinstance(value, dict):
            return value

    return {
        "chunk_id": str(getattr(result, "chunk_id", "")),
        "score": float(getattr(result, "score", 0.0)),
        "metadata": dict(getattr(result, "metadata", {})),
        "text": str(getattr(result, "text", "")),
    }


def _date_key(result: Any) -> str:
    """Extract the date string from result metadata for sorting."""
    metadata = getattr(result, "metadata", {}) or {}
    return str(metadata.get("date", "")).strip()


def _sender_key(result: Any) -> str:
    """Extract the sender name/email from result metadata for sorting."""
    metadata = getattr(result, "metadata", {}) or {}
    sender_name = str(metadata.get("sender_name", "")).strip()
    sender_email = str(metadata.get("sender_email", "")).strip()
    return (sender_name or sender_email).lower()


def _normalize_optional_text(value: str | None) -> str | None:
    """Normalize optional text by stripping whitespace, returning None if empty."""
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


RELEVANCE_LABELS = ("Tangential", "Background", "Supporting", "Significant", "Critical")


def relevance_label(value: Any) -> str:
    """Name a 1-5 evidence relevance with its number, clamping stored outliers."""
    try:
        relevance = max(1, min(5, int(value)))
    except TypeError, ValueError:
        relevance = 1
    return f"{relevance} · {RELEVANCE_LABELS[relevance - 1]}"


def quote_markup(quote: str, *, verified: bool) -> str:
    """Mark a quote found in its stored message; underline any other one, so the state is not color alone."""
    return f"<span class='{'marked' if verified else 'not-marked'}'>{escape(quote)}</span>"


def build_register_table_html(rows: Sequence[Mapping[str, Any]], columns: Mapping[str, str], numeric: Iterable[str] = ()) -> str:
    """Render derived rows as an escaped, accessible table; ``columns`` maps row keys to headings."""
    numeric_keys = set(numeric)

    def cell(key: str, value: Any) -> str:
        css = " class='is-num'" if key in numeric_keys else ""
        if isinstance(value, float):
            value = f"{value:,.4f}".rstrip("0").rstrip(".") if abs(value) < 1 else f"{value:,.2f}"
        elif isinstance(value, int) and not isinstance(value, bool):
            value = f"{value:,}"
        return f"<td{css}>{escape('' if value is None else str(value))}</td>"

    head = "".join(
        f"<th scope='col'{' class=is-num' if key in numeric_keys else ''}>{escape(label)}</th>" for key, label in columns.items()
    )
    body = "".join("<tr>" + "".join(cell(key, row.get(key)) for key in columns) + "</tr>" for row in rows)
    return single_line_markup(
        "<div class='register-table-wrap'><table class='register-table'>"
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
    )
