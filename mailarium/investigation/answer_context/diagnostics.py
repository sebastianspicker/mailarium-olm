"""Retrieval diagnostics shaping for answer-context payloads."""

from __future__ import annotations

from typing import Any

from mailarium.model.data_shapes import as_dict

from .text import _nonblank_strings, _text


def _lane_diagnostic(item: dict[str, Any]) -> dict[str, Any]:
    """Project internal lane execution data onto the stable public diagnostics schema."""
    return {
        "lane_id": _text(item.get("lane_id")),
        "query": _text(item.get("query")),
        "executed_query": _text(item.get("executed_query")),
        "result_count": int(item.get("result_count") or 0),
        "used_query_expansion": bool(item.get("used_query_expansion")),
        "scan_id": _text(item.get("scan_id")),
        "excluded_count": int(item.get("excluded_count") or 0),
        "search_top_k": int(item.get("search_top_k") or 0),
        "segment_search_error": bool(item.get("segment_search_error")),
        "new_key_count": int(item.get("new_key_count") or 0),
        "expansion_terms": _nonblank_strings(item.get("expansion_terms")),
        "recovered_expansion_terms": _nonblank_strings(item.get("recovered_expansion_terms")),
        "recovered_expansion_key_count": int(item.get("recovered_expansion_key_count") or 0),
    }


def _attach_query_diagnostics(payload: dict[str, Any], context: dict[str, Any], debug: dict[str, Any]) -> None:
    """Apply query diagnostics while retaining source diagnostics."""
    original = _text(context.get("original_query") or debug.get("original_query")).strip()
    executed = _text(context.get("executed_query") or debug.get("executed_query")).strip()
    suffix = _text(debug.get("query_expansion_suffix")).strip()
    if original:
        payload["original_query"] = original
    if executed:
        payload["executed_query"] = executed
    if executed and executed != original:
        payload["query_changed"] = True
    if suffix:
        payload["query_expansion_suffix"] = suffix


def _retrieval_diagnostics(
    retriever: Any,
    *,
    candidate_count: int,
    attachment_candidate_count: int,
    lane_diagnostics: list[dict[str, Any]] | None = None,
    retrieval_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return visible retrieval diagnostics for answer-context callers."""
    debug = as_dict(getattr(retriever, "last_search_debug", getattr(retriever, "_last_search_debug", None)))
    policy = as_dict(debug.get("retrieval_policy"))
    fusion = as_dict(debug.get("fusion"))
    payload: dict[str, Any] = {
        "used_query_expansion": bool(debug.get("used_query_expansion")),
        "expand_query_requested": bool(debug.get("expand_query_requested")),
        "use_hybrid": bool(debug.get("use_hybrid")),
        "use_rerank": bool(debug.get("use_rerank")),
        "fetch_size": int(debug.get("fetch_size") or 0),
        "result_mix": {
            "body_candidates": candidate_count,
            "attachment_candidates": attachment_candidate_count,
            "total_candidates": candidate_count + attachment_candidate_count,
        },
    }
    if policy:
        payload["retrieval_policy"] = policy
    if fusion:
        payload["fusion"] = fusion
    context = as_dict(retrieval_context)
    _attach_query_diagnostics(payload, context, debug)
    if any(item.get("results_may_be_incomplete") for item in lane_diagnostics or [debug]):
        payload["results_may_be_incomplete"] = True
    if lane_diagnostics:
        payload["query_lane_count"] = len(lane_diagnostics)
        payload["query_lanes"] = [_lane_diagnostic(item) for item in lane_diagnostics if isinstance(item, dict)]
    return payload


def _copy_if_truthy(source: dict[str, Any], target: dict[str, Any], keys: tuple[str, ...]) -> None:
    """Copy selected diagnostic fields only when their values carry useful information."""
    for key in keys:
        if source.get(key):
            target[key] = source[key]


def _public_retrieval_diagnostics(retrieval_diagnostics: dict[str, Any], *, compact_search: bool) -> dict[str, Any]:
    """Return a budget-safe retrieval diagnostics payload for answer-context output."""
    payload: dict[str, Any] = {
        "used_query_expansion": bool(retrieval_diagnostics.get("used_query_expansion")),
        "use_hybrid": bool(retrieval_diagnostics.get("use_hybrid")),
    }
    policy = as_dict(retrieval_diagnostics.get("retrieval_policy"))
    if policy:
        payload["retrieval_policy"] = policy
    fusion = as_dict(retrieval_diagnostics.get("fusion"))
    if fusion and not compact_search:
        payload["fusion"] = fusion
    keys = (
        "query_lane_count",
        "query_lanes",
        "original_query",
        "executed_query",
        "query_expansion_suffix",
        "results_may_be_incomplete",
    )
    _copy_if_truthy(retrieval_diagnostics, payload, keys)
    if not compact_search:
        _copy_if_truthy(retrieval_diagnostics, payload, ("expand_query_requested", "use_rerank", "fetch_size", "query_changed"))
    failure = _text(retrieval_diagnostics.get("suspected_failure_mode"))
    if failure:
        payload["suspected_failure_mode"] = failure
        if not compact_search:
            payload["review_note"] = _text(retrieval_diagnostics.get("review_note"))
    return payload
