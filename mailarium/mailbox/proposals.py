"""Mailbox proposal creation, validation, approval, and rejection policy."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from mailarium.model.mailbox_models import MAILBOX_OPERATIONS, ActorKind, ProposalState

from .accounts import MailboxAccounts, account_config_fingerprint
from .ews.gateway import _is_xml_10_character

if TYPE_CHECKING:
    from mailarium.archive import MailboxRepository

_UPDATE_FIELDS = frozenset({"is_read", "categories", "importance", "follow_up", "subject", "body_text", "recipients"})
_MAX_DRAFT_BODY_CHARS = 1_000_000
_MAX_RECIPIENTS = 500
_MAX_CATEGORIES = 100


_MAX_RESOLUTION_NOTE_CHARS = 500


class ProposalPolicy:
    """Create immutable, allowlisted proposals and apply the trusted-human approval and rejection rules."""

    def __init__(self, accounts: MailboxAccounts, store: MailboxRepository) -> None:
        self._accounts = accounts
        self.store = store

    def triage(self, account_id: str, *, folders: Iterable[str] = (), create_proposals: bool = False) -> list[dict[str, Any]]:
        """Generate deterministic unread-message suggestions from synchronized state."""
        selected = self._accounts.selected_folders(account_id, folders)
        suggestions: list[dict[str, Any]] = []
        for folder_id in selected:
            for row in self.store.sources.list_sources(account_id, folder_id):
                metadata = row.get("metadata") or {}
                if bool(metadata.get("is_read", True)):
                    continue
                suggestion = {
                    "account_id": account_id,
                    "folder_id": folder_id,
                    "operation": "update_item",
                    "target_identity": row["remote_item_id"],
                    "target_change_key": row["change_key"],
                    "parameters": {"is_read": True},
                    "reason": "message is unread",
                }
                if create_proposals:
                    proposal = self.propose_action(
                        **{
                            key: suggestion[key]
                            for key in (
                                "account_id",
                                "folder_id",
                                "operation",
                                "target_identity",
                                "target_change_key",
                                "parameters",
                            )
                        }
                    )
                    suggestion["proposal_id"] = proposal["proposal_id"]
                suggestions.append(suggestion)
        return suggestions

    def propose_action(
        self,
        *,
        account_id: str,
        folder_id: str,
        operation: str,
        target_identity: str,
        target_change_key: str,
        parameters: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Create an idempotent, immutable assistant proposal from allowlisted input."""
        account = self.store.accounts.get_account(account_id)
        if account is None:
            raise KeyError(account_id)
        normalized = _validate_operation(operation, parameters)
        folder_id = _validated_proposal_folder(
            self.store,
            account_id,
            folder_id,
            operation,
            target_identity,
            target_change_key,
            normalized,
        )
        proposal = self.store.proposals.create_proposal(
            account_id=account_id,
            folder_id=folder_id,
            operation=operation,
            target_identity=target_identity or ("drafts" if operation == "create_draft" else ""),
            target_change_key=target_change_key or ("new" if operation == "create_draft" else ""),
            proposer_kind=ActorKind.ASSISTANT,
            target={
                "item_id": target_identity,
                "change_key": target_change_key,
                "account_config_fingerprint": account_config_fingerprint(account),
            },
            parameters=normalized,
        )
        return _proposal_dict(proposal)

    def proposals(self, *, state: str | None = None) -> list[dict[str, Any]]:
        """List proposals with decoded immutable payloads."""
        proposal_state = ProposalState(state) if state else None
        return [_proposal_dict(value) for value in self.store.proposals.list_proposals(state=proposal_state)]

    def proposal(self, proposal_id: str) -> dict[str, Any]:
        """Return one proposal with decoded immutable target and parameter payloads."""
        return _proposal_dict(self.store.proposals.shown_proposal(proposal_id))

    def approve(self, proposal_id: str) -> dict[str, Any]:
        """Approve as the trusted local human surface; no actor input is accepted."""
        return _proposal_dict(self.store.proposals.approve_proposal(proposal_id, approver_kind=ActorKind.HUMAN))

    def reject(self, proposal_id: str, *, reason: str) -> dict[str, Any]:
        """Reject as the trusted local human surface; no actor input is accepted."""
        return _proposal_dict(
            self.store.proposals.reject_proposal(proposal_id, actor_kind=ActorKind.HUMAN, detail={"reason": reason})
        )

    def describe(self, proposal_id: str) -> dict[str, Any]:
        """Name the message an action is about, in the words the approving person knows it by."""
        proposal = self.store.proposals.get_proposal(proposal_id)
        action = {"action": proposal.operation.replace("_", " ")}
        if proposal.operation == "create_draft":
            return {**action, **_draft_summary(proposal.parameters)}
        action["folder"] = proposal.folder_id
        action.update({f"new {key}": value for key, value in proposal.parameters.items()})
        source = self.store.sources.active_source(proposal.account_id, proposal.folder_id, "ews", proposal.target_identity)
        metadata = json.loads(str(source["metadata_json"] or "{}")) if source is not None else {}
        created_by = metadata.get("proposal_id")
        if created_by:
            message = _draft_summary(self.store.proposals.get_proposal(created_by).parameters)
        else:
            message = _message_summary(
                self.store.sources.target_message(proposal.account_id, proposal.target_identity),
                with_text=proposal.operation == "send_item",
            )
        # An approved update is newer than both the original draft and the last synchronized copy.
        changed = metadata.get("changed_content") or {}
        return {**action, **message, **{_SHOWN_FIELDS[key]: value for key, value in changed.items()}}

    def expire_stale_claim(self, proposal_id: str) -> dict[str, Any]:
        """Return one proposal after turning an execution whose lease ran out into an uncertain one."""
        return _proposal_dict(self.store.proposals.expire_stale_claim(proposal_id))

    def _restore_draft_key(self, proposal: Any) -> None:
        """Let an unsent draft be proposed again: tagging it for its proposal had changed its key."""
        change_key = str(self.store.proposals.last_attempt_detail(proposal.proposal_id).get("draft_change_key") or "")
        source = self.store.sources.active_source(proposal.account_id, proposal.folder_id, "ews", proposal.target_identity)
        if change_key and source is not None:
            self.store.sources.record_remote_identity_change(
                account_id=proposal.account_id,
                source="ews",
                old_remote_item_id=proposal.target_identity,
                new_remote_item_id=proposal.target_identity,
                new_change_key=change_key,
                destination_folder_id=str(source["folder_id"]),
            )

    def resolve(self, proposal_id: str, *, executed: bool, note: str) -> dict[str, Any]:
        """Close an uncertain proposal as the trusted local human after checking the mailbox."""
        if len(note) > _MAX_RESOLUTION_NOTE_CHARS:
            raise ValueError(f"resolution note must be at most {_MAX_RESOLUTION_NOTE_CHARS} characters")
        proposal = self.store.proposals.expire_stale_claim(proposal_id)
        if not executed and proposal.state == ProposalState.UNCERTAIN:
            self._restore_draft_key(proposal)
        reason = "operator_verified_executed" if executed else "operator_verified_not_executed"
        return _proposal_dict(
            self.store.proposals.resolve_uncertain_by_operator(
                proposal_id,
                executed=executed,
                detail={"reason": reason, "note": note},
            )
        )


_SHOWN_FIELDS = {"subject": "subject", "recipients": "to", "body_text": "text"}


def _message_summary(message: Mapping[str, Any] | None, *, with_text: bool) -> dict[str, Any]:
    if message is None:
        return {"message": "not in the archive; check it in the mailbox before you approve"}
    sender = f"{message['sender_name']} <{message['sender_email']}>".strip()
    summary = {"subject": message["subject"], "from": sender, "to": message["to"], "date": message["date"]}
    summary.update({kind: message[kind] for kind in ("cc", "bcc") if message[kind]})
    if with_text:
        summary["text"] = message["body_text"]
        if message["attachments"]:
            summary["attachments"] = message["attachments"]
    return summary


def _draft_summary(parameters: Mapping[str, Any]) -> dict[str, Any]:
    return {"subject": parameters["subject"], "to": parameters["recipients"], "text": parameters["body_text"]}


def _validated_proposal_folder(
    store: MailboxRepository,
    account_id: str,
    folder_id: str,
    operation: str,
    target_identity: str,
    target_change_key: str,
    parameters: Mapping[str, Any],
) -> str:
    if operation == "create_draft":
        store.accounts.set_folders(account_id, {"drafts": "drafts"}, source="ews", selected=False)
        return "drafts"
    _validate_existing_proposal_folder(store, account_id, folder_id, operation, target_identity, parameters)
    source = store.sources.active_source(account_id, folder_id, "ews", target_identity)
    if source is None or str(source["change_key"]) != target_change_key:
        raise ValueError(
            "The target is not the current version of a synchronized message in this folder; synchronize and propose again."
        )
    return folder_id


def _validate_existing_proposal_folder(
    store: MailboxRepository,
    account_id: str,
    folder_id: str,
    operation: str,
    target_identity: str,
    parameters: Mapping[str, Any],
) -> None:
    configured = {str(row["folder_id"]) for row in store.accounts.list_folders(account_id)}
    tracked_draft = _tracked_draft_source(store, account_id, folder_id, operation, target_identity)
    if folder_id not in configured and tracked_draft is None:
        raise ValueError("The proposal folder is outside the configured allowlist.")
    destination = str(parameters.get("destination_folder_id") or "")
    if destination and destination not in configured:
        raise ValueError("The destination folder is outside the configured allowlist.")


def _tracked_draft_source(
    store: MailboxRepository,
    account_id: str,
    folder_id: str,
    operation: str,
    target_identity: str,
) -> Any | None:
    if operation != "send_item" or folder_id != "drafts":
        return None
    return store.sources.active_source(account_id, folder_id, "ews", target_identity)


def _validate_operation(operation: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    if operation not in MAILBOX_OPERATIONS:
        raise ValueError(f"Unsupported mailbox operation: {operation}")
    values = dict(parameters)
    if operation == "update_item":
        return _validated_update_parameters(values)
    elif operation in {"move_item", "copy_item"}:
        if set(values) != {"destination_folder_id"} or not str(values["destination_folder_id"]).strip():
            raise ValueError(f"{operation} requires destination_folder_id only.")
    elif operation == "delete_item" and values:
        raise ValueError("delete_item accepts no parameters and always moves to Deleted Items.")
    elif operation == "create_draft":
        if set(values) != {"subject", "body_text", "recipients"}:
            raise ValueError("create_draft requires subject, body_text, and recipients.")
        values["subject"] = _validated_text(values["subject"], name="subject")
        values["body_text"] = _validated_text(values["body_text"], name="body_text")
        values["recipients"] = _validated_string_list(
            values["recipients"],
            name="recipients",
            maximum=_MAX_RECIPIENTS,
        )
    elif operation == "send_item" and values:
        raise ValueError("send_item accepts no parameters.")
    return values


def _validated_update_parameters(values: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(values) - _UPDATE_FIELDS)
    if unknown or not values:
        raise ValueError("update_item requires only supported update fields.")
    for name in ("is_read", "follow_up"):
        if name in values and not isinstance(values[name], bool):
            raise ValueError(f"{name} must be a boolean.")
    if "importance" in values and values["importance"] not in {"Low", "Normal", "High"}:
        raise ValueError("importance must be Low, Normal, or High.")
    for name, maximum, allow_empty in (("categories", _MAX_CATEGORIES, True), ("recipients", _MAX_RECIPIENTS, False)):
        if name in values:
            values[name] = _validated_string_list(values[name], name=name, maximum=maximum, allow_empty=allow_empty)
    for name in ("subject", "body_text"):
        if name in values:
            values[name] = _validated_text(values[name], name=name)
    return values


def _validated_text(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string.")
    maximum = 998 if name == "subject" else _MAX_DRAFT_BODY_CHARS
    if len(value) > maximum:
        raise ValueError(f"{name} exceeds the supported size limit.")
    _reject_non_xml_characters(value, name=name)
    return value


def _reject_non_xml_characters(value: str, *, name: str) -> None:
    # EWS rejects these in SOAP, which would leave an executed proposal UNCERTAIN forever.
    if not all(_is_xml_10_character(ord(character)) for character in value):
        raise ValueError(f"{name} contains characters that are not allowed in XML 1.0.")


def _validated_string_list(
    value: Any,
    *,
    name: str,
    maximum: int,
    allow_empty: bool = False,
) -> list[str]:
    if not isinstance(value, (list, tuple)) or (not value and not allow_empty):
        raise ValueError(f"{name} must be a list of strings.")
    if len(value) > maximum:
        raise ValueError(f"{name} exceeds the supported item limit.")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{name} must contain only non-empty strings.")
    for item in value:
        _reject_non_xml_characters(item, name=name)
    return list(value)


def _proposal_dict(proposal: Any) -> dict[str, Any]:
    value = asdict(proposal)
    value["state"] = proposal.state.value
    value["proposer_kind"] = proposal.proposer_kind.value
    return value
