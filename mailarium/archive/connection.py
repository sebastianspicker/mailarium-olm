"""Explicit SQLite connection ownership for a local mail archive."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from .schema.tables import init_schema, require_supported_schema


class ArchiveConnection:
    """Lazily open, configure, and close one SQLite archive connection.

    The archive database owns transaction serialization.  This object owns
    only connection setup and lifetime, so SQLite configuration cannot drift
    between archive repositories or vector storage.
    """

    def __init__(self, path: str = ":memory:", *, busy_timeout_ms: int = 5000) -> None:
        self.path = path
        self.busy_timeout_ms = max(int(busy_timeout_ms), 0)
        self._connection: sqlite3.Connection | None = None
        self._open_lock = threading.Lock()

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the configured shared connection, opening it once on demand."""
        if self._connection is not None:
            return self._connection
        with self._open_lock:
            if self._connection is None:
                if self.path != ":memory:":
                    Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                timeout = max(self.busy_timeout_ms / 1000.0, 0.1)
                connection = sqlite3.connect(self.path, check_same_thread=False, timeout=timeout)
                try:
                    self._configure(connection)
                except BaseException:
                    connection.close()
                    raise
                self._connection = connection
        return self._connection

    def _configure(self, connection: sqlite3.Connection) -> None:
        """Apply the archive's SQLite settings and bring its schema up to date."""
        # Switching the journal mode writes to the file, so an unsupported archive is refused before that.
        require_supported_schema(connection)
        self._enable_wal(connection)
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.row_factory = sqlite3.Row
        init_schema(connection)

    def _enable_wal(self, connection: sqlite3.Connection) -> None:
        """Switch to write-ahead logging, retrying because SQLite does not wait when two processes switch at once."""
        deadline = time.monotonic() + self.busy_timeout_ms / 1000.0
        while True:
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    @property
    def in_transaction(self) -> bool:
        """Return whether an already opened connection has an open transaction."""
        return self._connection is not None and self._connection.in_transaction

    def rollback(self) -> None:
        """Discard the open transaction, if any, without opening the connection."""
        if self._connection is not None:
            self._connection.rollback()

    def close(self) -> None:
        """Release the connection; the instance can be opened again later."""
        with self._open_lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
