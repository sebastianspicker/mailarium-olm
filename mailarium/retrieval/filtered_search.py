"""Plan and execute filtered searches with expansion, hybrid recall, and reranking."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .limits import DEDUP_OVERFETCH, FILTER_OVERFETCH, MAX_FETCH_SIZE, MAX_TOP_K, RERANK_OVERFETCH
from .models import SearchPlan, SearchResponse
from .result_filters import SearchFilters, _deduplicate_by_email, _normalize_filter
from .retrieval_policy import RetrievalPolicy, apply_scope_context, resolve_retrieval_policy

if TYPE_CHECKING:
    from mailarium.platform.settings import Settings

    from .diagnostics import SearchDiagnostics
    from .filter_resolution import FilterResolver, MatchingMessages
    from .hybrid import HybridFusion
    from .models import SearchRequest, SearchResult
    from .query_expansion import QueryExpansion
    from .reranking import ResultReranker
    from .semantic_filters import SemanticFilterResolver
    from .semantic_search import SemanticSearch
    from .visibility import ResultVisibility

# An unfiltered search only refetches to replace further chunks of emails it already found.
_MAX_UNFILTERED_ATTEMPTS = 6


@dataclass(frozen=True, slots=True)
class _PreparedSearchDebugContext:
    """Carry expansion and semantic-filter diagnostics as one value."""

    semantic_requested: bool
    semantic_errors: list[dict]
    allowed_uids: set[str] | None
    normalized_query: str
    expansion_debug: dict[str, Any]
    expansion_suffix: str
    expansion_status: str


class FilteredSearch:
    """Turn one ``SearchRequest`` into deduplicated, filtered, optionally reranked results."""

    def __init__(
        self,
        *,
        settings: Settings,
        semantic_search: SemanticSearch,
        hybrid: HybridFusion,
        reranker: ResultReranker,
        visibility: ResultVisibility,
        semantic_filters: SemanticFilterResolver,
        filter_resolver: FilterResolver,
        expansion: QueryExpansion,
        diagnostics: SearchDiagnostics,
    ) -> None:
        """Compose the candidate, filtering, and diagnostics collaborators for one engine."""
        self._settings = settings
        self._semantic_search = semantic_search
        self._hybrid = hybrid
        self._reranker = reranker
        self._visibility = visibility
        self._semantic_filters = semantic_filters
        self._filter_resolver = filter_resolver
        self._expansion = expansion
        self._diagnostics = diagnostics

    def execute(self, request: SearchRequest) -> SearchResponse:
        """Execute one typed request and return immutable results plus diagnostics."""
        plan, filters = self._prepare(request)
        if plan is None:
            return SearchResponse(results=(), diagnostics=copy.deepcopy(self._diagnostics.search_debug))
        results = self._execute(plan, filters)
        return SearchResponse(results=tuple(results), diagnostics=copy.deepcopy(self._diagnostics.search_debug))

    def _prepare(self, request: SearchRequest) -> tuple[SearchPlan | None, SearchFilters]:
        """Normalize filtered-search inputs and derive an execution plan."""
        semantic_filter_requested = request.topic_id is not None or request.cluster_id is not None
        retrieval_policy = resolve_retrieval_policy(request.query, self._expansion.resolve_scope(request.scope))
        allowed_uids = self._semantic_filters.allowed_uids(topic_id=request.topic_id, cluster_id=request.cluster_id)
        semantic_filter_errors = list(self._diagnostics.semantic_filter_errors or [])
        failure = self._semantic_filter_failure(request, retrieval_policy, allowed_uids, semantic_filter_errors)
        if failure is not None:
            return failure
        normalized_query, expansion_debug, expansion_suffix, expansion_status = self._expanded_query_state(
            request, retrieval_policy
        )
        filters = _normalized_filters(request, allowed_uids)
        _validate_filtered_search(top_k=request.top_k, min_score=request.min_score, filters=filters)
        plan = _build_search_plan(
            self._settings,
            apply_scope_context(normalized_query, retrieval_policy.scope),
            normalized_query,
            request.top_k,
            filters,
            rerank=request.rerank,
            hybrid=request.hybrid,
            retrieval_policy=retrieval_policy,
        )
        self._record_prepared_search_debug(
            request,
            plan,
            filters,
            retrieval_policy,
            _PreparedSearchDebugContext(
                semantic_requested=semantic_filter_requested,
                semantic_errors=semantic_filter_errors,
                allowed_uids=allowed_uids,
                normalized_query=normalized_query,
                expansion_debug=expansion_debug,
                expansion_suffix=expansion_suffix,
                expansion_status=expansion_status,
            ),
        )
        return plan, filters

    def _semantic_filter_failure(
        self,
        request: SearchRequest,
        retrieval_policy: RetrievalPolicy,
        allowed_uids: set[str] | None,
        errors: list[dict],
    ) -> tuple[SearchPlan | None, SearchFilters] | None:
        requested = request.topic_id is not None or request.cluster_id is not None
        if requested and allowed_uids is None and not errors:
            errors.append(
                {
                    "filter": "topic_or_cluster",
                    "value": {"topic_id": request.topic_id, "cluster_id": request.cluster_id},
                    "error_type": "SemanticFilterUnavailable",
                    "message": "SQLite email database is not available for semantic filter resolution.",
                }
            )
        if not requested or (not errors and allowed_uids):
            return None
        self._diagnostics.set_search_debug(_semantic_failure_debug(request, retrieval_policy, errors))
        return None, _empty_semantic_filter_filters(
            has_attachments=request.has_attachments,
            priority=request.priority,
            min_score=request.min_score,
            is_calendar=request.is_calendar,
        )

    def _expanded_query_state(
        self,
        request: SearchRequest,
        retrieval_policy: RetrievalPolicy,
    ) -> tuple[str, dict, str, str]:
        """Expand the query and retain the exact diagnostic state used by callers."""
        normalized = (
            self._expansion.expand(request.query, scope=retrieval_policy.scope)
            if request.expand_query and request.query
            else request.query
        )
        debug = dict(self._diagnostics.query_expansion or {}) if request.expand_query else {}
        suffix = (
            normalized[len(request.query) :].strip()
            if normalized != request.query and normalized.startswith(request.query)
            else ""
        )
        status = str(debug.get("query_expansion_status") or "").strip() or (
            "expanded" if normalized != request.query else "unchanged"
        )
        return normalized, debug, suffix, status if request.expand_query else "not_requested"

    def _record_prepared_search_debug(
        self,
        request: SearchRequest,
        plan: SearchPlan,
        filters: SearchFilters,
        retrieval_policy: RetrievalPolicy,
        context: _PreparedSearchDebugContext,
    ) -> None:
        """Persist the normalized search plan for diagnostics before retrieval begins."""
        debug = {
            "original_query": request.query,
            "executed_query": plan.query,
            "used_query_expansion": context.normalized_query != request.query,
            "query_expansion_status": context.expansion_status,
            "query_expansion_error_type": str(context.expansion_debug.get("query_expansion_error_type") or ""),
            "query_expansion_error": str(context.expansion_debug.get("query_expansion_error") or ""),
            "query_expansion_suffix": context.expansion_suffix,
            "expand_query_requested": bool(request.expand_query),
            "use_hybrid": bool(plan.use_hybrid),
            "use_rerank": bool(plan.use_rerank),
            "top_k": int(request.top_k),
            "fetch_size": int(plan.fetch_size),
            "retrieval_policy": retrieval_policy.to_dict(),
            "semantic_filter_status": "matched" if context.semantic_requested else "not_requested",
            "semantic_filter_errors": context.semantic_errors,
            "semantic_filter_uid_count": len(context.allowed_uids or set()),
            "filter_summary": {
                "has_filters": bool(filters.has_filters),
                "topic_or_cluster_constrained": context.allowed_uids is not None,
                "semantic_filter_error": bool(context.semantic_errors),
                "attachment_filter": bool(filters.attachment_name or filters.attachment_type),
            },
        }
        self._diagnostics.set_search_debug(debug)

    def _execute(self, plan: SearchPlan, filters: SearchFilters) -> list[SearchResult]:
        """Collect enough matching emails, then rerank and cut them to the requested limit."""
        matches = self._matching_emails(plan, filters)
        if plan.use_rerank and matches:
            matches = self._reranker.rerank(plan.query, matches, plan.top_k)
            if filters.min_score is not None:
                matches = [result for result in matches if (1.0 - result.distance) >= filters.min_score]
        return matches[: plan.top_k]

    def _matching_emails(self, plan: SearchPlan, filters: SearchFilters) -> list[SearchResult]:
        """Fetch, filter, and deduplicate candidates until the requested result limit is met.

        When the first batch leaves a filtered search short, the filters are resolved to message ids, and only those
        messages are ranked from then on. Filters that cannot be resolved keep widening the ranked batch.
        """
        fetch_size = plan.fetch_size
        matching: MatchingMessages | None = None
        attempt = 1
        while True:
            candidates, exhausted = self._collect_candidates(plan, fetch_size, matching)
            deduped = _deduplicate_by_email(filters.apply(self._visibility.visible(candidates), use_rerank=plan.use_rerank))
            if len(deduped) >= plan.top_k or exhausted or _below_min_score(plan, filters, candidates):
                return deduped
            if attempt == 1:
                matching = self._filter_resolver.resolve(filters, with_chunk_ids=plan.use_hybrid)
            if matching is None or attempt > 1:
                if fetch_size >= MAX_FETCH_SIZE or (not filters.has_filters and attempt >= _MAX_UNFILTERED_ATTEMPTS):
                    self._diagnostics.record_search_debug("results_may_be_incomplete", True)
                    return deduped
                fetch_size = min(fetch_size * 2, MAX_FETCH_SIZE)
            attempt += 1

    def _collect_candidates(
        self,
        plan: SearchPlan,
        fetch_size: int,
        matching: MatchingMessages | None,
    ) -> tuple[list[SearchResult], bool]:
        """Collect text and image candidates, optionally merged with keyword results, and whether there are no more."""
        candidates, exhausted = self._semantic_search.candidates(
            plan.query, fetch_size, where=matching.where if matching else None
        )
        if plan.use_hybrid:
            candidates = self._hybrid.merge(
                plan.lexical_query,
                candidates,
                fetch_size,
                retrieval_policy=plan.retrieval_policy,
                allowed_ids=matching.chunk_ids if matching else None,
            )
        return candidates, exhausted


def _below_min_score(plan: SearchPlan, filters: SearchFilters, candidates: list[SearchResult]) -> bool:
    """Report that the ranked batch already reaches below ``min_score``, so a larger one adds no match."""
    if filters.min_score is None or plan.use_rerank or plan.use_hybrid:
        return False
    # Image rows have no comparable score and are exempt from min_score, so a larger batch may add some.
    return all(row.score_calibration == "calibrated" for row in candidates) and any(
        row.score < filters.min_score for row in candidates
    )


def _semantic_failure_debug(
    request: SearchRequest,
    retrieval_policy: RetrievalPolicy,
    errors: list[dict],
) -> dict:
    """Create stable debug data for a failed or empty semantic filter resolution."""
    debug = {
        "original_query": request.query,
        "executed_query": apply_scope_context(request.query, retrieval_policy.scope),
        "used_query_expansion": False,
        "query_expansion_suffix": "",
        "expand_query_requested": bool(request.expand_query),
        "use_hybrid": False,
        "use_rerank": False,
        "top_k": int(request.top_k),
        "fetch_size": 0,
        "retrieval_policy": retrieval_policy.to_dict(),
        "semantic_filter_status": "error" if errors else "empty",
        "semantic_filter_errors": errors,
        "semantic_filter_uid_count": 0,
        "filter_summary": {
            "has_filters": True,
            "topic_or_cluster_constrained": True,
            "semantic_filter_error": bool(errors),
            "attachment_filter": bool(request.attachment_name or request.attachment_type),
        },
    }
    return debug


def _empty_semantic_filter_filters(
    *,
    has_attachments: bool | None,
    priority: int | None,
    min_score: float | None,
    is_calendar: bool | None,
) -> SearchFilters:
    return SearchFilters(
        sender=None,
        date_from=None,
        date_to=None,
        subject=None,
        folder=None,
        cc=None,
        to=None,
        bcc=None,
        has_attachments=has_attachments,
        priority=priority,
        min_score=min_score,
        email_type=None,
        allowed_uids=None,
        category=None,
        is_calendar=is_calendar,
        attachment_name=None,
        attachment_type=None,
    )


def _normalized_filters(request: SearchRequest, allowed_uids: set[str] | None) -> SearchFilters:
    """Normalize all text fields into the immutable runtime filter state."""
    return SearchFilters(
        sender=_normalize_filter(request.sender),
        date_from=_normalize_filter(request.date_from),
        date_to=_normalize_filter(request.date_to),
        subject=_normalize_filter(request.subject),
        folder=_normalize_filter(request.folder),
        cc=_normalize_filter(request.cc),
        to=_normalize_filter(request.to),
        bcc=_normalize_filter(request.bcc),
        has_attachments=request.has_attachments,
        priority=request.priority,
        min_score=request.min_score,
        email_type=(_normalize_filter(request.email_type) or "").lower() or None,
        allowed_uids=allowed_uids,
        category=_normalize_filter(request.category),
        is_calendar=request.is_calendar,
        attachment_name=_normalize_filter(request.attachment_name),
        attachment_type=_normalize_filter(request.attachment_type),
    )


def _validate_filtered_search(*, top_k: int, min_score: float | None, filters: SearchFilters) -> None:
    """Validate normalized filtered-search inputs."""
    if top_k <= 0:
        raise ValueError("top_k must be a positive integer.")
    if top_k > MAX_TOP_K:
        raise ValueError(f"top_k must be <= {MAX_TOP_K}.")
    if min_score is not None and not (0.0 <= min_score <= 1.0):
        raise ValueError("min_score must be between 0.0 and 1.0.")
    if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
        raise ValueError(f"date_from ({filters.date_from}) must be <= date_to ({filters.date_to}).")


def _build_search_plan(
    settings: Settings,
    query: str,
    lexical_query: str,
    top_k: int,
    filters: SearchFilters,
    *,
    rerank: bool,
    hybrid: bool,
    retrieval_policy: RetrievalPolicy,
) -> SearchPlan:
    """Choose rerank and hybrid stages and the overfetch size for one request."""
    use_rerank = rerank or settings.rerank_enabled
    use_hybrid = hybrid or settings.hybrid_enabled
    rerank_multiplier = RERANK_OVERFETCH if use_rerank else 1
    multiplier = (FILTER_OVERFETCH if filters.has_filters else 1) * DEDUP_OVERFETCH * rerank_multiplier
    fetch_size = max(top_k * multiplier, top_k)
    return SearchPlan(
        query=query,
        lexical_query=lexical_query,
        top_k=top_k,
        use_rerank=use_rerank,
        use_hybrid=use_hybrid,
        fetch_size=fetch_size,
        retrieval_policy=retrieval_policy,
    )
