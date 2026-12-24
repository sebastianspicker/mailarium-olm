"""Support-type classification for retrieved results."""

from __future__ import annotations

import re
from typing import Any

from mailarium.model.data_shapes import as_dict

from .text import _text

# Whole English and German words; German compounds may start or end with "Termin". "determine" is not one of them.
_CALENDAR_WORD_RE = re.compile(
    r"\b(?:calendars?|\w*meetings?|invit(?:e|es|ed|ing|ation|ations)|\w*besprechung(?:en|s\w+)?"
    r"|(?!\w*determin)\w*termin(?:e|en|es|s)?"
    r"|termin(?:plan|kalender|einladung|vorschl|absage|bestätig|verschieb|anfrage|übersicht|serie|abstimmung|findung)\w*)\b",
    re.IGNORECASE,
)


def _basic_support_type(metadata: dict[str, Any], text: str) -> str | None:
    """Classify attachment, segment, or calendar support from metadata and conservative text cues."""
    if _text(metadata.get("attachment_filename") or metadata.get("filename")).strip():
        return "attachment"
    if _text(metadata.get("score_kind")) == "segment_sql" or _text(metadata.get("segment_type")).strip():
        return "segment"
    if bool(metadata.get("is_calendar_message")) or _CALENDAR_WORD_RE.search(text):
        return "calendar"
    return None


def _support_type_for_result(result: Any) -> str:
    """Determine the support type for a search result.

    Classifies a result as body, segment, attachment, or calendar evidence.

    Args:
        result: The search result object to classify.

    Returns:
        A string representing the support type classification.
    """
    metadata = as_dict(result.metadata)
    explicit_support_type = _text(metadata.get("support_type")).strip().lower()
    if explicit_support_type in {"body", "segment", "attachment", "calendar"}:
        return explicit_support_type

    text = " ".join(
        part
        for part in (
            _text(getattr(result, "text", "")),
            _text(metadata.get("subject")),
            _text(metadata.get("body_render_source")),
            _text(metadata.get("segment_type")),
            _text(metadata.get("source_type")),
        )
        if part
    ).lower()

    basic = _basic_support_type(metadata, text)
    if basic is not None:
        return basic
    return "body"
