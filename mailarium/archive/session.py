"""One archive connection plus the operation lock shared by its repositories."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from .connection import ArchiveConnection


class ArchiveSession:
    """Own the shared SQLite connection and its re-entrant operation lock.

    SQLite permits the connection to be used from MCP worker threads, but
    transactions on one connection must remain atomic with respect to one
    another.  Every archive repository serializes its public operations on this
    single ``RLock``; re-entrancy lets one public operation call another
    repository's public operations without self-deadlocking.

    Code that needs several locks takes them in this order: runtime lock,
    archive operation lock, vector-collection lock, index file lock.  A search
    takes runtime locks, so it must not start inside an archive operation.
    """

    def __init__(self, connection: ArchiveConnection) -> None:
        self._connection_owner = connection
        self._operation_lock = threading.RLock()
        self._operation_depth = 0

    @property
    def conn(self) -> sqlite3.Connection:
        """Return the shared connection, opening and migrating it on first use."""
        return self._connection_owner.connection

    @contextmanager
    def operation(self) -> Iterator[None]:
        """Hold the archive-operation lock for one complete call.

        An error that leaves the outermost operation rolls back a transaction
        opened inside it; a transaction the caller had open before survives.
        """
        with self._operation_lock:
            outermost = self._operation_depth == 0
            keep_transaction = not outermost or self._connection_owner.in_transaction
            self._operation_depth += 1
            try:
                yield
            except GeneratorExit:
                # An abandoned row iterator is not a failure, and the caller may have written meanwhile.
                raise
            except BaseException:
                if not keep_transaction:
                    self._connection_owner.rollback()
                raise
            finally:
                self._operation_depth -= 1

    def close(self) -> None:
        """Close the shared connection under the operation lock."""
        with self.operation():
            self._connection_owner.close()
