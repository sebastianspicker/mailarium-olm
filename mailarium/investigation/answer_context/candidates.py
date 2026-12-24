"""Candidate construction for retrieved results."""

from __future__ import annotations

from typing import Any

from mailarium.model.attachment_record_semantics import enrich_attachment_record
from mailarium.model.data_shapes import as_dict

from .attachments import (
    _attachment_evidence_profile,
    _attachment_filename,
    _attachment_info,
    _attachment_provenance,
    _attachment_record_for_candidate,
    _is_attachment_result,
)
from .contracts import AnswerContextRequest
from .models import _CandidateData
from .provenance import (
    _chunk_passage,
    _Excerpt,
    _located_excerpt,
    _provenance_for_candidate,
    _unlocated_excerpt,
    preload_candidate_data,
)
from .support import _support_type_for_result
from .text import _text, _truthy_strings


def candidate_summary(
    metadata: dict[str, Any],
    result: Any,
    *,
    rank: int,
    uid: str,
    snippet: str,
    match_reason: str,
) -> dict[str, Any]:
    """Project the common ranked email fields used by every evidence lane."""
    return {
        "rank": rank,
        "uid": uid,
        "subject": metadata.get("subject", ""),
        "sender_email": metadata.get("sender_email", ""),
        "sender_name": metadata.get("sender_name", ""),
        "date": metadata.get("date", ""),
        "conversation_id": metadata.get("conversation_id", ""),
        "score": result.score,
        "snippet": snippet,
        "match_reason": match_reason,
    }


def _match_reason(rank: int, params: AnswerContextRequest) -> str:
    """Return a compact explanation for why a candidate was included."""
    parts = ["Top-ranked semantic match" if rank == 1 else "High-ranked semantic match"]
    if params.hybrid:
        parts.append("hybrid recall enabled")
    if params.rerank:
        parts.append("reranked for precision")
    return "; ".join(parts) + "."


def _attachment_excerpt(record: dict[str, Any] | None, result: Any, query: str) -> tuple[str, _Excerpt]:
    """Locate the matched passage in the stored attachment text."""
    passage = _chunk_passage(result.text, result.chunk_id)
    for field in ("extracted_text", "normalized_text"):
        source = str((record or {}).get(field) or "")
        excerpt = _located_excerpt(source, passage, query, hint=int(result.metadata.get("char_start") or 0))
        if excerpt:
            return field, excerpt
    return "", _unlocated_excerpt(passage, query)


def _attachment_candidate(
    data: _CandidateData,
    result: Any,
    *,
    rank: int,
    params: AnswerContextRequest,
) -> dict[str, Any]:
    """Build one attachment evidence candidate from a search result."""
    metadata = result.metadata
    uid = str(metadata.get("uid", ""))
    filename = _attachment_filename(metadata, result.text)
    record = _attachment_record_for_candidate(data, uid, filename, metadata)
    query = " ".join([params.question, *_truthy_strings(metadata.get("matched_query_queries"))])
    source_field, excerpt = _attachment_excerpt(record, result, query)
    snippet = excerpt.snippet
    if isinstance(record, dict):
        record = enrich_attachment_record(
            record,
            title=str(metadata.get("subject", "")),
            snippet=snippet,
        )
    evidence_profile = _attachment_evidence_profile(metadata, chunk_id=result.chunk_id, snippet=result.text)
    attachment_info = _attachment_info(metadata, record, filename, evidence_profile)
    provenance = _attachment_provenance(metadata, record, result, uid, filename, excerpt.start, excerpt.end)
    provenance.update(source_field=source_field, snippet_truncated=excerpt.truncated)
    return {
        **candidate_summary(
            metadata,
            result,
            rank=rank,
            uid=uid,
            snippet=snippet,
            match_reason=_match_reason(rank, params),
        ),
        "attachment": attachment_info,
        "snippet_truncated": excerpt.truncated,
        "provenance": provenance,
        "follow_up": {
            "tool": "email_deep_context",
            "uid": uid,
        },
    }


def _result_attachment(data: _CandidateData, result: Any, rank: int, params: Any, exact_wording: bool) -> dict[str, Any]:
    """Enrich a retrieved attachment with source identity, calibration, query-lane, and verification metadata."""
    metadata = result.metadata
    candidate = _attachment_candidate(data, result, rank=rank, params=params)
    attachment = as_dict(candidate.get("attachment"))
    uid = _text(metadata.get("uid"))
    source_type = _text(attachment.get("source_type_hint"), "attachment")
    candidate.update(
        source_id=f"{source_type}:{uid}:{_text(attachment.get('filename'), 'attachment')}",
        verification_status=_text(metadata.get("verification_status"), "attachment_reference"),
        exact_wording_requested=exact_wording,
        score_kind=_text(metadata.get("score_kind"), "semantic"),
        score_calibration=_text(metadata.get("score_calibration"), "calibrated"),
        result_key=_text(metadata.get("result_key")),
        matched_query_lanes=_truthy_strings(metadata.get("matched_query_lanes")),
        matched_query_queries=_truthy_strings(metadata.get("matched_query_queries")),
    )
    candidate["support_type"] = _support_type_for_result(result)
    return candidate


def _result_body(data: _CandidateData, result: Any, rank: int, params: Any, exact_wording: bool) -> dict[str, Any]:
    """Convert a retrieved body result into a provenance-aware, wording-sensitive answer candidate."""
    metadata = {**result.metadata, "evidence_mode": params.evidence_mode}
    uid = _text(metadata.get("uid"))
    queries = _truthy_strings(metadata.get("matched_query_queries"))
    excerpt, mode, source, verification, provenance = _provenance_for_candidate(
        data,
        uid,
        metadata=metadata,
        chunk_id=result.chunk_id,
        text=result.text,
        query=" ".join([params.question, *queries]),
    )
    segment = {key: provenance[key] for key in ("segment_type", "segment_ordinal") if "segment_type" in provenance}
    return {
        **segment,
        "quoted": provenance["quoted"],
        **candidate_summary(
            metadata,
            result,
            rank=rank,
            uid=uid,
            snippet=excerpt.snippet,
            match_reason=_match_reason(rank, params),
        ),
        "snippet_truncated": excerpt.truncated,
        "source_id": f"email:{uid}",
        "body_render_mode": mode,
        "body_render_source": source,
        "verification_status": verification,
        "exact_wording_requested": exact_wording,
        "provenance": provenance,
        "score_kind": metadata.get("score_kind", "semantic"),
        "score_calibration": metadata.get("score_calibration", "calibrated"),
        "result_key": metadata.get("result_key", ""),
        "matched_query_lanes": _truthy_strings(metadata.get("matched_query_lanes")),
        "matched_query_queries": queries,
        "support_type": _support_type_for_result(result),
        "follow_up": {"tool": "email_deep_context", "uid": uid},
    }


def _search_result_candidates(
    results: list[Any], data: _CandidateData, params: Any, exact_wording: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Preserve retrieval order while partitioning results into body and attachment candidates."""
    bodies: list[dict[str, Any]] = []
    attachments: list[dict[str, Any]] = []
    for rank, result in enumerate(results, start=1):
        if _is_attachment_result(result.metadata, chunk_id=result.chunk_id):
            attachments.append(_result_attachment(data, result, rank, params, exact_wording))
        else:
            bodies.append(_result_body(data, result, rank, params, exact_wording))
    return bodies, attachments


def build_initial_candidate_rows(
    *,
    results: list[Any],
    data: _CandidateData,
    params: Any,
    exact_wording: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert search results into payload candidates."""
    return _search_result_candidates(results, data, params, exact_wording)


__all__ = ["build_initial_candidate_rows", "preload_candidate_data"]
