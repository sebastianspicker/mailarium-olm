"""Read-only EWS download of attachments the OLM export left unresolved, into a local overlay folder.

Nothing here writes to SQLite, the vector index, stored sync cursors, or the mailbox: folder watermarks live
only in memory and the only output is ``<out_dir>/<email_uid>/<index:03d>__<safe name>`` plus ``manifest.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mailarium.model.attachment_profiles import is_document_name

from .accounts import MailboxAccounts, _discovered_mail_folders, gateway_session
from .ews.errors import EWSValidationError
from .policy import MailboxRuntimePolicy
from .sync import _AttachmentContentBudget, _content_limit_reason, _synchronized_items

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

_MANIFEST = "manifest.jsonl"


def fetch_missing_attachments(
    accounts: MailboxAccounts,
    db: ArchiveDatabase | None,
    policy: MailboxRuntimePolicy,
    account_id: str,
    *,
    out_dir: str,
    folders: Iterable[str] = (),
) -> dict[str, Any]:
    """Download remote copies of unresolved OLM attachments into *out_dir* and return run counters."""
    if not policy.attachment_content_enabled:
        raise PermissionError("Attachment content is disabled; set EWS_ATTACHMENT_CONTENT_ENABLED=true to opt in.")
    if db is None:
        raise RuntimeError("Attachment fetch requires the canonical ArchiveDatabase.")
    account = accounts.remote_account(account_id, require_write=False)
    requested = tuple(folders)
    selected = accounts.selected_folders(account_id, requested) if requested else ()
    targets = db.attachments.unresolved_payload_targets()
    by_message_key = {target["message_key"]: target for target in targets if target["message_key"]}
    target_keys = {
        (target["email_uid"], attachment["attachment_index"])
        for target in targets
        for attachment in target["attachments"]
        if attachment["unresolved"]
    }
    out = Path(out_dir)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved = _present_downloads(out)
    run = _FetchRun(out, policy, _AttachmentContentBudget(policy.max_attachment_total_bytes_per_sync), resolved)
    gateway = accounts.open_gateway(account)
    with gateway_session(gateway):
        folder_ids = selected or tuple(folder["folder_id"] for folder in _discovered_mail_folders(gateway.find_mail_folders()))
        for folder_id in folder_ids:
            if run.counters["budget_exhausted"] or target_keys <= resolved:
                break
            run.counters["folders"] += 1
            run.scan_folder(gateway, folder_id, by_message_key)
    run.counters.update(
        emails_matched=len(run.matched),
        targets_total=len(target_keys),
        targets_still_missing=len(target_keys - resolved),
    )
    return {"account_id": account_id, **run.counters}


class _FetchRun:
    """Pair remote attachments with archived ones, enforce limits, and write files and manifest lines."""

    def __init__(
        self, out: Path, policy: MailboxRuntimePolicy, budget: _AttachmentContentBudget, resolved: set[tuple[str, int]]
    ) -> None:
        self.out = out
        self.policy = policy
        self.budget = budget
        self.resolved = resolved
        self.matched: set[str] = set()
        self.counters: dict[str, Any] = {
            "folders": 0,
            "items_seen": 0,
            "emails_matched": 0,
            "attachments_downloaded": 0,
            "bytes_downloaded": 0,
            "skipped": {},
            "targets_total": 0,
            "targets_still_missing": 0,
            "budget_exhausted": False,
        }

    def scan_folder(self, gateway: Any, folder_id: str, by_message_key: dict[str, dict[str, Any]]) -> None:
        """Page through one folder from an in-memory empty watermark and fetch attachments of matched items."""
        watermark: str | None = None
        while True:
            delta = gateway.sync_folder_items(folder_id, watermark=watermark, max_changes=100)
            for item in _synchronized_items(gateway, delta):
                self.counters["items_seen"] += 1
                target = by_message_key.get(hashlib.sha256((item.internet_message_id or "").encode()).hexdigest())
                if not item.internet_message_id or target is None:
                    continue
                self.matched.add(target["email_uid"])
                self.fetch_item(gateway, folder_id, item, target)
                if self.counters["budget_exhausted"]:
                    return
            if not delta.has_more:
                return
            if not delta.watermark or delta.watermark == watermark:
                raise RuntimeError("EWS sync watermark did not advance for a partial page.")
            watermark = delta.watermark

    def fetch_item(self, gateway: Any, folder_id: str, item: Any, target: dict[str, Any]) -> None:
        """Download every still-missing unresolved attachment of one archived email from its remote item."""
        uid = target["email_uid"]
        if not uid.isalnum():  # the uid becomes a directory name
            return
        item_remaining = self.policy.max_attachment_total_bytes_per_item
        for archived, remote in _pair_by_name(target["attachments"], item.attachments):
            key = (uid, archived["attachment_index"])
            if not archived["unresolved"] or key in self.resolved:
                continue
            entry = {"email_uid": uid, "attachment_index": key[1], "name": archived["name"], "folder": folder_id}
            reason = _content_limit_reason(self.policy, remote, item_remaining, self.budget)
            if reason == "attachment_content_exceeds_sync_budget":
                self.counters["budget_exhausted"] = True
            if reason:
                self._skip(entry, reason)
                if self.counters["budget_exhausted"]:
                    return
                continue
            allowed = min(self.policy.max_attachment_bytes, item_remaining, self.budget.remaining_bytes)
            try:
                content = gateway.get_attachment(remote.attachment_id, max_content_bytes=allowed).content
            except EWSValidationError:  # the declared size understated the content
                content = None
                reason = "attachment_content_exceeds_max_bytes"
            if content is None or len(content) > allowed:
                too_large = reason or content is not None
                self._skip(entry, "attachment_content_exceeds_max_bytes" if too_large else "attachment_content_unavailable")
                continue
            item_remaining -= len(content)
            self.budget.consume(len(content))
            self._write(entry, content)
            self.resolved.add(key)

    def _write(self, entry: dict[str, Any], content: bytes) -> None:
        from mailarium.ingestion.attachments.reprocessing import overlay_file_name

        folder = self.out / entry["email_uid"]
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / overlay_file_name(entry["attachment_index"], entry["name"])
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        self._append({**entry, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
        self.counters["attachments_downloaded"] += 1
        self.counters["bytes_downloaded"] += len(content)

    def _skip(self, entry: dict[str, Any], reason: str) -> None:
        self._append({**entry, "skipped": True, "reason": reason})
        self.counters["skipped"][reason] = self.counters["skipped"].get(reason, 0) + 1

    def _append(self, entry: dict[str, Any]) -> None:
        descriptor = os.open(self.out / _MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def _name_key(name: str | None) -> str:
    return unicodedata.normalize("NFC", str(name or "")).casefold()


def _pair_by_name(archived: list[dict[str, Any]], remote_attachments: Iterable[Any]) -> list[tuple[dict[str, Any], Any]]:
    """Pair archived file attachments with remote ones by name; duplicates pair in order."""
    remaining = [
        value
        for value in remote_attachments
        if value.attachment_type == "file" and (not value.is_inline or is_document_name(value.name))
    ]
    pairs: list[tuple[dict[str, Any], Any]] = []
    for attachment in archived:
        match = next((value for value in remaining if _name_key(value.name) == _name_key(attachment["name"])), None)
        if match is not None:
            remaining.remove(match)
            pairs.append((attachment, match))
    return pairs


def _present_downloads(out: Path) -> set[tuple[str, int]]:
    """Return manifest downloads whose file still exists with the recorded size."""
    from mailarium.ingestion.attachments.reprocessing import overlay_file_name

    manifest = out / _MANIFEST
    if not manifest.exists():
        return set()
    present: set[tuple[str, int]] = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            uid, index, name, size = str(entry["email_uid"]), int(entry["attachment_index"]), str(entry["name"]), entry["size"]
        except ValueError, KeyError, TypeError:
            continue
        path = out / uid / overlay_file_name(index, name)
        if uid.isalnum() and path.is_file() and path.stat().st_size == size:
            present.add((uid, index))
    return present
