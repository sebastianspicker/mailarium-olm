"""Thread intelligence MCP tools."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from mailarium.interfaces.presentation import serialize_results

from ..models.analysis import ActionItemsInput, DecisionsInput, EmailThreadLookupInput, ThreadSummaryInput
from .utils import ToolDepsProto, json_error, json_response, run_with_db

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

# Above any real conversation, so a thread is counted in full before it is cut to a page.
_ALL_THREAD_EMAILS = 100_000
# Emails of one thread that the summary and extraction tools read.
_ANALYZED_THREAD_EMAILS = 50
# Characters of one body that they read.
_ANALYZED_BODY_CHARS = 50_000


def register(mcp: Any, deps: ToolDepsProto) -> None:
    """Register thread intelligence tools."""
    _register_thread_lookup_tool(mcp, deps)
    _register_thread_summary_tool(mcp, deps)
    _register_action_items_tool(mcp, deps)
    _register_decisions_tool(mcp, deps)


def _analysis_results(
    deps: ToolDepsProto,
    *,
    conversation_id: str | None,
    days: int | None,
    recent_query: str,
    recent_top_k: int,
) -> tuple[list[Any], int | None] | None:
    """Load either one conversation, with its full email count, or a bounded recent-search result set."""
    retriever = deps.get_retriever()
    if conversation_id:
        thread = retriever.search_by_thread(conversation_id=conversation_id, top_k=_ALL_THREAD_EMAILS)
        return thread[:_ANALYZED_THREAD_EMAILS], len(thread)
    if days:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        return (
            retriever.search_filtered(
                query=recent_query,
                top_k=recent_top_k,
                date_from=cutoff,
            ),
            None,
        )
    return None


def _analysis_texts(deps: ToolDepsProto, results: list[Any]) -> tuple[list[str], bool]:
    """Return the text to analyze for each hit, and whether any was cut.

    An email hit carries only one indexed chunk, so its complete stored body is read, once per email.
    """
    db = deps.get_archive_database()
    uids = [str(result.metadata.get("uid") or "") for result in results]
    unread = db.queries.body_texts(list(dict.fromkeys(uids))) if db else {}
    stored = set(unread)
    texts: list[str] = []
    for uid, result in zip(uids, results, strict=True):
        is_attachment = str(result.metadata.get("is_attachment") or "").casefold() == "true"
        texts.append(result.text or "" if is_attachment or uid not in stored else unread.pop(uid, ""))
    return [deps.sanitize(text[:_ANALYZED_BODY_CHARS]) for text in texts], any(len(text) > _ANALYZED_BODY_CHARS for text in texts)


def _thread_analysis_payload(
    deps: ToolDepsProto,
    *,
    conversation_id: str | None,
    days: int | None,
    recent_query: str,
    recent_top_k: int,
    limit: int,
    missing_scope_error: str,
    extract: Callable[[Any, str, dict[str, Any]], list[Any]],
    serialize: Callable[[Any], dict[str, Any]],
) -> str:
    """Extract and serialize bounded thread intelligence from a selected scope."""
    selection = _analysis_results(
        deps,
        conversation_id=conversation_id,
        days=days,
        recent_query=recent_query,
        recent_top_k=recent_top_k,
    )
    if selection is None:
        return json_error(missing_scope_error)
    results, thread_total = selection
    if thread_total == 0:
        return json_error("No emails found for this thread.")

    from mailarium.investigation.thread_intelligence import ThreadAnalyzer

    analyzer = ThreadAnalyzer()
    extracted: list[Any] = []
    texts, cut = _analysis_texts(deps, results)
    for result, text in zip(results, texts, strict=True):
        extracted.extend(extract(analyzer, text, result.metadata))
    items = [serialize(item) for item in extracted[:limit]]
    payload: dict[str, Any] = {"count": len(items), "items": items, "total_items": len(extracted)}
    truncated = cut or len(extracted) > len(items)
    if thread_total is not None:
        payload["total_emails"] = thread_total
        truncated = truncated or thread_total > len(results)
    else:  # a search over the last days: at the cap there may be more emails that nobody read
        payload["hits_read"] = len(results)
        truncated = truncated or len(results) >= recent_top_k
    payload["truncated"] = truncated
    return json_response(payload)


def _extract_action_items(analyzer: Any, text: str, metadata: dict[str, Any]) -> list[Any]:
    return analyzer.extract_action_items(
        text,
        sender=metadata.get("sender_email", ""),
        source_uid=metadata.get("uid", ""),
    )


def _action_item_payload(item: Any) -> dict[str, Any]:
    return {
        "text": item.text,
        "assignee": item.assignee,
        "deadline": item.deadline,
        "is_urgent": item.is_urgent,
        "source_uid": item.source_uid,
    }


def _extract_decisions(analyzer: Any, text: str, metadata: dict[str, Any]) -> list[Any]:
    return analyzer.extract_decisions(
        text,
        sender=metadata.get("sender_email", ""),
        date=metadata.get("date", ""),
        source_uid=metadata.get("uid", ""),
    )


def _decision_payload(item: Any) -> dict[str, Any]:
    return {
        "text": item.text,
        "made_by": item.made_by,
        "date": item.date,
        "source_uid": item.source_uid,
    }


def _sanitized(deps: ToolDepsProto, value: Any) -> Any:
    """Strip control characters from every string of a thread payload."""
    if isinstance(value, str):
        return deps.sanitize(value)
    if isinstance(value, dict):
        return {key: _sanitized(deps, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitized(deps, item) for item in value]
    return value


def _register_thread_lookup_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the thread lookup tool without coupling it to sibling tool modules."""

    @mcp.tool(name="email_thread_lookup", annotations=deps.tool_annotations("Thread Lookup"))
    async def email_thread_lookup(params: EmailThreadLookupInput) -> str:
        """Retrieve the emails in a thread by conversation_id or thread_topic.

        Provide exactly one: conversation_id (from search result metadata)
        or thread_topic (from OLM metadata). Emails are sorted by date; while
        truncated is true, raise offset to read further.
        """
        if params.conversation_id:
            conv_id: str = params.conversation_id

            def _run():
                retriever = deps.get_retriever()
                results = retriever.search_by_thread(
                    conversation_id=conv_id,
                    top_k=_ALL_THREAD_EMAILS,
                )
                payload = serialize_results(
                    retriever.settings,
                    conv_id,
                    results[params.offset : params.offset + params.limit],
                )
                payload["conversation_id"] = conv_id
                payload["total_emails"] = len(results)
                payload["offset"] = params.offset
                payload["truncated"] = params.offset + payload["returned_count"] < len(results)
                return json_response(_sanitized(deps, payload))

            return await deps.offload(_run)

        def _work(db: ArchiveDatabase) -> str:
            thread = db.queries.thread_by_topic(params.thread_topic or "", limit=_ALL_THREAD_EMAILS)
            emails = thread[params.offset : params.offset + params.limit]
            return json_response(
                _sanitized(
                    deps,
                    {
                        "thread_topic": params.thread_topic,
                        "emails": emails,
                        "count": len(emails),
                        "total_emails": len(thread),
                        "offset": params.offset,
                        "truncated": params.offset + len(emails) < len(thread),
                    },
                )
            )

        return await run_with_db(deps, _work)


def _register_thread_summary_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the thread summary tool without coupling it to sibling tool modules."""

    @mcp.tool(name="email_thread_summary", annotations=deps.tool_annotations("Summarize Thread"))
    async def email_thread_summary(params: ThreadSummaryInput) -> str:
        """Summarize a conversation thread using extractive summarization.

        Selects the most important sentences from the thread based on
        TF-IDF scoring with position bias. Reads the first 50 emails by date;
        truncated marks a longer thread.
        """

        def _run():
            retriever = deps.get_retriever()
            thread = retriever.search_by_thread(
                conversation_id=params.conversation_id,
                top_k=_ALL_THREAD_EMAILS,
            )
            results = thread[:_ANALYZED_THREAD_EMAILS]
            if not results:
                return json_error(f"No emails found for thread: {params.conversation_id}")

            texts, cut = _analysis_texts(deps, results)
            emails = [
                {
                    "clean_body": text,
                    "sender_email": r.metadata.get("sender_email", ""),
                    "sender_name": r.metadata.get("sender_name", ""),
                    "date": r.metadata.get("date", ""),
                    "uid": r.metadata.get("uid", ""),
                    "subject": r.metadata.get("subject", ""),
                }
                for r, text in zip(results, texts, strict=True)
            ]

            from mailarium.investigation.thread_summarizer import summarize_thread

            summary = summarize_thread(emails, max_sentences=params.max_sentences)
            participants = list(dict.fromkeys(e["sender_email"] for e in emails if e["sender_email"]))
            dates = [str(e["date"])[:10] for e in emails if e["date"]]
            return json_response(
                {
                    "conversation_id": params.conversation_id,
                    "email_count": len(emails),
                    "total_emails": len(thread),
                    "truncated": cut or len(thread) > len(emails),
                    "participants": participants,
                    "date_range": {"first": min(dates), "last": max(dates)} if dates else {},
                    "summary": summary,
                }
            )

        return await deps.offload(_run)


def _register_action_items_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the action items tool without coupling it to sibling tool modules."""

    @mcp.tool(name="email_action_items", annotations=deps.tool_annotations("Extract Action Items"))
    async def email_action_items(params: ActionItemsInput) -> str:
        """Extract action items from a thread or across recent emails.

        Detects patterns like 'please do X', 'need to', 'I will', 'by Friday'.
        """

        def _run():
            return _thread_analysis_payload(
                deps,
                conversation_id=params.conversation_id,
                days=params.days,
                recent_query="action items tasks todo",
                recent_top_k=params.limit * 3,
                limit=params.limit,
                missing_scope_error="Provide conversation_id or days to extract action items.",
                extract=_extract_action_items,
                serialize=_action_item_payload,
            )

        return await deps.offload(_run)


def _register_decisions_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the decisions tool without coupling it to sibling tool modules."""

    @mcp.tool(name="email_decisions", annotations=deps.tool_annotations("Extract Decisions"))
    async def email_decisions(params: DecisionsInput) -> str:
        """Extract decisions from email threads.

        Detects patterns like 'we decided', 'agreed to', 'approved', 'go ahead with'.
        """

        def _run():
            return _thread_analysis_payload(
                deps,
                conversation_id=params.conversation_id,
                days=params.days,
                recent_query="decided agreed approved confirmed",
                recent_top_k=100,
                limit=params.limit,
                missing_scope_error="Provide conversation_id or days to extract decisions.",
                extract=_extract_decisions,
                serialize=_decision_payload,
            )

        return await deps.offload(_run)
