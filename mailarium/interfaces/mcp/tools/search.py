"""Core MCP tools for email search, triage, archive inspection, and ingestion."""

from __future__ import annotations

import logging
import sqlite3
import zipfile
from typing import Any

from mailarium.interfaces.presentation import serialize_results
from mailarium.investigation.answer_context import build_answer_context_payload
from mailarium.model.message_formatting import format_triage_results
from mailarium.platform.repo_paths import normalize_local_path
from mailarium.retrieval.scan_session import search_unseen

from ..models.answer_context import EmailAnswerContextInput
from ..models.search import EmailIngestInput, EmailSearchStructuredInput, EmailTriageInput, ListSendersInput
from .utils import ToolDepsProto, json_error, json_response, run_exclusive_job, run_with_retriever, scan_response

logger = logging.getLogger(__name__)

_FILTER_FIELDS = [
    "sender",
    "subject",
    "folder",
    "cc",
    "to",
    "bcc",
    "has_attachments",
    "priority",
    "email_type",
    "date_from",
    "date_to",
    "min_score",
    "topic_id",
    "cluster_id",
    "category",
    "is_calendar",
    "attachment_name",
    "attachment_type",
    "scope",
]
_BOOL_FIELDS = ["rerank", "hybrid", "expand_query"]


def _build_search_kwargs(params: EmailSearchStructuredInput) -> dict[str, Any]:
    """Build search_filtered kwargs from structured input, skipping None values."""
    kwargs: dict = {"query": params.query, "top_k": params.top_k}
    for field in _FILTER_FIELDS:
        value = getattr(params, field)
        if value is not None:
            kwargs[field] = value
    for field in _BOOL_FIELDS:
        if getattr(params, field):
            kwargs[field] = True
    return kwargs


def _retrieval_diagnostics(debug: object) -> dict[str, Any]:
    """Project the stable public diagnostics fields from a retriever debug record."""
    if not isinstance(debug, dict) or not debug:
        return {}
    diagnostics: dict[str, Any] = {}
    _add_text_diagnostics(debug, diagnostics)
    _add_expansion_diagnostics(debug, diagnostics)
    _add_semantic_filter_diagnostics(debug, diagnostics)
    _add_nested_diagnostics(debug, diagnostics)
    return diagnostics


def _add_text_diagnostics(debug: dict[str, Any], diagnostics: dict[str, Any]) -> None:
    """Copy populated string diagnostics from a retriever debug record."""
    text_fields = (
        "original_query",
        "executed_query",
        "query_expansion_status",
        "query_expansion_error_type",
        "query_expansion_error",
        "query_expansion_suffix",
        "semantic_filter_status",
    )
    for field in text_fields:
        value = str(debug.get(field) or "").strip()
        if value:
            diagnostics[field] = value


def _add_expansion_diagnostics(debug: dict[str, Any], diagnostics: dict[str, Any]) -> None:
    """Copy query-expansion flags when the retriever reported them."""
    for field in ("expand_query_requested", "used_query_expansion"):
        if field in debug:
            diagnostics[field] = bool(debug[field])


def _add_semantic_filter_diagnostics(debug: dict[str, Any], diagnostics: dict[str, Any]) -> None:
    """Copy semantic-filter counts and errors, and whether the filters may have left matches out."""
    if debug.get("results_may_be_incomplete"):
        diagnostics["results_may_be_incomplete"] = True
    if "semantic_filter_uid_count" in debug:
        diagnostics["semantic_filter_uid_count"] = int(debug.get("semantic_filter_uid_count") or 0)
    errors = debug.get("semantic_filter_errors")
    if isinstance(errors, list) and errors:
        diagnostics["semantic_filter_errors"] = errors


def _add_nested_diagnostics(debug: dict[str, Any], diagnostics: dict[str, Any]) -> None:
    """Copy nested policy and fusion diagnostics without exposing mutable records."""
    policy = debug.get("retrieval_policy")
    if isinstance(policy, dict):
        diagnostics["retrieval_policy"] = dict(policy)
    fusion = debug.get("fusion")
    if isinstance(fusion, dict):
        diagnostics["fusion"] = dict(fusion)


def _structured_filters(params: EmailSearchStructuredInput) -> dict[str, Any]:
    """Return every structured-search filter, including explicit false values."""
    output_order = (
        "sender",
        "subject",
        "folder",
        "cc",
        "to",
        "bcc",
        "has_attachments",
        "priority",
        "email_type",
        "date_from",
        "date_to",
        "min_score",
        "rerank",
        "hybrid",
        "topic_id",
        "cluster_id",
        "expand_query",
        "attachment_name",
        "attachment_type",
        "category",
        "is_calendar",
        "scope",
    )
    return {field: getattr(params, field) for field in output_order}


async def _answer_context(deps: ToolDepsProto, params: EmailAnswerContextInput) -> str:
    payload = await build_answer_context_payload(deps, params)
    # A missing archive arrives from the offload as the ready-made error response.
    return payload if isinstance(payload, str) else json_response(payload)


async def _list_senders(deps: ToolDepsProto, params: ListSendersInput) -> str:
    def _run() -> str:
        r = deps.get_retriever()
        senders = r.list_senders(limit=params.limit)
        payload: dict[str, Any] = {
            "count": len(senders),
            "senders": senders,
        }
        if not senders:
            payload["message"] = "No senders found. The archive may be empty."
        return json_response(payload)

    return await deps.offload(_run)


async def _stats(deps: ToolDepsProto) -> str:
    return await run_with_retriever(deps, lambda r: json_response(r.stats()))


async def _search_structured(deps: ToolDepsProto, params: EmailSearchStructuredInput) -> str:
    def _run() -> str:
        from mailarium.platform.settings import get_settings

        settings = get_settings()
        r = deps.get_retriever()
        effective_top_k = min(params.top_k, settings.mcp_max_search_results)
        search_kwargs = _build_search_kwargs(params)
        results, scan_meta = search_unseen(
            params.scan_id, effective_top_k, lambda limit: r.search_filtered(**{**search_kwargs, "top_k": limit})
        )
        payload = serialize_results(r.settings, params.query, results)
        diagnostics = _retrieval_diagnostics(getattr(r, "last_search_debug", getattr(r, "_last_search_debug", None)))
        if diagnostics:
            payload["retrieval_diagnostics"] = diagnostics
        payload["top_k"] = effective_top_k
        payload["filters"] = _structured_filters(params)
        payload["model"] = settings.embedding_model
        if scan_meta:
            payload["_scan"] = scan_meta
        if effective_top_k < params.top_k:
            payload["_capped"] = {
                "requested": params.top_k,
                "effective": effective_top_k,
                "profile": settings.mcp_model_profile,
            }
        return scan_response(params.scan_id, payload, results)

    return await deps.offload(_run)


async def _list_folders(deps: ToolDepsProto) -> str:
    def _run() -> str:
        r = deps.get_retriever()
        folders = r.list_folders()
        payload: dict[str, Any] = {
            "count": len(folders),
            "folders": folders,
        }
        if not folders:
            payload["message"] = "No folders found. The archive may be empty."
        return json_response(payload)

    return await deps.offload(_run)


async def _ingest(deps: ToolDepsProto, params: EmailIngestInput) -> str:
    def _run() -> str:
        from mailarium.ingestion import ingest_archive

        active_vector, active_sqlite = deps.resolved_runtime_paths()
        try:
            stats = ingest_archive(
                olm_path=params.olm_path,
                vector_index_path=params.vector_index_path or active_vector,
                sqlite_path=params.sqlite_path or active_sqlite,
                batch_size=params.batch_size,
                max_emails=params.max_emails,
                dry_run=params.dry_run,
                extract_attachments=params.extract_attachments,
                extract_entities=params.extract_entities,
                embed_images=params.embed_images,
                incremental=params.incremental,
                timing=params.timing,
            )
        except FileNotFoundError:
            return json_error(f"OLM file not found: {params.olm_path}")
        except (ValueError, zipfile.BadZipFile, sqlite3.OperationalError) as exc:  # a path, setting, file or lock problem
            return json_error(f"Ingestion failed: {type(exc).__name__}: {exc}")
        except Exception as exc:  # the text may quote hostile mail, so it goes to the log only
            logger.warning("Ingestion failed", exc_info=True)
            return json_error(f"Ingestion failed: {type(exc).__name__}. The server log has the details.")

        payload: dict[str, Any] = dict(stats)

        # Invalidate cached singletons only when ingestion targeted the active
        # runtime archive. Ingesting into an alternate archive is explicit and
        # does not silently retarget future searches in this server process.
        if params.dry_run:
            payload["ingest_archive_status"] = "dry_run"
        else:
            active_vector_index_path, active_sqlite_path = deps.resolved_runtime_paths()
            target_vector_index_path = params.vector_index_path or active_vector_index_path
            target_sqlite_path = params.sqlite_path or active_sqlite_path
            # SQLite is the source of truth: writing it changes the active archive wherever the vectors go.
            target_is_active_archive = normalize_local_path(target_sqlite_path, field_name="sqlite_path") == normalize_local_path(
                active_sqlite_path, field_name="sqlite_path"
            )
            if target_is_active_archive:
                invalidate_mcp_singletons(deps)
                payload["ingest_archive_status"] = "active_archive_updated"
            else:
                payload["ingest_archive_status"] = "inactive_target_success"
                payload["runtime_archive_unchanged"] = True
                payload["searches_continue_against_active_archive"] = True
                payload["active_archive_switch_required"] = True
                payload["active_archive"] = {
                    "vector_index_path": active_vector_index_path,
                    "sqlite_path": active_sqlite_path,
                }
                payload["ingest_target_archive"] = {
                    "vector_index_path": target_vector_index_path,
                    "sqlite_path": target_sqlite_path,
                }

        return json_response(payload)

    return await run_exclusive_job(deps, _run)


def invalidate_mcp_singletons(deps: ToolDepsProto) -> None:
    """Reset every archive-backed singleton after archive mutations.

    The retriever caches BM25/sparse indices, query embeddings, and the
    USearch vector index collection reference. After ingest or maintenance writes these
    caches are stale. Re-creating the singletons forces a fresh load.
    """
    deps.reset_runtime_clients()


def _archive_stats_hint(retriever: Any) -> dict[str, Any]:
    """Compact archive overview for triage results (total emails, date range, senders)."""
    try:
        s = retriever.stats()
        dr = s.get("date_range", {})
        return {
            "total_emails": s.get("total_emails", 0),
            "date_range": f"{dr.get('earliest', '?')} to {dr.get('latest', '?')}",
            "unique_senders": s.get("unique_senders", 0),
        }
    except Exception:
        return {}


async def _triage(deps: ToolDepsProto, params: EmailTriageInput) -> str:
    return await deps.offload(lambda: _run_triage(deps, params))


def _triage_search_kwargs(params: EmailTriageInput, top_k: int) -> dict[str, Any]:
    """Translate populated triage filters into retriever arguments and preserve explicit scope controls."""
    kwargs: dict[str, Any] = {"query": params.query, "top_k": top_k, "expand_query": True}
    for field in ("sender", "date_from", "date_to", "folder"):
        value = getattr(params, field)
        if value is not None and value != "":
            kwargs[field] = value
    if params.has_attachments is not None:
        kwargs["has_attachments"] = params.has_attachments
    if params.hybrid:
        kwargs["hybrid"] = True
    if params.scope is not None:
        kwargs["scope"] = params.scope
    return kwargs


def _run_triage(deps: ToolDepsProto, params: EmailTriageInput) -> str:
    """Bound triage retrieval by settings, apply optional scan filtering, and serialize archive diagnostics."""
    from mailarium.platform.settings import get_settings

    settings = get_settings()
    retriever = deps.get_retriever()
    effective_top_k = min(params.top_k, settings.mcp_max_triage_results)
    results, scan_meta = search_unseen(
        params.scan_id, effective_top_k, lambda limit: retriever.search_filtered(**_triage_search_kwargs(params, limit))
    )
    triage = format_triage_results(results, preview_chars=params.preview_chars)
    payload: dict[str, Any] = {
        "query": params.query,
        "count": len(triage),
        "archive": _archive_stats_hint(retriever),
        "results": triage,
    }
    _add_triage_metadata(payload, retriever, scan_meta, params.top_k, effective_top_k, settings.mcp_model_profile)
    return scan_response(params.scan_id, payload)


def _add_triage_metadata(
    payload: dict[str, Any], retriever: Any, scan_meta: Any, requested_top_k: int, effective_top_k: int, profile: str
) -> None:
    """Attach retrieval diagnostics and scan/cap metadata to a triage response."""
    diagnostics = _retrieval_diagnostics(getattr(retriever, "last_search_debug", getattr(retriever, "_last_search_debug", None)))
    if diagnostics:
        payload["retrieval_diagnostics"] = diagnostics
    if scan_meta:
        payload["_scan"] = scan_meta
    if effective_top_k < requested_top_k:
        payload["_capped"] = {"requested": requested_top_k, "effective": effective_top_k, "profile": profile}


def register(mcp_instance: Any, deps: ToolDepsProto) -> None:
    """Register core search tools bound to ``deps``."""
    ann = deps.tool_annotations
    # email_search removed - subsumed by email_search_structured (no filters = same)

    @mcp_instance.tool(name="email_list_senders", annotations=ann("List Email Senders"))
    async def email_list_senders(params: ListSendersInput) -> str:
        """List all unique senders in the email archive, sorted by frequency.

        Useful for discovering who is in the archive before searching for
        specific conversations. Returns sender name, email, and message count.
        """
        return await _list_senders(deps, params)

    @mcp_instance.tool(name="email_stats", annotations=ann("Email Archive Stats"))
    async def email_stats() -> str:
        """Get statistics about the email archive.

        Returns total email count, date range, number of unique senders,
        and folder distribution. Useful for understanding the scope of the
        archive before searching.
        """
        return await _stats(deps)

    @mcp_instance.tool(name="email_answer_context", annotations=deps.scan_annotations("Question-to-Evidence Context"))
    async def email_answer_context(params: EmailAnswerContextInput) -> str:
        """Build an answer-oriented evidence bundle for a natural-language question."""
        return await _answer_context(deps, params)

    @mcp_instance.tool(name="email_search_structured", annotations=deps.scan_annotations("Search Emails (Structured JSON)"))
    async def email_search_structured(params: EmailSearchStructuredInput) -> str:
        """Combine semantic retrieval with metadata filters in one search request.

        Supports filters: sender, date range, folder, to, cc, bcc, attachments,
        priority, topic, cluster. Returns structured JSON. Also supports reranking,
        hybrid BM25 search, and query expansion.
        """
        return await _search_structured(deps, params)

    @mcp_instance.tool(name="email_list_folders", annotations=ann("List Email Folders"))
    async def email_list_folders() -> str:
        """List all folders in the email archive with email counts.

        Returns a sorted list of folder names and the number of emails in each.
        Useful for understanding archive structure before scoping a search.
        """
        return await _list_folders(deps)

    @mcp_instance.tool(name="email_ingest", annotations=deps.idempotent_write_annotations("Ingest Email Archive"))
    async def email_ingest(params: EmailIngestInput) -> str:
        """Ingest an Outlook .olm export into the email vector database.

        Parses the archive, chunks each email, embeds the chunks, and stores
        them in USearch vector index. Already-indexed emails are skipped automatically.
        """
        return await _ingest(deps, params)

    # email_search_thread removed - subsumed by email_thread_lookup in threads.py
    @mcp_instance.tool(name="email_triage", annotations=deps.scan_annotations("Fast Triage Scan"))
    async def email_triage(params: EmailTriageInput) -> str:
        """Fast triage scan: ultra-compact results, high recall, up to 100 emails.

        Returns minimal JSON per result (uid, sender, date, subject, score, preview).
        Always uses query expansion for maximum recall. Issue 3-5 triage calls
        with different queries in one message for pseudo-parallel scanning.
        """
        return await _triage(deps, params)
