"""
MCP Server for Mailarium.

Exposes email search as tools that any MCP client can call directly.
Run with: python -m mailarium.mcp_server

Example MCP client settings:
{
    "mcpServers": {
        "mailarium": {
            "command": "<repo-root>/.venv/bin/python",
            "args": ["-m", "mailarium.mcp_server"],
            "cwd": "<repo-root>"
        }
    }
}

IMPORTANT: Use absolute paths when your MCP client launches servers from a
different working directory.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from mailarium import __version__

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase
    from mailarium.mailbox.service import MailboxService
    from mailarium.retrieval.retriever import SearchEngine

from mailarium.interfaces.mcp.instance_lock import acquire_instance_lock, release_instance_lock
from mailarium.interfaces.mcp.runtime_state import ArchiveUnavailableError, McpRuntimeState
from mailarium.platform.repo_paths import PathPolicyError
from mailarium.platform.sanitization import sanitize_untrusted_text
from mailarium.platform.settings import SettingsError, clear_settings_cache, get_settings

logger = logging.getLogger(__name__)


def _log_startup_info(state: McpRuntimeState) -> None:
    """Log diagnostic info to stderr on startup."""
    vector_index_path, sqlite_path = state.resolved_runtime_paths()
    settings = get_settings()
    sqlite_exists = os.path.exists(sqlite_path)
    vector_index_exists = os.path.isdir(vector_index_path)
    lines = [
        f"MCP server starting | pid={os.getpid()} | python={sys.executable} | cwd={os.getcwd()}",
        f"runtime | sqlite={sqlite_path} (exists={sqlite_exists}) "
        f"| vector_index={vector_index_path} (exists={vector_index_exists})",
        (
            f"limits | profile={settings.mcp_model_profile} | body={settings.mcp_max_body_chars} "
            f"| tokens={settings.mcp_max_response_tokens} | full={settings.mcp_max_full_body_chars} "
            f"| json={settings.mcp_max_json_response_chars} | triage_cap={settings.mcp_max_triage_results} "
            f"| search_cap={settings.mcp_max_search_results}"
        ),
    ]
    summary = "\n".join(lines)
    sys.stderr.write(summary + "\n")
    sys.stderr.flush()
    for line in lines:
        logger.info(line)


def _tool_annotations(title: str) -> Any:
    """Standardized non-destructive MCP tool annotations."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )


def _scan_annotations(title: str) -> Any:
    """Read-only tool annotations where a scan_id makes a repeated call return something else."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )


_DB_UNAVAILABLE = json.dumps({"error": "SQLite database not available. Run ingestion first."})


def _write_tool_annotations(title: str) -> Any:
    """Tool annotations for write operations."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )


def _destructive_write_annotations(title: str) -> Any:
    """Tool annotations for local writes that delete or replace data."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    )


def _idempotent_write_annotations(title: str) -> Any:
    """Tool annotations for writes that change nothing when repeated, such as an ingest or a proposal."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )


def _remote_sync_annotations(title: str) -> Any:
    """Annotations for remote reads that mutate only canonical local state."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )


def _remote_execute_annotations(title: str) -> Any:
    """Annotations for proposal-bound remote mailbox mutations."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )


# ── Tool Module Registration ──────────────────────────────────


class ToolDeps:
    """Dependencies injected into tool modules to avoid circular imports."""

    def __init__(self, state: McpRuntimeState) -> None:
        self._state = state

    def get_retriever(self) -> SearchEngine:
        """Expose the shared retriever to registered tool modules."""
        return cast("SearchEngine", self._state.get_retriever())

    def get_archive_database(self) -> ArchiveDatabase | None:
        """Expose the optional shared metadata database to registered tool modules."""
        return cast("ArchiveDatabase | None", self._state.get_archive_database())

    def get_mailbox_service(self) -> MailboxService | None:
        """Expose the shared proposal-gated mailbox service."""
        return cast("MailboxService | None", self._state.get_mailbox_service())

    @property
    def job_lock(self) -> threading.Lock:
        """Expose the lock that admits one ingest or maintenance job at a time."""
        return self._state.job_lock

    def resolved_runtime_paths(self) -> tuple[str, str]:
        """Expose the active archive paths without coupling tools to this module."""
        return self._state.resolved_runtime_paths()

    def reset_runtime_clients(self) -> None:
        """Invalidate archive-backed runtime clients after a successful mutation."""
        self._state.reset_runtime_clients()

    async def offload(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run blocking tool work through this registration's leased state."""
        try:
            return await self._state.offload(fn, *args, **kwargs)
        except ArchiveUnavailableError:
            return self.DB_UNAVAILABLE

    tool_annotations = staticmethod(_tool_annotations)
    scan_annotations = staticmethod(_scan_annotations)
    write_tool_annotations = staticmethod(_write_tool_annotations)
    destructive_write_annotations = staticmethod(_destructive_write_annotations)
    idempotent_write_annotations = staticmethod(_idempotent_write_annotations)
    remote_sync_annotations = staticmethod(_remote_sync_annotations)
    remote_execute_annotations = staticmethod(_remote_execute_annotations)
    DB_UNAVAILABLE = _DB_UNAVAILABLE
    sanitize = staticmethod(sanitize_untrusted_text)


def create_mcp_server(state: McpRuntimeState) -> Any:
    """Register one MCP server whose tools resolve through ``state``."""
    from mailarium.interfaces.mcp.tools import register_all

    server = FastMCP("mailarium")
    register_all(server, ToolDeps(state))
    return server


# ── Entry Point ────────────────────────────────────────────────


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the stdio server CLI with process-local archive path overrides."""
    parser = argparse.ArgumentParser(
        prog="python -m mailarium.mcp_server",
        description="Run the Mailarium MCP server over stdio.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--vector-index-path", default=None, help="Custom USearch vector index path for this MCP server process.")
    parser.add_argument("--sqlite-path", default=None, help="Custom SQLite metadata path for this MCP server process.")
    return parser


def main(argv: list[str] | None = None) -> None:
    """Startup routine: load ``.env``, acquire lock, log diagnostics, then run the server."""
    load_dotenv()
    # Clear any previously cached settings so they reflect the .env values
    # loaded above instead of a stale Settings instance built before load_dotenv ran.
    clear_settings_cache()
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    state = McpRuntimeState(
        vector_index_path=getattr(args, "vector_index_path", None),
        sqlite_path=getattr(args, "sqlite_path", None),
    )
    try:
        state.resolved_runtime_paths()
        get_settings()
    except (PathPolicyError, SettingsError) as exc:
        parser.error(str(exc))
    try:
        acquire_instance_lock(state)
        _log_startup_info(state)
        create_mcp_server(state).run()
    finally:
        state.close()
        release_instance_lock()
