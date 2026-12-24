"""Read-only archive diagnostics and question-answering readiness counters."""

from __future__ import annotations

import sqlite3
from collections import Counter
from typing import Any

from ..locking import ArchiveRepository, archive_repository

_EMAIL_LABELS = ("body_kind", "body_empty_reason", "recipient_identity_source")
_EMAIL_FLAGS = {
    "content": "body_kind = 'content'",
    "attachment": "COALESCE(has_attachments, 0) != 0",
    "forensic_body": "forensic_body_text != ''",
    "raw_source": "raw_source != ''",
    "reply_or_forward": "email_type IN ('reply', 'forward')",
    "reply_context_recovered": "reply_context_from != ''",
    "canonical_thread_linked": "in_reply_to != '' OR references_json NOT IN ('', '[]')",
    "inferred_thread_linked": "inferred_parent_uid != ''",
}
# Most of these columns are stored behind the message bodies, so every scan of the table reads all of
# it.  Grouping by the few distinct labels yields all counters from one scan.
_EMAIL_COUNTERS_SQL = (
    f"SELECT {', '.join(_EMAIL_LABELS)}, COUNT(*) AS total, "  # nosec B608
    + ", ".join(f"COUNT(CASE WHEN {condition} THEN 1 END) AS {name}" for name, condition in _EMAIL_FLAGS.items())
    + f" FROM emails GROUP BY {', '.join(_EMAIL_LABELS)}"
)


def _email_counters(conn: sqlite3.Connection) -> tuple[Counter[str], dict[str, dict[str, int]]]:
    """Return per-condition message counts and per-label counts, most frequent label first."""
    counts: Counter[str] = Counter()
    labels: dict[str, Counter[str]] = {name: Counter() for name in _EMAIL_LABELS}
    for row in conn.execute(_EMAIL_COUNTERS_SQL):
        for name in ("total", *_EMAIL_FLAGS):
            counts[name] += int(row[name])
        for name, counter in labels.items():
            if row[name]:
                counter[str(row[name])] += int(row["total"])
    return counts, {name: dict(sorted(counter.items(), key=lambda item: (-item[1], item[0]))) for name, counter in labels.items()}


def _rate(count: int, total: int) -> float:
    """Return a stable float rate, guarding zero denominators."""
    if total <= 0:
        return 0.0
    return count / total


def _segmented_email_count(conn: sqlite3.Connection) -> int:
    """Return how many messages have stored conversation segments."""
    return int(conn.execute("SELECT COUNT(DISTINCT email_uid) FROM message_segments").fetchone()[0])


def _content_diagnostics(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return body, recipient, reply-context, segment, and inferred-thread counters."""
    counts, labels = _email_counters(conn)
    return {
        "body_kind_counts": labels["body_kind"],
        "body_empty_reason_counts": labels["body_empty_reason"],
        "recipient_identity_source_counts": labels["recipient_identity_source"],
        "reply_context_recovered_count": counts["reply_context_recovered"],
        "message_segment_count": int(conn.execute("SELECT COUNT(*) FROM message_segments").fetchone()[0]),
        "emails_with_segments_count": _segmented_email_count(conn),
        "emails_with_inferred_thread_count": counts["inferred_thread_linked"],
    }


def _qa_readiness_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return corpus-level Q&A readiness metrics from stored archive data."""
    counts, labels = _email_counters(conn)
    total_emails = counts["total"]
    emails_with_segments_count = _segmented_email_count(conn)
    return {
        "total_emails": total_emails,
        "content_email_count": counts["content"],
        "content_email_rate": _rate(counts["content"], total_emails),
        "attachment_email_count": counts["attachment"],
        "attachment_email_rate": _rate(counts["attachment"], total_emails),
        "forensic_body_count": counts["forensic_body"],
        "forensic_body_rate": _rate(counts["forensic_body"], total_emails),
        "raw_source_count": counts["raw_source"],
        "raw_source_rate": _rate(counts["raw_source"], total_emails),
        "emails_with_segments_count": emails_with_segments_count,
        "segment_provenance_rate": _rate(emails_with_segments_count, total_emails),
        "reply_or_forward_count": counts["reply_or_forward"],
        "reply_context_recovered_count": counts["reply_context_recovered"],
        "reply_context_recovery_rate": _rate(counts["reply_context_recovered"], counts["reply_or_forward"]),
        "canonical_thread_linked_count": counts["canonical_thread_linked"],
        "canonical_thread_link_rate": _rate(counts["canonical_thread_linked"], total_emails),
        "inferred_thread_linked_count": counts["inferred_thread_linked"],
        "inferred_thread_link_rate": _rate(counts["inferred_thread_linked"], total_emails),
        "top_body_empty_reasons": [
            {"label": label, "count": count} for label, count in list(labels["body_empty_reason"].items())[:5]
        ],
    }


@archive_repository
class DiagnosticsRepository(ArchiveRepository):
    """Read-only corpus diagnostics; database errors reach the caller instead of appearing as zero counts."""

    def content_diagnostics(self) -> dict[str, Any]:
        """Return body-kind, recipient, reply-context, segment, and inferred-thread counters."""
        return _content_diagnostics(self.conn)

    def qa_readiness_summary(self) -> dict[str, Any]:
        """Return corpus-level question-answering readiness metrics from stored archive data."""
        return _qa_readiness_summary(self.conn)
