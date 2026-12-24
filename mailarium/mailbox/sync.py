"""Bounded EWS synchronization and canonical record projection."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mailarium.model.mailbox_models import MailboxMessageRecord

from .accounts import MailboxAccounts, gateway_session
from .ews.errors import ITEM_CODES, REQUEST_WIDE_CODES, EWSFaultError, EWSValidationError
from .ews.gateway import NON_MAIL_FOLDER_IDS, EWSItemRef
from .policy import MailboxRuntimePolicy

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase, MailboxRepository

_GET_ITEM_BATCH_SIZE = 20
_MAX_REPORTED_ITEMS = 50
_MAX_DEFERRED_ITEMS = 100
_COUNTERS = ("created", "updated", "deleted", "indexed_chunks", "skipped_items", "attachments_metadata_only")

PersistRecords = Callable[..., Any]


@dataclass
class _AttachmentContentBudget:
    remaining_bytes: int

    def consume(self, size: int) -> None:
        if size < 0 or size > self.remaining_bytes:
            raise ValueError("EWS attachment content exceeds the per-sync byte limit.")
        self.remaining_bytes -= size


class MailboxSynchronizer:
    """Project selected EWS folders into canonical archive state with bounded, resumable passes."""

    def __init__(
        self,
        accounts: MailboxAccounts,
        store: MailboxRepository,
        *,
        db: ArchiveDatabase | None,
        policy: MailboxRuntimePolicy,
        embedder_factory: Callable[[], Any] | None,
        persist_records: PersistRecords,
    ) -> None:
        self._accounts = accounts
        self.store = store
        self.db = db
        self.policy = policy
        self.embedder_factory = embedder_factory
        self._persist_records = persist_records

    def sync(
        self,
        account_id: str,
        *,
        folders: Iterable[str] = (),
        include_attachment_content: bool = False,
        until_complete: bool = False,
        defer_indexing: bool = False,
    ) -> dict[str, Any]:
        """Synchronize selected folders in one bounded pass or until complete when explicitly requested."""
        account = self._accounts.remote_account(account_id, require_write=False)
        selected = self._accounts.selected_folders(account_id, folders)
        if include_attachment_content and not self.policy.attachment_content_enabled:
            raise PermissionError("Attachment content is disabled; set EWS_ATTACHMENT_CONTENT_ENABLED=true to opt in.")
        if self.db is None:
            raise RuntimeError("Mailbox synchronization requires the canonical ArchiveDatabase.")

        gateway = self._accounts.open_gateway(account)
        embedder = self.embedder_factory() if not defer_indexing and self.embedder_factory is not None else None
        attachment_budget = (
            _AttachmentContentBudget(self.policy.max_attachment_total_bytes_per_sync) if include_attachment_content else None
        )
        totals = dict.fromkeys(_COUNTERS, 0)
        folder_totals: dict[str, dict[str, Any]] = {}
        failures: dict[str, EWSFaultError] = {}
        pending = selected
        passes = 0
        try:
            with gateway_session(gateway):
                while pending:
                    passes += 1
                    next_pending, cursor_before = self._sync_pass(
                        account_id,
                        pending,
                        gateway,
                        embedder,
                        include_attachment_content=include_attachment_content,
                        attachment_budget=attachment_budget,
                        folder_totals=folder_totals,
                        totals=totals,
                        failures=failures,
                    )
                    if not until_complete or not next_pending:
                        pending = tuple(next_pending)
                        break
                    if not any(
                        cursor_before[folder_id] != _cursor_progress_state(self.store, account_id, folder_id)
                        for folder_id in next_pending
                    ):
                        raise RuntimeError("EWS sync made no cursor progress while incomplete folders remain.")
                    pending = tuple(next_pending)
                self._load_deferred_attachments(
                    account_id, set(selected) - set(failures), gateway, embedder, attachment_budget, folder_totals, totals
                )
        finally:
            close = getattr(embedder, "close", None)
            if callable(close):
                close()
        if len(failures) == len(selected):
            raise next(iter(failures.values()))
        result = {"account_id": account_id, **totals, "folders": folder_totals}
        if until_complete:
            result.update({"passes": passes, "complete": not pending and not failures})
        return result

    def _sync_pass(
        self,
        account_id: str,
        pending: Iterable[str],
        gateway: Any,
        embedder: Any | None,
        *,
        include_attachment_content: bool,
        attachment_budget: _AttachmentContentBudget | None,
        folder_totals: dict[str, dict[str, Any]],
        totals: dict[str, int],
        failures: dict[str, EWSFaultError],
    ) -> tuple[list[str], dict[str, tuple[int, str, str]]]:
        cursor_before = {folder_id: _cursor_progress_state(self.store, account_id, folder_id) for folder_id in pending}
        next_pending: list[str] = []
        for folder_id in pending:
            pass_totals: dict[str, Any] = {**dict.fromkeys(_COUNTERS, 0), "complete": False, "unavailable": []}
            aggregate = folder_totals.setdefault(folder_id, {**dict.fromkeys(_COUNTERS, 0), "complete": False})
            try:
                self._sync_folder(
                    account_id,
                    folder_id,
                    gateway,
                    embedder,
                    pass_totals,
                    include_attachment_content=include_attachment_content,
                    attachment_budget=attachment_budget,
                )
            except EWSFaultError as exc:
                if exc.code in REQUEST_WIDE_CODES or exc.http_status is not None:
                    raise
                failures[folder_id] = exc  # the other folders can still be synchronized
                aggregate["error"] = exc.code
            _add_totals(pass_totals, aggregate, totals)
            aggregate["complete"] = bool(pass_totals["complete"])
            if not aggregate["complete"] and folder_id not in failures:
                next_pending.append(folder_id)
        return next_pending, cursor_before

    def _sync_folder(
        self,
        account_id: str,
        folder_id: str,
        gateway: Any,
        embedder: Any | None,
        result: dict[str, Any],
        *,
        include_attachment_content: bool,
        attachment_budget: _AttachmentContentBudget | None,
    ) -> None:
        """Synchronize one folder into *result*, which keeps the committed progress when a later page fails."""
        generation, watermark, full_refresh = self._sync_cursor_state(account_id, folder_id)
        reset_attempted = False
        pages_requested = 0
        while True:
            remaining = self.policy.max_sync_items - _sync_processed_count(result)
            if remaining <= 0 or pages_requested >= self.policy.max_sync_items:
                return
            request_watermark = watermark
            pages_requested += 1
            delta, generation, watermark, full_refresh, reset_attempted = self._request_sync_delta(
                account_id, folder_id, gateway, generation, watermark, full_refresh, reset_attempted, remaining
            )
            if delta is None:
                continue
            next_watermark = _validate_sync_delta(delta, watermark, remaining)
            result["skipped_items"] += int(getattr(delta, "skipped_count", 0))
            items, unavailable = _synchronized_items(gateway, delta)
            if unavailable:
                if folder_id.casefold() in NON_MAIL_FOLDER_IDS:
                    raise RuntimeError("EWS GetItem did not return every synchronized item.")
                self._skip_items(result, account_id, unavailable, generation)
                result["unavailable"] += [{"item_id": item.item_id, "code": item.unavailable_code} for item in unavailable]
            self._persist_sync_items(
                result,
                account_id,
                folder_id,
                items,
                delta,
                gateway,
                embedder,
                generation,
                include_attachment_content,
                attachment_budget,
            )
            self._tombstone_sync_items(result, account_id, folder_id, delta.deleted)
            watermark = next_watermark
            self._commit_sync_page(result, account_id, folder_id, delta, watermark, generation, request_watermark, full_refresh)
            if not delta.has_more:
                result["complete"] = True
                return
            if _sync_processed_count(result) >= self.policy.max_sync_items:
                return

    def _skip_items(self, result: dict[str, Any], account_id: str, items: Iterable[Any], generation: int) -> None:
        """Count items that stay as they are; a full refresh must not mistake them for deleted ones."""
        skipped = [item.item_id for item in items]
        result["skipped_items"] += len(skipped)
        self.store.sources.stamp_generation(account_id, "ews", skipped, generation)

    def _load_deferred_attachments(
        self,
        account_id: str,
        folder_ids: Iterable[str],
        gateway: Any,
        embedder: Any | None,
        attachment_budget: _AttachmentContentBudget | None,
        folder_totals: dict[str, dict[str, Any]],
        totals: dict[str, int],
    ) -> None:
        if attachment_budget is None or self.policy.fill_previews_only:
            return
        for folder_id in sorted(folder_ids):
            try:
                self._load_deferred_folder_attachments(
                    account_id, folder_id, gateway, embedder, attachment_budget, folder_totals[folder_id], totals
                )
            except EWSFaultError as exc:  # the folders themselves are already synchronized and committed
                folder_totals[folder_id]["postponed_error"] = exc.code
                if exc.code in REQUEST_WIDE_CODES:
                    return

    def _load_deferred_folder_attachments(
        self,
        account_id: str,
        folder_id: str,
        gateway: Any,
        embedder: Any | None,
        attachment_budget: _AttachmentContentBudget,
        aggregate: dict[str, Any],
        totals: dict[str, int],
    ) -> None:
        """Spend what is left of the per-sync byte limit on attachments that an earlier sync had to postpone."""
        waiting = self.store.sources.items_with_postponed_content(
            account_id, folder_id, max_bytes=attachment_budget.remaining_bytes, limit=_MAX_DEFERRED_ITEMS
        )
        if not waiting:
            return
        generation, _watermark = self.store.sources.get_cursor(account_id, folder_id, scope="items")
        items = _read_items(gateway, tuple(EWSItemRef(item_id, None) for item_id in waiting))
        result: dict[str, Any] = dict.fromkeys(_COUNTERS, 0)
        self._persist_items(
            result, account_id, folder_id, tuple(item for item in items if not item.unavailable_code), set(), gateway, embedder,
            generation, True, attachment_budget, waiting,
        )  # fmt: skip
        _add_totals(result, aggregate, totals)

    def _sync_cursor_state(self, account_id: str, folder_id: str) -> tuple[int, str, bool]:
        generation, watermark = self.store.sources.get_cursor(account_id, folder_id, scope="items")
        full_refresh = generation == 0 or self.store.sources.cursor_state(account_id, folder_id) == "full_refresh"
        if full_refresh and generation == 0:
            generation = self.store.sources.start_cursor_generation(
                account_id, folder_id, scope="items", expected_generation=generation
            )
        return generation, watermark, full_refresh

    def _request_sync_delta(
        self,
        account_id: str,
        folder_id: str,
        gateway: Any,
        generation: int,
        watermark: str,
        full_refresh: bool,
        reset_attempted: bool,
        remaining: int,
    ) -> tuple[Any | None, int, str, bool, bool]:
        try:
            delta = gateway.sync_folder_items(folder_id, watermark=watermark or None, max_changes=min(100, remaining))
        except Exception as exc:
            if reset_attempted or not _is_expired_watermark(exc):
                raise
            generation = self.store.sources.start_cursor_generation(
                account_id, folder_id, scope="items", expected_generation=generation
            )
            return None, generation, "", True, True
        return delta, generation, watermark, full_refresh, reset_attempted

    def _persist_sync_items(
        self,
        result: dict[str, Any],
        account_id: str,
        folder_id: str,
        items: tuple[Any, ...],
        delta: Any,
        gateway: Any,
        embedder: Any | None,
        generation: int,
        include_attachment_content: bool,
        attachment_budget: _AttachmentContentBudget | None,
    ) -> None:
        if self.policy.fill_previews_only:
            items = self._items_filling_previews(result, account_id, folder_id, items, gateway, generation)
        if items:
            self._persist_items(
                result,
                account_id,
                folder_id,
                items,
                {value.item_id for value in delta.created},
                gateway,
                embedder,
                generation,
                include_attachment_content,
                attachment_budget,
            )

    def _items_filling_previews(
        self, result: dict[str, Any], account_id: str, folder_id: str, items: tuple[Any, ...], gateway: Any, generation: int
    ) -> tuple[Any, ...]:
        """Select the items that complete an archived export preview, before any attachment is downloaded."""
        from mailarium.ingestion.mailbox_ingest import fills_export_preview

        db = self.db
        if db is None:  # sync() already refuses to start without the archive
            raise RuntimeError("Mailbox synchronization requires the canonical ArchiveDatabase.")
        kept: list[Any] = []
        skipped: list[Any] = []
        for item in items:
            record = self._record_from_ews_item(
                account_id,
                folder_id,
                item,
                gateway,
                generation=generation,
                include_attachment_content=False,
                attachment_budget=None,
            )
            (kept if fills_export_preview(record, db) else skipped).append(item)
        self._skip_items(result, account_id, skipped, generation)
        return tuple(kept)

    def _persist_items(
        self,
        result: dict[str, Any],
        account_id: str,
        folder_id: str,
        items: tuple[Any, ...],
        created_ids: set[str],
        gateway: Any,
        embedder: Any | None,
        generation: int,
        include_attachment_content: bool,
        attachment_budget: _AttachmentContentBudget | None,
        wanted_files: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        records = [
            self._record_from_ews_item(
                account_id,
                folder_id,
                item,
                gateway,
                generation=generation,
                include_attachment_content=include_attachment_content,
                attachment_budget=attachment_budget,
                wanted_files=wanted_files[item.item_id] if wanted_files is not None else None,
            )
            for item in items
        ]
        result["attachments_metadata_only"] += sum(
            "failure_reason" in attachment for record in records for attachment in record.attachments
        )
        persisted_records = self._persist_records(records, db=self.db, store=self.store.sources, embedder=embedder)
        for item, persisted in zip(items, persisted_records, strict=True):
            result["created" if item.item_id in created_ids else "updated"] += 1
            result["indexed_chunks"] += int(getattr(persisted, "indexed_chunks", 0))

    def _tombstone_sync_items(self, result: dict[str, Any], account_id: str, folder_id: str, deleted: Any) -> None:
        for item in deleted:
            tombstone_remote(self.store, account_id, folder_id, item.item_id, item.change_key or "")
            result["deleted"] += 1

    def _commit_sync_page(
        self,
        result: dict[str, Any],
        account_id: str,
        folder_id: str,
        delta: Any,
        watermark: str,
        generation: int,
        request_watermark: str,
        full_refresh: bool,
    ) -> None:
        if not delta.has_more and full_refresh:
            result["deleted"] += self.store.sources.complete_full_refresh(
                account_id,
                folder_id,
                watermark,
                generation=generation,
                expected_cursor_value=request_watermark,
                scope="items",
            )
            return
        self.store.sources.commit_cursor(
            account_id,
            folder_id,
            watermark,
            scope="items",
            expected_generation=generation,
            expected_cursor_value=request_watermark,
            completed=not delta.has_more,
        )

    def _record_from_ews_item(
        self,
        account_id: str,
        folder_id: str,
        item: Any,
        gateway: Any,
        *,
        generation: int,
        include_attachment_content: bool,
        attachment_budget: _AttachmentContentBudget | None,
        wanted_files: frozenset[str] | None = None,
    ) -> MailboxMessageRecord:
        attachments, contents = self._item_attachments(item, gateway, include_attachment_content, attachment_budget, wanted_files)
        return MailboxMessageRecord(
            account_id=account_id,
            folder_id=folder_id,
            source="ews",
            source_identity=item.item_id,
            remote_item_id=item.item_id,
            change_key=item.change_key or "",
            subject=item.subject,
            received_at=item.received_at or "",
            internet_message_id=item.internet_message_id or "",
            sender_name=item.sender_name,
            sender_email=item.sender or "",
            to=tuple(item.recipients),
            cc=tuple(item.cc_recipients),
            bcc=tuple(item.bcc_recipients),
            body_text=item.body_text or "",
            is_read=bool(item.is_read),
            importance=item.importance or "Normal",
            categories=tuple(item.categories),
            conversation_id=item.conversation_id or "",
            attachments=tuple(attachments),
            attachment_contents=tuple(contents),
            metadata={
                "sync_generation": generation,
                "is_read": bool(item.is_read),
                "importance": item.importance or "Normal",
                "subject": item.subject,
            },
        )

    def _item_attachments(
        self,
        item: Any,
        gateway: Any,
        include_attachment_content: bool,
        attachment_budget: _AttachmentContentBudget | None,
        wanted_files: frozenset[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[tuple[str, bytes]]]:
        attachments = [_attachment_metadata(attachment) for attachment in item.attachments]
        if not include_attachment_content:
            return attachments, []
        for metadata in attachments:
            if metadata["attachment_type"] != "file":
                _mark_metadata_only(metadata, "attachment_type_unsupported")
        file_attachments = tuple(
            (attachment, metadata)
            for attachment, metadata in zip(item.attachments, attachments, strict=True)
            if attachment.attachment_type == "file" and (wanted_files is None or metadata["name"] in wanted_files)
        )
        if len(file_attachments) > self.policy.max_attachments_per_item:
            for _attachment, metadata in file_attachments:
                _mark_metadata_only(metadata, "attachment_count_exceeds_item_limit")
            return attachments, []
        return attachments, self._load_attachment_contents(file_attachments, gateway, attachment_budget)

    def _load_attachment_contents(
        self,
        attachments: tuple[tuple[Any, dict[str, Any]], ...],
        gateway: Any,
        attachment_budget: _AttachmentContentBudget | None,
    ) -> list[tuple[str, bytes]]:
        if attachment_budget is None:
            raise RuntimeError("Attachment content budget is unavailable.")
        contents: list[tuple[str, bytes]] = []
        item_remaining_bytes = self.policy.max_attachment_total_bytes_per_item
        for attachment, metadata in attachments:
            reason = _content_limit_reason(self.policy, attachment, item_remaining_bytes, attachment_budget)
            if reason:
                _mark_metadata_only(metadata, reason)
                continue
            allowed_bytes = min(self.policy.max_attachment_bytes, item_remaining_bytes, attachment_budget.remaining_bytes)
            content, reason = read_attachment(gateway, attachment.attachment_id, allowed_bytes)
            if content is None:
                _mark_metadata_only(metadata, reason)
                continue
            item_remaining_bytes -= len(content)
            attachment_budget.consume(len(content))
            contents.append((attachment.attachment_id, content))
        return contents


def tombstone_remote(store: MailboxRepository, account_id: str, folder_id: str, remote_item_id: str, change_key: str) -> None:
    """Record that a remote item no longer exists, shared by synchronization and proposal execution."""
    store.sources.tombstone_source(
        account_id=account_id,
        folder_id=folder_id,
        source="ews",
        source_identity=remote_item_id,
        change_key=change_key,
    )


def _sync_processed_count(result: Mapping[str, Any]) -> int:
    return sum(int(result[name]) for name in ("created", "updated", "deleted"))


def _cursor_progress_state(store: MailboxRepository, account_id: str, folder_id: str) -> tuple[int, str, str]:
    generation, watermark = store.sources.get_cursor(account_id, folder_id, scope="items")
    return generation, watermark, store.sources.cursor_state(account_id, folder_id)


def _validate_sync_delta(delta: Any, watermark: str, remaining: int) -> str:
    returned_changes = len(delta.created) + len(delta.updated) + len(delta.deleted)
    raw_change_count = getattr(delta, "raw_change_count", None)
    skipped = int(getattr(delta, "skipped_count", 0))
    if raw_change_count is not None and returned_changes + skipped != int(raw_change_count):
        raise RuntimeError("EWS sync response contained unsupported or unparsed changes.")
    if returned_changes > min(100, remaining):
        raise RuntimeError("EWS sync response exceeded the requested change limit.")
    next_watermark = delta.watermark or watermark
    if delta.has_more and next_watermark == watermark:
        raise RuntimeError("EWS sync watermark did not advance for a partial page.")
    return next_watermark


def read_attachment(gateway: Any, attachment_id: str, allowed: int) -> tuple[bytes | None, str]:
    """Return the content, or None and the reason why this one attachment has to be skipped.

    An internal server error is tried twice before it is blamed on the attachment.
    """
    for last_try in (False, True):
        try:
            content = gateway.get_attachment(attachment_id, max_content_bytes=allowed).content
        except EWSValidationError:  # the declared size understated the content
            return None, "attachment_content_exceeds_max_bytes"
        except EWSFaultError as exc:
            internal = exc.code == "ErrorInternalServerError"
            if exc.http_status is not None or not (internal or exc.code in ITEM_CODES):
                raise
            if internal and not last_try:
                continue
            content = None
        if content is None:
            return None, "attachment_content_unavailable"
        return (content, "") if len(content) <= allowed else (None, "attachment_content_exceeds_max_bytes")
    raise AssertionError("unreachable")


def _add_totals(result: Mapping[str, Any], aggregate: dict[str, Any], totals: dict[str, int]) -> None:
    for name in _COUNTERS:
        aggregate[name] += int(result[name])
        totals[name] += int(result[name])
    if unavailable := result.get("unavailable"):
        aggregate["unavailable"] = [*aggregate.get("unavailable", []), *unavailable][:_MAX_REPORTED_ITEMS]


def _synchronized_items(gateway: Any, delta: Any, **options: Any) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """Return the readable and the unavailable items behind one page of changes."""
    items = _read_items(gateway, (*delta.created, *delta.updated), **options)
    return (
        tuple(item for item in items if not item.unavailable_code),
        tuple(item for item in items if item.unavailable_code),
    )


def _read_items(gateway: Any, refs: tuple[Any, ...], **options: Any) -> tuple[Any, ...]:
    items = tuple(
        item
        for start in range(0, len(refs), _GET_ITEM_BATCH_SIZE)
        for item in gateway.get_items(refs[start : start + _GET_ITEM_BATCH_SIZE], **options)
    )
    if len(items) != len(refs):
        raise RuntimeError("EWS GetItem did not return every synchronized item.")
    return tuple(
        _second_try(gateway, item, options) if item.unavailable_code == "ErrorInternalServerError" else item for item in items
    )


def _second_try(gateway: Any, item: Any, options: Mapping[str, Any]) -> Any:
    """Ask again for an item that failed without a reason of its own, before it is skipped for good."""
    try:
        return gateway.get_items((EWSItemRef(item.item_id, item.change_key),), **options)[0]
    except EWSFaultError as exc:
        if exc.code != "ErrorInternalServerError":
            raise
        return item


def _attachment_metadata(attachment: Any) -> dict[str, Any]:
    return {
        "remote_attachment_id": attachment.attachment_id,
        "name": attachment.name or "",
        "mime_type": attachment.content_type or "",
        "size": int(attachment.size or 0),
        "is_inline": bool(attachment.is_inline),
        "attachment_type": attachment.attachment_type,
    }


def _content_limit_reason(
    policy: MailboxRuntimePolicy,
    attachment: Any,
    item_remaining_bytes: int,
    attachment_budget: _AttachmentContentBudget,
) -> str:
    """Name the limit that keeps this attachment's content out of the sync, or return an empty string."""
    needed = max(1, int(attachment.size or 0))
    if needed > policy.max_attachment_bytes:
        return "attachment_content_exceeds_max_bytes"
    if needed > item_remaining_bytes:
        return "attachment_content_exceeds_message_budget"
    if needed > attachment_budget.remaining_bytes:
        return "attachment_content_exceeds_sync_budget"
    return ""


def _mark_metadata_only(metadata: dict[str, Any], reason: str) -> None:
    """Keep an attachment as a metadata row without content, flagged like OLM's oversized attachments."""
    metadata.update({"extraction_state": "binary_only", "failure_reason": reason})


def _is_expired_watermark(exc: Exception) -> bool:
    return getattr(exc, "code", "") in {"ErrorInvalidSyncStateData", "ErrorSyncStateNotFound"}
