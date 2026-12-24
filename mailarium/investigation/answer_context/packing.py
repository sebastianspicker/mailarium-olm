"""Response-budget packing stage for answer-context payloads."""

from __future__ import annotations

from typing import Any

from mailarium.model.data_shapes import as_dict

from .budgeting import (
    _compact_snippets_for_budget,
    _compact_timeline_events,
    _cut_snippet,
    _estimated_json_chars,
    _reindex_evidence,
    _strip_optional_evidence_fields,
    _summarize_conversation_groups_for_budget,
    _summarize_timeline_for_budget,
    _trim_candidate_for_budget,
    _weakest_evidence_target,
)
from .models import AnswerContextPayloadState, AnswerContextRuntime
from .payload import build_payload


def _public_copy(item: dict[str, Any]) -> dict[str, Any]:
    """Copy one evidence item so that budgeting leaves the analysed evidence untouched."""
    copied = dict(item)
    if isinstance(copied.get("provenance"), dict):
        copied["provenance"] = dict(copied["provenance"])
    return copied


class AnswerContextPacker:
    """Shorten the public payload of one runtime state; the analysis of the full evidence stays as computed."""

    def __init__(self, runtime: AnswerContextRuntime) -> None:
        """Bind one answer-context runtime and its configured response-size budget."""
        self.runtime = runtime
        self.budget = runtime.settings.mcp_max_json_response_chars
        self.reductions = 0
        self.full_groups = len(runtime.conversation_groups)
        self.full_events = len(runtime.timeline.get("events") or [])
        runtime.full_candidates, runtime.full_attachment_candidates = runtime.candidates, runtime.attachment_candidates
        runtime.candidates = [_public_copy(item) for item in runtime.candidates]
        runtime.attachment_candidates = [_public_copy(item) for item in runtime.attachment_candidates]

    @property
    def truncated(self) -> dict[str, int]:
        """Return the mutable counters for evidence removed during budget packing."""
        return self.runtime.packing["truncated"]

    def render(self) -> dict[str, Any]:
        """Build the current public answer-context payload with the section reductions applied so far."""
        payload = build_payload(AnswerContextPayloadState(self.runtime))
        for reduce_sections, _field_count in _SECTION_REDUCTIONS[: self.reductions]:
            reduce_sections(payload)
        return payload

    def over_budget(self) -> bool:
        """Determine whether the rendered payload exceeds the configured character budget."""
        return self.budget > 0 and _estimated_json_chars(self.render()) > self.budget

    def cited_uids(self) -> list[str]:
        """List candidate identifiers protected from removal because the policy cites them."""
        return [str(uid) for uid in self.runtime.answer_policy.get("cite_candidate_uids", []) if uid]

    def compact_groups_and_timeline(self) -> None:
        """Trim conversation groups and timeline events when their rendered payload exceeds budget."""
        runtime = self.runtime
        if len(runtime.conversation_groups) > 3 and self.over_budget():
            runtime.conversation_groups = runtime.conversation_groups[:3]
            runtime.packing["applied"] = True
        compacted, dropped = _compact_timeline_events(runtime.timeline)
        if dropped > 0 and self.over_budget():
            runtime.timeline = compacted
            runtime.packing["applied"] = True

    def summarize_sections(self) -> None:
        """Condense the thread and timeline sections."""
        if not self.over_budget():
            return
        runtime = self.runtime
        if runtime.conversation_groups:
            runtime.conversation_groups, _dropped = _summarize_conversation_groups_for_budget(runtime.conversation_groups)
        if runtime.timeline.get("events"):
            runtime.timeline, _dropped = _summarize_timeline_for_budget(runtime.timeline)
        runtime.packing["applied"] = True

    def strip_optional_fields(self) -> None:
        """Remove nonessential evidence fields."""
        if not self.over_budget():
            return
        count = _strip_optional_evidence_fields(self.runtime.candidates, self.runtime.attachment_candidates)
        if count <= 0:
            return
        self.truncated["field_compactions"] += count
        self.runtime.packing["applied"] = True

    def compact_snippets(self, phase: str) -> None:
        """Shorten evidence snippets for one phase."""
        if not self.over_budget():
            return
        count = _compact_snippets_for_budget(
            self.runtime.candidates,
            self.runtime.attachment_candidates,
            cited_candidate_uids=self.cited_uids(),
            phase=phase,
        )
        if count <= 0:
            return
        self.truncated["snippet_compactions"] += count
        self.runtime.packing["applied"] = True

    def enable_contract_compaction(self) -> None:
        """Enable compact policy and search representations while the response remains oversized."""
        runtime = self.runtime
        if self.over_budget() and not runtime.compact_policy_contract:
            runtime.compact_policy_contract = True
            self.truncated["field_compactions"] += 2
            runtime.packing["applied"] = True
        if self.over_budget() and not runtime.compact_search:
            runtime.compact_search = True
            self.truncated["field_compactions"] += 1
            runtime.packing["applied"] = True

    def reduce_sections(self) -> None:
        """Reduce derived payload sections step by step before any evidence is removed."""
        while self.reductions < len(_SECTION_REDUCTIONS) and self.over_budget():
            self.truncated["field_compactions"] += _SECTION_REDUCTIONS[self.reductions][1]
            self.reductions += 1
            self.runtime.packing["applied"] = True

    def drop_weakest_candidates(self) -> None:
        """Remove lowest-priority uncited evidence until the response fits its size budget."""
        runtime = self.runtime
        while self.over_budget() and len(runtime.candidates) + len(runtime.attachment_candidates) > 1:
            target = _weakest_evidence_target(
                runtime.candidates,
                runtime.attachment_candidates,
                cited_candidate_uids=self.cited_uids(),
            )
            if target is None:
                break
            kind, index = target
            if kind == "attachment":
                runtime.attachment_candidates.pop(index)
                self.truncated["attachment_candidates"] += 1
            else:
                runtime.candidates.pop(index)
                self.truncated["body_candidates"] += 1
            _reindex_evidence(runtime.candidates)
            _reindex_evidence(runtime.attachment_candidates)
            runtime.packing["applied"] = True

    def shorten_remaining_evidence(self, payload: dict[str, Any]) -> None:
        """Reduce the remaining evidence to its essential fields, then to very short snippets."""
        keys = ("candidates", "attachment_candidates")
        if self.budget <= 0 or _estimated_json_chars(payload) <= self.budget:
            return
        for key in keys:
            payload[key] = [_trim_candidate_for_budget(item) for item in list(payload.get(key) or [])]
        self.truncated["field_compactions"] += 1
        self.runtime.packing["applied"] = True
        if _estimated_json_chars(payload) <= self.budget:
            return
        for key in keys:
            for item in payload[key]:
                self.truncated["snippet_compactions"] += int(_cut_snippet(item, 48))

    def record_removals(self, payload: dict[str, Any]) -> None:
        """Count removed groups and timeline events from the final section lengths."""
        self.truncated["conversation_groups"] = self.full_groups - len(payload.get("conversation_groups") or [])
        self.truncated["timeline_events"] = self.full_events - len((payload.get("timeline") or {}).get("events") or [])


def _reduce_to_summaries(payload: dict[str, Any]) -> None:
    """Keep only the headline fields of answer quality, timeline, and the leading conversation group."""
    quality = payload.get("answer_quality")
    if isinstance(quality, dict):
        payload["answer_quality"] = {
            "confidence_label": quality.get("confidence_label"),
            "confidence_score": quality.get("confidence_score"),
            "top_candidate_uid": quality.get("top_candidate_uid"),
        }
    timeline = payload.get("timeline")
    if isinstance(timeline, dict):
        payload["timeline"] = _compact_timeline_payload(timeline, include_transition=True)
    groups = payload.get("conversation_groups")
    if isinstance(groups, list):
        payload["conversation_groups"] = [
            {
                "thread_group_id": group.get("thread_group_id"),
                "thread_group_source": group.get("thread_group_source"),
                "top_uid": group.get("top_uid"),
                "message_count": group.get("message_count"),
            }
            for group in groups[:1]
            if isinstance(group, dict)
        ]


def _drop_optional_sections(payload: dict[str, Any]) -> None:
    """Remove answer quality and conversation groups and shorten the timeline further."""
    payload.pop("answer_quality", None)
    payload.pop("conversation_groups", None)
    timeline = payload.get("timeline")
    if isinstance(timeline, dict):
        payload["timeline"] = _compact_timeline_payload(timeline, include_transition=False)


def _reduce_contracts(payload: dict[str, Any]) -> None:
    """Shrink the policy, answer contract, and search sections to their essential fields."""
    policy = payload.get("answer_policy")
    if isinstance(policy, dict):
        payload["answer_policy"] = {
            "decision": policy.get("decision"),
            "verification_mode": policy.get("verification_mode"),
            "max_citations": policy.get("max_citations"),
        }
    contract = payload.get("final_answer_contract")
    if isinstance(contract, dict):
        citation_format = contract.get("citation_format")
        citation_style = str(citation_format.get("style") or "") if isinstance(citation_format, dict) else ""
        payload["final_answer_contract"] = {
            "decision": contract.get("decision"),
            "citation_style": citation_style or contract.get("citation_style"),
            "required_citation_handles": contract.get("required_citation_handles"),
            "verification_mode": contract.get("verification_mode"),
        }
    search = payload.get("search")
    if isinstance(search, dict):
        payload["search"] = {
            "top_k": search.get("top_k"),
            "hybrid": search.get("hybrid"),
            "expand_query": search.get("expand_query"),
            "retrieval_diagnostics": as_dict(search.get("retrieval_diagnostics")),
        }


def _drop_timeline_and_search(payload: dict[str, Any]) -> None:
    """Keep only the effective result limit of the search section and no timeline."""
    payload.pop("timeline", None)
    payload["search"] = {"top_k": (payload.get("search") or {}).get("top_k")}


_SECTION_REDUCTIONS = (
    (_reduce_to_summaries, 4),
    (_drop_optional_sections, 2),
    (_reduce_contracts, 3),
    (_drop_timeline_and_search, 2),
)


def _compact_timeline_payload(timeline: dict[str, Any], *, include_transition: bool) -> dict[str, Any]:
    """Retain the bounded timeline summary fields needed by final payloads."""
    keys = ["event_count", "date_range", "first_uid", "last_uid"]
    if include_transition:
        keys.append("key_transition_uid")
    return {key: timeline.get(key) for key in keys}


def _initialize_packing(runtime: AnswerContextRuntime) -> None:
    """Initialize budget, deduplication, and truncation counters for one response."""
    runtime.packing = {
        "applied": False,
        "budget_chars": runtime.settings.mcp_max_json_response_chars,
        "estimated_chars_before": 0,
        "estimated_chars_after": 0,
        "deduplicated": {
            "body_candidates": runtime.deduped_body,
            "attachment_candidates": runtime.deduped_attachments,
        },
        "truncated": {
            "body_candidates": 0,
            "attachment_candidates": 0,
            "conversation_groups": 0,
            "timeline_events": 0,
            "snippet_compactions": 0,
            "field_compactions": 0,
        },
    }


def pack_answer_context(runtime: AnswerContextRuntime) -> dict[str, Any]:
    """Apply ordered budget phases and return the final public payload."""
    _initialize_packing(runtime)
    packer = AnswerContextPacker(runtime)
    initial = packer.render()
    before = _estimated_json_chars(initial)
    runtime.packing["estimated_chars_before"] = before
    runtime.packing["applied"] = bool(
        runtime.deduped_body or runtime.deduped_attachments or before > runtime.settings.mcp_max_json_response_chars > 0
    )
    if packer.budget > 0:
        packer.compact_groups_and_timeline()
        packer.summarize_sections()
        packer.strip_optional_fields()
        packer.compact_snippets("primary")
        packer.enable_contract_compaction()
        packer.compact_snippets("secondary")
        packer.reduce_sections()
        packer.drop_weakest_candidates()
    payload = packer.render()
    packer.shorten_remaining_evidence(payload)
    packer.record_removals(payload)
    runtime.packing["estimated_chars_after"] = _estimated_json_chars(payload)
    payload["_packed"] = runtime.packing
    return payload


__all__ = ["AnswerContextPacker", "pack_answer_context"]
