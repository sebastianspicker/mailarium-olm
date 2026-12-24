"""Attachment discovery MCP tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..models.analysis import EmailAttachmentsInput
from .utils import ToolDepsProto, json_error, json_response, run_with_db

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase


def register(mcp: Any, deps: ToolDepsProto) -> None:
    """Register attachment discovery tools."""

    @mcp.tool(
        name="email_attachments",
        annotations=deps.tool_annotations("Attachment Discovery"),
    )
    async def email_attachments(params: EmailAttachmentsInput) -> str:
        """Attachment discovery: list, search, or get statistics.

        mode='list': browse all attachments with filters and pagination.
        mode='search': find emails with matching attachments.
        mode='stats': aggregate statistics (counts, sizes, type distribution).
        """

        def _work(db: ArchiveDatabase) -> str:
            if params.mode == "list":
                return json_response(
                    db.attachments.list_attachments(
                        filename=params.filename,
                        extension=params.extension,
                        mime_type=params.mime_type,
                        sender=params.sender,
                        limit=params.limit,
                        offset=params.offset,
                    )
                )
            if params.mode == "search":
                results = db.attachments.search_emails_by_attachment(
                    filename=params.filename,
                    extension=params.extension,
                    mime_type=params.mime_type,
                    limit=params.limit + 1,
                )
                shown = results[: params.limit]
                return json_response({"emails": shown, "count": len(shown), "truncated": len(results) > len(shown)})
            if params.mode == "stats":
                return json_response(db.attachments.attachment_stats())
            return json_error(f"Invalid mode: {params.mode}. Use 'list', 'search', or 'stats'.")

        return await run_with_db(deps, _work)
