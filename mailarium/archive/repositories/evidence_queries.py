"""Quote verification and read-query helpers for the evidence repository."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from typing import Any

from .custody import compute_content_hash

_WS_RE = re.compile(r"\s+")
_WRAP = "\x00"  # stands for a line break directly after a hyphen inside a word
_WRAP_RE = re.compile(r"(?<=[^\W_][-‐‑‒–])[ \t\xa0]*\r?\n[ \t\xa0]*(?=[^\W_])")
_WRAP_OR_SPACE_RE = re.compile(rf"(?P<wrap>{_WRAP_RE.pattern})|\s+")
_SOFT_WRAP_RE = re.compile(r"\xad(?=[ \t]*\r?\n)")
_THREE_DIGITS_RE = re.compile(r"\d{3}(?!\d)")
_DASH_CLASS = "[-‐‑‒–—−]"
_HYPHENS = frozenset("-‐‑")
_SIGNS = frozenset("-‐‑‒–—−+±")
_DIGIT_SEPARATORS = frozenset(".,':/")
_TYPOGRAPHY = str.maketrans(
    {
        **dict.fromkeys("“”„‟«»", '"'),
        **dict.fromkeys("’‘‚‛", "'"),
        **dict.fromkeys("\xad\u200b\u2060\ufeff"),
        "…": "...",
        "ﬀ": "ff",
        "ﬁ": "fi",
        "ﬂ": "fl",
        "ﬃ": "ffi",
        "ﬄ": "ffl",
    }
)
_MIN_LOOSE_MATCH_LENGTH = 24
_BLOCK_BREAK_RE = re.compile(r"\n[ \t]*\n(?:\s*[-\u2013\u2014\u2022*][ \t]+)?|(?:^|\n)[ \t]*[-\u2013\u2014\u2022*][ \t]+")
_QUOTE_VERIFICATION_FIELDS = ("forensic_body_text", "body_text", "raw_body_text")
_GERMAN_TRANSLITERATION = str.maketrans(
    {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "ß": "ss",
    }
)


def _decode_json_text(value: Any) -> dict[str, Any]:
    """Decode a stored JSON object, returning an empty mapping when invalid."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        loaded = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _decode_evidence_row(row: dict[str, Any]) -> dict[str, Any]:
    """Replace stored ``*_json`` fields with decoded public mappings."""
    decoded = dict(row)
    for key in ("provenance_json", "document_locator_json", "context_json"):
        decoded[key.removesuffix("_json")] = _decode_json_text(decoded.get(key))
    return decoded


def _literal_text(text: str) -> str:
    """Unify whitespace, quotation marks, ligatures and umlaut composition; letters, case and digits stay as written."""
    composed = _SOFT_WRAP_RE.sub("-", unicodedata.normalize("NFC", text).replace(_WRAP, ""))
    return _WS_RE.sub(" ", _WRAP_RE.sub(_WRAP, composed.translate(_TYPOGRAPHY)).strip())


def _near_text(text: str) -> str:
    """Additionally unify case, compatibility characters and German transliteration for near-exact matching."""
    return _literal_text(unicodedata.normalize("NFKC", text)).casefold().translate(_GERMAN_TRANSLITERATION)


def _is_word(character: str) -> bool:
    """Tell whether a character belongs to a word, combining marks of non-Latin scripts included."""
    return bool(character) and (character.isalnum() or character == "_" or unicodedata.category(character).startswith("M"))


def _loose_text(near_text: str) -> str:
    """Drop spacing and punctuation, but keep signs and separators that belong to a number."""
    kept: list[str] = []
    for index, character in enumerate(near_text):
        before, after = near_text[index - 1 : index], near_text[index + 1 : index + 2]
        sign = character in _SIGNS and after.isdigit() and not _is_word(before)
        separator = character in _DIGIT_SEPARATORS and before.isdigit() and after.isdigit()
        if _is_word(character) or separator:
            kept.append(character)
        elif sign:
            kept.append("+" if character in "+±" else "-")
    return "".join(kept)


def _literal_pattern(quote: str) -> re.Pattern[str]:
    """Match the quote character by character; only dashes and hyphenated line breaks have variants."""
    parts: list[str] = []
    index = 0
    while index < len(quote):
        character, following = quote[index], quote[index + 1 : index + 2]
        if character not in _SIGNS or character in "+±":
            parts.append(re.escape(character))
            if character.isalpha() and following.isalpha():
                parts.append(f"(?:{_DASH_CLASS}{_WRAP})?")
        elif following == _WRAP:
            joins_word = quote[index - 1].isalpha() and quote[index + 2].isalpha()
            parts.append(f"(?:{_DASH_CLASS}[{_WRAP} ]?)" + ("?" if joins_word else ""))
            index += 1
        elif following == " ":
            parts.append(f"{_DASH_CLASS}[{_WRAP} ]")
            index += 1
        else:
            parts.append(f"{_DASH_CLASS}{_WRAP}?")
        index += 1
    return re.compile("".join(parts))


def _context(text: str) -> tuple[str, str]:
    """Return the next two characters, ignoring invisible format characters."""
    visible = [character for character in text if unicodedata.category(character) != "Cf"]
    return "".join(visible[:1]), "".join(visible[1:2])


def _cuts_word_before(first: str, second: str, near: str, far: str) -> bool:
    """Tell whether a quote starting with ``first`` begins inside a word, a compound or a number."""
    if near == _WRAP:
        return True
    if _is_word(first):
        return _is_word(near) or (near in _HYPHENS and _is_word(far))
    if first in _DIGIT_SEPARATORS:
        return second.isdigit() and near.isdigit()
    return first in _SIGNS and _is_word(near) and (first in _HYPHENS or second.isdigit())


def _cuts_number_before(head: str, near: str, far: str) -> bool:
    """Tell whether a sign, decimal part or thousands group directly before a leading digit was left out."""
    if not head[:1].isdigit():
        return False
    if near in _SIGNS or (near == " " and far in _SIGNS):
        return True
    if near in _DIGIT_SEPARATORS and (far.isdigit() or (near in {".", ","} and far in {"", " ", "("})):
        return True
    return near == " " and far.isdigit() and _THREE_DIGITS_RE.match(head) is not None


def _cuts_word_after(last: str, previous: str, near: str, far: str) -> bool:
    """Tell whether a quote ending with ``last`` stops inside a word, a compound or a number."""
    if near == _WRAP:
        return True
    if _is_word(last):
        joined = _is_word(far) or far == _WRAP
        return _is_word(near) or (near in _HYPHENS and joined) or (near == "'" and far.isalpha())
    if last == "'" and _is_word(previous):
        return _is_word(near)
    if last in _DIGIT_SEPARATORS:
        return previous.isdigit() and near.isdigit()
    return last in _HYPHENS and _is_word(near)


def _cuts_number_after(last: str, following: str) -> bool:
    """Tell whether a decimal part, range end or thousands group directly after a final digit was left out."""
    if not last.isdigit():
        return False
    near, far = _context(following)
    if far.isdigit() and (near in _DIGIT_SEPARATORS or near in _SIGNS):
        return True
    return near == " " and _THREE_DIGITS_RE.match(following[1:]) is not None


def _past_emphasis(context: str) -> str:
    """Skip underscores that emphasise a word; inside a name such as ``file_name`` they stay part of the word."""
    rest = context.lstrip("_")
    return context if _is_word(rest[:1]) else rest


def _is_whole_match(text: str, start: int, end: int) -> bool:
    """Accept a match only when it starts and ends at the edge of a word and of a number."""
    before, after = _past_emphasis(text[max(0, start - 12) : start][::-1]), _past_emphasis(text[end : end + 12])
    first, second = _context(text[start:end])
    last, previous = _context(text[start:end][::-1])
    return not (
        _cuts_word_before(first, second, *_context(before))
        or _cuts_number_before(text[start:end], *_context(before))
        or _cuts_word_after(last, previous, *_context(after))
        or _cuts_number_after(last, after)
    )


def _find_quote(surface: str, quote: str) -> tuple[int, int] | None:
    """Find the quote as whole words in a surface that went through the same normalization."""
    pattern = _literal_pattern(quote)
    match = pattern.search(surface)
    while match is not None:
        if _is_whole_match(surface, match.start(), match.end()):
            return match.span()
        match = pattern.search(surface, match.start() + 1)
    return None


def _contains_quote(surface: str, quote: str) -> bool:
    """Tell whether the quote stands as whole words in a surface that went through the same normalization."""
    return _find_quote(surface, quote) is not None


def _stands_in_one_block(surface_text: str, quote: str, normalize: Callable[[str], str]) -> bool:
    """Look for a quote with a number at its edge inside single paragraphs and list items.

    With all white space unified, a list dash before "5" reads like a minus sign, and "100" at the start of the next
    paragraph like the end of a number.
    """
    if not (quote[:1].isdigit() or quote[-1:].isdigit()):
        return False
    return any(_contains_quote(normalize(block), quote) for block in _BLOCK_BREAK_RE.split(surface_text) if block)


def _literal_text_sources(text: str) -> list[tuple[int, int]] | None:
    """Return the range of ``text`` behind each character of ``_literal_text(text)``.

    The steps repeat that function one character at a time. The result is compared with it, so a text that cannot be
    followed exactly yields ``None`` instead of a shifted position.
    """
    characters: list[str] = []
    sources: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        end = start + 1
        while end < len(text) and unicodedata.combining(text[end]):
            end += 1
        composed = unicodedata.normalize("NFC", text[start:end]).replace(_WRAP, "")
        shown = "-" if _SOFT_WRAP_RE.match(text, start) else composed.translate(_TYPOGRAPHY)
        characters.extend(shown)
        sources.extend([(start, end)] * len(shown))
        start = end

    unified = "".join(characters)
    result: list[str] = []
    ranges: list[tuple[int, int]] = []
    position = 0
    for space in _WRAP_OR_SPACE_RE.finditer(unified):
        result.append(unified[position : space.start()])
        ranges.extend(sources[position : space.start()])
        position = space.end()
        if space["wrap"] is not None or (space.start() > 0 and position < len(unified)):
            result.append(_WRAP if space["wrap"] is not None else " ")
            ranges.append((sources[space.start()][0], sources[position - 1][1]))
    result.append(unified[position:])
    ranges.extend(sources[position:])
    return ranges if "".join(result) == _literal_text(text) else None


def quote_span(text: str, quote: str) -> tuple[int, int] | None:
    """Return where the literal check finds a quote in the stored text, so that it can be marked there."""
    literal_quote = _literal_text(quote)
    if not literal_quote:
        return None
    if (found := _find_quote(_literal_text(text), literal_quote)) is not None:
        ranges = _literal_text_sources(text)
        return (ranges[found[0]][0], ranges[found[1] - 1][1]) if ranges else None
    if not (literal_quote[:1].isdigit() or literal_quote[-1:].isdigit()):
        return None
    edges = [0, *(edge for gap in _BLOCK_BREAK_RE.finditer(text) for edge in gap.span()), len(text)]
    for start, end in zip(edges[::2], edges[1::2], strict=True):
        block = text[start:end]
        if (found := _find_quote(_literal_text(block), literal_quote)) is not None:
            ranges = _literal_text_sources(block)
            return (start + ranges[found[0]][0], start + ranges[found[1] - 1][1]) if ranges else None
    return None


def _match_state_against_surface(quote: str, surface_text: str) -> str:
    """Classify a quote as literal, near-exact, or absent on a surface."""
    literal_quote = _literal_text(quote)
    if not literal_quote:
        return ""
    if _contains_quote(_literal_text(surface_text), literal_quote) or _stands_in_one_block(
        surface_text, literal_quote, _literal_text
    ):
        return "exact"

    near_quote, near_surface = _near_text(quote), _near_text(surface_text)
    if _contains_quote(near_surface, near_quote) or _stands_in_one_block(surface_text, near_quote, _near_text):
        return "near_exact_verified"
    loose_quote = _loose_text(near_quote)
    if len(loose_quote) >= _MIN_LOOSE_MATCH_LENGTH and loose_quote in _loose_text(near_surface):
        return "near_exact_verified"
    return ""


def _candidate_locator_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """Decode the artifact locator stored on an evidence candidate row."""
    return _decode_json_text(row.get("document_locator_json"))


def _candidate_kind_from_row(row: dict[str, Any]) -> str:
    """Normalize the candidate artifact kind used to choose searchable surfaces."""
    return str(row.get("candidate_kind") or "").strip().casefold()


def _surface_rows_for_evidence(
    conn: sqlite3.Connection,
    *,
    email_uid: str,
    candidate_kind: str,
    locator: dict[str, Any],
) -> list[tuple[str, str]]:
    """Load all persisted attachment surfaces relevant to an evidence row."""
    surfaces = [
        *_body_surfaces_for_evidence(conn, email_uid, candidate_kind, locator),
        *_attachment_surfaces_for_evidence(conn, email_uid, candidate_kind, locator),
        *_segment_surfaces_for_evidence(conn, email_uid, candidate_kind, locator),
    ]
    return _deduped_evidence_surfaces(surfaces)


def _body_surfaces_for_evidence(
    conn: sqlite3.Connection, email_uid: str, candidate_kind: str, locator: dict[str, Any]
) -> list[tuple[str, str]]:
    """Expose visible and source body variants as evidence-match surfaces."""
    body_row = conn.execute(
        "SELECT forensic_body_text, body_text, raw_body_text, subject FROM emails WHERE uid = ?",
        (email_uid,),
    ).fetchone()
    if body_row is None or candidate_kind == "attachment":
        return []
    render_source = str(locator.get("body_render_source") or "").strip()
    if render_source in {*_QUOTE_VERIFICATION_FIELDS}:
        return [(render_source, str(body_row[render_source] or ""))]
    return [(field, str(body_row[field] or "")) for field in (*_QUOTE_VERIFICATION_FIELDS, "subject")]


def _attachment_surfaces_for_evidence(
    conn: sqlite3.Connection, email_uid: str, candidate_kind: str, locator: dict[str, Any]
) -> list[tuple[str, str]]:
    """Expose normalized attachment surfaces for evidence matching."""
    if candidate_kind != "attachment":
        return []
    rows = conn.execute(
        """SELECT name, attachment_id, content_sha256, extracted_text, text_preview
               FROM attachments WHERE email_uid = ?""",
        (email_uid,),
    ).fetchall()
    targets = _attachment_surface_targets(locator)
    candidates = _attachment_surface_candidates(rows, targets)
    return _attachment_text_surfaces(candidates)


def _attachment_surface_targets(locator: dict[str, Any]) -> dict[str, str]:
    """Derive locator keys that narrow attachment-surface matching."""
    return {
        "attachment_id": str(locator.get("attachment_id") or "").strip().casefold(),
        "content_sha256": str(locator.get("content_sha256") or "").strip().casefold(),
        "name": str(locator.get("attachment_filename") or "").strip().casefold(),
    }


def _attachment_surface_candidates(rows: list[Any], targets: dict[str, str]) -> list[Any]:
    """Filter attachment surfaces to those compatible with candidate locator data."""
    filtered = [row for row in rows if _attachment_row_matches(row, targets)]
    identity_supplied = any((targets["attachment_id"], targets["content_sha256"]))
    return filtered if filtered else ([] if identity_supplied else rows)


def _attachment_text_surfaces(candidates: list[Any]) -> list[tuple[str, str]]:
    """Return non-empty text variants from an attachment row."""
    return [
        ("attachment", str(row["extracted_text"] or row["text_preview"] or ""))
        for row in candidates
        if str(row["extracted_text"] or row["text_preview"] or "").strip()
    ]


def _attachment_row_matches(row: Any, targets: dict[str, str]) -> bool:
    """Test candidate text and locator data against one attachment record."""
    values = {
        "attachment_id": str(row["attachment_id"] or "").strip().casefold(),
        "content_sha256": str(row["content_sha256"] or "").strip().casefold(),
        "name": str(row["name"] or "").strip().casefold(),
    }
    return all(not target or not values[key] or values[key] == target for key, target in targets.items())


def _segment_surfaces_for_evidence(
    conn: sqlite3.Connection, email_uid: str, candidate_kind: str, locator: dict[str, Any]
) -> list[tuple[str, str]]:
    """Load conversation segments that can substantiate an evidence candidate."""
    if candidate_kind not in {"segment", "body"}:
        return []
    rows = conn.execute(
        """SELECT segment_type, ordinal, text
               FROM message_segments
              WHERE email_uid = ?
              ORDER BY ordinal ASC""",
        (email_uid,),
    ).fetchall()
    segment_type = str(locator.get("segment_type") or "").strip()
    segment_ordinal = _safe_int(locator.get("segment_ordinal"))
    filtered = [row for row in rows if _segment_row_matches(row, segment_type, segment_ordinal)]
    target_supplied = any((segment_type, segment_ordinal))
    candidates = filtered if filtered else ([] if target_supplied and candidate_kind == "segment" else rows)
    return [("segment", str(row["text"] or "")) for row in candidates if str(row["text"] or "").strip()]


def _safe_int(value: Any) -> int:
    """Parse a stored segment ordinal, defaulting malformed values to zero."""
    try:
        return int(str(value or "0").strip())
    except TypeError, ValueError:
        return 0


def _segment_row_matches(row: Any, segment_type: str, segment_ordinal: int) -> bool:
    """Test candidate text and offsets against one conversation segment."""
    type_matches = not segment_type or str(row["segment_type"] or "").strip() == segment_type
    ordinal_matches = not segment_ordinal or int(row["ordinal"] or 0) == segment_ordinal
    return type_matches and ordinal_matches


def _deduped_evidence_surfaces(surfaces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Remove duplicate source surfaces while preserving their first-seen order."""
    deduped_surfaces: list[tuple[str, str]] = []
    seen_texts: set[tuple[str, str]] = set()
    for surface_name, text_value in surfaces:
        compact = text_value.strip()
        if not compact:
            continue
        dedupe_key = (surface_name, _WS_RE.sub(" ", compact))
        if dedupe_key in seen_texts:
            continue
        seen_texts.add(dedupe_key)
        deduped_surfaces.append((surface_name, compact))
    return deduped_surfaces


def quote_verification_state_for_evidence(
    conn: sqlite3.Connection,
    *,
    email_uid: str,
    quote: str,
    candidate_kind: str = "",
    document_locator: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify one quote against artifact-scoped surfaces; return the state with the surface name and text that matched."""
    compact_quote = str(quote or "").strip()
    if not compact_quote:
        return _verification_state("unverified", has_surfaces=False)

    locator = document_locator if isinstance(document_locator, dict) else {}
    normalized_kind = str(candidate_kind or "").strip().casefold()
    surfaces = _surface_rows_for_evidence(
        conn,
        email_uid=email_uid,
        candidate_kind=normalized_kind,
        locator=locator,
    )
    if not surfaces:
        return _verification_state("orphaned", has_surfaces=False)

    near_exact: tuple[str, str] | None = None
    for surface_name, surface_text in surfaces:
        state = _match_state_against_surface(compact_quote, surface_text)
        if state == "exact":
            return _verification_state("exact_verified", surface_name, surface_text)
        if state == "near_exact_verified" and near_exact is None:
            near_exact = (surface_name, surface_text)

    if near_exact is not None:
        return _verification_state("near_exact_verified", *near_exact)
    return _verification_state("unverified")


def _verification_state(state: str, surface: str = "", text: str = "", *, has_surfaces: bool = True) -> dict[str, Any]:
    """Build the public result of one quote check."""
    return {"state": state, "matched_surface": surface, "matched_text": text, "has_surfaces": has_surfaces}


def list_evidence(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    min_relevance: int | None = None,
    email_uid: str | None = None,
    limit: int = 100,
    offset: int = 0,
    newest_first: bool = False,
    by_relevance: bool = False,
) -> dict:
    """List evidence items with optional filters, oldest first unless another order is requested."""
    conditions, params = _evidence_filters(category, min_relevance, email_uid=email_uid)

    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    total_row = conn.execute(
        f"SELECT COUNT(*) AS c FROM evidence_items{where}",  # nosec B608
        params,
    ).fetchone()
    total = total_row["c"]

    rows = conn.execute(
        f"SELECT * FROM evidence_items{where} ORDER BY {_evidence_order(newest_first, by_relevance)} LIMIT ? OFFSET ?",  # nosec B608
        [*params, limit, offset],
    ).fetchall()

    return {
        "items": [_decode_evidence_row(dict(r)) for r in rows],
        "total": total,
    }


def _evidence_order(newest_first: bool, by_relevance: bool) -> str:
    """Return the fixed ordering clause; the id keeps pages stable for equal dates."""
    order = "date DESC, id DESC" if newest_first else "date ASC, id ASC"
    return f"relevance DESC, {order}" if by_relevance else order


def get_evidence(conn: sqlite3.Connection, evidence_id: int) -> dict | None:
    """Get a single evidence item by ID."""
    row = conn.execute(
        "SELECT * FROM evidence_items WHERE id = ?",
        (evidence_id,),
    ).fetchone()
    return _decode_evidence_row(dict(row)) if row else None


_RESULT_KEYS = {
    "exact_verified": "verified",
    "near_exact_verified": "near_exact",
    "orphaned": "orphaned",
    "unverified": "failed",
}
_FAILURE_REASONS = {
    "near_exact": "similar wording only, not a literal match",
    "orphaned": "no stored text to compare with",
    "failed": "quote not found in the stored text",
}


def evidence_content_hash(email_uid: str, category: str, key_quote: str) -> str:
    """Hash the fields that identify one evidence item: its message, category and quote."""
    return compute_content_hash(f"{email_uid}|{category}|{key_quote}")


def verify_evidence_quotes(conn: sqlite3.Connection, *, email_uid: str | None = None) -> dict[str, Any]:
    """Check the evidence quotes of the collection or of one message and update changed flags; the caller commits."""
    conditions, params = _evidence_filters(None, None, email_uid=email_uid)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    rows = conn.execute(
        "SELECT id, key_quote, email_uid, category, candidate_kind, document_locator_json, verified, content_hash "
        f"FROM evidence_items{where} ORDER BY id",  # nosec B608
        params,
    ).fetchall()

    counts = dict.fromkeys(("verified", "failed", "near_exact", "orphaned"), 0)
    failures: list[dict[str, Any]] = []
    changed: list[dict[str, int]] = []
    hash_mismatches: list[int] = []
    hash_missing: list[int] = []
    for row in rows:
        payload = dict(row)
        quote = str(payload["key_quote"] or "").strip()
        source_uid = str(payload["email_uid"] or "")
        verification = quote_verification_state_for_evidence(
            conn,
            email_uid=source_uid,
            quote=quote,
            candidate_kind=_candidate_kind_from_row(payload),
            document_locator=_candidate_locator_from_row(payload),
        )
        outcome = _RESULT_KEYS[verification["state"]]
        counts[outcome] += 1
        if outcome != "verified":
            failures.append(_quote_failure(payload, quote, source_uid, outcome))
        old, new = int(payload["verified"] or 0), int(outcome == "verified")
        if old != new:
            changed.append({"evidence_id": payload["id"], "old": old, "new": new})
        if not payload["content_hash"]:
            hash_missing.append(payload["id"])
        elif payload["content_hash"] != evidence_content_hash(source_uid, payload["category"], payload["key_quote"]):
            hash_mismatches.append(payload["id"])

    conn.executemany("UPDATE evidence_items SET verified = ? WHERE id = ?", [(c["new"], c["evidence_id"]) for c in changed])
    return {
        **counts,
        "total": len(rows),
        "changed": changed,
        "hash_mismatches": hash_mismatches,
        "hash_missing": hash_missing,
        "failures": failures,
    }


def evidence_stats(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    min_relevance: int | None = None,
) -> dict:
    """Return evidence collection statistics, optionally filtered."""
    conditions: list[str] = []
    params: list[Any] = []
    if category:
        conditions.append("category = ?")
        params.append(category)
    if min_relevance is not None:
        conditions.append("relevance >= ?")
        params.append(min_relevance)
    where_sql = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    total_row = conn.execute(
        f"SELECT COUNT(*) AS c FROM evidence_items{where_sql}",  # nosec B608
        params,
    ).fetchone()
    total = total_row["c"]

    verified_row = conn.execute(
        f"SELECT COUNT(*) AS c FROM evidence_items{where_sql} {'AND' if conditions else 'WHERE'} verified = 1",  # nosec B608
        params,
    ).fetchone()
    verified = verified_row["c"]

    cat_rows = conn.execute(
        f"SELECT category, COUNT(*) AS count FROM evidence_items{where_sql} GROUP BY category ORDER BY count DESC",  # nosec B608
        params,
    ).fetchall()

    rel_rows = conn.execute(
        f"SELECT relevance, COUNT(*) AS count FROM evidence_items{where_sql} GROUP BY relevance ORDER BY relevance DESC",  # nosec B608
        params,
    ).fetchall()

    return {
        "total": total,
        "verified": verified,
        "unverified": total - verified,
        "by_category": [dict(r) for r in cat_rows],
        "by_relevance": [dict(r) for r in rel_rows],
    }


def _search_text(value: object) -> str:
    """Fold case, umlaut composition and whitespace for text search."""
    return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().split())


def search_evidence(
    conn: sqlite3.Connection,
    *,
    query: str,
    category: str | None = None,
    min_relevance: int | None = None,
    limit: int = 50,
    offset: int = 0,
    newest_first: bool = False,
    by_relevance: bool = False,
) -> dict:
    """Search evidence items by text across key_quote, summary, and notes."""
    # LIKE ignores case for ASCII letters only.
    conn.create_function("evidence_fold", 1, _search_text, deterministic=True)
    fields = ("key_quote", "summary", "notes")
    conditions = ["(" + " OR ".join(f"instr(evidence_fold({field}), ?) > 0" for field in fields) + ")"]
    params: list[Any] = [_search_text(query)] * len(fields)

    if category:
        conditions.append("category = ?")
        params.append(category)
    if min_relevance is not None:
        conditions.append("relevance >= ?")
        params.append(min_relevance)

    where = " WHERE " + " AND ".join(conditions)

    total_row = conn.execute(
        f"SELECT COUNT(*) AS c FROM evidence_items{where}",  # nosec B608
        params,
    ).fetchone()

    rows = conn.execute(
        f"SELECT * FROM evidence_items{where} ORDER BY {_evidence_order(newest_first, by_relevance)} LIMIT ? OFFSET ?",  # nosec B608
        [*params, limit, offset],
    ).fetchall()

    return {
        "items": [_decode_evidence_row(dict(r)) for r in rows],
        "total": total_row["c"],
        "query": query,
    }


def evidence_timeline(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    min_relevance: int | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[dict]:
    """Return evidence items in chronological order for narrative building."""
    conditions, params = _evidence_filters(category, min_relevance)

    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    # B608: `where` is built from hardcoded condition strings; all values are bound as params.
    sql = f"SELECT * FROM evidence_items{where} ORDER BY {_evidence_order(False, False)}"
    if limit is not None and limit >= 0:
        sql += " LIMIT ?"
        params.append(limit)
    elif offset > 0:
        sql += " LIMIT -1"
    if offset > 0:
        sql += " OFFSET ?"
        params.append(offset)

    rows = conn.execute(sql, params).fetchall()
    return [_decode_evidence_row(dict(r)) for r in rows]


def _evidence_filters(
    category: str | None,
    min_relevance: int | None,
    *,
    email_uid: str | None = None,
) -> tuple[list[str], list[Any]]:
    """Build the fixed evidence predicates and their bound parameters."""
    conditions: list[str] = []
    params: list[Any] = []

    if category:
        conditions.append("category = ?")
        params.append(category)
    if min_relevance is not None:
        conditions.append("relevance >= ?")
        params.append(min_relevance)
    if email_uid:
        conditions.append("email_uid = ?")
        params.append(email_uid)
    return conditions, params


def _quote_failure(payload: dict[str, Any], quote: str, email_uid: str, outcome: str) -> dict[str, Any]:
    """Build the public failure record, with its reason, for one quote that is not verified."""
    failure = {
        "evidence_id": payload["id"],
        "key_quote_preview": quote[:80] + ("..." if len(quote) > 80 else ""),
        "email_uid": email_uid,
        "reason": _FAILURE_REASONS[outcome],
    }
    if outcome == "orphaned":
        failure["orphaned"] = True
    return failure


def evidence_categories(conn: sqlite3.Connection, suggested: list[str]) -> list[dict]:
    """Return suggested and user-defined categories with current evidence counts."""
    count_rows = conn.execute("SELECT category, COUNT(*) AS count FROM evidence_items GROUP BY category").fetchall()
    counts = {r["category"]: r["count"] for r in count_rows}
    categories = [*suggested]
    categories.extend(sorted(set(counts).difference(categories)))
    return [{"category": cat, "count": counts.get(cat, 0)} for cat in categories]
