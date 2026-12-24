"""Extracted NLP entities, mentions, and occurrence provenance."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from typing import Any

from ..locking import ArchiveRepository, archive_repository
from ..sql import escape_like as _escape_like
from ..sql import sql_in_placeholders as _sql_in_placeholders

_ENTITY_MENTION_INCREMENT_SQL = """INSERT INTO entity_mentions(
       entity_id, email_uid, mention_count, extractor_key, extraction_version, extracted_at
   )
   VALUES(?, ?, 1, ?, ?, datetime('now'))
   ON CONFLICT(entity_id, email_uid) DO UPDATE SET
     mention_count = entity_mentions.mention_count + 1,
     extractor_key = excluded.extractor_key,
     extraction_version = excluded.extraction_version,
     extracted_at = datetime('now')"""
_ENTITY_MENTION_IDEMPOTENT_SQL = """INSERT INTO entity_mentions(
       entity_id, email_uid, mention_count, extractor_key, extraction_version, extracted_at
   )
   VALUES(?, ?, ?, ?, ?, datetime('now'))
   ON CONFLICT(entity_id, email_uid) DO UPDATE SET
     mention_count = MAX(entity_mentions.mention_count, excluded.mention_count),
     extractor_key = excluded.extractor_key,
     extraction_version = excluded.extraction_version,
     extracted_at = datetime('now')"""


def _safe_optional_int(value: Any) -> int | None:
    """Parse an optional integer without propagating malformed stored values."""
    if value is None:
        return None
    try:
        return int(str(value))
    except TypeError, ValueError:
        return None


@dataclass(frozen=True)
class _EntityOccurrence:
    """Represent one extracted entity occurrence before database persistence."""

    text: str
    entity_type: str
    normalized_form: str
    source_scope: str
    surface_scope: str
    segment_ordinal: int | None
    char_start: int | None
    char_end: int | None
    occurrence_text: str


def _entity_occurrence(row: tuple[object, ...]) -> _EntityOccurrence:
    """Normalize an extracted occurrence before entity persistence."""
    if len(row) != 9:
        raise ValueError(f"Unsupported occurrence row shape: {len(row)}")
    entity_text, entity_type, normalized_form, source_scope, surface_scope, ordinal, start, end, occurrence_text = row
    return _EntityOccurrence(
        text=str(entity_text or ""),
        entity_type=str(entity_type or ""),
        normalized_form=str(normalized_form or ""),
        source_scope=str(source_scope or "email_text"),
        surface_scope=str(surface_scope or ""),
        segment_ordinal=_safe_optional_int(ordinal),
        char_start=_safe_optional_int(start),
        char_end=_safe_optional_int(end),
        occurrence_text=str(occurrence_text or ""),
    )


def _upsert_occurrence_entity(cur: sqlite3.Cursor, occurrence: _EntityOccurrence) -> int | None:
    """Upsert occurrence entity while preserving the invariants of entity database persistence."""
    row = cur.execute(
        """INSERT INTO entities(entity_text, entity_type, normalized_form)
           VALUES(?, ?, ?)
           ON CONFLICT(normalized_form, entity_type) DO UPDATE SET
             entity_text = excluded.entity_text
           RETURNING id""",
        (occurrence.text, occurrence.entity_type, occurrence.normalized_form),
    ).fetchone()
    return int(row[0]) if row is not None else None


def _occurrence_hash(entity_id: int, email_uid: str, occurrence: _EntityOccurrence) -> str:
    """Hash occurrence identity fields to make repeated persistence idempotent."""
    values = (
        entity_id,
        email_uid,
        occurrence.source_scope,
        occurrence.surface_scope,
        occurrence.segment_ordinal,
        occurrence.char_start,
        occurrence.char_end,
        occurrence.occurrence_text.casefold(),
    )
    return hashlib.sha256(
        "|".join("" if value is None else str(value) for value in values).encode("utf-8", errors="ignore")
    ).hexdigest()


def _persist_entity_occurrence(
    cur: sqlite3.Cursor,
    email_uid: str,
    entity_id: int,
    occurrence: _EntityOccurrence,
    extractor_key: str,
    extraction_version: str,
) -> None:
    """Persist entity occurrence while preserving the invariants of entity database persistence."""
    cur.execute(
        """
        INSERT INTO entity_occurrences(
            entity_id, email_uid, source_scope, surface_scope, segment_ordinal,
            char_start, char_end, occurrence_text, occurrence_hash,
            extractor_key, extraction_version, extracted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(entity_id, email_uid, occurrence_hash) DO UPDATE SET
            source_scope=excluded.source_scope,
            surface_scope=excluded.surface_scope,
            segment_ordinal=excluded.segment_ordinal,
            char_start=excluded.char_start,
            char_end=excluded.char_end,
            occurrence_text=excluded.occurrence_text,
            extractor_key=excluded.extractor_key,
            extraction_version=excluded.extraction_version,
            extracted_at=datetime('now')
        """,
        (
            entity_id,
            email_uid,
            occurrence.source_scope,
            occurrence.surface_scope,
            occurrence.segment_ordinal,
            occurrence.char_start,
            occurrence.char_end,
            occurrence.occurrence_text,
            _occurrence_hash(entity_id, email_uid, occurrence),
            str(extractor_key or ""),
            str(extraction_version or ""),
        ),
    )


def _entity_search_result(row: sqlite3.Row) -> dict[str, Any]:
    """Shape one email's search row; ``entity_text``/``entity_type`` name the first of its matched entities."""
    result = dict(row)
    matched = [{"entity_text": text, "entity_type": kind} for kind, text in sorted(json.loads(result.pop("matched")))]
    return {**result, **matched[0], "matched_entities": matched}


@archive_repository
class EntityRepository(ArchiveRepository):
    """NLP entity insert, search, timeline, and co-occurrence queries."""

    @staticmethod
    def _coerce_entity_row(entity: tuple[str, str, str] | Any) -> tuple[str, str, str]:
        """Accept tuple-based or object-based extracted entities."""
        if isinstance(entity, tuple) and len(entity) == 3:
            text, entity_type, normalized_form = entity
            return str(text), str(entity_type), str(normalized_form)
        text = getattr(entity, "text", None)
        entity_type = getattr(entity, "entity_type", None)
        normalized_form = getattr(entity, "normalized_form", None)
        if text is None or entity_type is None or normalized_form is None:
            raise TypeError(f"Unsupported entity row: {entity!r}")
        return str(text), str(entity_type), str(normalized_form)

    def insert_entities_batch(
        self,
        email_uid: str,
        entities: list[tuple[str, str, str]],
        *,
        extractor_key: str = "",
        extraction_version: str = "",
        commit: bool = True,
    ) -> None:
        """Insert extracted entities for an email.

        Each entity is (entity_text, entity_type, normalized_form).

        Args:
            commit: If False, skip the final commit (caller is responsible).
        """
        self._insert_entity_mentions(
            email_uid,
            entities,
            extractor_key=extractor_key,
            extraction_version=extraction_version,
            mention_sql=_ENTITY_MENTION_INCREMENT_SQL,
            commit=commit,
        )

    def insert_entities_batch_idempotent(
        self,
        email_uid: str,
        entities: list[tuple[str, str, str]],
        *,
        extractor_key: str = "",
        extraction_version: str = "",
        commit: bool = True,
    ) -> None:
        """Insert extracted entities for maintenance paths without count inflation on rerun."""
        self._insert_entity_mentions(
            email_uid,
            entities,
            extractor_key=extractor_key,
            extraction_version=extraction_version,
            mention_sql=_ENTITY_MENTION_IDEMPOTENT_SQL,
            commit=commit,
        )

    @staticmethod
    def _upsert_entity(cur: sqlite3.Cursor, entity_row: tuple[str, str, str]) -> int:
        """Insert or refresh one canonical entity and return its id."""
        row = cur.execute(
            """INSERT INTO entities(entity_text, entity_type, normalized_form)
               VALUES(?, ?, ?)
               ON CONFLICT(normalized_form, entity_type) DO UPDATE SET
                 entity_text = excluded.entity_text
               RETURNING id""",
            entity_row,
        ).fetchone()
        return int(row[0])

    def _insert_entity_mentions(
        self,
        email_uid: str,
        entities: list[tuple[str, str, str]],
        *,
        extractor_key: str,
        extraction_version: str,
        mention_sql: str,
        commit: bool,
    ) -> None:
        """Upsert entities and persist mentions with the selected count policy."""
        cur = self.conn.cursor()
        provenance = (str(extractor_key or ""), str(extraction_version or ""))
        rows = [self._coerce_entity_row(entity) for entity in entities]
        if mention_sql is _ENTITY_MENTION_IDEMPOTENT_SQL:
            # Count occurrences per canonical entity, then keep the larger of stored and extracted counts.
            counts = Counter((norm, etype) for _text, etype, norm in rows)
            last_rows = {(norm, etype): (text, etype, norm) for text, etype, norm in rows}
            for key, count in counts.items():
                cur.execute(mention_sql, (self._upsert_entity(cur, last_rows[key]), email_uid, count, *provenance))
        else:
            for entity_row in rows:
                cur.execute(mention_sql, (self._upsert_entity(cur, entity_row), email_uid, *provenance))
        if commit:
            self.conn.commit()

    def insert_entity_occurrences(
        self,
        email_uid: str,
        occurrences: list[tuple[object, ...]],
        *,
        extractor_key: str = "",
        extraction_version: str = "",
        commit: bool = True,
    ) -> int:
        """Insert occurrence-level entity provenance rows without count inflation."""
        if not occurrences:
            return 0
        inserted = 0
        cur = self.conn.cursor()
        for raw_occurrence in occurrences:
            occurrence = _entity_occurrence(raw_occurrence)
            if not occurrence.normalized_form or not occurrence.entity_type:
                continue
            entity_id = _upsert_occurrence_entity(cur, occurrence)
            if entity_id is None:
                continue
            _persist_entity_occurrence(cur, email_uid, entity_id, occurrence, extractor_key, extraction_version)
            inserted += 1
        if commit:
            self.conn.commit()
        return inserted

    def entity_occurrences_for_uids(
        self,
        uids: list[str],
        *,
        limit_per_uid: int = 64,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return occurrence-level entity rows grouped by email UID."""
        normalized_uids = [str(uid or "") for uid in uids if str(uid or "")]
        if not normalized_uids:
            return {}
        result: dict[str, list[dict[str, Any]]] = {uid: [] for uid in normalized_uids}
        placeholders = _sql_in_placeholders(normalized_uids)
        rows = self.conn.execute(
            "SELECT eo.id, eo.email_uid, eo.source_scope, eo.surface_scope, "
            "eo.segment_ordinal, eo.char_start, eo.char_end, "
            "eo.occurrence_text, eo.occurrence_hash, "
            "eo.extractor_key, eo.extraction_version, eo.extracted_at, "
            "ent.entity_text, ent.entity_type, ent.normalized_form "
            "FROM entity_occurrences eo "
            "JOIN entities ent ON ent.id = eo.entity_id "
            f"WHERE eo.email_uid IN ({placeholders}) "  # nosec B608
            "ORDER BY eo.email_uid, COALESCE(eo.segment_ordinal, 999999), "
            "COALESCE(eo.char_start, 999999), eo.id",
            normalized_uids,
        ).fetchall()
        limit_value = max(int(limit_per_uid), 1)
        for row in rows:
            uid = str(row["email_uid"] or "")
            if not uid:
                continue
            bucket = result.setdefault(uid, [])
            if len(bucket) >= limit_value:
                continue
            bucket.append(dict(row))
        return result

    def email_uids_with_extractor(self, extractor_key: str, email_uids: list[str] | None = None) -> set[str]:
        """Return messages that *extractor_key* has processed, optionally limited to *email_uids*.

        These hold mentions from it, or a mark that it found none.
        """
        limit, selected = "", []
        if email_uids is not None:
            selected = [str(uid) for uid in dict.fromkeys(email_uids) if str(uid or "")]
            if not selected:
                return set()
            limit = f" AND email_uid IN ({_sql_in_placeholders(selected)})"  # nosec B608
        key = str(extractor_key or "")
        rows = self.conn.execute(
            f"SELECT email_uid FROM entity_mentions WHERE COALESCE(extractor_key, '') = ?{limit} "  # nosec B608
            f"UNION SELECT email_uid FROM email_ingest_state WHERE entity_extractor_key = NULLIF(?, ''){limit}",
            [key, *selected, key, *selected],
        ).fetchall()
        return {str(row["email_uid"]) for row in rows if str(row["email_uid"] or "")}

    def mark_without_entities(self, email_uid: str, extractor_key: str) -> None:
        """Record that *extractor_key* found nothing in a message, so that it is not analysed again; the caller commits."""
        self.conn.execute(
            "UPDATE email_ingest_state SET entity_extractor_key = ? WHERE email_uid = ?", (str(extractor_key or ""), email_uid)
        )

    def delete_entity_mentions_for_email(self, email_uid: str, *, commit: bool = True) -> int:
        """Delete one email's entity mentions and occurrences, then prune the entities this orphaned."""
        cur = self.conn.cursor()
        entity_ids = [
            row[0]
            for row in cur.execute(
                "SELECT entity_id FROM entity_mentions WHERE email_uid = ? "
                "UNION SELECT entity_id FROM entity_occurrences WHERE email_uid = ?",
                (email_uid, email_uid),
            )
        ]
        cur.execute("DELETE FROM entity_occurrences WHERE email_uid = ?", (email_uid,))
        deleted = cur.execute("DELETE FROM entity_mentions WHERE email_uid = ?", (email_uid,)).rowcount
        cur.execute(
            """DELETE FROM entities
               WHERE id IN (SELECT value FROM json_each(?))
                 AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = entities.id)""",
            (json.dumps(entity_ids),),
        )
        if commit:
            self.conn.commit()
        return deleted

    def stored_segments_for_email(self, email_uid: str) -> list[dict[str, Any]]:
        """Return one email's stored segments, the surfaces its entity occurrences are located in."""
        rows = self.conn.execute(
            "SELECT ordinal, segment_type, text FROM message_segments WHERE email_uid = ? ORDER BY ordinal", (email_uid,)
        ).fetchall()
        return [dict(row) for row in rows]

    def entity_reextraction_candidates(
        self, *, force: bool = False, after_uid: str = "", limit: int = 500
    ) -> list[dict[str, Any]]:
        """Return one uid-ordered page of stored message surfaces whose entity mentions should be (re)extracted.

        Pass the last returned uid as ``after_uid`` to fetch the next page.

        Without ``force`` only messages lacking entity mentions, or holding
        mentions without extractor provenance, are returned.
        """
        query = (
            "SELECT uid, subject, forensic_body_text, body_text, raw_body_text, sender_email, "
            "exchange_extracted_links_json, exchange_extracted_emails_json, "
            "exchange_extracted_contacts_json, exchange_extracted_meetings_json, "
            "(SELECT GROUP_CONCAT(COALESCE(extracted_text, text_preview, name), '\n') "
            "   FROM attachments a WHERE a.email_uid = emails.uid) AS attachment_text "
            "FROM emails "
            "WHERE uid > ?"
        )
        if not force:
            query += (
                " AND ("
                " uid NOT IN (SELECT DISTINCT email_uid FROM entity_mentions)"
                " OR uid IN (SELECT DISTINCT email_uid FROM entity_mentions WHERE COALESCE(extractor_key, '') = '')"
                " )"
            )
        query += " ORDER BY uid LIMIT ?"
        return [dict(row) for row in self.conn.execute(query, (after_uid, limit)).fetchall()]

    def search_by_entity(self, entity_text: str, entity_type: str | None = None, limit: int = 20) -> list[dict]:
        """Find emails mentioning an entity (LIKE match), one row per email with all its matched entities."""
        params: list[object] = [f"%{_escape_like(entity_text.lower())}%"]
        type_filter = ""
        if entity_type:
            type_filter = " AND ent.entity_type = ?"
            params.append(entity_type)
        rows = self.conn.execute(
            """SELECT e.uid, e.subject, e.sender_email, e.date, e.folder,
                      json_group_array(json_array(ent.entity_type, ent.entity_text)) AS matched
               FROM entity_mentions em
               JOIN entities ent ON em.entity_id = ent.id
               JOIN emails e ON em.email_uid = e.uid
               WHERE ent.normalized_form LIKE ? ESCAPE '\\'"""
            f"{type_filter} GROUP BY e.uid ORDER BY e.date DESC LIMIT ?",  # nosec B608
            (*params, limit),
        ).fetchall()
        return [_entity_search_result(row) for row in rows]

    def top_entities(self, entity_type: str | None = None, limit: int = 20) -> list[dict]:
        """Most frequently mentioned entities."""
        if entity_type:
            rows = self.conn.execute(
                """SELECT ent.entity_text, ent.entity_type, ent.normalized_form,
                          SUM(em.mention_count) AS total_mentions,
                          COUNT(DISTINCT em.email_uid) AS email_count
                   FROM entities ent
                   JOIN entity_mentions em ON ent.id = em.entity_id
                   WHERE ent.entity_type = ?
                   GROUP BY ent.id
                   ORDER BY total_mentions DESC LIMIT ?""",
                (entity_type, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT ent.entity_text, ent.entity_type, ent.normalized_form,
                          SUM(em.mention_count) AS total_mentions,
                          COUNT(DISTINCT em.email_uid) AS email_count
                   FROM entities ent
                   JOIN entity_mentions em ON ent.id = em.entity_id
                   GROUP BY ent.id
                   ORDER BY total_mentions DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def entity_timeline(self, entity_text: str, period: str = "month") -> list[dict]:
        """Show how often an entity appears over time.

        Args:
            entity_text: Entity text to search for (partial match).
            period: 'day', 'week', or 'month'.

        Returns:
            List of {period, count} dicts.
        """
        if period == "day":
            date_expr = "substr(e.date, 1, 10)"
        elif period == "week":
            # Use date only (day granularity) and compute ISO week in Python
            # because SQLite's %W uses Sunday-based weeks, not ISO 8601.
            date_expr = "substr(e.date, 1, 10)"
        else:
            date_expr = "substr(e.date, 1, 7)"

        _date_expr_allowlist = {"substr(e.date, 1, 10)", "substr(e.date, 1, 7)"}
        if date_expr not in _date_expr_allowlist:
            date_expr = "substr(e.date, 1, 7)"

        query = (
            f"SELECT {date_expr} AS period, COUNT(DISTINCT em.email_uid) AS count"  # nosec B608
            f" FROM entity_mentions em"  # nosec B608
            f" JOIN entities ent ON em.entity_id = ent.id"  # nosec B608
            f" JOIN emails e ON em.email_uid = e.uid"  # nosec B608
            r" WHERE ent.normalized_form LIKE ? ESCAPE '\'"  # nosec B608
            f" GROUP BY period"  # nosec B608
            f" ORDER BY period"  # nosec B608
        )
        rows = self.conn.execute(
            query,
            (f"%{_escape_like(entity_text.lower())}%",),
        ).fetchall()

        if period == "week":
            # Aggregate day-level rows into ISO 8601 weeks (Monday-based)
            from datetime import datetime as _dt

            week_counts: dict[str, int] = {}
            for r in rows:
                try:
                    d = _dt.strptime(r["period"], "%Y-%m-%d")
                    iso_year, iso_week, _ = d.isocalendar()
                    week_key = f"{iso_year}-W{iso_week:02d}"
                except ValueError, TypeError:
                    week_key = r["period"]
                week_counts[week_key] = week_counts.get(week_key, 0) + r["count"]
            return [{"period": k, "count": v} for k, v in sorted(week_counts.items())]

        return [dict(r) for r in rows]

    def entity_co_occurrences(self, entity_text: str, limit: int = 20) -> list[dict]:
        """Entities that co-occur with the given entity in the same emails."""
        rows = self.conn.execute(
            """SELECT ent2.entity_text, ent2.entity_type, ent2.normalized_form,
                      COUNT(DISTINCT em1.email_uid) AS co_occurrence_count
               FROM entity_mentions em1
               JOIN entities ent1 ON em1.entity_id = ent1.id
               JOIN entity_mentions em2 ON em1.email_uid = em2.email_uid
               JOIN entities ent2 ON em2.entity_id = ent2.id
               WHERE ent1.normalized_form LIKE ? ESCAPE '\\' AND ent2.id != ent1.id
               GROUP BY ent2.id
               ORDER BY co_occurrence_count DESC LIMIT ?""",
            (f"%{_escape_like(entity_text.lower())}%", limit),
        ).fetchall()
        return [dict(r) for r in rows]
