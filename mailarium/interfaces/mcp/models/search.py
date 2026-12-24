"""MCP input models for search, browse, export, and scan tools."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator

from mailarium.platform.validation import MAX_SCOPE_LENGTH, normalize_scope

from .base import (
    MAX_OFFSET,
    DateRangeInput,
    MessageSearchFilterInput,
    PlainInput,
    StrictInput,
    _validate_olm_path,
    _validate_output_path,
    _validate_runtime_path,
    refuse_unused,
)

# ── Core Search Inputs ───────────────────────────────────────


class EmailSearchStructuredInput(DateRangeInput, MessageSearchFilterInput, StrictInput):
    """Structured JSON search input for automation clients."""

    query: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Semantic search query (natural language).",
    )
    top_k: int = Field(
        default=10,
        ge=1,
        le=30,
        description="Number of results to return (1-30).",
        validation_alias=AliasChoices("top_k", "max_results"),
    )
    cc: str | None = Field(default=None, description="CC recipient filter (partial match).")
    to: str | None = Field(default=None, description="To recipient filter (partial match).")
    bcc: str | None = Field(default=None, description="BCC recipient filter (partial match).")
    priority: int | None = Field(default=None, ge=0, description="Minimum priority level (emails with priority >= this value).")
    min_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Minimum similarity score threshold (0.0-1.0).",
    )
    rerank: bool = Field(
        default=False,
        description="Re-rank results with cross-encoder for better precision (slower).",
    )
    hybrid: bool = Field(
        default=False,
        description="Use hybrid semantic + BM25 keyword search for better recall.",
    )
    topic_id: int | None = Field(
        default=None,
        ge=0,
        description="Filter to emails assigned to this topic (from email_topics tool).",
    )
    cluster_id: int | None = Field(
        default=None,
        ge=0,
        description="Filter to emails in this cluster (from email_clusters tool).",
    )
    expand_query: bool = Field(
        default=False,
        description="Append related keywords stored in the archive. Without stored keywords the query stays unchanged.",
        validation_alias=AliasChoices("expand_query", "query_expansion"),
    )
    category: str | None = Field(
        default=None,
        description="Filter by the exact Outlook category name, ignoring case. E.g., 'Meeting'.",
    )
    is_calendar: bool | None = Field(
        default=None,
        description="Filter by calendar/meeting messages. True = only calendar, False = exclude.",
    )
    attachment_name: str | None = Field(
        default=None,
        description="Filter by attachment filename (partial match). E.g., 'report' or 'budget.xlsx'.",
    )
    attachment_type: str | None = Field(
        default=None,
        description="Filter by attachment file extension. E.g., 'pdf', 'docx', 'xlsx'.",
    )
    scan_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Scan session ID for progressive search. Excludes previously seen emails and tracks new ones.",
    )
    scope: str | None = Field(
        default=None,
        max_length=MAX_SCOPE_LENGTH,
        description=(
            "Optional relevance scope such as 'general', 'finance', or 'research'. "
            "The retriever applies it to this request and chooses explainable hybrid weights automatically."
        ),
    )

    @field_validator("scope")
    @classmethod
    def normalize_retrieval_scope(cls, value: str | None) -> str | None:
        """Normalize scope whitespace/case and reject unsafe or oversized labels."""
        return normalize_scope(value) if value is not None else None


class FindSimilarInput(StrictInput):
    """Input for finding similar emails."""

    uid: str | None = Field(default=None, description="Email UID to find similar emails for.")
    query: str | None = Field(default=None, description="Query text to find similar emails for.")
    top_k: int = Field(default=10, ge=1, le=50, description="Number of results to return (1-50).")
    scan_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Scan session ID for progressive search. Excludes previously seen emails and tracks new ones.",
    )
    scope: str | None = Field(
        default=None,
        max_length=MAX_SCOPE_LENGTH,
        description="Optional per-request relevance scope for the similarity search.",
    )

    @field_validator("scope")
    @classmethod
    def normalize_retrieval_scope(cls, value: str | None) -> str | None:
        """Normalize scope whitespace/case and reject unsafe or oversized labels."""
        return normalize_scope(value) if value is not None else None

    @model_validator(mode="after")
    def at_least_one_input(self):
        """Require either a known email identifier or text to search around."""
        if not self.uid and not self.query:
            raise ValueError("Provide at least one of uid or query.")
        return self


class EmailTriageInput(DateRangeInput, StrictInput):
    """Input for fast-triage email scanning with ultra-compact results."""

    query: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Natural language query for triage scanning.",
    )
    top_k: int = Field(
        default=50,
        ge=1,
        le=100,
        description="Results to return (1-100). Use high values to avoid missing evidence.",
    )
    preview_chars: int = Field(
        default=200,
        ge=0,
        le=500,
        description="Body preview per result. 0=metadata only, 200=decide relevance, 500=extract quotes.",
    )
    sender: str | None = Field(default=None, description="Filter by sender (partial match).")
    folder: str | None = Field(default=None, description="Filter by folder name.")
    has_attachments: bool | None = Field(default=None, description="Filter by attachment presence.")
    hybrid: bool = Field(
        default=False,
        description="Use hybrid semantic + keyword search for better recall.",
    )
    scan_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Scan session ID for progressive search. Excludes previously seen emails and tracks new ones.",
    )
    scope: str | None = Field(
        default=None,
        max_length=MAX_SCOPE_LENGTH,
        description="Optional per-request relevance scope; hybrid weights are chosen automatically.",
    )

    @field_validator("scope")
    @classmethod
    def normalize_retrieval_scope(cls, value: str | None) -> str | None:
        """Normalize scope whitespace/case and reject unsafe or oversized labels."""
        return normalize_scope(value) if value is not None else None


# ── Archive Info Inputs ──────────────────────────────────────


class ListSendersInput(PlainInput):
    """Input for listing senders."""

    limit: int = Field(
        default=30,
        description="Max number of senders to return, sorted by email count.",
        ge=1,
        le=200,
    )


# ── Ingestion Input ──────────────────────────────────────────


class EmailIngestInput(StrictInput):
    """Input for ingesting an OLM email archive."""

    olm_path: str = Field(
        ...,
        description="Absolute path to the .olm file to ingest.",
        min_length=1,
    )
    max_emails: int | None = Field(
        default=None,
        description="Optional cap on number of emails to parse.",
        ge=1,
    )
    batch_size: int = Field(
        default=500,
        ge=1,
        le=5000,
        description="Chunk-write batch size for ingest.",
    )
    dry_run: bool = Field(
        default=False,
        description="If true, parse and chunk without writing to the database.",
    )
    extract_attachments: bool = Field(
        default=False,
        description="If true, extract and index text content from attachments (PDF, DOCX, XLSX, text).",
    )
    extract_entities: bool = Field(
        default=False,
        description="If true, extract named entities (people, orgs, locations) during ingestion.",
    )
    embed_images: bool = Field(
        default=False,
        description=(
            "If true, embed image attachments (JPG, PNG, etc.) into the separate "
            "SigLIP2 image-search space. Automatically enables extract_attachments."
        ),
    )
    incremental: bool = Field(
        default=False,
        description="If true, skip emails already marked complete in the ingest ledger.",
    )
    timing: bool = Field(
        default=False,
        description="If true, include parse/queue/sqlite/entity/analytics/embed timing buckets.",
    )
    vector_index_path: str | None = Field(
        default=None,
        description="Optional custom USearch vector index directory for the ingest run.",
    )
    sqlite_path: str | None = Field(
        default=None,
        description="Optional custom SQLite metadata database path for the ingest run.",
    )

    @field_validator("olm_path")
    @classmethod
    def validate_olm_path(cls, value: str) -> str:
        """Require a readable local file whose extension identifies an OLM archive."""
        validated = _validate_olm_path(value)
        if validated is None:
            raise ValueError("olm_path is required")
        return validated

    @field_validator("vector_index_path")
    @classmethod
    def validate_vector_index_path(cls, value: str | None) -> str | None:
        """Resolve optional vector-index overrides within the permitted runtime boundary."""
        return _validate_runtime_path(value, field_name="vector_index_path")

    @field_validator("sqlite_path")
    @classmethod
    def validate_sqlite_path(cls, value: str | None) -> str | None:
        """Resolve optional SQLite overrides within the permitted runtime boundary."""
        return _validate_runtime_path(value, field_name="sqlite_path")

    @model_validator(mode="after")
    def both_target_paths_or_neither(self):
        """Keep one archive from being paired with another archive's vector index."""
        if (self.vector_index_path is None) != (self.sqlite_path is None):
            raise ValueError("Provide both vector_index_path and sqlite_path, or neither.")
        return self


# ── Export & Browse Inputs ──────────────────────────────────


class EmailExportInput(StrictInput):
    """Input for exporting a single email or conversation thread as HTML/PDF.

    Provide exactly one of ``uid`` (single email) or ``conversation_id`` (thread).
    """

    uid: str | None = Field(
        default=None,
        description="Email UID to export a single email.",
        min_length=1,
    )
    conversation_id: str | None = Field(
        default=None,
        description="Conversation thread ID to export a full thread.",
        min_length=1,
    )
    output_path: str | None = Field(
        default=None,
        description="File path to save export. If omitted, returns HTML string.",
    )
    format: Literal["html", "pdf"] = Field(
        default="html",
        description="Output format: 'html' or 'pdf' (pdf requires weasyprint).",
    )
    render_mode: Literal["retrieval", "forensic"] = Field(
        default="retrieval",
        description="Body render mode: 'retrieval' for normalized text or 'forensic' for source-preserved body text.",
    )

    @field_validator("output_path")
    @classmethod
    def validate_output_path(cls, v: str | None) -> str | None:
        """Reject export destinations outside the configured local output boundary."""
        return _validate_output_path(v)

    @model_validator(mode="after")
    def exactly_one_id(self):
        """Require one export target and forbid in-memory PDF output."""
        if self.uid and self.conversation_id:
            raise ValueError("Provide exactly one of uid or conversation_id, not both.")
        if not self.uid and not self.conversation_id:
            raise ValueError("Provide exactly one of uid or conversation_id.")
        if self.format == "pdf" and self.output_path is None:
            raise ValueError("pdf export requires output_path; omit output_path only for in-memory HTML export.")
        return self


class BrowseInput(DateRangeInput, PlainInput):
    """Input for paginated email browsing, category listing, and calendar browsing."""

    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, description="Starting position.")
    limit: int = Field(default=10, ge=1, le=50, description="Emails per page.")
    folder: str | None = Field(default=None, description="Filter by folder (exact match).")
    sender: str | None = Field(default=None, description="Filter by sender (partial match).")
    category: str | None = Field(default=None, description="Filter by category (exact match).")
    sort_order: Literal["asc", "desc"] = Field(
        default="desc",
        description="Sort order: 'asc' (oldest first) or 'desc' (newest first).",
    )
    include_body: bool = Field(
        default=False,
        description="Include body text in results (default off to save context).",
    )
    render_mode: Literal["retrieval", "forensic"] = Field(
        default="retrieval",
        description="Body render mode when include_body=true: 'retrieval' or 'forensic'.",
    )
    is_calendar: bool | None = Field(
        default=None,
        description="Filter by calendar/meeting messages. True = only calendar emails.",
    )
    list_categories: bool = Field(
        default=False,
        description="If true, return category list with counts instead of emails.",
    )

    @model_validator(mode="after")
    def calendar_filters(self):
        """Reject filters that the category or calendar listing cannot apply."""
        if self.list_categories:
            refuse_unused(
                "list_categories=true",
                self,
                ("sender", "folder", "category", "date_from", "date_to", "is_calendar", "include_body"),
            )
        if self.is_calendar is False:
            raise ValueError("is_calendar=false is not supported: omit is_calendar to browse all emails.")
        if self.is_calendar:
            unsupported = [name for name in ("folder", "sender", "category") if getattr(self, name) is not None]
            if self.sort_order != "desc":
                unsupported.append("sort_order")
            if unsupported:
                raise ValueError(f"is_calendar=true cannot be combined with {', '.join(unsupported)}.")
        return self


class EmailDeepContextInput(StrictInput):
    """Input for deep single-email analysis combining body, thread, evidence, and sender."""

    uid: str = Field(
        ...,
        min_length=1,
        description="Email UID to analyze in depth.",
        validation_alias=AliasChoices("uid", "email_uid"),
    )
    include_thread: bool = Field(default=True, description="Include thread summary and timeline.")
    include_evidence: bool = Field(default=True, description="Include existing evidence from this email.")
    include_sender_stats: bool = Field(
        default=True,
        description="Include sender communication profile.",
        validation_alias=AliasChoices("include_sender_stats", "include_sender_profile"),
    )
    include_conversation_debug: bool = Field(
        default=False,
        description="Include segments and inferred-thread debug metadata.",
    )
    render_mode: Literal["retrieval", "forensic"] = Field(
        default="retrieval",
        description="Body render mode for the returned email body: 'retrieval' or 'forensic'.",
    )
    max_body_chars: int | None = Field(
        default=None,
        ge=0,
        description="Max body text chars (0=unlimited, None=use profile default).",
    )
    body_offset: int = Field(
        default=0,
        ge=0,
        description="Start position in the body; pass next_body_offset from the previous response to read on.",
    )


# ── Discovery & Scan Inputs ─────────────────────────────────


class EmailDiscoveryInput(StrictInput):
    """Input for keyword/suggestion discovery.

    mode='keywords': top keywords (filterable by sender/folder).
    mode='suggestions': categorized search suggestions.
    """

    mode: Literal["keywords", "suggestions"] = Field(
        ...,
        description="Discovery mode: 'keywords' or 'suggestions'.",
    )
    sender: str | None = Field(default=None, description="Filter keywords by sender email.")
    folder: str | None = Field(default=None, description="Filter keywords by folder name.")
    limit: int = Field(default=30, ge=1, le=200, description="Max results to return.")

    @model_validator(mode="after")
    def supported_filters(self):
        """Reject filters that suggestions cannot apply."""
        if self.mode == "suggestions":
            refuse_unused("mode='suggestions'", self, ("sender", "folder"))
        return self


class EmailScanInput(StrictInput):
    """Input for scan session management.

    action='status': session stats (seen count, candidate counts).
    action='flag': flag UIDs as candidates with a label.
    action='candidates': return flagged candidates, optionally filtered.
    action='reset': clear a session (or all if scan_id='__all__').
    """

    action: Literal["status", "flag", "candidates", "reset"] = Field(
        ...,
        description="Scan action: 'status', 'flag', 'candidates', or 'reset'.",
    )
    scan_id: str = Field(
        ...,
        description="Scan session identifier (e.g., 'project_review_2026', 'migration_notes').",
        min_length=1,
        max_length=100,
    )
    uids: list[str] | None = Field(
        default=None,
        description="Email UIDs to flag (for action='flag'). Max 50 per call.",
        max_length=50,
    )
    label: str | None = Field(
        default=None,
        description="Label for flagging or filtering candidates (e.g., 'decision', 'relevant', 'maybe').",
    )
    phase: int | None = Field(
        default=None,
        ge=1,
        le=3,
        description="Phase marker: 1=scan, 2=refine, 3=deep.",
    )
    score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Relevance score to record with flagged candidates.",
    )
