"""MCP tools for synchronized EWS state and immutable action proposals."""

from __future__ import annotations

import sqlite3
from typing import Any

from pydantic import Field

from ..models.base import MAX_OFFSET, StrictInput
from .utils import ToolDepsProto, json_error, json_response, run_exclusive_job


class MailboxAccountInput(StrictInput):
    """Validate the account identifier required by account-scoped mailbox tools."""

    account_id: str = Field(min_length=1, max_length=200)


class MailboxSyncInput(MailboxAccountInput):
    """Validate optional folder and attachment-content controls for mailbox synchronization."""

    folders: list[str] = Field(default_factory=list, max_length=100)
    include_attachment_content: bool = False


class MailboxTriageInput(MailboxAccountInput):
    """Validate optional folder selection and paging for synchronized mailbox triage."""

    folders: list[str] = Field(default_factory=list, max_length=100)
    limit: int | None = Field(default=None, ge=1, le=500, description="Max entries to return; omit for as many as fit.")
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, description="Number of entries to skip.")


class MailboxProposalInput(MailboxAccountInput):
    """Validate immutable parameters for creating a mailbox action proposal."""

    folder_id: str = Field(min_length=1, max_length=500)
    operation: str = Field(min_length=1, max_length=50)
    target_identity: str = Field(default="", max_length=4000)
    target_change_key: str = Field(default="", max_length=4000)
    parameters: dict[str, Any] = Field(default_factory=dict)


class MailboxProposalStatusInput(StrictInput):
    """Validate a proposal identifier, or a lifecycle-state filter with paging, for proposal lookup."""

    proposal_id: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=30)
    limit: int | None = Field(default=None, ge=1, le=500, description="Max entries to return; omit for as many as fit.")
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, description="Number of entries to skip.")


class MailboxProposalIdInput(StrictInput):
    """Validate the identifier required to act on one mailbox proposal."""

    proposal_id: str = Field(min_length=1, max_length=100)


def _service(deps: ToolDepsProto) -> Any:
    service = deps.get_mailbox_service()
    if service is None:
        raise RuntimeError("SQLite database not available. Run ingestion or configure the archive path first.")
    return service


def _page(key: str, rows: list[Any], limit: int | None, offset: int) -> dict[str, Any]:
    """Cut one page from a list and say how much there is in total."""
    page = rows[offset:] if limit is None else rows[offset : offset + limit]
    return {key: page, "count": len(page), "total": len(rows), "offset": offset, "truncated": offset + len(page) < len(rows)}


def _remote_error(exc: Exception) -> str:
    """Return a stable error shape without exposing remote SOAP diagnostics."""
    return json_error(f"Remote mailbox operation failed: {type(exc).__name__}")


def _request_error(exc: Exception) -> str:
    """Name what was not found instead of returning a bare quoted identifier."""
    if isinstance(exc, KeyError):
        return json_error(f"Unknown account or proposal ID: {exc.args[0] if exc.args else ''}")
    return json_error(str(exc))


def _database_error(exc: sqlite3.OperationalError) -> str:
    """Report a locked or unreadable local mailbox database without a traceback."""
    return json_error(f"Mailbox database operation failed: {type(exc).__name__}")


def register(mcp_instance: Any, deps: ToolDepsProto) -> None:
    """Register mailbox tools without exposing approval or actor parameters."""

    @mcp_instance.tool(name="email_mailbox_status", annotations=deps.tool_annotations("Mailbox Readiness"))
    async def email_mailbox_status(params: MailboxAccountInput) -> str:
        """Report the local readiness of one mailbox account without any network call."""
        try:
            return json_response(await deps.offload(lambda: _service(deps).readiness(params.account_id)))
        except (KeyError, ValueError, RuntimeError) as exc:
            return _request_error(exc)
        except sqlite3.OperationalError as exc:
            return _database_error(exc)

    _register_sync_tool(mcp_instance, deps)
    _register_triage_tool(mcp_instance, deps)
    _register_proposal_tools(mcp_instance, deps)
    _register_execution_tools(mcp_instance, deps)


def _register_triage_tool(mcp_instance: Any, deps: ToolDepsProto) -> None:
    @mcp_instance.tool(name="email_mailbox_triage", annotations=deps.tool_annotations("Triage Synchronized Mailbox"))
    async def email_mailbox_triage(params: MailboxTriageInput) -> str:
        """Suggest actions for unread synchronized messages. Nothing is proposed or sent."""
        try:
            result = await deps.offload(lambda: _service(deps).triage(params.account_id, folders=params.folders))
            return json_response(_page("suggestions", result, params.limit, params.offset))
        except (KeyError, ValueError, RuntimeError) as exc:
            return _request_error(exc)
        except sqlite3.OperationalError as exc:
            return _database_error(exc)


def _register_proposal_tools(mcp_instance: Any, deps: ToolDepsProto) -> None:
    @mcp_instance.tool(
        name="email_mailbox_propose_action",
        annotations=deps.idempotent_write_annotations("Propose Mailbox Action"),
    )
    async def email_mailbox_propose_action(params: MailboxProposalInput) -> str:
        """Record an immutable mailbox action proposal. Nothing is executed.

        Approval happens only in the local CLI, never through MCP.
        """
        try:
            result = await deps.offload(
                lambda: _service(deps).propose_action(
                    account_id=params.account_id,
                    folder_id=params.folder_id,
                    operation=params.operation,
                    target_identity=params.target_identity,
                    target_change_key=params.target_change_key,
                    parameters=params.parameters,
                )
            )
            return json_response(result)
        except (KeyError, ValueError, RuntimeError) as exc:
            return _request_error(exc)
        except sqlite3.OperationalError as exc:
            return _database_error(exc)

    @mcp_instance.tool(name="email_mailbox_proposal_status", annotations=deps.tool_annotations("Mailbox Proposal Status"))
    async def email_mailbox_proposal_status(params: MailboxProposalStatusInput) -> str:
        """Show one proposal by ID, or list proposals newest first, optionally by lifecycle state.

        Approval and rejection happen only in the local CLI, never through MCP.
        """
        try:
            if params.proposal_id:
                result = await deps.offload(lambda: _service(deps).proposal(params.proposal_id))
            else:
                rows = await deps.offload(lambda: _service(deps).proposals(state=params.state))
                result = _page("proposals", rows[::-1], params.limit, params.offset)  # stored oldest first
            return json_response(result)
        except (KeyError, ValueError, RuntimeError) as exc:
            return _request_error(exc)
        except sqlite3.OperationalError as exc:
            return _database_error(exc)


def _register_sync_tool(mcp_instance: Any, deps: ToolDepsProto) -> None:
    @mcp_instance.tool(name="email_mailbox_sync", annotations=deps.remote_sync_annotations("Synchronize EWS Mailbox"))
    async def email_mailbox_sync(params: MailboxSyncInput) -> str:
        """Synchronize EWS folders of one account into the local archive.

        Without folders, all folders configured for the account are synchronized.
        """
        try:
            return await run_exclusive_job(
                deps,
                lambda: json_response(
                    _service(deps).sync(
                        params.account_id,
                        folders=params.folders,
                        include_attachment_content=params.include_attachment_content,
                    )
                ),
            )
        except (KeyError, ValueError, PermissionError, RuntimeError) as exc:
            return _request_error(exc)
        except Exception as exc:
            return _remote_error(exc)


def _register_execution_tools(mcp_instance: Any, deps: ToolDepsProto) -> None:
    @mcp_instance.tool(
        name="email_mailbox_execute_approved",
        annotations=deps.remote_execute_annotations("Execute Approved Mailbox Action"),
    )
    async def email_mailbox_execute_approved(params: MailboxProposalIdInput) -> str:
        """Execute a proposal that a person has already approved. This changes the remote mailbox.

        Approval happens only in the local CLI; this tool cannot approve a proposal.
        """
        try:
            return json_response(await deps.offload(lambda: _service(deps).execute(params.proposal_id)))
        except (KeyError, ValueError, PermissionError, RuntimeError) as exc:
            return _request_error(exc)
        except Exception as exc:
            return _remote_error(exc)

    @mcp_instance.tool(
        name="email_mailbox_reconcile",
        annotations=deps.remote_sync_annotations("Reconcile Uncertain Mailbox Action"),
    )
    async def email_mailbox_reconcile(params: MailboxProposalIdInput) -> str:
        """Check the mailbox for the outcome of a create or send whose result is uncertain."""
        try:
            return json_response(await deps.offload(lambda: _service(deps).reconcile(params.proposal_id)))
        except (KeyError, ValueError, PermissionError, RuntimeError) as exc:
            return _request_error(exc)
        except Exception as exc:
            return _remote_error(exc)
