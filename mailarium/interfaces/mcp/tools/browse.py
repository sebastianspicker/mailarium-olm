"""Email browsing and export MCP tools."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from mailarium.investigation.formatting import resolve_body_for_render, weak_message_semantics
from mailarium.model.message_formatting import truncate_body
from mailarium.platform.settings import get_settings

from ..models.search import BrowseInput, EmailDeepContextInput, EmailExportInput
from .utils import ToolDepsProto, json_error, json_response, run_with_db

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

logger = logging.getLogger(__name__)

_DEEP_CONTEXT_EMAIL_FIELDS = {
    "uid",
    "message_id",
    "subject",
    "sender_name",
    "sender_email",
    "date",
    "folder",
    "email_type",
    "has_attachments",
    "attachment_count",
    "priority",
    "is_read",
    "conversation_id",
    "in_reply_to",
    "base_subject",
    "body_length",
    "body_text",
    "body_render_mode",
    "body_render_source",
    "thread_topic",
    "inference_classification",
    "is_calendar_message",
    "detected_language",
    "sentiment_label",
    "sentiment_score",
    "content_sha256",
    "body_kind",
    "body_empty_reason",
    "recovery_strategy",
    "recovery_confidence",
    "normalized_body_source",
    "body_normalization_version",
    "to",
    "cc",
    "bcc",
    "categories",
    "references",
    "attachments",
}


def _thread_graph_for_email(email: dict[str, Any]) -> dict[str, Any]:
    """Return canonical vs inferred thread graph fields for one email."""
    canonical = _canonical_thread_graph(email)
    inferred = _inferred_thread_graph(email)
    return {"canonical": canonical, "inferred": inferred}


def _canonical_thread_graph(email: dict[str, Any]) -> dict[str, Any]:
    """Expose canonical conversation, reply, and reference links with an explicit link-presence flag."""
    references = _email_references(email)
    canonical: dict[str, Any] = {
        "conversation_id": str(email.get("conversation_id") or ""),
        "in_reply_to": str(email.get("in_reply_to") or ""),
        "references": [str(reference) for reference in references if reference],
    }
    canonical["has_thread_links"] = bool(canonical["conversation_id"] or canonical["in_reply_to"] or canonical["references"])
    return canonical


def _email_references(email: dict[str, Any]) -> list[Any]:
    """Decode stored reference JSON defensively and return only list-shaped message references."""
    references = email.get("references") or []
    if not references and email.get("references_json"):
        try:
            references = json.loads(str(email.get("references_json") or "[]"))
        except json.JSONDecodeError:
            references = []
    if not isinstance(references, list):
        return []
    return references


def _inferred_thread_graph(email: dict[str, Any]) -> dict[str, Any]:
    """Expose inferred parent, thread, reason, and confidence fields with an explicit link-presence flag."""
    inferred: dict[str, Any] = {
        "parent_uid": str(email.get("inferred_parent_uid") or ""),
        "thread_id": str(email.get("inferred_thread_id") or ""),
        "reason": str(email.get("inferred_match_reason") or ""),
        "confidence": float(email.get("inferred_match_confidence") or 0.0),
    }
    inferred["has_parent_link"] = bool(inferred["parent_uid"] or inferred["thread_id"])
    return inferred


def _compact_email_for_deep_context(email: dict[str, Any]) -> dict[str, Any]:
    """Return a stable email payload without giant raw-body fields."""
    return {key: email.get(key) for key in _DEEP_CONTEXT_EMAIL_FIELDS if key in email}


def _estimated_json_chars(payload: dict[str, Any]) -> int:
    """Measure the compact JSON as it will be sent, for response-budget decisions."""
    return len(json.dumps(payload, default=str, separators=(",", ":")))


def _trim_text(value: Any, max_chars: int) -> str:
    """Truncate text to the requested limit while reserving room for an ellipsis."""
    collapsed = str(value or "")
    if len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 3:
        return collapsed[:max_chars]
    return collapsed[: max_chars - 3].rstrip() + "..."


def _compact_deep_context_payload(payload: dict[str, Any], *, budget: int) -> dict[str, Any]:
    """Drop low-priority deep-context sidecars before the generic JSON budget guard runs."""
    if budget <= 0 or _estimated_json_chars(payload) <= budget:
        return payload
    compacted = json.loads(json.dumps(payload, default=str))
    email = compacted.get("email")
    _compact_email_body_metadata(email)
    _compact_conversation_debug(compacted.get("conversation_debug"))
    if _estimated_json_chars(compacted) <= budget:
        return compacted
    _compact_thread_payload(compacted.get("thread"))
    if _estimated_json_chars(compacted) <= budget:
        return compacted
    _compact_evidence_payload(compacted.get("evidence"))
    if _estimated_json_chars(compacted) <= budget:
        return compacted
    omitted: list[str] = []
    if isinstance(email, dict):
        trimmed_email = {
            key: email.get(key)
            for key in (
                "uid",
                "subject",
                "sender_email",
                "sender_name",
                "date",
                "body_text",
                "body_total_chars",
                "body_offset",
                "next_body_offset",
                "body_hint",
                "body_render_mode",
                "body_render_source",
                "weak_message",
                "conversation_id",
                "has_attachments",
                "attachment_count",
            )
            if key in email
        }
        compacted["email"] = trimmed_email
        omitted.extend(f"email.{key}" for key, value in email.items() if key not in trimmed_email and value)
    for optional_key in ("conversation_debug", "sender", "evidence", "thread"):
        if _estimated_json_chars(compacted) <= budget:
            break
        if compacted.pop(optional_key, None) is not None:
            omitted.append(optional_key)
    if omitted:
        compacted["omitted_sections"] = omitted
    return compacted


def _compact_email_body_metadata(email: Any) -> None:
    """Compact email body metadata to keep bounded tool responses useful."""
    if isinstance(email, dict) and (body_text := str(email.get("body_text") or "")):
        email.setdefault("body_total_chars", len(body_text))


def _set_body_page(email: dict[str, Any], body: str, start: int, end: int) -> None:
    """Put ``body[start:end]`` on the email and say where the next page begins."""
    email["body_text"] = body[start:end]
    for key in ("body_offset", "next_body_offset", "body_hint"):
        email.pop(key, None)
    if start or end < len(body):
        email["body_offset"] = start
        email["body_total_chars"] = len(body)
    if end < len(body):
        email["next_body_offset"] = end
        email["body_hint"] = (
            f"Body truncated at {end:,}/{len(body):,} chars. Call email_deep_context again with body_offset={end} to read on."
        )


def _fit_body_page(payload: dict[str, Any], body: str, offset: int, budget: int) -> None:
    """Shorten the body page to the response budget, so the generic size guard never cuts it unmarked."""
    if budget <= 0 or _estimated_json_chars(payload) <= budget:
        return
    email = payload["email"]
    start = min(offset, len(body))
    end = start + len(email["body_text"])
    lo, hi = min(start + 200, end), end  # always advance, or paging would never finish
    while lo < hi:
        mid = (lo + hi + 1) // 2
        _set_body_page(email, body, start, mid)
        if _estimated_json_chars(payload) <= budget:
            lo = mid
        else:
            hi = mid - 1
    _set_body_page(email, body, start, lo)


def _compact_conversation_debug(debug: Any) -> None:
    """Compact conversation debug to keep bounded tool responses useful."""
    if not isinstance(debug, dict) or not isinstance(debug.get("segments"), list) or not debug["segments"]:
        return
    segments = debug["segments"]
    debug["segment_sample"] = [
        {"ordinal": item.get("ordinal"), "segment_type": item.get("segment_type"), "source_surface": item.get("source_surface")}
        for item in segments[:3]
        if isinstance(item, dict)
    ]
    debug["segment_truncated_count"] = max(0, len(segments) - len(debug["segment_sample"]))
    debug.pop("segments", None)


def _compact_thread_payload(thread: Any) -> None:
    """Compact thread payload to keep bounded tool responses useful."""
    if not isinstance(thread, dict):
        return
    timeline = thread.get("timeline")
    if isinstance(timeline, list) and len(timeline) > 2:
        thread["timeline"] = timeline[:1] + timeline[-1:]
        thread["timeline_truncated_count"] = max(0, len(timeline) - len(thread["timeline"]))
    if summary := str(thread.get("summary") or ""):
        thread["summary"] = _trim_text(summary, 240)


def _compact_evidence_payload(evidence: Any) -> None:
    """Compact evidence payload to keep bounded tool responses useful."""
    if not isinstance(evidence, dict) or not isinstance(evidence.get("items"), list):
        return
    items = evidence["items"]
    if len(items) > 8:
        evidence["items"] = items[:8]
        evidence["truncated_count"] = len(items) - len(evidence["items"])


def register(mcp: Any, deps: ToolDepsProto) -> None:
    """Register browse and export tools."""
    _register_export_tool(mcp, deps)
    _register_browse_tool(mcp, deps)
    _register_deep_context_tool(mcp, deps)


def _register_export_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the export tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="email_export",
        annotations=deps.write_tool_annotations("Export Email as HTML/PDF"),
    )
    async def email_export(params: EmailExportInput) -> str:
        """Export a single email or conversation thread as formatted HTML/PDF.

        Provide exactly one of uid (single email) or conversation_id (thread).
        """

        if params.format == "pdf" and not params.output_path:
            return json_error("pdf export requires output_path; omit output_path only for in-memory HTML export.")

        def _work(db: ArchiveDatabase) -> str:
            from mailarium.investigation.email_exporter import EmailExporter

            exporter = EmailExporter(db)
            if params.uid:
                if params.output_path:
                    result = exporter.export_single_file(
                        params.uid,
                        params.output_path,
                        fmt=params.format,
                        render_mode=params.render_mode,
                    )
                else:
                    result = exporter.export_single_html(params.uid, render_mode=params.render_mode)
            else:
                if params.conversation_id is None:
                    return json_error("Provide either uid or conversation_id.")
                if params.output_path:
                    result = exporter.export_thread_file(
                        params.conversation_id,
                        params.output_path,
                        fmt=params.format,
                        render_mode=params.render_mode,
                    )
                else:
                    result = exporter.export_thread_html(params.conversation_id, render_mode=params.render_mode)
            return json_response(result)

        return await run_with_db(deps, _work)


def _add_browse_bodies(db: ArchiveDatabase, deps: ToolDepsProto, emails: list[dict[str, Any]], render_mode: str) -> None:
    """Attach the bounded body and its render provenance to each listed email."""
    max_chars = get_settings().mcp_max_body_chars
    full_map = db.queries.get_emails_full_batch([email["uid"] for email in emails])
    for email in emails:
        full = full_map.get(email["uid"])
        if full:
            body_text, body_source = resolve_body_for_render(full, render_mode)
            body = deps.sanitize(body_text)
            email["body_text"] = truncate_body(body, max_chars)
            email["body_render_mode"] = render_mode
            email["body_render_source"] = body_source
            weak_message = weak_message_semantics(full)
            if weak_message:
                email["weak_message"] = weak_message


def _register_browse_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the browse tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="email_browse",
        annotations=deps.tool_annotations("Browse Emails / Categories / Calendar"),
    )
    async def email_browse(params: BrowseInput) -> str:
        """Browse emails, list categories, or browse calendar emails.

        Default: paginated email list. Set list_categories=True to get
        category counts. Set is_calendar=True to browse calendar/meeting emails
        (newest first; only date, offset, limit and body options apply).
        """

        def _work(db: ArchiveDatabase) -> str:
            # Category listing mode
            if params.list_categories:
                cats = db.queries.category_counts()
                if not cats:
                    return json_response({"categories": [], "total": 0, "message": "No categories found in the archive."})
                shown = cats[params.offset : params.offset + params.limit]
                more = params.offset + len(shown) < len(cats)
                return json_response({"categories": shown, "total": len(cats), "offset": params.offset, "truncated": more})

            # Calendar browsing mode
            if params.is_calendar:
                emails = db.queries.calendar_emails(
                    date_from=params.date_from,
                    date_to=params.date_to,
                    limit=params.offset + params.limit,
                )[params.offset :]
                if params.include_body:
                    _add_browse_bodies(db, deps, emails, params.render_mode)
                return json_response({"emails": emails, "count": len(emails)})

            # Standard email browsing
            page = db.queries.list_emails_paginated(
                offset=params.offset,
                limit=params.limit,
                folder=params.folder,
                sender=params.sender,
                category=params.category,
                sort_order=params.sort_order.upper(),
                date_from=params.date_from,
                date_to=params.date_to,
            )

            if params.include_body:
                _add_browse_bodies(db, deps, page["emails"], params.render_mode)

            return json_response(page)

        return await run_with_db(deps, _work)


def _register_deep_context_tool(mcp: Any, deps: ToolDepsProto) -> None:
    # email_get_full removed - subsumed by email_deep_context(include_thread=False, ...)
    """Register the deep context tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="email_deep_context",
        annotations=deps.tool_annotations("Deep Email Analysis"),
    )
    async def email_deep_context(params: EmailDeepContextInput) -> str:
        """One-call deep analysis: full body + thread context + evidence + sender profile.

        Replaces 3-5 separate tool calls when investigating a specific email.
        Use after email_triage identifies emails of interest. Required before
        evidence_add to extract exact quotes from the full body text.
        A long body comes in pages: repeat with body_offset=next_body_offset.
        """

        def _work(db: ArchiveDatabase) -> str:
            prepared = _prepare_deep_context_email(db, params, deps)
            if isinstance(prepared, str):
                return prepared
            email, result, body = prepared
            if params.include_thread:
                _add_deep_thread(result, email, db, deps)
            if params.include_evidence:
                _add_deep_evidence(result, db, params.uid)
            if params.include_sender_stats:
                _add_deep_sender(result, email, db)
            if params.include_conversation_debug:
                _add_deep_conversation_debug(result, email, db, params.uid)

            budget = get_settings().mcp_max_json_response_chars
            payload = _compact_deep_context_payload(result, budget=budget)
            _fit_body_page(payload, body, params.body_offset, budget)
            return json_response(payload, default=str)

        return await run_with_db(deps, _work)


def _prepare_deep_context_email(
    db: ArchiveDatabase, params: EmailDeepContextInput, deps: ToolDepsProto
) -> tuple[dict, dict, str] | str:
    """Load one email and initialize its public deep-context response."""
    email = db.queries.get_email_full(params.uid)
    if not email:
        return json_error(f"Email not found: {params.uid}. Verify the UID is correct.")
    body_text, body_source = resolve_body_for_render(email, params.render_mode)
    body = deps.sanitize(body_text).replace("\xa0", " ")
    email["body_text"] = body
    email["body_render_mode"] = params.render_mode
    email["body_render_source"] = body_source
    weak_message = weak_message_semantics(email)
    if weak_message:
        email["weak_message"] = weak_message
    max_body = params.max_body_chars if params.max_body_chars is not None else get_settings().mcp_max_full_body_chars
    result = {"email": _compact_email_for_deep_context(email)}
    start = min(params.body_offset, len(body))
    _set_body_page(result["email"], body, start, min(start + max_body, len(body)) if max_body > 0 else len(body))
    if weak_message:
        result["email"]["weak_message"] = weak_message
    return email, result, body


def _add_deep_thread(result: dict, email: dict, db: ArchiveDatabase, deps: ToolDepsProto) -> None:
    """Build standalone or multi-email thread detail for a deep-context response."""
    conversation_id = email.get("conversation_id", "") or email.get("inferred_thread_id", "")
    if not conversation_id:
        result["thread"] = {"note": "No conversation or reply-header thread - standalone email."}
        return
    emails = db.queries.get_thread_emails(conversation_id)
    thread = {
        "conversation_id": conversation_id,
        "email_count": len(emails),
        "participants": _unique_participants(emails),
        "date_range": _thread_date_range(emails),
    }
    if len(emails) > 1:
        from mailarium.investigation.thread_summarizer import summarize_thread

        thread["summary"] = summarize_thread([_thread_summary_email(item, deps) for item in emails], max_sentences=5)
        thread["timeline"] = [_thread_timeline_email(item) for item in emails]
    result["thread"] = thread


def _thread_summary_email(email: dict, deps) -> dict[str, str]:
    """Sanitize body text and retain only fields consumed by thread summarization."""
    return {
        "clean_body": deps.sanitize(email.get("body_text") or ""),
        "sender_email": email.get("sender_email", ""),
        "sender_name": email.get("sender_name", ""),
        "date": email.get("date", ""),
        "subject": email.get("subject", ""),
    }


def _thread_timeline_email(email: dict) -> dict[str, str]:
    """Reduce an email to sender, calendar date, and subject for timeline rendering."""
    return {"sender": email.get("sender_email", ""), "date": str(email.get("date", ""))[:10], "subject": email.get("subject", "")}


def _add_deep_evidence(result: dict, db: ArchiveDatabase, uid: str) -> None:
    """Attach up to 50 public evidence records for the requested email."""
    items = db.evidence.list_evidence(email_uid=uid, limit=50).get("items", [])
    result["evidence"] = {"count": len(items), "items": [_deep_evidence_item(item) for item in items]}


def _deep_evidence_item(item: dict) -> dict[str, Any]:
    """Limit deep-context evidence to public fields and an 80-character quote preview."""
    quote = item.get("key_quote") or ""
    return {
        "id": item.get("id"),
        "category": item.get("category"),
        "relevance": item.get("relevance"),
        "summary": item.get("summary", ""),
        "quote_preview": quote[:80] + "..." if len(quote) > 80 else quote,
    }


def _add_deep_sender(result: dict, email: dict, db: ArchiveDatabase) -> None:
    """Attach sender contact and sent-email summaries when the sender is known."""
    sender_email = email.get("sender_email", "")
    if not sender_email:
        return
    sender = {"email": sender_email}
    try:
        sender["top_contacts"] = db.analytics.top_contacts(sender_email, limit=5)
    except Exception:
        logger.debug("Failed to fetch top_contacts for %s", sender_email, exc_info=True)
    try:
        sender["total_emails_sent"] = db.queries.sender_email_count(sender_email)
    except Exception:
        logger.debug("Failed to count emails for sender %s", sender_email, exc_info=True)
    result["sender"] = sender


def _add_deep_conversation_debug(result: dict, email: dict, db: ArchiveDatabase, uid: str) -> None:
    """Attach message segments plus canonical and inferred thread debug data."""
    segments = email.get("segments")
    if segments is None:
        segments = db.queries.message_segments_for_email(uid, include_provenance=True)
    graph = _thread_graph_for_email(email)
    result["conversation_debug"] = {
        "segment_count": len(segments),
        "segments": [dict(segment) if not isinstance(segment, dict) else segment for segment in segments],
        "canonical_thread": graph["canonical"],
        "inferred_thread": graph["inferred"],
    }


def _unique_participants(thread_emails: list[dict]) -> list[str]:
    """Extract unique sender emails from a thread, preserving first-seen order."""
    seen: set[str] = set()
    result: list[str] = []
    for e in thread_emails:
        s = (e.get("sender_email") or "").strip().lower()
        if s and s not in seen:
            seen.add(s)
            result.append(s)
    return result


def _thread_date_range(thread_emails: list[dict]) -> dict:
    """Extract first/last date strings from thread emails."""
    dates = [str(e.get("date", ""))[:10] for e in thread_emails if e.get("date")]
    return {"first": min(dates), "last": max(dates)} if dates else {}
