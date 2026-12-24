"""Communication network analysis using NetworkX."""

from __future__ import annotations

import collections
import heapq
import io
import logging
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase

from mailarium.platform.repo_paths import validate_new_output_path

from .formatting import write_new_file

logger = logging.getLogger(__name__)

# Maximum entries in per-instance analysis caches.  The graph is static
# once built, so distinct cache keys only vary by ``top_n`` - 16 slots
# is generous while preventing unbounded growth.
_ANALYSIS_CACHE_MAX = 16
_BETWEENNESS_CACHE_MAX = 8
# Simple paths grow exponentially inside a dense contact group, and a worker thread cannot be cancelled.
# One step is one contact looked at, which bounds both the time and the paths held in memory.
_MAX_PATH_STEPS = 500_000
_DatedSenderEvent = tuple[datetime, str]


class CommunicationNetwork:
    """Graph-based analysis of email communication patterns."""

    def __init__(self, email_db: ArchiveDatabase) -> None:
        self._db = email_db
        self._graph: Any | None = None
        # Bounded LRU caches - evict oldest entry when full.
        self._analysis_cache: collections.OrderedDict[tuple, dict[str, Any]] = collections.OrderedDict()
        self._betweenness_cache: collections.OrderedDict[tuple, dict[str, float]] = collections.OrderedDict()

    def top_contacts(self, email_address: str, limit: int = 20) -> list[dict[str, Any]]:
        """Top communication partners (bidirectional frequency)."""
        return self._db.analytics.top_contacts(email_address, limit=limit)

    def communication_between(self, email_a: str, email_b: str) -> dict[str, Any]:
        """Bidirectional communication stats between two addresses."""
        return self._db.analytics.communication_between(email_a, email_b)

    def network_analysis(self, top_n: int = 20) -> dict[str, Any]:
        """Summarize centrality, communities, and bridges, caching results by graph shape."""
        nx = self._ensure_graph()
        if nx is None:
            return {"error": "networkx not installed. Run: pip install networkx"}
        graph = self._graph
        if graph is None:
            return {
                "total_nodes": 0,
                "total_edges": 0,
                "most_connected": [],
                "communities": [],
                "bridge_nodes": [],
            }

        if graph.number_of_nodes() == 0:
            return {
                "total_nodes": 0,
                "total_edges": 0,
                "most_connected": [],
                "communities": [],
                "bridge_nodes": [],
            }

        # Check result cache (keyed by node count + edge count + top_n), with LRU eviction
        cache_key = (graph.number_of_nodes(), graph.number_of_edges(), top_n)
        if cache_key in self._analysis_cache:
            self._analysis_cache.move_to_end(cache_key)
            return self._analysis_cache[cache_key]

        # Degree centrality (most connected)
        degree = nx.degree_centrality(graph)
        most_connected = sorted(degree.items(), key=lambda x: x[1], reverse=True)[:top_n]

        # Betweenness centrality (bridge nodes) - approximate for large graphs
        bridge_nodes = self._get_bridge_nodes(nx, top_n)

        # Community detection
        communities: list[list[str]] = []
        try:
            undirected = self._to_undirected_summed(nx)
            if hasattr(nx.community, "louvain_communities"):
                comms = nx.community.louvain_communities(undirected, seed=42)
            else:
                comms = nx.community.label_propagation_communities(undirected)
            communities = [sorted(c) for c in comms]
            communities.sort(key=len, reverse=True)
        except Exception:
            logger.debug("Community detection failed", exc_info=True)

        result = {
            "total_nodes": graph.number_of_nodes(),
            "total_edges": graph.number_of_edges(),
            "most_connected": [{"email": email, "centrality": round(score, 4)} for email, score in most_connected],
            "communities": [{"members": c} for c in communities[:top_n]],
            "community_count": len(communities),
            "bridge_nodes": [{"email": email, "betweenness": round(score, 4)} for email, score in bridge_nodes],
        }
        self._analysis_cache[cache_key] = result
        if len(self._analysis_cache) > _ANALYSIS_CACHE_MAX:
            self._analysis_cache.popitem(last=False)  # evict oldest
        return result

    def _get_betweenness(self, nx) -> dict[str, float]:
        """Cache bridge scores that treat frequent correspondence as lower path cost."""
        graph = self._graph
        if graph is None:
            return {}
        cache_key = (graph.number_of_nodes(), graph.number_of_edges())
        if cache_key in self._betweenness_cache:
            self._betweenness_cache.move_to_end(cache_key)
            return self._betweenness_cache[cache_key]

        # Build a copy of the graph with inverted weights for path cost
        cost_graph = graph.copy()
        for _u, _v, data in cost_graph.edges(data=True):
            w = data.get("weight", 1)
            data["cost"] = 1.0 / max(w, 1)

        try:
            n_nodes = cost_graph.number_of_nodes()
            if n_nodes > 100:
                betweenness = nx.betweenness_centrality(cost_graph, weight="cost", k=min(n_nodes, 100), seed=42)
            else:
                betweenness = nx.betweenness_centrality(cost_graph, weight="cost")
        except Exception:
            logger.debug("betweenness_centrality failed", exc_info=True)
            betweenness = {}
        self._betweenness_cache[cache_key] = betweenness
        if len(self._betweenness_cache) > _BETWEENNESS_CACHE_MAX:
            self._betweenness_cache.popitem(last=False)  # evict oldest
        return betweenness

    def _get_bridge_nodes(self, nx, top_n: int) -> list[tuple[str, float]]:
        """Get top bridge nodes by betweenness centrality."""
        betweenness = self._get_betweenness(nx)
        return sorted(betweenness.items(), key=lambda x: x[1], reverse=True)[:top_n]

    def _to_undirected_summed(self, nx) -> Any:
        """Combine reciprocal message counts so undirected weights reflect total exchange."""
        undirected = nx.Graph()
        graph = self._graph
        if graph is None:
            return undirected
        for u, v, data in graph.edges(data=True):
            w = data.get("weight", 1)
            if undirected.has_edge(u, v):
                undirected[u][v]["weight"] += w
            else:
                undirected.add_edge(u, v, weight=w)
        return undirected

    def _ensure_graph(self):
        """Import NetworkX lazily and materialize the directed graph from database edges."""
        try:
            import networkx as nx
        except ImportError:
            return None

        if self._graph is None:
            graph = nx.DiGraph()
            for sender, recipient, count in self._db.analytics.all_edges():
                graph.add_edge(sender, recipient, weight=count)
            self._graph = graph  # publish only when complete so parallel callers never see a half-built graph
        return nx

    def find_paths(self, source: str, target: str, max_hops: int = 3, top_k: int = 5) -> list[dict[str, Any]]:
        """Find shortest communication paths between two email addresses.

        Returns:
            List of {"nodes": [str], "edges": [{"from": str, "to": str, "weight": int}], "hops": int}
        """
        return self.search_paths(source, target, max_hops=max_hops, top_k=top_k)[0]

    def search_paths(self, source: str, target: str, max_hops: int = 3, top_k: int = 5) -> tuple[list[dict[str, Any]], bool]:
        """Run ``find_paths`` and also report whether the expansion limit ended the search early."""
        if max_hops < 1:
            max_hops = 1
        if top_k < 1:
            top_k = 1

        nx = self._ensure_graph()
        if nx is None:
            return [{"error": "networkx not installed"}], False
        graph = self._graph
        if graph is None:
            return [], False

        if graph.number_of_nodes() == 0:
            return [], False

        # Build undirected graph with inverted weights (1/count) for
        # shortest-path computation: stronger connections = shorter paths.
        undirected = self._weighted_undirected_graph(nx)

        source, target = source.strip().lower(), target.strip().lower()
        if source not in undirected or target not in undirected:
            return [], False

        if source == target:
            return [{"error": "source and target are the same address"}], False

        return self._shortest_paths(nx, undirected, source, target, max_hops, top_k)

    def _weighted_undirected_graph(self, nx):
        """Attach inverse-frequency traversal costs to combined communication edges."""
        undirected = self._to_undirected_summed(nx)
        for _u, _v, data in undirected.edges(data=True):
            data["cost"] = 1.0 / max(data.get("weight", 1), 1)
        return undirected

    def _shortest_paths(self, nx, graph, source, target, max_hops, top_k):
        """Collect weighted simple paths within a finite hop boundary and expansion limit."""
        remaining_hops = nx.single_source_shortest_path_length(graph, target, cutoff=max_hops)
        if source not in remaining_hops:
            return [], False
        paths: list[dict[str, Any]] = []
        frontier: list[tuple[float, int, tuple[str, ...]]] = [(0.0, 0, (source,))]

        neighbors: dict[str, list[str]] = {}
        steps = 0

        while frontier and len(paths) < top_k:
            if steps >= _MAX_PATH_STEPS:
                return paths, True
            cost, hops, path_nodes = heapq.heappop(frontier)
            node = path_nodes[-1]
            if node == target:
                paths.append(
                    {
                        "nodes": list(path_nodes),
                        "edges": self._path_edges(path_nodes),
                        "hops": hops,
                    }
                )
                continue
            if hops >= max_hops:
                continue

            if node not in neighbors:
                neighbors[node] = sorted(neighbor for neighbor in graph.neighbors(node) if neighbor in remaining_hops)
            steps += 1 + len(neighbors[node])
            for neighbor in neighbors[node]:
                if neighbor in path_nodes or hops + 1 + remaining_hops[neighbor] > max_hops:
                    continue
                edge_cost = float(graph[node][neighbor].get("cost", 1.0))
                next_path = (*path_nodes, neighbor)
                heapq.heappush(frontier, (cost + edge_cost, hops + 1, next_path))

        return paths, False

    def _path_edges(self, nodes):
        """Serialize path edges with communication counts from both directions."""
        graph = self._graph
        if graph is None:
            return []
        edges = []
        for a, b in pairwise(nodes):
            weight = graph[a][b].get("weight", 0) if graph.has_edge(a, b) else 0
            weight += graph[b][a].get("weight", 0) if graph.has_edge(b, a) else 0
            edges.append({"from": a, "to": b, "weight": weight})
        return edges

    def shared_recipients(self, email_addresses: list[str], min_shared: int = 2) -> list[dict[str, Any]]:
        """Find recipients who received emails from ALL specified senders.

        Delegates to ArchiveDatabase SQL query for accuracy.

        Returns:
            List of {"recipient": str, "senders": [str], "total_emails": int}
        """
        return self._db.analytics.shared_recipients_query(email_addresses, min_shared=min_shared)

    def coordinated_timing(
        self,
        email_addresses: list[str],
        window_hours: int = 24,
        min_events: int = 3,
    ) -> list[dict[str, Any]]:
        """Detect time windows where multiple senders were active simultaneously.

        Returns:
            List of {"window_start": str, "window_end": str, "senders": [str], "email_count": int}
        """
        if len(email_addresses) < 2:
            return []

        if window_hours < 1:
            window_hours = 1

        timeline = self._db.analytics.sender_activity_timeline(email_addresses)
        if not timeline:
            return []

        dated_events = _dated_sender_events(timeline)

        if not dated_events:
            return []

        dated_events.sort(key=lambda x: x[0])
        window_delta = timedelta(hours=window_hours)

        return _coordinated_timing_windows(dated_events, window_delta, min_events)

    def relationship_summary(self, email_address: str, limit: int = 20) -> dict[str, Any]:
        """Full profile for a single email address.

        Returns:
            {"email": str, "top_contacts": [...], "community": [str],
             "bridge_score": float, "send_count": int, "receive_count": int}
        """
        email_address = email_address.strip().lower()
        top_contacts = self.top_contacts(email_address, limit=limit)

        nx = self._ensure_graph()
        graph = self._graph
        bridge_score = 0.0
        community: list[str] = []
        send_count = 0
        receive_count = 0

        if nx and graph is not None and graph.number_of_nodes() > 0 and email_address in graph:
            # Bridge score - reuse cached betweenness
            try:
                betweenness = self._get_betweenness(nx)
                bridge_score = round(betweenness.get(email_address, 0.0), 4)
            except Exception:
                logger.debug("bridge_score failed for %r", email_address, exc_info=True)

            # Community - reuse cached analysis for consistency
            try:
                analysis = self.network_analysis(top_n=20)
                for comm_entry in analysis.get("communities", []):
                    members = comm_entry.get("members", [])
                    if email_address in members:
                        community = members
                        break
            except Exception:
                logger.debug("community detection failed for %r", email_address, exc_info=True)

            # Messages, not message-recipient pairs, which the weights of the graph count
            send_count = self._db.queries.sender_email_count(email_address)
            receive_count = self._db.queries.recipient_email_count(email_address)

        return {
            "email": email_address,
            "top_contacts": top_contacts,
            "community": community,
            "bridge_score": bridge_score,
            "send_count": send_count,
            "receive_count": receive_count,
        }

    def export_graphml(self, output_path: str) -> dict[str, Any]:
        """Export the communication graph as GraphML for external tools.

        The GraphML format is supported by Gephi, Cytoscape, and other
        network visualization tools.

        Args:
            output_path: File path to write the .graphml file.

        Returns:
            Dict with node/edge counts and the output path.
        """
        nx = self._ensure_graph()
        if nx is None:
            return {"error": "networkx not installed. Run: pip install networkx"}
        graph = self._graph
        if graph is None:
            return {"error": "communication graph is unavailable"}

        output = validate_new_output_path(output_path)
        content = io.BytesIO()
        nx.write_graphml(graph, content)
        write_new_file(output, content.getvalue())

        return {
            "output_path": output_path,
            "total_nodes": graph.number_of_nodes(),
            "total_edges": graph.number_of_edges(),
        }


def _dated_sender_events(timeline: list[dict[str, Any]]) -> list[_DatedSenderEvent]:
    """Normalize dated sender activity into sortable events for timing analysis."""
    events: list[_DatedSenderEvent] = []
    for entry in timeline:
        try:
            parsed = datetime.fromisoformat(entry["date"].replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(UTC).replace(tzinfo=None)
            events.append((parsed, entry["sender_email"]))
        except ValueError, TypeError:
            continue
    return events


def _coordinated_timing_windows(
    dated_events: list[_DatedSenderEvent],
    window_delta: timedelta,
    min_events: int,
) -> list[dict[str, Any]]:
    """Return qualifying non-overlapping sender activity windows."""
    results: list[dict[str, Any]] = []
    last_window_end: datetime | None = None
    senders: collections.Counter[str] = collections.Counter()
    end_index = 0
    for start_index, (window_start, sender) in enumerate(dated_events):
        # The counted events run from the anchor through the inclusive endpoint of its window.
        window_end = window_start + window_delta
        while end_index < len(dated_events) and dated_events[end_index][0] <= window_end:
            senders[dated_events[end_index][1]] += 1
            end_index += 1
        count = end_index - start_index
        # Anchors at the prior inclusive endpoint are part of that result.
        covered = last_window_end is not None and window_start <= last_window_end

        if not covered and len(senders) >= 2 and count >= min_events:
            results.append(
                {
                    "window_start": window_start.isoformat(),
                    "window_end": window_end.isoformat(),
                    "senders": sorted(senders),
                    "email_count": count,
                }
            )
            last_window_end = window_end

        senders[sender] -= 1
        if not senders[sender]:
            del senders[sender]

    return results
