"""Schema migration helpers for the email SQLite database."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable

from ..sql import validate_sql_identifier as _validate_sql_identifier
from .mailbox import MAILBOX_SCHEMA_SQL, ensure_mailbox_schema_compatibility

logger = logging.getLogger(__name__)

_KNOWN_TABLES = {
    "emails",
    "ingestion_runs",
    "email_ingest_state",
    "evidence_items",
    "attachments",
    "entity_mentions",
    "message_segments",
    "sparse_vectors",
}
_COLUMN_TYPE_RE = re.compile(
    r"^(TEXT|INTEGER|REAL|BLOB)"
    r"(\s+DEFAULT\s+((\d+(\.\d+)?)|-?\d+|'[^']*'|\"\"))?"
    r"(\s+NOT\s+NULL)?"
    r"(\s+CHECK\s*\([^)]+\))?"
    r"$"
)


def _alter_table_add_column_sql(table: str, column: str, column_type: str) -> str:
    """Build ALTER TABLE SQL only after validating all dynamic pieces."""
    safe_table = _validate_sql_identifier(table, allowlist=_KNOWN_TABLES)
    safe_col = _validate_sql_identifier(column)
    if not isinstance(column_type, str) or not _COLUMN_TYPE_RE.match(column_type):
        raise ValueError(f"Invalid column type for {column!r}: {column_type!r}")
    return f"ALTER TABLE {safe_table} ADD COLUMN {safe_col} {column_type}"


def _add_columns_safe(
    cur: sqlite3.Cursor,
    table: str,
    new_cols: dict[str, str],
    *,
    existing: set[str] | None = None,
) -> None:
    """Add columns from *new_cols* to *table* with validated identifiers.

    *new_cols* keys are column names, values are SQL type definitions.
    Both are validated before being used in SQL.
    """
    existing_set = existing if existing is not None else set()
    for col, col_type in new_cols.items():
        safe_col = _validate_sql_identifier(col)
        if safe_col not in existing_set:
            cur.execute(_alter_table_add_column_sql(table, safe_col, col_type))


def execute_statements(cur: sqlite3.Cursor, script: str) -> None:
    """Run a DDL script within the open transaction, which ``executescript`` would commit first.

    The schema scripts contain no semicolon inside a literal, comment, or trigger.
    """
    for statement in script.split(";"):
        if statement.strip():
            cur.execute(statement)


def apply_pending_migrations_impl(
    cur: sqlite3.Cursor,
    *,
    current: int,
    schema_version: int,
    table_columns: Callable[[sqlite3.Cursor, str], set[str]],
    sparse_schema_sql: str,
    vector_schema_sql: str,
) -> None:
    """Apply the migrations newer than ``current`` and record the version; the caller commits."""
    for version, migration in _migration_steps(cur, table_columns, sparse_schema_sql, vector_schema_sql):
        if current < version:
            migration()
    if current < schema_version:
        cur.execute(
            "INSERT OR REPLACE INTO schema_version(version) VALUES(?)",
            (schema_version,),
        )


def log_schema_change(previous: int, schema_version: int) -> None:
    """Report a committed schema upgrade or initialization once."""
    if previous == schema_version:
        return
    if previous:
        logger.info("Upgraded archive schema from v%d to v%d", previous, schema_version)
    else:
        logger.info("Initialized archive schema v%d", schema_version)


def _migration_steps(
    cur: sqlite3.Cursor,
    table_columns: Callable[[sqlite3.Cursor, str], set[str]],
    sparse_schema_sql: str,
    vector_schema_sql: str,
) -> tuple[tuple[int, Callable[[], None]], ...]:
    """Return ordered schema migrations from the current version to the target version."""

    def with_columns(migration: Callable[..., None]) -> Callable[[], None]:
        return lambda: migration(cur, table_columns=table_columns)

    return (
        (3, with_columns(_migrate_to_v3)),
        (4, with_columns(_migrate_to_v4)),
        (5, lambda: _migrate_to_v5(cur, sparse_schema_sql=sparse_schema_sql)),
        (6, lambda: _migrate_to_v6(cur)),
        (7, with_columns(_migrate_to_v7)),
        (8, with_columns(_migrate_to_v8)),
        (9, with_columns(_migrate_to_v9)),
        (10, with_columns(_migrate_to_v10)),
        (11, with_columns(_migrate_to_v11)),
        (12, with_columns(_migrate_to_v12)),
        (13, with_columns(_migrate_to_v13)),
        (14, with_columns(_migrate_to_v14)),
        (15, lambda: _migrate_to_v15(cur)),
        (16, with_columns(_migrate_to_v16)),
        (17, with_columns(_migrate_to_v17)),
        (18, with_columns(_migrate_to_v18)),
        (21, lambda: _migrate_to_v21(cur)),
        (22, with_columns(_migrate_to_v22)),
        (23, with_columns(_migrate_to_v23)),
        (24, with_columns(_migrate_to_v24)),
        (25, lambda: _migrate_to_v25(cur)),
        (26, with_columns(_migrate_to_v26)),
        (27, with_columns(_migrate_to_v27)),
        (28, with_columns(_migrate_to_v28)),
        (29, lambda: _migrate_to_v29(cur)),
        (30, lambda: _migrate_to_v30(cur)),
        (31, lambda: _migrate_to_v31(cur)),
        (32, lambda: _migrate_to_v32(cur)),
        (33, lambda: _migrate_to_v33(cur)),
        (34, lambda: _migrate_to_v34(cur)),
        (35, lambda: _migrate_to_v35(cur, table_columns=table_columns, vector_schema_sql=vector_schema_sql)),
        (36, lambda: _migrate_to_v36(cur)),
        (37, with_columns(_migrate_to_v37)),
    )


def _migrate_to_v3(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add body_text and body_html columns (schema v3)."""
    existing = table_columns(cur, "emails")
    if "body_text" not in existing:
        cur.execute("ALTER TABLE emails ADD COLUMN body_text TEXT")
        logger.debug("Schema migration v3: added body_text column")
    if "body_html" not in existing:
        cur.execute("ALTER TABLE emails ADD COLUMN body_html TEXT")
        logger.debug("Schema migration v3: added body_html column")


def _migrate_to_v4(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add chain-of-custody columns and tables (schema v4)."""
    _add_columns_safe(
        cur,
        "ingestion_runs",
        {"olm_sha256": "TEXT", "file_size_bytes": "INTEGER", "custodian": "TEXT DEFAULT 'system'"},
        existing=table_columns(cur, "ingestion_runs"),
    )
    _add_columns_safe(cur, "emails", {"content_sha256": "TEXT"}, existing=table_columns(cur, "emails"))
    _add_columns_safe(
        cur,
        "evidence_items",
        {"content_hash": "TEXT", "ingestion_run_id": "INTEGER"},
        existing=table_columns(cur, "evidence_items"),
    )
    logger.debug("Schema migration v4: added chain-of-custody columns")


def _migrate_to_v5(cur: sqlite3.Cursor, *, sparse_schema_sql: str) -> None:
    """Add sparse_vectors table (schema v5)."""
    execute_statements(cur, sparse_schema_sql)
    logger.debug("Schema migration v5: created sparse_vectors table")


def _migrate_to_v6(cur: sqlite3.Cursor) -> None:
    """Add composite indexes for common query patterns (schema v6)."""
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_sender_date ON emails(sender_email, date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_folder_date ON emails(folder, date)")
    logger.debug("Schema migration v6: added composite indexes (sender_date, folder_date)")


def _migrate_to_v7(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add categories, calendar, thread_topic, references_json columns + tables (schema v7)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "categories": "TEXT",
        "thread_topic": "TEXT",
        "inference_classification": "TEXT",
        "is_calendar_message": "INTEGER DEFAULT 0",
        "references_json": "TEXT",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_calendar ON emails(is_calendar_message, date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_inference ON emails(inference_classification)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_thread_topic ON emails(thread_topic)")
    logger.debug("Schema migration v7: added categories, calendar, thread_topic, references_json columns + tables")


def _migrate_to_v8(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add language detection and sentiment analysis columns (schema v8)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "detected_language": "TEXT",
        "sentiment_label": "TEXT",
        "sentiment_score": "REAL",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_language ON emails(detected_language)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_sentiment ON emails(sentiment_label)")
    logger.debug("Schema migration v8: added detected_language, sentiment_label, sentiment_score columns")


def _migrate_to_v9(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add ingestion_run_id to emails for provenance tracking (schema v9)."""
    existing = table_columns(cur, "emails")
    if "ingestion_run_id" not in existing:
        cur.execute("ALTER TABLE emails ADD COLUMN ingestion_run_id INTEGER")
        logger.debug("Schema migration v9: added emails.ingestion_run_id")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_ingestion_run ON emails(ingestion_run_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_evidence_category_relevance ON evidence_items(category, relevance)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_type_date ON emails(email_type, date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_recipients_uid_type ON recipients(email_uid, type)")


def _migrate_to_v10(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add normalized body provenance columns (schema v10)."""
    existing = table_columns(cur, "emails")
    if "normalized_body_source" not in existing:
        cur.execute("ALTER TABLE emails ADD COLUMN normalized_body_source TEXT DEFAULT 'body_text'")
    if "body_normalization_version" not in existing:
        cur.execute("ALTER TABLE emails ADD COLUMN body_normalization_version INTEGER DEFAULT 10")
    logger.debug("Schema migration v10: added normalized body provenance columns")


def _migrate_to_v11(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add raw and forensic body preservation columns (schema v11)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "raw_body_text": "TEXT",
        "raw_body_html": "TEXT",
        "raw_source": "TEXT",
        "raw_source_headers_json": "TEXT DEFAULT '{}'",
        "forensic_body_text": "TEXT",
        "forensic_body_source": "TEXT DEFAULT ''",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    logger.debug("Schema migration v11: added raw and forensic body preservation columns")


def _migrate_to_v12(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add empty-body classification and recovery provenance columns (schema v12)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "body_kind": "TEXT DEFAULT 'content'",
        "body_empty_reason": "TEXT DEFAULT ''",
        "recovery_strategy": "TEXT DEFAULT ''",
        "recovery_confidence": "REAL DEFAULT 0",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    logger.debug("Schema migration v12: added empty-body classification and recovery provenance columns")


def _migrate_to_v13(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add durable recipient identity persistence columns (schema v13)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "to_identities_json": "TEXT DEFAULT '[]'",
        "cc_identities_json": "TEXT DEFAULT '[]'",
        "bcc_identities_json": "TEXT DEFAULT '[]'",
        "recipient_identity_source": "TEXT DEFAULT ''",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    logger.debug("Schema migration v13: added durable recipient identity persistence columns")


def _migrate_to_v14(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add inferred quoted reply-context persistence columns (schema v14)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "reply_context_from": "TEXT DEFAULT ''",
        "reply_context_to_json": "TEXT DEFAULT '[]'",
        "reply_context_subject": "TEXT DEFAULT ''",
        "reply_context_date": "TEXT DEFAULT ''",
        "reply_context_source": "TEXT DEFAULT ''",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    logger.debug("Schema migration v14: added inferred quoted reply-context persistence columns")


def _migrate_to_v15(cur: sqlite3.Cursor) -> None:
    """Add persisted conversation segments (schema v15)."""
    cur.execute(
        """CREATE TABLE IF NOT EXISTS message_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            segment_type TEXT NOT NULL,
            depth INTEGER DEFAULT 0,
            text TEXT NOT NULL,
            source_surface TEXT NOT NULL,
            provenance_json TEXT DEFAULT '{}'
        )"""
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_message_segments_email_uid ON message_segments(email_uid, ordinal)")
    logger.debug("Schema migration v15: added conversation segment persistence table")


def _migrate_to_v16(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add inferred thread persistence columns and edges (schema v16)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "inferred_parent_uid": "TEXT DEFAULT ''",
        "inferred_thread_id": "TEXT DEFAULT ''",
        "inferred_match_reason": "TEXT DEFAULT ''",
        "inferred_match_confidence": "REAL DEFAULT 0",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    cur.execute(
        """CREATE TABLE IF NOT EXISTS conversation_edges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            child_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
            parent_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
            edge_type TEXT NOT NULL,
            reason TEXT DEFAULT '',
            confidence REAL DEFAULT 0
        )"""
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_inferred_parent_uid ON emails(inferred_parent_uid)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_inferred_thread_id ON emails(inferred_thread_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_conversation_edges_child ON conversation_edges(child_uid)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_conversation_edges_parent ON conversation_edges(parent_uid)")
    logger.debug("Schema migration v16: added inferred thread persistence columns and edges table")


def _migrate_to_v17(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add attachment evidence metadata columns (schema v17)."""
    existing = table_columns(cur, "attachments")
    new_cols = {
        "extraction_state": "TEXT DEFAULT ''",
        "evidence_strength": "TEXT DEFAULT ''",
        "ocr_used": "INTEGER DEFAULT 0",
        "failure_reason": "TEXT DEFAULT ''",
    }
    _add_columns_safe(cur, "attachments", new_cols, existing=existing)
    logger.debug("Schema migration v17: added attachment evidence metadata columns")


def _migrate_to_v18(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add attachment text preview persistence column (schema v18)."""
    existing = table_columns(cur, "attachments")
    if "text_preview" not in existing:
        cur.execute("ALTER TABLE attachments ADD COLUMN text_preview TEXT DEFAULT ''")
    logger.debug("Schema migration v18: added attachments.text_preview")


def _migrate_to_v21(cur: sqlite3.Cursor) -> None:
    """Add ingest completion ledger and inferred-edge uniqueness (schema v21)."""
    cur.execute(
        """CREATE TABLE IF NOT EXISTS email_ingest_state (
            email_uid TEXT PRIMARY KEY REFERENCES emails(uid) ON DELETE CASCADE,
            body_chunk_count INTEGER DEFAULT 0,
            attachment_chunk_count INTEGER DEFAULT 0,
            image_chunk_count INTEGER DEFAULT 0,
            vector_chunk_count INTEGER DEFAULT 0,
            vector_status TEXT DEFAULT 'pending',
            attachment_status TEXT DEFAULT 'not_requested',
            image_status TEXT DEFAULT 'not_requested',
            last_error TEXT DEFAULT '',
            updated_at TEXT DEFAULT (datetime('now'))
        )"""
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_email_ingest_state_vector_status ON email_ingest_state(vector_status)")
    cur.execute(
        """DELETE FROM conversation_edges
           WHERE id NOT IN (
               SELECT MIN(id)
               FROM conversation_edges
               GROUP BY child_uid, parent_uid, edge_type
           )"""
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_conversation_edges_unique ON conversation_edges(child_uid, parent_uid, edge_type)"
    )
    logger.debug("Schema migration v21: added ingest completion ledger and inferred-edge uniqueness")


def _migrate_to_v22(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add durable attachment text and locator persistence columns (schema v22)."""
    existing = table_columns(cur, "attachments")
    new_cols = {
        "extracted_text": "TEXT DEFAULT ''",
        "text_source_path": "TEXT DEFAULT ''",
        "text_locator_json": "TEXT DEFAULT '{}'",
    }
    _add_columns_safe(cur, "attachments", new_cols, existing=existing)
    logger.debug("Schema migration v22: added durable attachment text and locator persistence columns")


def _migrate_to_v23(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add entity extractor provenance columns (schema v23)."""
    existing = table_columns(cur, "entity_mentions")
    new_cols = {
        "extractor_key": "TEXT DEFAULT ''",
        "extraction_version": "TEXT DEFAULT ''",
        "extracted_at": "TEXT DEFAULT ''",
    }
    _add_columns_safe(cur, "entity_mentions", new_cols, existing=existing)
    cur.execute(
        """UPDATE entity_mentions
           SET extracted_at = datetime('now')
         WHERE COALESCE(extracted_at, '') = ''"""
    )
    logger.debug("Schema migration v23: added entity extractor provenance columns")


def _migrate_to_v24(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add language analytics provenance and confidence columns (schema v24)."""
    existing = table_columns(cur, "emails")
    token_count_default = f"INTEGER DEFAULT {0}"
    new_cols = {
        "detected_language_confidence": "TEXT",
        "detected_language_reason": "TEXT",
        "detected_language_token_count": token_count_default,
        "detected_language_source": "TEXT DEFAULT ''",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_emails_language_confidence ON emails(detected_language_confidence)")
    logger.debug("Schema migration v24: added language analytics provenance and confidence columns")


def _migrate_to_v25(cur: sqlite3.Cursor) -> None:
    """Add evidence-candidate persistence for archive-harvest runs (schema v25)."""
    execute_statements(
        cur,
        """\
CREATE TABLE IF NOT EXISTS evidence_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    phase_id TEXT DEFAULT '',
    wave_id TEXT NOT NULL,
    wave_label TEXT DEFAULT '',
    question_ids_json TEXT DEFAULT '[]',
    email_uid TEXT REFERENCES emails(uid),
    candidate_kind TEXT NOT NULL DEFAULT 'body',
    quote_candidate TEXT NOT NULL,
    summary TEXT DEFAULT '',
    category_hint TEXT DEFAULT 'general',
    rank INTEGER DEFAULT 0,
    score REAL DEFAULT 0,
    verification_status TEXT DEFAULT '',
    verified_exact INTEGER DEFAULT 0,
    subject TEXT DEFAULT '',
    sender_name TEXT DEFAULT '',
    sender_email TEXT DEFAULT '',
    date TEXT DEFAULT '',
    conversation_id TEXT DEFAULT '',
    matched_query_lanes_json TEXT DEFAULT '[]',
    matched_query_queries_json TEXT DEFAULT '[]',
    provenance_json TEXT DEFAULT '{}',
    context_json TEXT DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'harvested',
    promoted_evidence_id INTEGER REFERENCES evidence_items(id),
    content_hash TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE(run_id, wave_id, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_evidence_candidates_run ON evidence_candidates(run_id, wave_id);
CREATE INDEX IF NOT EXISTS idx_evidence_candidates_email ON evidence_candidates(email_uid);
CREATE INDEX IF NOT EXISTS idx_evidence_candidates_status ON evidence_candidates(status);
CREATE INDEX IF NOT EXISTS idx_evidence_candidates_exact ON evidence_candidates(verified_exact);
""",
    )
    logger.debug("Schema migration v25: added evidence_candidates harvest table")


def _migrate_to_v26(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add durable meeting and Exchange metadata JSON columns (schema v26)."""
    existing = table_columns(cur, "emails")
    new_cols = {
        "meeting_data_json": "TEXT DEFAULT '{}'",
        "exchange_extracted_links_json": "TEXT DEFAULT '[]'",
        "exchange_extracted_emails_json": "TEXT DEFAULT '[]'",
        "exchange_extracted_contacts_json": "TEXT DEFAULT '[]'",
        "exchange_extracted_meetings_json": "TEXT DEFAULT '[]'",
    }
    _add_columns_safe(cur, "emails", new_cols, existing=existing)
    logger.debug("Schema migration v26: added durable meeting and Exchange metadata JSON columns")


def _migrate_to_v27(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add durable evidence provenance JSON columns (schema v27)."""
    existing = table_columns(cur, "evidence_items")
    new_cols = {
        "candidate_kind": "TEXT DEFAULT ''",
        "provenance_json": "TEXT DEFAULT '{}'",
        "document_locator_json": "TEXT DEFAULT '{}'",
        "context_json": "TEXT DEFAULT '{}'",
    }
    _add_columns_safe(cur, "evidence_items", new_cols, existing=existing)
    logger.debug("Schema migration v27: added durable evidence provenance columns")


def _migrate_to_v28(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add stable attachment identity and normalization columns (schema v28)."""
    existing = table_columns(cur, "attachments")
    new_cols = {
        "attachment_id": "TEXT DEFAULT ''",
        "content_sha256": "TEXT DEFAULT ''",
        "ocr_engine": "TEXT DEFAULT ''",
        "ocr_lang": "TEXT DEFAULT ''",
        "ocr_confidence": "REAL DEFAULT 0",
        "normalized_text": "TEXT DEFAULT ''",
        "text_normalization_version": "INTEGER DEFAULT 0",
        "locator_version": "INTEGER DEFAULT 1",
    }
    _add_columns_safe(cur, "attachments", new_cols, existing=existing)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_attachments_attachment_id ON attachments(attachment_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_attachments_content_sha256 ON attachments(content_sha256)")
    logger.debug("Schema migration v28: added attachment identity and normalization columns")


def _migrate_to_v29(cur: sqlite3.Cursor) -> None:
    """Add per-surface language analytics table (schema v29)."""
    execute_statements(
        cur,
        """\
CREATE TABLE IF NOT EXISTS language_surface_analytics (
    email_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
    surface_scope TEXT NOT NULL,
    source_surface TEXT DEFAULT '',
    segment_ordinal INTEGER,
    text_hash TEXT DEFAULT '',
    text_char_count INTEGER DEFAULT 0,
    detected_language TEXT DEFAULT 'unknown',
    detected_language_confidence TEXT DEFAULT '',
    detected_language_reason TEXT DEFAULT '',
    detected_language_token_count INTEGER DEFAULT 0,
    detector_version TEXT DEFAULT 'stopword_v1',
    analyzed_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (email_uid, surface_scope)
);
CREATE INDEX IF NOT EXISTS idx_language_surface_scope ON language_surface_analytics(surface_scope, detected_language);
CREATE INDEX IF NOT EXISTS idx_language_surface_email ON language_surface_analytics(email_uid);
""",
    )
    logger.debug("Schema migration v29: added per-surface language analytics table")


def _migrate_to_v30(cur: sqlite3.Cursor) -> None:
    """Add source-aware event record persistence table (schema v30)."""
    execute_statements(
        cur,
        """\
CREATE TABLE IF NOT EXISTS event_records (
    event_key TEXT PRIMARY KEY,
    email_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
    event_kind TEXT NOT NULL,
    source_scope TEXT NOT NULL,
    surface_scope TEXT DEFAULT '',
    segment_ordinal INTEGER,
    char_start INTEGER,
    char_end INTEGER,
    trigger_text TEXT DEFAULT '',
    event_date TEXT DEFAULT '',
    surface_hash TEXT DEFAULT '',
    detected_language TEXT DEFAULT 'unknown',
    confidence TEXT DEFAULT 'low',
    extractor_version TEXT DEFAULT 'de_event_rule_v1',
    provenance_json TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_event_records_uid ON event_records(email_uid, event_kind);
CREATE INDEX IF NOT EXISTS idx_event_records_scope ON event_records(source_scope, event_kind);
""",
    )
    logger.debug("Schema migration v30: added event_records table")


def _migrate_to_v31(cur: sqlite3.Cursor) -> None:
    """Add entity occurrence-level provenance table (schema v31)."""
    execute_statements(
        cur,
        """\
CREATE TABLE IF NOT EXISTS entity_occurrences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    email_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
    source_scope TEXT NOT NULL DEFAULT 'email_text',
    surface_scope TEXT DEFAULT '',
    segment_ordinal INTEGER,
    char_start INTEGER,
    char_end INTEGER,
    occurrence_text TEXT DEFAULT '',
    occurrence_hash TEXT NOT NULL,
    extractor_key TEXT DEFAULT '',
    extraction_version TEXT DEFAULT '',
    extracted_at TEXT DEFAULT (datetime('now')),
    UNIQUE(entity_id, email_uid, occurrence_hash)
);
CREATE INDEX IF NOT EXISTS idx_entity_occurrences_uid ON entity_occurrences(email_uid, source_scope);
CREATE INDEX IF NOT EXISTS idx_entity_occurrences_entity_id ON entity_occurrences(entity_id, extracted_at);
""",
    )
    logger.debug("Schema migration v31: added entity_occurrences table")


def _migrate_to_v32(cur: sqlite3.Cursor) -> None:
    """Add resumable ingest checkpoint table (schema v32)."""
    execute_statements(
        cur,
        """\
CREATE TABLE IF NOT EXISTS ingest_checkpoints (
    run_id INTEGER PRIMARY KEY REFERENCES ingestion_runs(id) ON DELETE CASCADE,
    olm_path TEXT NOT NULL,
    last_batch_ordinal INTEGER DEFAULT 0,
    emails_parsed INTEGER DEFAULT 0,
    emails_inserted INTEGER DEFAULT 0,
    last_email_uid TEXT DEFAULT '',
    status TEXT DEFAULT 'running',
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ingest_checkpoints_olm_path ON ingest_checkpoints(olm_path, status, updated_at);
""",
    )
    logger.debug("Schema migration v32: added ingest_checkpoints table")


def _migrate_to_v33(cur: sqlite3.Cursor) -> None:
    """Upgrade mailbox locator payload compatibility markers (schema v33)."""
    cur.execute(
        """
        UPDATE attachments
        SET locator_version = 2
        WHERE COALESCE(locator_version, 0) < 2
          AND COALESCE(text_locator_json, '{}') NOT IN ('', '{}')
        """
    )
    logger.debug("Schema migration v33: normalized mailbox locator versions")


def _migrate_to_v34(cur: sqlite3.Cursor) -> None:
    """Add durable attachment surface child table (schema v34)."""
    execute_statements(
        cur,
        """\
CREATE TABLE IF NOT EXISTS attachment_surfaces (
    surface_id TEXT NOT NULL,
    attachment_id TEXT NOT NULL,
    email_uid TEXT NOT NULL REFERENCES emails(uid) ON DELETE CASCADE,
    attachment_name TEXT DEFAULT '',
    surface_kind TEXT NOT NULL,
    origin_kind TEXT DEFAULT '',
    text TEXT DEFAULT '',
    normalized_text TEXT DEFAULT '',
    alignment_map_json TEXT DEFAULT '{}',
    language TEXT DEFAULT 'unknown',
    language_confidence TEXT DEFAULT '',
    ocr_confidence REAL DEFAULT 0,
    surface_hash TEXT DEFAULT '',
    locator_json TEXT DEFAULT '{}',
    quality_json TEXT DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (attachment_id, surface_id)
);
CREATE INDEX IF NOT EXISTS idx_attachment_surfaces_email_uid ON attachment_surfaces(email_uid);
CREATE INDEX IF NOT EXISTS idx_attachment_surfaces_attachment_id ON attachment_surfaces(attachment_id);
CREATE INDEX IF NOT EXISTS idx_attachment_surfaces_kind ON attachment_surfaces(surface_kind);
""",
    )
    logger.debug("Schema migration v34: added attachment_surfaces table")


def _migrate_to_v35(
    cur: sqlite3.Cursor,
    *,
    table_columns: Callable[[sqlite3.Cursor, str], set[str]],
    vector_schema_sql: str,
) -> None:
    """Add canonical dense-vector persistence and sparse model provenance."""
    execute_statements(cur, vector_schema_sql)
    existing = table_columns(cur, "sparse_vectors")
    _add_columns_safe(
        cur,
        "sparse_vectors",
        {
            "model_id": "TEXT DEFAULT ''",
            "model_revision": "TEXT DEFAULT ''",
            "vocab_hash": "TEXT DEFAULT ''",
            "generation": "INTEGER DEFAULT 1",
        },
        existing=existing,
    )
    logger.debug("Schema migration v35: added SQLite-authoritative vector storage")


def _migrate_to_v36(cur: sqlite3.Cursor) -> None:
    """Add canonical mailbox source, synchronization, and action state."""
    execute_statements(cur, MAILBOX_SCHEMA_SQL)
    ensure_mailbox_schema_compatibility(cur)
    logger.debug("Schema migration v36: added canonical mailbox state")


def _migrate_to_v37(cur: sqlite3.Cursor, *, table_columns: Callable[[sqlite3.Cursor, str], set[str]]) -> None:
    """Add the index for the model check, and the extractor that finished a message even if it found no entities."""
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_vector_chunks_generation ON vector_chunks(embedding_space, model_id, model_revision)"
    )
    _add_columns_safe(
        cur,
        "email_ingest_state",
        {"entity_extractor_key": "TEXT DEFAULT ''"},
        existing=table_columns(cur, "email_ingest_state"),
    )
    logger.debug("Schema migration v37: added the vector generation index and the entity extraction marker")
