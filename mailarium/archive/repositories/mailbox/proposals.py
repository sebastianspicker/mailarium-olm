"""Durable immutable mailbox proposal lifecycle repository."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from mailarium.model.mailbox_models import (
    MAILBOX_OPERATIONS,
    ActorKind,
    MailboxActionClaim,
    MailboxActionOutcome,
    MailboxActionProposal,
    ProposalState,
)

from ...locking import archive_repository
from .rows import _now, _proposal_payload, _redacted, _stamp
from .session import MailboxSessionRepository

_PROPOSAL_LIFETIME = timedelta(hours=24)
_APPROVAL_LIFETIME = timedelta(minutes=15)
_EXECUTION_LEASE = timedelta(minutes=10)
_OUTCOME_STATES = {
    ProposalState.SUCCEEDED,
    ProposalState.RETRYABLE,
    ProposalState.CONFLICTED,
    ProposalState.FAILED,
    ProposalState.UNCERTAIN,
}


@archive_repository
class MailboxProposalRepository(MailboxSessionRepository):
    """Immutable action proposals, their lifecycle events, and execution attempts."""

    def create_proposal(
        self,
        *,
        account_id: str,
        folder_id: str,
        operation: str,
        target_identity: str,
        target_change_key: str,
        proposer_kind: ActorKind = ActorKind.ASSISTANT,
        target: Mapping[str, Any] | None = None,
        parameters: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> MailboxActionProposal:
        """Create or reuse the durable proposal for an identical mailbox action request."""
        if operation not in MAILBOX_OPERATIONS:
            raise ValueError(f"unsupported mailbox operation: {operation}")
        if not all((account_id, folder_id, operation, target_identity, target_change_key)):
            raise ValueError("account, folder, operation, target identity, and change key are required")
        created = now or _now()
        exact_target, exact_parameters, digest = _proposal_payload(
            account_id, folder_id, operation, target_identity, target_change_key, target, parameters
        )
        with self._write() as cur:
            existing = cur.execute(
                "SELECT * FROM mailbox_action_proposals WHERE proposal_digest=?",
                (digest,),
            ).fetchone()
            if existing is not None:
                current = self._shown(self._proposal(existing), created)
                if current.state in {
                    ProposalState.EXPIRED,
                    ProposalState.FAILED,
                    ProposalState.CONFLICTED,
                }:
                    self._reopen_proposal(cur, current, proposer_kind, created)
                    return self.get_proposal(current.proposal_id, cur=cur)
                return current
            proposal_id = str(uuid4())
            self._insert_proposal(
                cur,
                proposal_id,
                account_id,
                folder_id,
                operation,
                target_identity,
                target_change_key,
                exact_target,
                exact_parameters,
                digest,
                proposer_kind,
                created,
            )
            self._event(
                cur,
                proposal_id,
                "proposed",
                proposer_kind,
                {"operation": operation, "parameter_keys": sorted((parameters or {}).keys())},
                created,
            )
            return self.get_proposal(proposal_id, cur=cur)

    def _reopen_proposal(
        self, cur: sqlite3.Cursor, proposal: MailboxActionProposal, proposer_kind: ActorKind, created: datetime
    ) -> None:
        expires = created + _PROPOSAL_LIFETIME
        cur.execute(
            "UPDATE mailbox_action_proposals SET state=?,proposer_kind=?,created_at=?,expires_at=?,"
            "approved_at=NULL,execution_deadline=NULL WHERE proposal_id=?",
            (ProposalState.PENDING, proposer_kind, _stamp(created), _stamp(expires), proposal.proposal_id),
        )
        self._event(
            cur,
            proposal.proposal_id,
            "reproposed",
            proposer_kind,
            {"previous_state": proposal.state.value},
            created,
        )

    @staticmethod
    def _insert_proposal(
        cur: sqlite3.Cursor,
        proposal_id: str,
        account_id: str,
        folder_id: str,
        operation: str,
        target_identity: str,
        target_change_key: str,
        exact_target: str,
        exact_parameters: str,
        digest: str,
        proposer_kind: ActorKind,
        created: datetime,
    ) -> None:
        cur.execute(
            "INSERT INTO mailbox_action_proposals(proposal_id,account_id,folder_id,operation,target_identity,"
            "target_change_key,target_json,parameters_json,proposal_digest,state,proposer_kind,created_at,"
            "expires_at,approved_at,execution_deadline) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                proposal_id,
                account_id,
                folder_id,
                operation,
                target_identity,
                target_change_key,
                exact_target,
                exact_parameters,
                digest,
                ProposalState.PENDING,
                proposer_kind,
                _stamp(created),
                _stamp(created + _PROPOSAL_LIFETIME),
                None,
                None,
            ),
        )

    def approve(
        self,
        proposal_id: str,
        *,
        approver_kind: ActorKind,
        now: datetime | None = None,
    ) -> MailboxActionProposal:
        """Approve a pending proposal only when a different trusted actor confirms it."""
        when = now or _now()
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.proposer_kind == approver_kind:
                raise PermissionError("approver kind must differ from proposer kind")
            if proposal.state == ProposalState.PENDING and when >= datetime.fromisoformat(proposal.expires_at):
                return self._transition(
                    cur,
                    proposal,
                    ProposalState.EXPIRED,
                    approver_kind,
                    {},
                    when,
                )
            if proposal.state != ProposalState.PENDING:
                raise RuntimeError("proposal is not pending")
            return self._transition(
                cur,
                proposal,
                ProposalState.APPROVED,
                approver_kind,
                {},
                when,
                approved_at=_stamp(when),
                deadline=_stamp(when + _APPROVAL_LIFETIME),
            )

    approve_proposal = approve

    def reject(
        self,
        proposal_id: str,
        *,
        actor_kind: ActorKind,
        detail: Mapping[str, Any] | None = None,
    ) -> MailboxActionProposal:
        """Reject any proposal that could still run and record the acting trusted actor."""
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.state not in {ProposalState.PENDING, ProposalState.APPROVED, ProposalState.RETRYABLE}:
                raise RuntimeError("proposal cannot be rejected")
            return self._transition(
                cur,
                proposal,
                ProposalState.REJECTED,
                actor_kind,
                detail or {},
            )

    reject_proposal = reject

    def conflict_unexecuted_proposal(
        self,
        proposal_id: str,
        *,
        detail: Mapping[str, Any],
    ) -> MailboxActionProposal:
        """Conflict an approved intent before any remote execution claim."""
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.state not in {ProposalState.APPROVED, ProposalState.RETRYABLE}:
                return proposal
            return self._transition(
                cur,
                proposal,
                ProposalState.CONFLICTED,
                ActorKind.SYSTEM,
                detail,
            )

    def list_proposals(
        self,
        *,
        state: ProposalState | None = None,
    ) -> list[MailboxActionProposal]:
        """List mailbox proposals, showing overdue ones as expired, optionally restricted to one state."""
        when = _now()
        rows = self.conn.execute("SELECT * FROM mailbox_action_proposals ORDER BY created_at,proposal_id")
        proposals = [self._shown(self._proposal(row), when) for row in rows]
        return [proposal for proposal in proposals if state is None or proposal.state == state]

    @staticmethod
    def _shown(proposal: MailboxActionProposal, when: datetime) -> MailboxActionProposal:
        """Return the proposal with the state its deadlines imply; the stored row changes on the next action."""
        due = proposal.expires_at if proposal.state == ProposalState.PENDING else proposal.execution_deadline
        waiting = proposal.state in {ProposalState.PENDING, ProposalState.APPROVED, ProposalState.RETRYABLE}
        if waiting and due is not None and when >= datetime.fromisoformat(due):
            return replace(proposal, state=ProposalState.EXPIRED)
        return proposal

    def shown_proposal(self, proposal_id: str) -> MailboxActionProposal:
        """Return one proposal with the state its deadlines imply, like the list does."""
        return self._shown(self.get_proposal(proposal_id), _now())

    def last_attempt_detail(self, proposal_id: str) -> dict[str, Any]:
        """Return the recorded detail of the newest execution attempt."""
        row = self.conn.execute(
            "SELECT detail_json FROM mailbox_action_attempts WHERE proposal_id=? ORDER BY id DESC LIMIT 1", (proposal_id,)
        ).fetchone()
        return dict(json.loads(str(row["detail_json"] or "{}"))) if row is not None else {}

    def expire_stale_claim(self, proposal_id: str, *, now: datetime | None = None) -> MailboxActionProposal:
        """Mark an execution whose lease ran out as uncertain, so that it can be reconciled or resolved."""
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            self._expire_stale_claim(cur, proposal, ActorKind.SYSTEM, now or _now())
            return self.get_proposal(proposal_id, cur=cur)

    def _expire_stale_claim(
        self, cur: sqlite3.Cursor, proposal: MailboxActionProposal, actor_kind: ActorKind, when: datetime
    ) -> bool:
        deadline = proposal.execution_deadline
        if proposal.state != ProposalState.EXECUTING or deadline is None or when < datetime.fromisoformat(deadline):
            return False
        detail = {"reason": "execution_claim_expired"}
        self._transition(cur, proposal, ProposalState.UNCERTAIN, actor_kind, detail, when)
        cur.execute(
            "UPDATE mailbox_action_attempts SET state=?,completed_at=?,"
            "detail_json=? WHERE id=(SELECT id FROM mailbox_action_attempts "
            "WHERE proposal_id=? AND state=? ORDER BY id DESC LIMIT 1)",
            (ProposalState.UNCERTAIN, _stamp(when), _redacted(detail), proposal.proposal_id, ProposalState.EXECUTING),
        )
        return True

    def claim_execution(
        self,
        proposal_id: str,
        *,
        actor_kind: ActorKind = ActorKind.SYSTEM,
        now: datetime | None = None,
    ) -> MailboxActionClaim | None:
        """Acquire the exclusive lease for an executable proposal, or return no claim."""
        when = now or _now()
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.state == ProposalState.PENDING and when >= datetime.fromisoformat(proposal.expires_at):
                self._transition(cur, proposal, ProposalState.EXPIRED, actor_kind, {}, when)
                return None
            deadline_expired = proposal.execution_deadline is not None and when >= datetime.fromisoformat(
                proposal.execution_deadline
            )
            if self._expire_stale_claim(cur, proposal, actor_kind, when):
                return None
            executable_states = {ProposalState.APPROVED, ProposalState.RETRYABLE}
            if proposal.state not in executable_states or deadline_expired:
                if proposal.state in executable_states and deadline_expired:
                    self._transition(
                        cur,
                        proposal,
                        ProposalState.EXPIRED,
                        actor_kind,
                        {},
                        when,
                    )
                return None
            if proposal.execution_deadline is None:
                raise RuntimeError("executable mailbox action has no execution deadline")
            # The approval deadline was checked above; the running request gets its own full lease.
            execution_deadline = max(proposal.execution_deadline, _stamp(when + _EXECUTION_LEASE))
            cur.execute(
                "UPDATE mailbox_action_proposals SET state=?,execution_deadline=? WHERE proposal_id=? AND state IN (?,?)",
                (
                    ProposalState.EXECUTING,
                    execution_deadline,
                    proposal_id,
                    ProposalState.APPROVED,
                    ProposalState.RETRYABLE,
                ),
            )
            if cur.rowcount != 1:
                return None
            cur.execute(
                "INSERT INTO mailbox_action_attempts(proposal_id,state,started_at,detail_json) VALUES(?,?,?,?)",
                (proposal_id, ProposalState.EXECUTING, _stamp(when), "{}"),
            )
            if cur.lastrowid is None:
                raise RuntimeError("mailbox action attempt insert did not return an ID")
            attempt_id = int(cur.lastrowid)
            self._event(cur, proposal_id, "claimed", actor_kind, {"attempt_id": attempt_id}, when)
            return MailboxActionClaim(
                self.get_proposal(proposal_id, cur=cur),
                attempt_id,
                execution_deadline,
            )

    def complete_execution(
        self,
        claim: MailboxActionClaim,
        outcome: ProposalState,
        *,
        detail: Mapping[str, Any] | None = None,
        actor_kind: ActorKind = ActorKind.SYSTEM,
    ) -> MailboxActionOutcome:
        """Persist a terminal execution outcome for the currently held proposal lease."""
        if outcome not in _OUTCOME_STATES:
            raise ValueError("invalid execution outcome")
        with self._write() as cur:
            proposal = self.get_proposal(claim.proposal.proposal_id, cur=cur)
            newest = cur.execute(
                "SELECT MAX(id) AS id FROM mailbox_action_attempts WHERE proposal_id=?", (proposal.proposal_id,)
            ).fetchone()
            if proposal.state != ProposalState.EXECUTING or newest["id"] != claim.attempt_id:
                raise RuntimeError("proposal is not executing")
            payload = detail or {}
            # A retry stays inside the window the human approved, whatever the lease of this attempt was.
            retry_until = (
                _stamp(datetime.fromisoformat(proposal.approved_at) + _APPROVAL_LIFETIME)
                if outcome == ProposalState.RETRYABLE and proposal.approved_at
                else None
            )
            self._transition(cur, proposal, outcome, actor_kind, payload, deadline=retry_until)
            cur.execute(
                "UPDATE mailbox_action_attempts SET state=?,completed_at=?,detail_json=? WHERE id=? AND proposal_id=?",
                (
                    outcome,
                    _stamp(),
                    _redacted(payload),
                    claim.attempt_id,
                    proposal.proposal_id,
                ),
            )
            return MailboxActionOutcome(proposal.proposal_id, outcome, dict(payload))

    def reconcile_uncertain(
        self,
        proposal_id: str,
        *,
        detail: Mapping[str, Any] | None = None,
    ) -> MailboxActionProposal:
        """Mark a correlated uncertain create/send as succeeded without replay."""
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.state != ProposalState.UNCERTAIN:
                return proposal
            return self._transition(
                cur,
                proposal,
                ProposalState.SUCCEEDED,
                ActorKind.SYSTEM,
                detail or {},
            )

    def resolve_uncertain_by_operator(
        self,
        proposal_id: str,
        *,
        executed: bool,
        detail: Mapping[str, Any],
    ) -> MailboxActionProposal:
        """Close an uncertain proposal on the local operator's verified account of the mailbox."""
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.state != ProposalState.UNCERTAIN:
                raise RuntimeError("only uncertain proposals can be resolved")
            return self._transition(
                cur,
                proposal,
                ProposalState.SUCCEEDED if executed else ProposalState.FAILED,
                ActorKind.HUMAN,
                detail,
            )

    def conflict_uncertain_proposal(
        self,
        proposal_id: str,
        *,
        detail: Mapping[str, Any],
    ) -> MailboxActionProposal:
        """Atomically conflict an uncertain proposal with ambiguous remote evidence."""
        with self._write() as cur:
            proposal = self.get_proposal(proposal_id, cur=cur)
            if proposal.state != ProposalState.UNCERTAIN:
                return proposal
            return self._transition(
                cur,
                proposal,
                ProposalState.CONFLICTED,
                ActorKind.SYSTEM,
                detail,
            )

    def get_proposal(
        self,
        proposal_id: str,
        *,
        cur: sqlite3.Cursor | None = None,
    ) -> MailboxActionProposal:
        """Return one stored proposal or raise when its identifier is unknown."""
        row = (
            (cur or self.conn)
            .execute(
                "SELECT * FROM mailbox_action_proposals WHERE proposal_id=?",
                (proposal_id,),
            )
            .fetchone()
        )
        if row is None:
            raise KeyError(proposal_id)
        return self._proposal(row)

    def _transition(
        self,
        cur: sqlite3.Cursor,
        proposal: MailboxActionProposal,
        state: ProposalState,
        actor_kind: ActorKind,
        detail: Mapping[str, Any],
        when: datetime | None = None,
        approved_at: str | None = None,
        deadline: str | None = None,
    ) -> MailboxActionProposal:
        cur.execute(
            "UPDATE mailbox_action_proposals SET "
            "state=?,approved_at=COALESCE(?,approved_at),"
            "execution_deadline=COALESCE(?,execution_deadline) WHERE proposal_id=?",
            (state, approved_at, deadline, proposal.proposal_id),
        )
        self._event(cur, proposal.proposal_id, state, actor_kind, detail, when)
        return self.get_proposal(proposal.proposal_id, cur=cur)

    @staticmethod
    def _proposal(row: sqlite3.Row) -> MailboxActionProposal:
        return MailboxActionProposal(
            row["proposal_id"],
            row["account_id"],
            row["folder_id"],
            row["operation"],
            row["target_identity"],
            row["target_change_key"],
            row["proposal_digest"],
            ProposalState(row["state"]),
            ActorKind(row["proposer_kind"]),
            row["created_at"],
            row["expires_at"],
            row["approved_at"],
            row["execution_deadline"],
            json.loads(row["target_json"]),
            json.loads(row["parameters_json"]),
        )

    @staticmethod
    def _event(
        cur: sqlite3.Cursor,
        proposal_id: str,
        event_type: str | ProposalState,
        actor_kind: ActorKind,
        detail: Mapping[str, Any],
        when: datetime | None = None,
    ) -> None:
        cur.execute(
            "INSERT INTO mailbox_action_events(proposal_id,event_type,actor_kind,detail_json,created_at) VALUES(?,?,?,?,?)",
            (proposal_id, str(event_type), actor_kind, _redacted(detail), _stamp(when)),
        )
