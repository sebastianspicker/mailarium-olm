"""Reporting and export MCP tools."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from ..models.analysis import EmailReportInput
from .utils import ToolDepsProto, json_error, json_response, run_with_db

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

logger = logging.getLogger(__name__)

_FULL_ADDRESS = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")
# The archive filter matches substrings, so an exact address is picked out of every substring match.
_ALL_MATCHES = 1_000_000


def _report_warnings(generator: Any) -> list[str]:
    """Normalize a generator warning list while discarding blank or non-list values."""
    warnings = getattr(generator, "last_warnings", [])
    if not isinstance(warnings, list):
        return []
    return [str(item) for item in warnings if str(item).strip()]


def register(mcp: Any, deps: ToolDepsProto) -> None:
    """Register reporting and export tools."""

    @mcp.tool(
        name="email_report",
        annotations=deps.write_tool_annotations("Generate Email Report"),
    )
    async def email_report(params: EmailReportInput) -> str:
        """Generate reports: archive overview, network export, or writing analysis.

        type='archive': self-contained HTML report with overview, top senders, volume.
        type='network': GraphML export for Gephi/Cytoscape visualization.
        type='writing': writing style and readability metrics per sender.
        """

        def _work(db: ArchiveDatabase) -> str:
            if params.type == "archive":
                from mailarium.investigation.report_generator import ReportGenerationError, ReportGenerator

                generator = ReportGenerator(db)
                try:
                    generator.generate(
                        title=params.title,
                        output_path=params.output_path,
                        privacy_mode=params.privacy_mode,
                    )
                except ReportGenerationError as exc:
                    return json_error(str(exc))

                warnings = _report_warnings(generator)
                status = "degraded" if warnings else "ok"
                return json_response(
                    {
                        "status": status,
                        "output_path": params.output_path,
                        "privacy_mode": params.privacy_mode,
                        "warnings": warnings,
                    }
                )

            if params.type == "network":
                from mailarium.investigation.network_analysis import CommunicationNetwork

                return json_response(CommunicationNetwork(db).export_graphml(params.output_path))

            return json_error(f"Invalid type: {params.type}. Use 'archive', 'network', or 'writing'.")

        def _writing() -> str:
            # The analysis may search, which must not happen under the archive-operation lock.
            db = deps.get_archive_database()
            if not db:
                return deps.DB_UNAVAILABLE
            return _writing_analysis(deps, db, params.sender, params.limit)

        if params.type == "writing":
            return await deps.offload(_writing)
        return await run_with_db(deps, _work)


def _writing_analysis(deps: ToolDepsProto, db: ArchiveDatabase, sender: str | None, limit: int) -> str:
    """Analyze one sender or top archive senders and format the resulting style report."""
    from mailarium.investigation.writing_analyzer import WritingAnalyzer

    retriever = deps.get_retriever()
    analyzer = WritingAnalyzer()
    if sender:
        return _single_sender_writing_analysis(_sender_texts(db, retriever, sender, limit), analyzer, sender)
    return _top_sender_writing_analysis(db, retriever, analyzer, limit)


def _sender_texts(db: ArchiveDatabase, retriever: Any, sender_filter: str, max_texts: int = 50) -> list[str]:
    """Get email body texts for a sender, preferring the SQLite archive.

    A full address matches that sender only; anything else matches part of the address.
    """
    address = sender_filter.casefold() if _FULL_ADDRESS.fullmatch(sender_filter) else None

    def _matches(sender: str | None) -> bool:
        return address is None or (sender or "").casefold() == address

    if db:
        try:
            limit = _ALL_MATCHES if address else max_texts
            emails = db.queries.list_emails_paginated(sender=sender_filter, limit=limit, offset=0)
            uids = [email["uid"] for email in emails.get("emails", []) if _matches(email.get("sender_email"))][:max_texts]
            if uids:
                full_map = db.queries.get_emails_full_batch(uids)
                return [full.get("body_text", "") for full in full_map.values() if full and full.get("body_text")][:max_texts]
        except Exception:
            logger.debug("SQLite query failed for sender %r, falling back", sender_filter, exc_info=True)
    try:
        results = retriever.search_filtered(query="email", top_k=max_texts, sender=sender_filter)
        return [result.text for result in results if result.text and _matches(result.metadata.get("sender_email"))]
    except Exception:
        logger.debug("search_filtered failed for sender %r", sender_filter, exc_info=True)
        return []


def _single_sender_writing_analysis(texts: list[str], analyzer: Any, sender: str) -> str:
    """Analyze one sender only when enough mailbox text exists to produce a profile."""
    if not texts:
        return json_error(f"No emails found for sender: {sender}")
    profile = analyzer.analyze_sender_profile(texts, sender)
    if not profile:
        return json_error(f"Not enough content to analyze: {sender}")
    return json_response(profile)


def _top_sender_writing_analysis(db: ArchiveDatabase, retriever: Any, analyzer: Any, limit: int) -> str:
    """Build writing profiles for top senders while skipping missing addresses and empty analyses."""
    if not db:
        return json_error("SQLite database not available.")
    try:
        senders = db.queries.top_senders(limit=limit)
    except Exception:
        return json_error("Could not fetch sender list.")
    profiles = []
    for sender in senders:
        email_addr = sender.get("sender_email", "")
        if not email_addr:
            continue
        profile = analyzer.analyze_sender_profile(_sender_texts(db, retriever, email_addr, max_texts=30), email_addr)
        if profile:
            profiles.append(profile)
    return json_response(profiles)
