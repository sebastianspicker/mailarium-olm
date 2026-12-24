"""Mailbox proposal execution, result projection, and reconciliation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from importlib import import_module
from typing import TYPE_CHECKING, Any
from urllib import error

from mailarium.model.mailbox_models import MailboxMessageRecord, OutcomeNotRecordedError, ProposalState

from .accounts import MailboxAccounts, account_config_fingerprint, gateway_session
from .ews.errors import (
    EWSAuthenticationError,
    EWSConfigurationError,
    EWSDraftCorrelatedError,
    EWSFaultError,
    EWSResponseTooLargeError,
    EWSValidationError,
)
from .sync import tombstone_remote

if TYPE_CHECKING:
    from mailarium.archive import MailboxRepository

_CONFLICT_CODES = frozenset({"ErrorChangeKeyRequired", "ErrorInvalidChangeKey", "ErrorIrresolvableConflict", "ErrorItemNotFound"})
_RETRYABLE_CODES = frozenset({"ErrorServerBusy"})
# Exchange checked the request and refused it. With any other code it may have completed the write before it gave up,
# so the outcome is unknown and must never be repeated blindly or reported as failed.
_REFUSED_CODES = frozenset(
    {
        "ErrorAccessDenied",
        "ErrorCannotDeleteObject",
        "ErrorFolderNotFound",
        "ErrorImpersonateUserDenied",
        "ErrorImpersonationDenied",
        "ErrorInvalidExtendedProperty",
        "ErrorInvalidExtendedPropertyValue",
        "ErrorInvalidId",
        "ErrorInvalidIdEmpty",
        "ErrorInvalidIdMalformed",
        "ErrorInvalidOperation",
        "ErrorInvalidPropertyForOperation",
        "ErrorInvalidPropertyRequest",
        "ErrorInvalidPropertySet",
        "ErrorInvalidRecipients",
        "ErrorInvalidRequest",
        "ErrorInvalidSendItemSaveSettings",
        "ErrorInvalidServerVersion",
        "ErrorMessageDispositionRequired",
        "ErrorMessageSizeExceeded",
        "ErrorMissingRecipients",
        "ErrorNonExistentMailbox",
        "ErrorObjectTypeChanged",
        "ErrorQuotaExceeded",
        "ErrorSchemaValidation",
        "ErrorSendAsDenied",
        "ErrorSubmissionQuotaExceeded",
        "ErrorToFolderNotFound",
        "ErrorUnsupportedPropertyDefinition",
    }
)
_SOURCE_METADATA_FIELDS = ("is_read", "importance", "subject")
_DRAFT_FIELDS = ("subject", "body_text", "recipients")


class ProposalExecutor:
    """Claim approved proposals, validate remote state, call EWS, and record or reconcile outcomes."""

    def __init__(self, accounts: MailboxAccounts, store: MailboxRepository) -> None:
        self._accounts = accounts
        self.store = store

    def execute(self, proposal_id: str) -> dict[str, Any]:
        """Claim and execute one previously approved immutable proposal."""
        proposal = self.store.proposals.get_proposal(proposal_id)
        if proposal.state not in {ProposalState.APPROVED, ProposalState.RETRYABLE}:
            # Not claim_execution: an approval given just now would be claimed here and never run.
            current = self.store.proposals.expire_stale_claim(proposal_id)
            return {
                "proposal_id": proposal_id,
                "state": current.state.value,
                "executed": False,
            }
        account = self._accounts.remote_account(proposal.account_id, require_write=True)
        expected_fingerprint = str(proposal.target.get("account_config_fingerprint") or "")
        if not expected_fingerprint or expected_fingerprint != account_config_fingerprint(account):
            conflicted = self.store.proposals.conflict_unexecuted_proposal(
                proposal_id,
                detail={"reason": "account_configuration_changed"},
            )
            return {
                "proposal_id": proposal_id,
                "state": conflicted.state.value,
                "executed": False,
                "detail": {"reason": "account_configuration_changed"},
            }
        # The default factory validates local credentials and constructs a
        # transport without network I/O. Complete this preflight before the
        # durable execution claim so local setup failures remain retryable.
        gateway = self._accounts.open_gateway(account)
        with gateway_session(gateway):
            claim = self.store.proposals.claim_execution(proposal_id)
            if claim is None:
                current = self.store.proposals.get_proposal(proposal_id)
                return {"proposal_id": proposal_id, "state": current.state.value, "executed": False}
            source = None
            try:
                source = self._current_source(claim.proposal)
                if source is None and claim.proposal.operation != "create_draft":
                    outcome = self.store.proposals.complete_execution(
                        claim,
                        ProposalState.CONFLICTED,
                        detail={"reason": "source_item_missing"},
                    )
                    return _outcome_dict(outcome)
                if source is not None and str(source["change_key"] or "") != claim.proposal.target_change_key:
                    outcome = self.store.proposals.complete_execution(
                        claim,
                        ProposalState.CONFLICTED,
                        detail={"reason": "stale_change_key"},
                    )
                    return _outcome_dict(outcome)
                result = _execute_gateway_operation(gateway, claim.proposal)
                done = {"operation": result.operation, "item_count": len(result.items)}
                self.store.record_patiently(lambda: self._record_successful_mutation(claim.proposal, source, result))
                outcome = self.store.record_patiently(
                    lambda: self.store.proposals.complete_execution(claim, ProposalState.SUCCEEDED, detail=done)
                )
            except OutcomeNotRecordedError:
                raise
            except Exception as exc:
                outcome = self._record_failure(claim, source, exc)
            return _outcome_dict(outcome)

    def reconcile(self, proposal_id: str) -> dict[str, Any]:
        """Reconcile an uncertain create/send through the durable correlation property."""
        proposal = self.store.proposals.expire_stale_claim(proposal_id)
        if proposal.state != ProposalState.UNCERTAIN:
            return {"proposal_id": proposal_id, "state": proposal.state.value, "reconciled": False}
        if proposal.operation not in {"create_draft", "send_item"}:
            return _unreconciled_result(proposal)
        account = self._accounts.remote_account(proposal.account_id, require_write=True)
        gateway = self._accounts.open_gateway(account)
        with gateway_session(gateway):
            folders = ("sentitems",) if proposal.operation == "send_item" else ("drafts",)
            matches = _correlated_items(gateway, folders, proposal_id)
            unresolved = self._unresolved_reconciliation(proposal, matches, folders)
            if unresolved is not None:
                return unresolved
            self._record_reconciled_match(proposal, matches[0])
            reconciled = self.store.proposals.reconcile_uncertain(
                proposal_id,
                detail={"matched": len(matches), "folder_count": len(folders)},
            )
            return {
                "proposal_id": proposal_id,
                "state": reconciled.state.value,
                "reconciled": reconciled.state == ProposalState.SUCCEEDED,
            }

    def _current_source(self, proposal: Any) -> Any | None:
        return self.store.sources.active_source(proposal.account_id, proposal.folder_id, "ews", proposal.target_identity)

    def _record_successful_mutation(self, proposal: Any, source: Any | None, result: Any) -> None:
        _require_result_identity(proposal, result)
        if proposal.operation == "create_draft":
            self._record_draft_source(proposal, result.items[0])
            return
        if source is None:
            return
        self._record_existing_mutation(proposal, source, result)

    def _record_failure(self, claim: Any, source: Any | None, exc: Exception) -> Any:
        state, detail = _classify_execution_error(exc, operation=claim.proposal.operation)
        if source is not None and isinstance(exc, EWSDraftCorrelatedError) and exc.change_key:
            if state == ProposalState.UNCERTAIN:
                detail["draft_change_key"] = exc.change_key  # needed only if the operator finds the draft unsent
            else:
                self.store.record_patiently(lambda: self._record_correlated_draft_key(claim.proposal, source, exc))
        return self.store.record_patiently(lambda: self.store.proposals.complete_execution(claim, state, detail=detail))

    def _record_correlated_draft_key(self, proposal: Any, source: Any, exc: Exception) -> None:
        """Keep an unsent draft usable: tagging it for its proposal gave it a new change key."""
        if not isinstance(exc, EWSDraftCorrelatedError) or not exc.change_key:
            return
        self.store.sources.record_remote_identity_change(
            account_id=proposal.account_id,
            source="ews",
            old_remote_item_id=str(source["remote_item_id"]),
            new_remote_item_id=str(source["remote_item_id"]),
            new_change_key=exc.change_key,
            destination_folder_id=str(source["folder_id"]),
        )

    def _record_draft_source(self, proposal: Any, item: Any) -> None:
        self.store.accounts.set_folders(
            proposal.account_id,
            {"drafts": "drafts"},
            source="ews",
            selected=False,
        )
        self.store.sources.upsert_source(
            MailboxMessageRecord(
                account_id=proposal.account_id,
                folder_id="drafts",
                source="ews",
                source_identity=item.item_id,
                remote_item_id=item.item_id,
                change_key=item.change_key or "",
                metadata={"proposal_id": proposal.proposal_id},
            ),
            stamp_current_generation=True,
        )

    def _record_existing_mutation(self, proposal: Any, source: Any, result: Any) -> None:
        if proposal.operation == "delete_item":
            tombstone_remote(
                self.store,
                proposal.account_id,
                str(source["folder_id"]),
                str(source["remote_item_id"]),
                str(source["change_key"]),
            )
            return
        if proposal.operation == "send_item" and not result.items:
            tombstone_remote(
                self.store,
                proposal.account_id,
                str(source["folder_id"]),
                str(source["remote_item_id"]),
                str(source["change_key"]),
            )
            return
        if not result.items:
            return
        returned = result.items[0]
        default_destination = "sentitems" if proposal.operation == "send_item" else source["folder_id"]
        destination = str(proposal.parameters.get("destination_folder_id") or default_destination)
        self.store.sources.record_remote_identity_change(
            account_id=proposal.account_id,
            source="ews",
            old_remote_item_id=str(source["remote_item_id"]),
            new_remote_item_id=returned.item_id,
            new_change_key=returned.change_key or str(source["change_key"]),
            destination_folder_id=destination,
            copy=proposal.operation == "copy_item",
            metadata_updates=_changed_metadata(source, proposal.parameters),
        )

    def _unresolved_reconciliation(
        self,
        proposal: Any,
        matches: tuple[Any, ...],
        folders: tuple[str, ...],
    ) -> dict[str, Any] | None:
        if not matches:
            return _unreconciled_result(proposal)
        if len(matches) == 1:
            return None
        detail = {
            "reason": "duplicate_correlation_matches",
            "matched": len(matches),
            "folder_count": len(folders),
        }
        conflicted = self.store.proposals.conflict_uncertain_proposal(proposal.proposal_id, detail=detail)
        return {
            "proposal_id": proposal.proposal_id,
            "state": conflicted.state.value,
            "reconciled": conflicted.state == ProposalState.SUCCEEDED,
            "detail": detail,
        }

    def _record_reconciled_match(self, proposal: Any, matched: Any) -> None:
        if proposal.operation == "create_draft":
            if not self.store.sources.has_remote_item(proposal.account_id, "ews", matched.item_id):
                self._record_draft_source(proposal, matched)
            return
        source = self._current_source(proposal)
        if source is not None:
            tombstone_remote(
                self.store,
                proposal.account_id,
                str(source["folder_id"]),
                str(source["remote_item_id"]),
                str(source["change_key"] or ""),
            )


def _changed_metadata(source: Any, parameters: Mapping[str, Any]) -> dict[str, Any]:
    """Return what an update changed; draft content stays visible for approval until the next synchronization."""
    updates = {key: parameters[key] for key in _SOURCE_METADATA_FIELDS if key in parameters}
    changed = {key: parameters[key] for key in _DRAFT_FIELDS if key in parameters}
    if changed:
        earlier = json.loads(str(source["metadata_json"] or "{}")).get("changed_content") or {}
        updates["changed_content"] = {**earlier, **changed}
    return updates


def _correlated_items(gateway: Any, folders: tuple[str, ...], proposal_id: str) -> tuple[Any, ...]:
    matches_by_id = {
        item.item_id: item
        for folder in folders
        for item in gateway.find_items_by_proposal_id(folder, proposal_id)
        if item.item_id
    }
    return tuple(matches_by_id.values())


def _unreconciled_result(proposal: Any) -> dict[str, Any]:
    return {"proposal_id": proposal.proposal_id, "state": proposal.state.value, "reconciled": False}


def _require_result_identity(proposal: Any, result: Any) -> None:
    result_required = proposal.operation in {
        "update_item",
        "move_item",
        "copy_item",
        "create_draft",
    }
    if result_required and not result.items:
        raise RuntimeError("EWS mutation response omitted the resulting item identity.")


def _execute_gateway_operation(gateway: Any, proposal: Any) -> Any:
    parameters = dict(proposal.parameters)
    if proposal.operation == "update_item":
        return gateway.update_item(proposal.target_identity, proposal.target_change_key, **parameters)
    if proposal.operation == "move_item":
        return gateway.move_item(
            proposal.target_identity,
            proposal.target_change_key,
            parameters["destination_folder_id"],
        )
    if proposal.operation == "copy_item":
        return gateway.copy_item(
            proposal.target_identity,
            proposal.target_change_key,
            parameters["destination_folder_id"],
        )
    if proposal.operation == "delete_item":
        return gateway.delete_to_deleted_items(proposal.target_identity, proposal.target_change_key)
    if proposal.operation == "create_draft":
        return gateway.create_text_draft(
            parameters["subject"],
            parameters["body_text"],
            parameters["recipients"],
            proposal_id=proposal.proposal_id,
        )
    if proposal.operation == "send_item":
        return gateway.send_existing_draft(
            proposal.target_identity,
            proposal.target_change_key,
            proposal_id=proposal.proposal_id,
        )
    raise AssertionError("validated operation is not executable")


def _classify_execution_error(exc: Exception, *, operation: str) -> tuple[ProposalState, dict[str, Any]]:
    correlated_outcome = _correlated_send_outcome(exc, operation=operation)
    if correlated_outcome is not None:
        return correlated_outcome
    if isinstance(exc, EWSFaultError):
        if exc.code in _CONFLICT_CODES:
            return ProposalState.CONFLICTED, {"reason": "ews_conflict", "code": exc.code}
        if exc.code in _RETRYABLE_CODES:
            return ProposalState.RETRYABLE, {"reason": "ews_transient", "code": exc.code}
        http_status = getattr(exc, "http_status", None)
        server_failed = http_status == 429 or (isinstance(http_status, int) and http_status >= 500)
        if exc.code not in _REFUSED_CODES or server_failed:
            detail: dict[str, Any] = {
                "reason": "transport_outcome_unknown",
                "operation": operation,
                "code": exc.code,
            }
            if exc.fault_code:
                detail["fault_code"] = exc.fault_code
            if http_status is not None:
                detail["http_status"] = http_status
            return ProposalState.UNCERTAIN, detail
        return ProposalState.FAILED, {"reason": "ews_fault", "code": exc.code}
    if isinstance(exc, (EWSAuthenticationError, EWSConfigurationError)):
        return ProposalState.RETRYABLE, {"reason": type(exc).__name__}
    if isinstance(exc, EWSValidationError) and not isinstance(exc, EWSResponseTooLargeError):
        return ProposalState.FAILED, {"reason": type(exc).__name__}
    return _transport_outcome(exc, operation=operation)


def _transport_outcome(exc: Exception, *, operation: str) -> tuple[ProposalState, dict[str, Any]]:
    """Retry requests that never left this machine; anything else may have reached Exchange."""
    if _request_never_sent(exc):
        return ProposalState.RETRYABLE, {"reason": "transport_not_sent", "operation": operation}
    return ProposalState.UNCERTAIN, {
        "reason": "transport_outcome_unknown",
        "operation": operation,
    }


def _correlated_send_outcome(exc: Exception, *, operation: str) -> tuple[ProposalState, dict[str, Any]] | None:
    """Classify a SendItem failure after draft correlation; a retry cannot succeed, so it is a conflict."""
    if not isinstance(exc, EWSDraftCorrelatedError) or not isinstance(exc.__cause__, Exception):
        return None
    # The correlation update changed the draft's key, which the immutable proposal cannot follow.
    state, detail = _classify_execution_error(exc.__cause__, operation=operation)
    if state == ProposalState.RETRYABLE:
        return ProposalState.CONFLICTED, {"reason": "draft_changed_before_send", "operation": operation}
    return state, detail


def _request_never_sent(exc: Exception) -> bool:
    """Return whether a transport error happened before the complete request could reach Exchange."""
    # urllib raises URLError only while connecting or sending (HTTP errors are converted to responses).
    if isinstance(exc, error.URLError) and not isinstance(exc, error.HTTPError):
        return True
    try:
        requests_exceptions = import_module("requests.exceptions")
        urllib3_exceptions = import_module("urllib3.exceptions")
    except ImportError:
        return False
    if isinstance(exc, (requests_exceptions.ConnectTimeout, requests_exceptions.ProxyError)):
        return True
    if isinstance(exc, requests_exceptions.ConnectionError):
        # A refused or unresolvable connection; "Connection aborted" after sending stays uncertain.
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        return isinstance(reason, urllib3_exceptions.NewConnectionError)
    return False


def _outcome_dict(outcome: Any) -> dict[str, Any]:
    return {"proposal_id": outcome.proposal_id, "state": outcome.state.value, "detail": dict(outcome.detail)}
