"""Resolve metadata filters to the matching messages before vector and keyword retrieval."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from mailarium.archive.repositories.queries import ChunkMetadataPrefilter
from mailarium.archive.vectors import get_vector_ids_for_uids

from .models import SearchResult

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

    from .result_filters import SearchFilters
    from .visibility import ResultVisibility

_ASCII_TERM = re.compile(r"[a-z0-9@._-]+")


@dataclass(frozen=True, slots=True)
class MatchingMessages:
    """The messages that pass the metadata filters, in the forms the retrieval channels accept."""

    uids: set[str]
    chunk_ids: set[str] | None = None

    @property
    def where(self) -> dict[str, Any]:
        """Return the vector-collection filter that admits only these messages."""
        return {"uid": {"$in": self.uids}}


class FilterResolver:
    """Find every message that passes the metadata filters and is visible to default retrieval."""

    def __init__(self, database: ArchiveDatabase | None, visibility: ResultVisibility) -> None:
        """Bind the caller-owned archive and the visibility policy applied to every result."""
        self._database = database
        self._visibility = visibility

    def resolve(self, filters: SearchFilters, *, with_chunk_ids: bool) -> MatchingMessages | None:
        """Return the matching messages, or None when the filters cannot be resolved without ranking."""
        metadata_filters = replace(filters, min_score=None)
        database = self._database
        if database is None or not metadata_filters.has_filters:
            return None

        def keep(metadatas: list[dict[str, Any]]) -> list[dict[str, Any]]:
            rows = [SearchResult(chunk_id="", text="", metadata=metadata, distance=0.0) for metadata in metadatas]
            return [row.metadata for row in metadata_filters.apply(self._visibility.visible(rows), use_rerank=False)]

        uids = database.queries.matching_message_uids(_prefilter(metadata_filters), keep)
        if uids is None:
            return None
        return MatchingMessages(uids, get_vector_ids_for_uids(database, list(uids)) if with_chunk_ids else None)

    def release(self) -> list[Any]:
        """Drop the archive reference; the resolver owns no closable resources."""
        self._database = None
        return []


def _prefilter(filters: SearchFilters) -> ChunkMetadataPrefilter:
    """Translate the filters into SQL conditions that no matching chunk fails."""
    texts = (
        filters.sender,
        filters.subject,
        filters.cc,
        filters.to,
        filters.bcc,
        filters.email_type,
        filters.category,
        filters.attachment_name,
        filters.attachment_type,
    )
    flags = {"has_attachments": filters.has_attachments, "is_calendar_message": filters.is_calendar}
    return ChunkMetadataPrefilter(
        terms=tuple(term for text in texts if (term := _ascii_term(text))),
        folder_term=_ascii_term(filters.folder),
        true_flags=tuple(name for name, wanted in flags.items() if wanted),
        date_from=filters.date_from,
        date_to=filters.date_to,
        min_priority=filters.priority,
        uids=filters.allowed_uids,
    )


def _ascii_term(text: str | None) -> str:
    """Return the longest part of a filter text that SQLite can match without folding other scripts."""
    return max(_ASCII_TERM.findall((text or "").lower()), key=len, default="")
