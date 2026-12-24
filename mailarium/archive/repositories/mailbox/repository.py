"""Mailbox persistence composed from focused account, source, and proposal repositories."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from mailarium.model.mailbox_models import OutcomeNotRecordedError

from ...locking import retry_while_locked
from .accounts import MailboxAccountRepository
from .proposals import MailboxProposalRepository
from .session import MailboxSession
from .sources import MailboxSourceRepository


class MailboxRepository:
    """Account, source/cursor, and proposal repositories over one mailbox session.

    ``ArchiveDatabase.mailbox`` binds this to the archive connection and lock.
    """

    def __init__(self, session: MailboxSession) -> None:
        self._session = session
        self.accounts = MailboxAccountRepository(session)
        self.sources = MailboxSourceRepository(session)
        self.proposals = MailboxProposalRepository(session)

    def record_patiently[T](self, write: Callable[[], T]) -> T:
        """Record what already happened in the mailbox, waiting about a minute for other writers of the archive."""
        try:
            return retry_while_locked(write)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            raise OutcomeNotRecordedError(
                "The action may have been carried out, but the archive stayed locked and the result is not recorded. "
                "Run 'mailarium mailbox reconcile' for this proposal before you do anything else with it."
            ) from exc


__all__ = ["MailboxRepository"]
