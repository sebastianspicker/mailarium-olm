"""Request-scoped candidate records, body rendering, and snippet provenance."""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mailarium.model.body_boundaries import strip_quoted_content

from .attachments import _is_attachment_result
from .models import _CandidateData

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase


_SNIPPET_CHARS = 280
_QUOTED_SEGMENT_TYPES = {"quoted_reply", "forwarded_message"}
_CHUNK_ID_RE = re.compile(r"__(?:att_.*__|forensic_)?\d+$")
_PART_MARKER_RE = re.compile(r"^\[(?:[^\n]* - )?Part \d+/\d+\]\n", re.MULTILINE)
_HEADER_START_RE = re.compile(
    r"(?:(?:Date|From|To|CC|Subject|Folder|Categories|Attachments): |\[Calendar|\[Attachment: |Has attach)"
)
_CHUNK_NOTES_RE = re.compile(r"(?:\n\[(?:Quoted: ~\d+ lines omitted|Signature stripped)\])+\s*$")
_OCR_LABEL = "[Normalized OCR search text]\n"


@dataclass(frozen=True)
class _Excerpt:
    """A shown slice and, when it was located in stored text, the offsets of exactly that slice."""

    snippet: str
    start: int | None
    end: int | None
    truncated: bool


def _chunk_passage(text: str, chunk_id: str) -> str:
    """Remove the header, part label, and notes that the chunker adds around stored text."""
    if not _CHUNK_ID_RE.search(chunk_id):
        return text.strip()
    text = _CHUNK_NOTES_RE.sub("", text)
    marker = _PART_MARKER_RE.search(text)
    if marker and "\n\n" not in text[: marker.start()].rstrip("\n"):
        text = text[marker.end() :]
    elif _HEADER_START_RE.match(text):
        text = text.partition("\n\n")[2]
    return text.partition(f"\n\n{_OCR_LABEL}")[0].removeprefix(_OCR_LABEL).strip()


def _window(source: str, start: int, end: int, query: str) -> tuple[int, int]:
    """Choose at most one snippet length of ``source[start:end]``, around the most query terms."""
    if end - start > _SNIPPET_CHARS:
        terms = sorted(set(re.findall(r"\w{4,}", query)), key=len, reverse=True)
        pattern = re.compile("|".join(map(re.escape, terms)) or r"(?!)", re.IGNORECASE)
        found = [(match.start(), match.group().casefold()) for match in pattern.finditer(source, start, end)]
        positions = [position for position, _term in found]

        def _score(anchor: int) -> int:
            window = found[bisect_left(positions, anchor) : bisect_left(positions, anchor + _SNIPPET_CHARS)]
            return sum(map(len, {term for _position, term in window}))

        anchors = [max(start, position - 80) for position in positions]
        first = min(max(anchors, key=_score, default=start), end - _SNIPPET_CHARS)
        if first > start and not source[first - 1].isspace():
            first += len(re.match(r"\S{0,40}", source[first:]).group())  # type: ignore[union-attr]
        last = min(end, first + _SNIPPET_CHARS)
        if last < end and not source[last].isspace():
            space = max(source.rfind(" ", first, last), source.rfind("\n", first, last))
            last = space if space > first else last
        start, end = first, last
    shown = source[start:end]
    start += len(shown) - len(shown.lstrip())
    return start, start + len(shown.strip())


def _located_excerpt(source: str, passage: str, query: str, *, hint: int = 0) -> _Excerpt | None:
    """Return a verbatim slice of *source* taken from the matched passage, or nothing when it is not there."""
    start, end = _find_snippet_bounds(source[hint:], passage)
    if start is not None and end is not None:
        start, end = start + hint, end + hint
    elif hint:
        start, end = _find_snippet_bounds(source, passage)
    if start is None or end is None:
        return None
    first, last = _window(source, start, end, query)
    return _Excerpt(source[first:last], first, last, last - first < len(source[start:end].strip()))


def _unlocated_excerpt(passage: str, query: str) -> _Excerpt:
    """Shorten a passage that has no stored source, without offsets."""
    first, last = _window(passage, 0, len(passage), query)
    return _Excerpt(passage[first:last], None, None, last - first < len(passage.strip()))


def _find_snippet_bounds(body_text: str, snippet: str) -> tuple[int | None, int | None]:
    """Locate *snippet* in *body_text*, tolerating collapsed whitespace."""
    if not body_text or not snippet:
        return None, None
    exact_start = body_text.find(snippet)
    if exact_start >= 0:
        return exact_start, exact_start + len(snippet)

    body_chars: list[str] = []
    body_map: list[int] = []
    prev_space = False
    for idx, char in enumerate(body_text):
        if char.isspace():
            if prev_space:
                continue
            body_chars.append(" ")
            body_map.append(idx)
            prev_space = True
        else:
            body_chars.append(char)
            body_map.append(idx)
            prev_space = False
    normalized_body = "".join(body_chars)
    normalized_snippet = " ".join(snippet.split())
    collapsed_start = normalized_body.find(normalized_snippet)
    if collapsed_start < 0:
        return None, None
    start = body_map[collapsed_start]
    end = body_map[collapsed_start + len(normalized_snippet) - 1] + 1
    return start, end


def preload_candidate_data(
    db: ArchiveDatabase | None,
    *,
    results: list[Any],
) -> _CandidateData:
    """Load each candidate message, segment set, and rich attachment set once per request."""
    result_uids = [str(result.metadata.get("uid") or "") for result in results]
    uids = list(dict.fromkeys(uid for uid in result_uids if uid))
    if not db or not uids:
        return _CandidateData({}, {}, {})

    full_by_uid = db.queries.get_emails_full_batch(uids)
    segments_by_uid = db.queries.message_segments_for_emails(uids)
    attachment_uids = list(
        dict.fromkeys(
            str(result.metadata.get("uid") or "")
            for result in results
            if _is_attachment_result(result.metadata, chunk_id=result.chunk_id) and result.metadata.get("uid")
        )
    )
    attachments_by_uid: dict[str, list[dict[str, Any]]] = {}
    for uid in attachment_uids:
        attachments_by_uid[uid] = list(db.attachments.attachments_for_email(uid) or [])
    return _CandidateData(full_by_uid if isinstance(full_by_uid, dict) else {}, segments_by_uid, attachments_by_uid)


def _segment_ordinal_for_snippet(segments: list[dict[str, Any]], snippet: str) -> int | None:
    """Return the first segment ordinal containing *snippet*, if available."""
    normalized_snippet = " ".join(snippet.split())
    for row in segments:
        segment_text = row.get("text", "")
        if not segment_text:
            continue
        if snippet in segment_text or normalized_snippet in " ".join(segment_text.split()):
            ordinal = row.get("ordinal")
            return int(ordinal) if ordinal is not None else None
    return None


def _locate_in_surfaces(surfaces: list[tuple[str, str]], passage: str, query: str, hint: int) -> tuple[str, str, _Excerpt, bool]:
    """Find the passage on the preferred surface first; otherwise show the preferred surface's own text."""
    for index, (field, source) in enumerate(surfaces):
        excerpt = _located_excerpt(source, passage, query, hint=hint)
        if excerpt:
            return field, source, excerpt, index == 0
    field, source = surfaces[0]
    excerpt = _located_excerpt(source, source.strip(), query) if source.strip() else None
    return field, source, excerpt or _Excerpt("", None, None, False), False


def _render_candidate_body(
    full_email: dict[str, Any], requested_mode: str, passage: str, *, chunk_id: str, query: str, hint: int
) -> tuple[_Excerpt, str, str, str, str]:
    """Return the excerpt, stored field, render mode, render source, and verification status for one body hit."""
    body = str(full_email.get("body_text") or "")
    forensic = str(full_email.get("forensic_body_text") or "")
    surfaces = [("body_text", body)]
    if forensic.strip():
        prefer_forensic = "__forensic_" in chunk_id or requested_mode in {"forensic", "hybrid"}
        surfaces.insert(0 if prefer_forensic else 1, ("forensic_body_text", forensic))
    field, _source_text, excerpt, preferred = _locate_in_surfaces(surfaces, passage, query, hint)
    if field == "forensic_body_text":
        mode, source = "forensic", str(full_email.get("forensic_body_source") or field)
    else:
        mode, source = "retrieval", str(full_email.get("normalized_body_source") or field)
    verification = _verification_status(requested_mode, mode, preferred, has_forensic=bool(forensic.strip()))
    return excerpt, field, mode, source, verification


def _quotes_history(source_text: str, excerpt: _Excerpt, segments: list[dict[str, Any]]) -> bool:
    """Detect quoted or forwarded history inside a shown body slice."""
    if excerpt.start is not None and excerpt.end is not None:
        line_start = source_text.rfind("\n", 0, excerpt.start) + 1
        if any(line.lstrip().startswith(">") for line in source_text[line_start : excerpt.end].splitlines()):
            return True
        authored, quoted_lines = strip_quoted_content(source_text, "reply")
        if quoted_lines and excerpt.end > len(authored):
            return True
    shown = " ".join(excerpt.snippet.split())
    quoted_types = {"quoted_reply"}
    if any(row.get("segment_type") == "system_separator" for row in segments):
        quoted_types.add("forwarded_message")
    quoted = [" ".join(str(row.get("text") or "").split()) for row in segments if row.get("segment_type") in quoted_types]
    return bool(shown) and any(shown in text or (len(text) >= 20 and text in shown) for text in quoted)


def _segment_provenance(
    data: _CandidateData, uid: str, *, metadata: dict[str, Any], text: str, query: str
) -> tuple[_Excerpt, str, str, str, dict[str, Any]]:
    """Verify a quoted-segment hit against its stored segment row instead of the message body."""
    ordinal = int(metadata.get("segment_ordinal") or 0)
    rows = data.segments_by_uid.get(uid, [])
    stored = next((str(row.get("text") or "") for row in rows if int(row.get("ordinal") or 0) == ordinal), "")
    located = _located_excerpt(stored, text.strip(), query)
    excerpt = located or _unlocated_excerpt(text.strip(), query)
    segment_type = str(metadata.get("segment_type") or "")
    mode = "forensic" if metadata.get("evidence_mode") == "forensic" else "retrieval"
    source = f"message_segments:{segment_type}"
    location = "unlocated" if excerpt.start is None else f"{excerpt.start}:{excerpt.end}"
    provenance = {
        "evidence_handle": f"email:{uid}:{mode}:{source}:{location}:{ordinal}",
        "uid": uid,
        "body_render_mode": mode,
        "body_render_source": source,
        "source_field": "message_segments.text" if located else "",
        "snippet_start": excerpt.start,
        "snippet_end": excerpt.end,
        "snippet_truncated": excerpt.truncated,
        "segment_ordinal": ordinal,
        "segment_type": segment_type,
        "quoted": segment_type in _QUOTED_SEGMENT_TYPES,
    }
    return excerpt, mode, source, "segment_exact" if located else "retrieval_fallback", provenance


def _verification_status(requested_mode: str, mode: str, verified: bool, *, has_forensic: bool) -> str:
    """Name how the shown slice relates to the requested evidence mode."""
    if requested_mode == "forensic":
        return "forensic_exact" if verified and mode == "forensic" else "forensic_fallback_retrieval"
    if requested_mode == "hybrid":
        if not has_forensic:
            return "hybrid_fallback_retrieval"
        return "hybrid_verified_forensic" if verified else "hybrid_forensic_fallback"
    if not verified:
        return "retrieval_fallback"
    return "forensic_exact" if mode == "forensic" else "retrieval_exact"


def _provenance_for_candidate(
    data: _CandidateData,
    uid: str,
    *,
    metadata: dict[str, Any],
    chunk_id: str,
    text: str,
    query: str,
) -> tuple[_Excerpt, str, str, str, dict[str, Any]]:
    """Resolve render provenance and a stable evidence handle for one candidate."""
    if metadata.get("score_kind") == "segment_sql":
        return _segment_provenance(data, uid, metadata=metadata, text=text, query=query)
    requested_mode = str(metadata.get("evidence_mode") or "retrieval")
    passage = _chunk_passage(text, chunk_id)
    segment_ordinal: int | None = None
    quoted = False
    full_email = data.full_by_uid.get(uid)
    if full_email:
        excerpt, field, mode, source, verification = _render_candidate_body(
            full_email,
            requested_mode,
            passage,
            chunk_id=chunk_id,
            query=query,
            hint=int(metadata.get("char_start") or 0),
        )
        if excerpt.snippet:
            segments = data.segments_by_uid.get(uid, [])
            segment_ordinal = _segment_ordinal_for_snippet(segments, excerpt.snippet)
            quoted = _quotes_history(str(full_email.get(field) or ""), excerpt, segments)
    else:
        excerpt, field, verification = _unlocated_excerpt(passage, query), "", "retrieval"
        mode = "forensic" if requested_mode == "forensic" else "retrieval"
        source = str(metadata.get("body_render_source") or metadata.get("normalized_body_source") or "search_result_text")

    location = f"unlocated:{chunk_id}" if excerpt.start is None else f"{excerpt.start}:{excerpt.end}"
    handle = f"email:{uid}:{mode}:{source}:{location}"
    if segment_ordinal is not None:
        handle += f":{segment_ordinal}"

    provenance = {
        "evidence_handle": handle,
        "uid": uid,
        "body_render_mode": mode,
        "body_render_source": source,
        "source_field": field,
        "snippet_start": excerpt.start,
        "snippet_end": excerpt.end,
        "snippet_truncated": excerpt.truncated,
        "segment_ordinal": segment_ordinal,
        "quoted": quoted,
    }
    return excerpt, mode, source, verification, provenance
