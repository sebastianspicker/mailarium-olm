"""Public answer-context orchestration entry points."""

from __future__ import annotations

from collections import Counter
from typing import Any

from mailarium.retrieval.scan_session import extract_uid, filter_seen

from .assembly import run_analysis_stage, run_enrichment_stage, run_retrieval_stage
from .contracts import AnswerContextDependencies, AnswerContextRequest
from .models import AnswerContextRuntime
from .packing import pack_answer_context

"""Orchestration entry points for answer-context runtime assembly."""


async def build_answer_context_payload(
    deps: AnswerContextDependencies,
    params: AnswerContextRequest,
) -> dict[str, Any]:
    """Run retrieval, enrichment, analysis, and budget packing for one request."""
    runtime = AnswerContextRuntime(deps=deps, params=params)

    def _run() -> dict[str, Any]:
        run_retrieval_stage(runtime)
        run_enrichment_stage(runtime)
        run_analysis_stage(runtime)
        payload = pack_answer_context(runtime)
        if params.scan_id:
            _mark_returned(params.scan_id, runtime, payload)
        return payload

    if hasattr(deps, "offload"):
        return await deps.offload(_run)
    return _run()


def _mark_returned(scan_id: str, runtime: AnswerContextRuntime, payload: dict[str, Any]) -> None:
    """Mark the returned emails as seen, except those with evidence that the size limit cut off.

    When every returned email has some, all are marked: their evidence alone fills a response, and the scan must go on.
    """
    returned = [*(payload.get("candidates") or []), *(payload.get("attachment_candidates") or [])]
    found = Counter(extract_uid(row) for row in [*runtime.full_candidates, *runtime.full_attachment_candidates])
    shown = Counter(extract_uid(row) for row in returned)
    complete = [row for row in returned if shown[extract_uid(row)] >= found[extract_uid(row)]]
    filter_seen(scan_id, complete or returned)


__all__ = ["build_answer_context_payload"]
