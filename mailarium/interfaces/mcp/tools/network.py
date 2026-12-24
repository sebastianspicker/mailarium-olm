"""Network analysis MCP tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..models.analysis import (
    CoordinatedTimingInput,
    EmailContactsInput,
    NetworkAnalysisInput,
    RelationshipPathsInput,
    RelationshipSummaryInput,
    SharedRecipientsInput,
)
from .utils import ToolDepsProto, json_response, run_with_db, run_with_network

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

_MAX_COMMUNITY_MEMBERS = 50


def _cap_community_members(analysis: dict[str, Any]) -> dict[str, Any]:
    """List the first members of each community beside its full size, leaving the cached result intact."""
    if "communities" not in analysis:
        return analysis
    communities = [
        {"members": entry["members"][:_MAX_COMMUNITY_MEMBERS], "member_count": len(entry["members"])}
        for entry in analysis["communities"]
    ]
    return {**analysis, "communities": communities}


def register(mcp: Any, deps: ToolDepsProto) -> None:
    """Register network analysis tools."""
    _register_contacts_tool(mcp, deps)
    _register_network_analysis_tool(mcp, deps)
    _register_relationship_paths_tool(mcp, deps)
    _register_shared_recipients_tool(mcp, deps)
    _register_coordinated_timing_tool(mcp, deps)
    _register_relationship_summary_tool(mcp, deps)


def _register_contacts_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the contacts tool without coupling it to sibling tool modules."""

    @mcp.tool(name="email_contacts", annotations=deps.tool_annotations("Email Contacts"))
    async def email_contacts(params: EmailContactsInput) -> str:
        """Top contacts for a person, or bidirectional stats between two people.

        Omit compare_with to get top communication partners ranked by frequency.
        Set compare_with to get bidirectional communication stats between two addresses.
        """
        compare_with = params.compare_with
        if compare_with:
            return await run_with_db(
                deps, lambda db: json_response(db.analytics.communication_between(params.email_address, compare_with))
            )
        return await run_with_db(
            deps, lambda db: json_response(db.analytics.top_contacts(params.email_address, limit=params.limit))
        )


def _register_network_analysis_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the network analysis tool without coupling it to sibling tool modules."""

    @mcp.tool(name="email_network_analysis", annotations=deps.tool_annotations("Email Network Analysis"))
    async def email_network_analysis(params: NetworkAnalysisInput) -> str:
        """Analyze the communication network: centrality, communities, bridge nodes."""
        return await run_with_network(
            deps, lambda db, net: json_response(_cap_community_members(net.network_analysis(top_n=params.top_n)))
        )


def _register_relationship_paths_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the relationship paths tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="relationship_paths",
        annotations=deps.tool_annotations("Find Communication Paths"),
    )
    async def relationship_paths(params: RelationshipPathsInput) -> str:
        """Find communication paths between two people via intermediaries.

        Shows how person A connects to person B through shared contacts.
        Useful for mapping relationships in communication and project analysis.
        """

        def _work(db: ArchiveDatabase, net: Any) -> str:
            paths, limited = net.search_paths(
                source=params.source,
                target=params.target,
                max_hops=params.max_hops,
                top_k=params.top_k,
            )
            payload: dict[str, Any] = {"paths": paths, "count": len(paths)}
            if limited:
                payload["search_limited"] = True
            return json_response(payload)

        return await run_with_network(deps, _work)


def _register_shared_recipients_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the shared recipients tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="shared_recipients",
        annotations=deps.tool_annotations("Find Shared Recipients"),
    )
    async def shared_recipients(params: SharedRecipientsInput) -> str:
        """Find recipients common to multiple senders.

        Identifies who is 'in the loop' on coordinated communications.
        Useful for discovering shared targets or information brokers.
        """

        def _work(db: ArchiveDatabase, net: Any) -> str:
            results = net.shared_recipients(
                email_addresses=params.email_addresses,
                min_shared=params.min_shared,
            )
            total = len(results)
            results = results[: params.limit]
            return json_response({"shared_recipients": results, "count": len(results), "total": total})

        return await run_with_network(deps, _work)


def _register_coordinated_timing_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the coordinated timing tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="coordinated_timing",
        annotations=deps.tool_annotations("Detect Coordinated Timing"),
    )
    async def coordinated_timing(params: CoordinatedTimingInput) -> str:
        """Detect time windows where multiple senders were emailing together.

        Finds synchronized communication patterns: periods where multiple
        people were actively emailing within the same time window.
        """

        def _work(db: ArchiveDatabase, net: Any) -> str:
            windows = net.coordinated_timing(
                email_addresses=params.email_addresses,
                window_hours=params.window_hours,
                min_events=params.min_events,
            )
            total = len(windows)
            windows = windows[: params.limit]
            return json_response({"windows": windows, "count": len(windows), "total": total})

        return await run_with_network(deps, _work)


def _register_relationship_summary_tool(mcp: Any, deps: ToolDepsProto) -> None:
    """Register the relationship summary tool without coupling it to sibling tool modules."""

    @mcp.tool(
        name="relationship_summary",
        annotations=deps.tool_annotations("Person Relationship Profile"),
    )
    async def relationship_summary(params: RelationshipSummaryInput) -> str:
        """Full relationship profile for one person.

        One-call profile: top contacts, community membership, bridge score,
        send/receive ratio. Saves tokens compared to multiple separate calls.
        """
        return await run_with_network(
            deps,
            lambda db, net: json_response(
                net.relationship_summary(
                    email_address=params.email_address,
                    limit=params.limit,
                )
            ),
        )
