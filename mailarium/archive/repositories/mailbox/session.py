"""Connection, lock, and write-transaction state shared by mailbox repositories.

Mailbox persistence has no transport dependency. Source adapters own EWS,
Graph, or local-file calls and supply only stable source identities/change keys.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol

from ...schema.mailbox import initialize_mailbox_schema
from ...session import ArchiveSession


class MailboxSession:
    """Small transactional state layer for source adapters and action executors.

    The session uses the archive's connection and the archive's single
    operation lock, so mailbox reads and writes serialize with every archive
    repository: on the shared connection, a read beside another thread's open
    transaction would see changes that may still be rolled back.
    """

    def __init__(
        self,
        connection: Callable[[], sqlite3.Connection],
        operation: Callable[[], AbstractContextManager[object]],
        *,
        archive: ArchiveSession | None = None,
    ) -> None:
        self._connection = connection
        self._operation_context = operation
        self.archive = archive
        self._batch_cursor: sqlite3.Cursor | None = None
        self.initialize()

    @classmethod
    def shared(cls, archive: ArchiveSession) -> MailboxSession:
        """Bind mailbox persistence to the archive connection and its operation lock."""
        return cls(lambda: archive.conn, archive.operation, archive=archive)

    @property
    def conn(self) -> sqlite3.Connection:
        """Return the connection that stores mailbox state."""
        return self._connection()

    def initialize(self) -> None:
        """Install the mailbox schema within the session's serialized operation context."""
        with self._operation_context():
            initialize_mailbox_schema(self.conn)

    def operation(self) -> AbstractContextManager[object]:
        """Hold the lock of the shared connection."""
        return self._operation_context()

    @contextmanager
    def batch_write(self) -> Iterator[None]:
        """Commit related source writes once, rolling back the batch on failure."""
        with self.write() as cur:
            if self._batch_cursor is not None:
                raise RuntimeError("mailbox write batches cannot be nested")
            self._batch_cursor = cur
            try:
                yield
            finally:
                self._batch_cursor = None

    @contextmanager
    def write(self) -> Iterator[sqlite3.Cursor]:
        """Run one write under the lock, joining an open batch or owning a ``BEGIN IMMEDIATE`` transaction."""
        with self._operation_context():
            if self._batch_cursor is not None:
                yield self._batch_cursor
                return
            cur = self.conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                yield cur
            except BaseException:
                self.conn.rollback()
                raise
            else:
                self.conn.commit()


class SessionOwner(Protocol):
    """Archive facade that can confirm whether it hosts a mailbox session."""

    def owns_mailbox_session(self, session: MailboxSession) -> bool: ...


class MailboxSessionRepository:
    """Base for mailbox repositories that share one :class:`MailboxSession`."""

    def __init__(self, session: MailboxSession) -> None:
        self._session = session

    @property
    def conn(self) -> sqlite3.Connection:
        """Return the connection that stores mailbox state."""
        return self._session.conn

    def operation(self) -> AbstractContextManager[object]:
        """Hold the lock of the shared connection for one complete call."""
        return self._session.operation()

    def shares_archive(self, database: SessionOwner) -> bool:
        """Return whether this mailbox state uses ``database``'s connection and operation lock."""
        return database.owns_mailbox_session(self._session)

    def batch_write(self) -> AbstractContextManager[None]:
        """Group related writes into one transaction committed at the end of the block."""
        return self._session.batch_write()

    def _write(self) -> AbstractContextManager[sqlite3.Cursor]:
        return self._session.write()
