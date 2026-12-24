"""Recognize bodies that are only Outlook's short export preview of a longer message."""

from __future__ import annotations

EXPORT_PREVIEW_MAX_CHARS = 300
PREVIEW_PROBE_CHARS = 120


def is_export_preview(stored_body: str, remote_body: str | None) -> bool:
    """Accept a stored body that is only Outlook's ~256-char export preview of the remote message.

    OLM exports keep just this preview for items Outlook never downloaded; the full EWS body must
    begin with it (whitespace-normalized) so the remote copy fills the record instead of duplicating it.
    """
    preview = " ".join(stored_body.split()).rstrip(" .…")
    full = " ".join((remote_body or "").split())
    if not preview or len(preview) > EXPORT_PREVIEW_MAX_CHARS or len(full) <= len(preview):
        return False
    probe = preview[:PREVIEW_PROBE_CHARS]
    return len(probe) >= 20 and full.startswith(probe)
