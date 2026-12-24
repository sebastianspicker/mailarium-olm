"""Maintenance operations for parsed archive records."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from mailarium.platform.repo_paths import validate_runtime_path
from mailarium.platform.settings import get_settings

from .export_preview import EXPORT_PREVIEW_MAX_CHARS, is_export_preview

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase


def _maintenance_sqlite_path(sqlite_path: str | None) -> str:
    """Resolve maintenance storage through the product runtime-path policy; never create a new archive."""
    selected = sqlite_path or get_settings().sqlite_path
    resolved = validate_runtime_path(str(selected), field_name="sqlite_path")
    if not Path(resolved).is_file():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")
    return str(resolved)


def _json_list(value: object) -> list[Any]:
    """Decode a JSON list while tolerating missing or malformed legacy values."""
    if isinstance(value, list):
        return value
    if value is None:
        return []
    raw = str(value or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _exchange_entities_from_row(row: Any) -> list[tuple[str, str, str]]:
    """Decode Exchange entity payloads stored on an email row."""
    fields = (("exchange_extracted_emails_json", "email"), ("exchange_extracted_contacts_json", "person"))
    entities = [entity for field, kind in fields for entity in _simple_exchange_entities(_json_list(row[field]), kind)]
    entities.extend(_dict_exchange_entities(_json_list(row["exchange_extracted_links_json"]), "url", "url"))
    entities.extend(_dict_exchange_entities(_json_list(row["exchange_extracted_meetings_json"]), "subject", "event"))
    return entities


def _simple_exchange_entities(values: list[Any], kind: str) -> list[tuple[str, str, str]]:
    """Normalize a simple list of Exchange entity values."""
    return [(text, kind, text.lower()) for value in values if (text := str(value or "").strip())]


def _dict_exchange_entities(values: list[Any], field: str, kind: str) -> list[tuple[str, str, str]]:
    """Normalize typed Exchange entity mappings into a flat list."""
    return [
        (text, kind, text.lower())
        for value in values
        if isinstance(value, dict) and (text := str(value.get(field) or "").strip())
    ]


def _delete_chunk_ids(*, embedder: Any, email_db: ArchiveDatabase, chunk_ids: list[str], commit_sparse: bool = True) -> int:
    """Delete chunk ids while preserving the invariants of attachment reprocessing."""
    filtered_ids = [chunk_id for chunk_id in chunk_ids if chunk_id]
    if not filtered_ids:
        return 0
    collection = getattr(embedder, "collection", None)
    delete = getattr(collection, "delete", None) if collection is not None else None
    if callable(delete):
        delete(ids=filtered_ids)
    email_db.sparse.delete_sparse_by_chunk_ids(filtered_ids, commit=commit_sparse)
    existing_ids = getattr(embedder, "get_existing_ids", None)
    if callable(existing_ids):
        cached_ids = existing_ids(refresh=False)
        if isinstance(cached_ids, set):
            cached_ids.difference_update(filtered_ids)
    touch_revision = getattr(embedder, "_touch_collection_revision", None)
    if callable(touch_revision):
        touch_revision()
    return len(filtered_ids)


def reingest_bodies(
    olm_path: str,
    sqlite_path: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Backfill body_text/body_html for emails missing them in SQLite.

    With ``force`` every email is re-parsed, but a stored body stays when the
    export holds only its preview or no body text.
    """
    from mailarium.archive import open_archive_database

    email_db = open_archive_database(_maintenance_sqlite_path(sqlite_path))
    try:
        if force:
            all_uids = email_db.queries.all_uids()
            if not all_uids:
                return {"updated": 0, "total": 0, "message": "No emails in database."}
            updated, kept = _reingest_matching_bodies(email_db, olm_path, all_uids, update_headers=True)
            email_db.commit()
            return {
                "updated": updated,
                "bodies_kept": kept,
                "total": len(all_uids),
                "message": (
                    f"Force-updated {updated} of {len(all_uids)} emails (bodies + headers). "
                    f"{kept} stored bodies kept because the export holds only a preview or no text. "
                    "Run mailarium-ingest --reembed to bring the search vectors up to date."
                ),
            }

        missing_uids = email_db.queries.uids_missing_body()
        if not missing_uids:
            return {"updated": 0, "total_missing": 0, "message": "All emails already have body text."}

        updated, _kept = _reingest_matching_bodies(email_db, olm_path, missing_uids, update_headers=False)
        email_db.commit()
        return {
            "updated": updated,
            "total_missing": len(missing_uids),
            "message": f"Updated {updated} of {len(missing_uids)} emails with body text.",
        }
    finally:
        email_db.close()


def _reingest_matching_bodies(
    email_db: ArchiveDatabase,
    olm_path: str,
    target_uids: set[str],
    *,
    update_headers: bool,
) -> tuple[int, int]:
    """Update requested messages from the OLM stream; return how many were updated and how many bodies stayed."""
    from mailarium.ingestion.olm.parser import parse_olm

    updated = kept = 0
    for email in parse_olm(olm_path):
        if email.uid not in target_uids:
            continue
        kept += not _update_reingested_email(email_db, email, update_headers=update_headers)
        updated += 1
        if updated % 200 == 0:
            email_db.commit()
    return updated, kept


def _keeps_stored_body(email: Any, stored: Any, *, has_mailbox_copy: bool) -> bool:
    """Return whether the stored body is more complete than what the export holds for this message."""
    stored_body = str(stored["body_text"] or "") if stored is not None else ""
    if not stored_body.strip() or stored_body == email.clean_body:
        return False
    # A recovery summary only describes a body without text.
    if not email.clean_body.strip() or email.recovery_strategy.endswith("_summary"):
        return True
    if is_export_preview(email.clean_body, stored_body):
        return True
    # A preview may also show quoted text that cleaning removed from a filled body.
    preview_only = email.recovery_strategy == "preview" or (
        bool(email.preview_text) and email.body_text == email.preview_text and not (email.raw_body_text or email.raw_body_html)
    )
    filled = any(stored[column] for column in ("raw_body_text", "raw_body_html", "body_html"))
    return preview_only and (filled or len(stored_body) > EXPORT_PREVIEW_MAX_CHARS or has_mailbox_copy)


def _update_reingested_email(email_db: ArchiveDatabase, email: Any, *, update_headers: bool) -> bool:
    """Write the re-parsed body and optional headers; return False if the stored body was kept."""
    previous_texts = email_db.messages.quotable_texts(email.uid)
    keep_body = _keeps_stored_body(
        email,
        email_db.queries.email_identity_fingerprint(email.uid),
        has_mailbox_copy=email_db.queries.has_mailbox_copy(email.uid),
    )
    if not keep_body:
        email_db.messages.update_body_text(
            email.uid,
            email.clean_body,
            email.body_html,
            normalized_body_source=email.clean_body_source,
            body_normalization_version=email.body_normalization_version,
            body_kind=email.body_kind,
            body_empty_reason=email.body_empty_reason,
            recovery_strategy=email.recovery_strategy,
            recovery_confidence=email.recovery_confidence,
            commit=False,
        )
        email_db.ingest_ledger.record_body_fingerprint(email.uid, email.clean_body, commit=False)
    if update_headers:
        email_db.messages.update_headers(
            email.uid,
            subject=email.subject,
            sender_name=email.sender_name,
            sender_email=email.sender_email,
            base_subject=email.base_subject,
            email_type=email.email_type,
            commit=False,
        )
    if email_db.messages.quotable_texts(email.uid) != previous_texts:
        email_db.evidence.recheck_message(email.uid, trigger="reingest_bodies")
    return not keep_body


def reingest_metadata(
    olm_path: str,
    sqlite_path: str | None = None,
    *,
    extract_exchange_entities: bool = False,
) -> dict[str, Any]:
    """Backfill schema-v7 metadata for existing emails in SQLite.

    With ``extract_exchange_entities``, entities derived from Exchange fields
    are inserted idempotently alongside the metadata backfill.
    """
    from mailarium.archive import open_archive_database
    from mailarium.ingestion.olm.parser import parse_olm

    resolved_sqlite = _maintenance_sqlite_path(sqlite_path)
    email_db = open_archive_database(resolved_sqlite)
    try:
        all_uids = email_db.queries.all_uids()
        if not all_uids:
            return {"updated": 0, "total": 0, "message": "No emails in database."}

        updated = 0
        exchange_entities_inserted = 0
        batch_size = 200
        rows_since_commit = 0
        from .ingest_embed_pipeline import (
            EXCHANGE_ENTITY_EXTRACTION_VERSION,
            EXCHANGE_ENTITY_EXTRACTOR_KEY,
            _exchange_entities_from_email,
        )

        for email in parse_olm(olm_path):
            if email.uid not in all_uids:
                continue

            if email_db.messages.update_v7_metadata(email, commit=False):
                updated += 1

            exchange_entities = _exchange_entities_from_email(email) if extract_exchange_entities else []
            if exchange_entities:
                email_db.entities.insert_entities_batch_idempotent(
                    email.uid,
                    exchange_entities,
                    extractor_key=EXCHANGE_ENTITY_EXTRACTOR_KEY,
                    extraction_version=EXCHANGE_ENTITY_EXTRACTION_VERSION,
                    commit=False,
                )
                exchange_entities_inserted += len(exchange_entities)

            rows_since_commit += 1
            if rows_since_commit >= batch_size:
                email_db.commit()
                rows_since_commit = 0

        threads_linked = email_db.messages.link_header_threads(commit=False)
        email_db.commit()
        return {
            "updated": updated,
            "total": len(all_uids),
            "exchange_entities_inserted": exchange_entities_inserted,
            "threads_linked": threads_linked,
            "message": (
                f"Updated {updated} of {len(all_uids)} emails with v7 metadata. "
                f"{exchange_entities_inserted} Exchange entities inserted. "
                f"{threads_linked} messages linked into reply threads."
            ),
        }
    finally:
        email_db.close()


def reingest_analytics(sqlite_path: str | None = None) -> dict[str, Any]:
    """Backfill missing analytics using bounded candidate and surface batches."""
    from mailarium.archive import open_archive_database
    from mailarium.ingestion.enrichment.language_analytics import (
        build_analytics_update_row,
        build_surface_language_rows_from_row,
        select_analytics_text_from_row,
    )

    email_db = open_archive_database(_maintenance_sqlite_path(sqlite_path))
    updated = surface_updated = total_missing = low_confidence = skipped_empty_text_rows = short_text_reason_count = 0
    try:
        for rows in email_db.analytics.iter_analytics_batches():
            total_missing += len(rows)
            batch: list[tuple[object, ...]] = []
            surface_batch: list[tuple[object, ...]] = []
            for row in rows:
                body, source = select_analytics_text_from_row(row)
                surface_batch.extend(build_surface_language_rows_from_row(row))
                if not body:
                    skipped_empty_text_rows += 1
                    continue
                analytics_row = build_analytics_update_row(uid=str(row["uid"]), text=body, source=source)
                low_confidence += str(analytics_row[1] or "") == "low"
                short_text_reason_count += str(analytics_row[2] or "").startswith("short_text_")
                batch.append(analytics_row)
            updated += email_db.analytics.update_analytics_batch(batch)
            if surface_batch:
                try:
                    surface_updated += email_db.analytics.upsert_language_surface_analytics(surface_batch)
                except sqlite3.OperationalError:
                    pass  # Legacy stores without the optional surface table remain backfillable.
        if not total_missing:
            return {"updated": 0, "total_missing": 0, "message": "All emails already have analytics data."}
        return {
            "updated": updated,
            "surface_rows_upserted": surface_updated,
            "total_missing": total_missing,
            "low_confidence_language_guesses": low_confidence,
            "skipped_empty_text_rows": skipped_empty_text_rows,
            "short_text_signal_limited_rows": short_text_reason_count,
            "message": f"Computed language and sentiment for {updated} emails; {surface_updated} surface rows upserted.",
        }
    finally:
        email_db.close()


def reextract_entities(
    *,
    sqlite_path: str | None = None,
    entity_extractor_fn=None,
    extractor_key: str = "",
    extraction_version: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Backfill or rebuild entity mentions from stored email bodies."""
    from mailarium.archive import open_archive_database
    from mailarium.ingestion.enrichment.language_analytics import select_entity_text_from_row

    if entity_extractor_fn is None:
        return {"updated": 0, "total_candidates": 0, "failed": True, "message": "Entity extraction is unavailable."}

    resolved_sqlite = _maintenance_sqlite_path(sqlite_path)
    email_db = open_archive_database(resolved_sqlite)
    progress = _EntityReextractProgress()
    try:
        after_uid = ""
        while page := email_db.entities.entity_reextraction_candidates(force=force, after_uid=after_uid):
            after_uid = str(page[-1]["uid"])
            for row in page:
                if not (select_entity_text_from_row(row)[0] or _exchange_entities_from_row(row)):
                    continue
                progress.inserted += _reextract_entity_row(email_db, row, entity_extractor_fn, extractor_key, extraction_version)
                progress.updated += 1
                progress.rows_since_commit += 1
                if progress.rows_since_commit >= 200:
                    email_db.commit()
                    progress.rows_since_commit = 0
        email_db.commit()
    finally:
        email_db.close()
    if not progress.updated:
        return {
            "updated": 0,
            "total_candidates": 0,
            "message": "All emails already have entity provenance metadata.",
        }
    return {
        "updated": progress.updated,
        "total_candidates": progress.updated,
        "inserted_mentions": progress.inserted,
        "extractor_key": extractor_key,
        "extraction_version": extraction_version,
        "message": (
            f"Re-extracted entities for {progress.updated} emails using {extractor_key or 'unknown'} "
            f"(version {extraction_version or 'unknown'})."
        ),
    }


@dataclass
class _EntityReextractProgress:
    """Track progress while entity extraction is rerun for stored messages."""

    updated: int = 0
    inserted: int = 0
    rows_since_commit: int = 0


def _coerce_entity(entity: tuple[str, str, str] | Any) -> tuple[str, str, str]:
    """Normalize tuple or entity-object results into canonical string triples."""
    if isinstance(entity, tuple) and len(entity) == 3:
        return tuple(str(value) for value in entity)  # type: ignore[return-value]
    values = (getattr(entity, "text", None), getattr(entity, "entity_type", None), getattr(entity, "normalized_form", None))
    if any(value is None for value in values):
        raise TypeError(f"Unsupported entity row: {entity!r}")
    return tuple(str(value) for value in values)  # type: ignore[return-value]


def _reextract_entity_row(
    email_db: ArchiveDatabase, row: Any, extractor: Any, extractor_key: str, extraction_version: str
) -> int:
    """Re-run entity extraction for one stored email and return canonical rows."""
    from .ingest_embed_pipeline import EXCHANGE_ENTITY_EXTRACTION_VERSION, EXCHANGE_ENTITY_EXTRACTOR_KEY

    uid = str(row["uid"])
    from mailarium.ingestion.enrichment.entity_occurrence_extractor import extract_entity_occurrence_rows_from_email
    from mailarium.ingestion.enrichment.language_analytics import select_entity_text_from_row

    body_text, _source = select_entity_text_from_row(row)
    body_entities = [_coerce_entity(entity) for entity in extractor(body_text, str(row["sender_email"] or ""))]
    sources = (
        (_exchange_entities_from_row(row), EXCHANGE_ENTITY_EXTRACTOR_KEY, EXCHANGE_ENTITY_EXTRACTION_VERSION),
        (body_entities, extractor_key, extraction_version),
    )
    canonical = _canonical_entity_rows(sources)
    email_db.entities.delete_entity_mentions_for_email(uid, commit=False)
    if not body_entities:
        email_db.entities.mark_without_entities(uid, extractor_key)
    for (key, version), entries in _entities_by_provenance(canonical).items():
        email_db.entities.insert_entities_batch_idempotent(
            uid, entries, extractor_key=key, extraction_version=version, commit=False
        )
    email_db.entities.insert_entity_occurrences(
        uid,
        extract_entity_occurrence_rows_from_email(_stored_occurrence_email(email_db, row), body_entities),
        extractor_key=extractor_key,
        extraction_version=extraction_version,
        commit=False,
    )
    return len(canonical)


def _stored_occurrence_email(email_db: ArchiveDatabase, row: Any) -> SimpleNamespace:
    """Rebuild the text surfaces of one stored email that entity occurrences point into."""
    uid = str(row["uid"])
    return SimpleNamespace(
        segments=[SimpleNamespace(**segment) for segment in email_db.entities.stored_segments_for_email(uid)],
        attachments=email_db.attachments.attachments_for_email(uid),
        forensic_body_text=row["forensic_body_text"],
        clean_body=row["body_text"],
        raw_body_text=row["raw_body_text"],
    )


def _canonical_entity_rows(
    sources: tuple[tuple[Any, str, str], ...],
) -> dict[tuple[str, str], tuple[str, str, str, str, str, int]]:
    """Deduplicate entity rows by normalized value and type, keeping provenance and the occurrence count."""
    canonical: dict[tuple[str, str], tuple[str, str, str, str, str, int]] = {}
    for entities, key, version in sources:
        for entity in entities:
            text, kind, normalized = _coerce_entity(entity)
            previous = canonical.get((normalized, kind))
            count = previous[5] + 1 if previous else 1
            canonical[(normalized, kind)] = (text, kind, normalized, key, version, count)
    return canonical


def _entities_by_provenance(
    canonical: dict[tuple[str, str], tuple[str, str, str, str, str, int]],
) -> dict[tuple[str, str], list[tuple[str, str, str]]]:
    """Group entity rows by their extraction provenance, one row per occurrence so writers can count them."""
    grouped: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for text, kind, normalized, key, version, count in canonical.values():
        grouped.setdefault((key, version), []).extend([(text, kind, normalized)] * count)
    return grouped
