"""Canonical SQLite archive persistence and rebuildable vector storage.

``open_archive_database`` is the production entry point for bounded archive
work.  Its caller owns the returned connection and must close it deterministically.
``ApplicationRuntime`` is the only long-lived composition owner.
"""

from .database import ArchiveDatabase
from .repositories.mailbox.repository import MailboxRepository
from .schema.tables import ArchiveVersionError


def open_archive_database(
    sqlite_path: str,
    *,
    busy_timeout_ms: int = 5000,
) -> ArchiveDatabase:
    """Open an archive database whose lifecycle remains with the caller."""
    return ArchiveDatabase(sqlite_path, busy_timeout_ms=busy_timeout_ms)


__all__ = ["ArchiveDatabase", "ArchiveVersionError", "MailboxRepository", "open_archive_database"]
