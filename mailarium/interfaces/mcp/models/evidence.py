"""MCP input models for evidence management, chain of custody, and dossier tools."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator

from .base import MAX_OFFSET, PlainInput, StrictInput, _default_output_path, _validate_output_path

# ── Evidence Management Inputs ──────────────────────────────


class EvidenceAddInput(StrictInput):
    """Input for adding an evidence item."""

    email_uid: str = Field(..., description="UID of the source email (from search results).", min_length=1)
    category: str = Field(
        ...,
        description=(
            "User-defined category for this evidence item, such as fact, decision, commitment, contradiction, risk, or general."
        ),
        min_length=1,
        max_length=80,
    )
    key_quote: str = Field(
        ...,
        description=(
            "Exact quote from the email's subject or body text that constitutes evidence. It is verified only when it "
            "appears there literally, with the same case, punctuation and numbers."
        ),
        min_length=1,
    )
    summary: str = Field(
        ...,
        description="Brief description of why this is evidence (1-2 sentences).",
        min_length=1,
    )
    relevance: int = Field(
        ...,
        ge=1,
        le=5,
        description="Relevance rating: 1=tangential, 2=minor, 3=moderate, 4=significant, 5=critical.",
    )
    notes: str = Field(
        default="",
        description="Optional analyst notes.",
    )


class EvidenceGetInput(PlainInput):
    """Input for getting a single evidence item."""

    evidence_id: int = Field(..., ge=1, description="ID of the evidence item.")


class EvidenceUpdateInput(StrictInput):
    """Input for updating an evidence item."""

    evidence_id: int = Field(..., ge=1, description="ID of the evidence item to update.")
    category: str | None = Field(
        default=None,
        description="New user-defined evidence category.",
        min_length=1,
        max_length=80,
    )
    key_quote: str | None = Field(
        default=None, description="New exact quote from the email's subject or body text.", min_length=1
    )
    summary: str | None = Field(default=None, description="New summary of why this is evidence.", min_length=1)
    relevance: int | None = Field(default=None, ge=1, le=5, description="New relevance rating (1-5).")
    notes: str | None = Field(default=None, description="New notes for the analyst.")

    @model_validator(mode="after")
    def require_update(self) -> EvidenceUpdateInput:
        """Reject no-op evidence updates that would otherwise appear successful."""
        if all(
            value is None
            for value in (
                self.category,
                self.key_quote,
                self.summary,
                self.relevance,
                self.notes,
            )
        ):
            raise ValueError("At least one evidence field must be provided")
        return self


class EvidenceRemoveInput(PlainInput):
    """Input for removing an evidence item."""

    evidence_id: int = Field(..., ge=1, description="ID of the evidence item to remove.")


class EvidenceExportInput(StrictInput):
    """Input for exporting the evidence report."""

    output_path: str = Field(
        default_factory=lambda: _default_output_path("evidence_report", ".html"),
        description="Output file path for the evidence report. Default: a timestamped name below the output root.",
    )
    format: Literal["html", "csv", "pdf"] = Field(
        default="html",
        description="Output format: 'html', 'csv', or 'pdf' (pdf requires weasyprint).",
    )
    min_relevance: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Only include items with this minimum relevance.",
    )
    category: str | None = Field(default=None, description="Only include items in this category.")

    @field_validator("output_path")
    @classmethod
    def validate_output_path(cls, v: str) -> str:
        """Reject evidence-export destinations outside the configured local output boundary."""
        return _validate_output_path(v)  # type: ignore[return-value]


class EvidenceAddBatchInput(PlainInput):
    """Input for batch-adding evidence items."""

    items: list[EvidenceAddInput] = Field(
        ...,
        description="List of evidence items to add (1-20 per batch).",
        min_length=1,
        max_length=20,
    )


class EvidenceQueryInput(PlainInput):
    """Input for querying evidence items (list, search, or timeline).

    Omit query to list; set query to search. Use sort='date' for timeline view.
    """

    query: str | None = Field(
        default=None,
        description="Text to search for across key_quote, summary, and notes. Omit to list all.",
        max_length=500,
    )
    sort: Literal["relevance", "date"] = Field(
        default="relevance",
        description="Sort order: 'relevance' (default) or 'date' (chronological timeline).",
    )
    category: str | None = Field(default=None, description="Filter by category.")
    min_relevance: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Minimum relevance score.",
    )
    email_uid: str | None = Field(
        default=None,
        description="Filter to evidence from a specific email.",
    )
    limit: int = Field(default=25, ge=1, le=200, description="Max evidence items to return.")
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, description="Pagination offset.")
    include_quotes: bool = Field(
        default=False,
        description="Include full key_quote text. Default: compact mode with 80-char preview.",
    )

    @model_validator(mode="after")
    def search_has_no_email_filter(self):
        """Reject a filter that the evidence text search cannot apply."""
        if self.query and self.email_uid:
            raise ValueError("query cannot be combined with email_uid; omit one of them.")
        return self


class EvidenceOverviewInput(PlainInput):
    """Input for evidence overview (stats + categories combined)."""

    category: str | None = Field(default=None, description="Filter stats by category.")
    min_relevance: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Filter stats by minimum relevance.",
    )


# ── Chain of Custody Inputs ─────────────────────────────────


class CustodyChainInput(PlainInput):
    """Input for viewing chain-of-custody audit trail."""

    target_type: Literal["email", "evidence", "ingestion_run", "export"] | None = Field(
        default=None,
        description="Filter by target type: 'email', 'evidence', 'ingestion_run', 'export'.",
    )
    target_id: str | None = Field(
        default=None,
        description="Filter by target ID (e.g., email UID, evidence ID).",
    )
    action: (
        Literal[
            "ingest_start",
            "ingest_failed",
            "evidence_add",
            "evidence_update",
            "evidence_remove",
            "export",
            "dossier_generate",
            "verify",
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "Filter by action type: 'ingest_start', 'ingest_failed', 'evidence_add', 'evidence_update', "
            "'evidence_remove', 'export', 'dossier_generate', 'verify'."
        ),
    )
    limit: int = Field(default=50, ge=1, le=200, description="Max events to return.")
    compact: bool = Field(
        default=True,
        description="Compact mode: omit details JSON and content_hash. Set false for full audit detail.",
    )


class EmailProvenanceInput(StrictInput):
    """Input for full email provenance lookup."""

    email_uid: str = Field(
        ...,
        description="Email UID to trace provenance for.",
        min_length=1,
        validation_alias=AliasChoices("email_uid", "uid"),
    )


class EvidenceProvenanceInput(PlainInput):
    """Input for full evidence provenance lookup."""

    evidence_id: int = Field(
        ...,
        ge=1,
        description="Evidence item ID to trace provenance for.",
    )


# ── Dossier Generation Inputs ───────────────────────────────


class EmailDossierInput(StrictInput):
    """Input for generating or previewing a proof dossier.

    Set preview_only=True to check scope before full generation.
    """

    preview_only: bool = Field(
        default=False,
        description="If true, return counts and scope only (no file generated).",
    )
    output_path: str = Field(
        default_factory=lambda: _default_output_path("dossier", ".html"),
        description="File path for the generated dossier. Default: a timestamped name below the output root.",
    )
    format: Literal["html", "pdf"] = Field(
        default="html",
        description="Output format: 'html' or 'pdf' (pdf requires weasyprint).",
    )
    title: str = Field(
        default="Evidence Collection",
        description="Title for the collection cover page.",
    )
    collection_reference: str = Field(
        default="",
        description="Optional project or collection reference.",
    )
    custodian: str = Field(default="", description="Name of the collection owner or evidence custodian.")
    prepared_by: str = Field(default="", description="Name/role of preparer.")
    min_relevance: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Only include evidence with this minimum relevance.",
    )
    category: str | None = Field(default=None, description="Only include this category.")
    include_relationships: bool = Field(default=True, description="Include relationship analysis.")
    include_custody: bool = Field(default=True, description="Include chain-of-custody log.")
    persons_of_interest: list[str] | None = Field(
        default=None,
        description="Email addresses to focus relationship analysis on.",
    )

    @field_validator("output_path")
    @classmethod
    def validate_output_path(cls, v: str) -> str:
        """Reject dossier destinations outside the configured local output boundary."""
        return _validate_output_path(v)  # type: ignore[return-value]
