"""JSON serialization, bounded-response, dependency, and database helpers for MCP tools."""

from __future__ import annotations

import copy
import json
import logging
import threading
from bisect import bisect_right
from collections.abc import Callable, Iterator, Sequence
from itertools import accumulate, islice
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from mcp.types import ToolAnnotations

    from mailarium.archive import ArchiveDatabase
    from mailarium.investigation.network_analysis import CommunicationNetwork
    from mailarium.mailbox.service import MailboxService
    from mailarium.retrieval.retriever import SearchEngine

logger = logging.getLogger(__name__)

# Size cap from which a shortened response still carries every top-level key.
MIN_STRUCTURED_JSON_CHARS = 500
# A mapping with more keys is a collection, such as counts per folder, and is shortened like a list.
_RECORD_MAX_KEYS = 50
# Strings up to this length, such as IDs and states, survive even when all other content has to go.
_SKELETON_STRING_CHARS = 100


def _serialize_json(data: Any, *, pretty: bool, **kwargs: Any) -> str:
    """Serialize JSON in pretty or compact form."""
    dump_kwargs = dict(kwargs)
    if pretty:
        dump_kwargs.setdefault("indent", 2)
    else:
        dump_kwargs.setdefault("separators", (",", ":"))
    return json.dumps(data, **dump_kwargs)


def _fit_json_candidates(candidates: list[Any], max_chars: int, **kwargs: Any) -> str:
    """Return the first candidate whose compact JSON fits within *max_chars*."""
    for candidate in candidates:
        rendered = _serialize_json(candidate, pretty=False, **kwargs)
        if len(rendered) <= max_chars:
            return rendered
    return "0"


def _fit_truncated_snippet(
    template: Callable[[str], Any],
    snippet: str,
    max_chars: int,
    **kwargs: Any,
) -> str | None:
    """Return the largest snippet payload that still fits within *max_chars*."""
    if not snippet:
        rendered = _serialize_json(template(""), pretty=False, **kwargs)
        return rendered if len(rendered) <= max_chars else None

    lo, hi = 0, len(snippet)
    best: str | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        rendered = _serialize_json(template(snippet[:mid]), pretty=False, **kwargs)
        if len(rendered) <= max_chars:
            best = rendered
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _iter_string_paths(data: Any, *, max_depth: int = 3, _path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], str]]:
    """Collect nested dict string fields up to *max_depth* for budget trimming."""
    if len(_path) > max_depth:
        return []
    if isinstance(data, str):
        return [(_path, data)]
    if not isinstance(data, dict):
        return []
    paths: list[tuple[tuple[str, ...], str]] = []
    for key, value in data.items():
        if key == "_truncated" or not isinstance(key, str):
            continue
        paths.extend(_iter_string_paths(value, max_depth=max_depth, _path=(*_path, key)))
    return paths


def _set_nested_string_field(data: dict[str, Any], path: tuple[str, ...], value: str) -> None:
    """Set one nested dict string field identified by *path*."""
    cursor: dict[str, Any] = data
    for key in path[:-1]:
        next_value = cursor.get(key)
        if not isinstance(next_value, dict):
            return
        cursor = next_value
    if path:
        cursor[path[-1]] = value


def _fallback_truncated_json(max_chars: int, *, snippet: str, **kwargs: Any) -> str:
    """Return the smallest valid truncated JSON payload that fits the hard cap."""
    for template in (
        lambda value: {"data": value, "_truncated": True, "note": "Response too large; truncated to fit limit."},
        lambda value: {"data": value, "_truncated": True},
    ):
        rendered = _fit_truncated_snippet(template, snippet, max_chars, **kwargs)
        if rendered is not None:
            return rendered
    return _fit_json_candidates([{"data": "", "_truncated": True}, {"_truncated": True}, [], 0], max_chars, **kwargs)


class ToolDepsProto(Protocol):
    """Protocol describing the ToolDeps interface injected by interfaces.mcp.server.

    Avoids circular imports while giving mypy full attr-defined checking.
    """

    def get_retriever(self) -> SearchEngine:
        """Return the process-scoped retriever used by read-only tool operations."""
        ...

    def get_archive_database(self) -> ArchiveDatabase | None:
        """Return the optional SQLite store so tools can fail closed when it is unavailable."""
        ...

    def get_mailbox_service(self) -> MailboxService | None:
        """Return the process-scoped mailbox service when SQLite is available."""
        ...

    def resolved_runtime_paths(self) -> tuple[str, str]:
        """Return the vector-index and SQLite paths used by the active runtime."""
        ...

    def reset_runtime_clients(self) -> None:
        """Invalidate archive-backed clients after a successful archive mutation."""
        ...

    async def offload(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run blocking work through the host executor instead of blocking the MCP event loop."""
        ...

    def tool_annotations(self, title: str) -> ToolAnnotations:
        """Describe a read-only MCP operation for clients and safety-aware tool dispatch."""
        ...

    def scan_annotations(self, title: str) -> ToolAnnotations:
        """Describe a read-only operation whose result depends on the scan session."""
        ...

    def write_tool_annotations(self, title: str) -> ToolAnnotations:
        """Describe a mutating MCP operation so clients can surface its side effects."""
        ...

    def destructive_write_annotations(self, title: str) -> ToolAnnotations:
        """Describe a local write that deletes data so clients can ask before running it."""
        ...

    def idempotent_write_annotations(self, title: str) -> ToolAnnotations:
        """Describe a repeat-safe write operation for client retry behavior."""
        ...

    def remote_sync_annotations(self, title: str) -> ToolAnnotations:
        """Describe open-world remote reads that also update local state."""
        ...

    def remote_execute_annotations(self, title: str) -> ToolAnnotations:
        """Describe an open-world proposal-bound destructive mailbox mutation."""
        ...

    DB_UNAVAILABLE: str

    @property
    def job_lock(self) -> threading.Lock:
        """Return the lock that admits one ingest or maintenance job at a time."""
        ...

    def sanitize(self, text: str) -> str:
        """Strip control characters before a tool returns archive text to its caller."""
        ...


async def run_with_db(deps: ToolDepsProto, fn: Callable[[ArchiveDatabase], str]) -> str:
    """Offload ``fn(db)`` to a thread, returning DB_UNAVAILABLE if db is None."""

    def _run() -> str:
        db = deps.get_archive_database()
        if not db:
            return deps.DB_UNAVAILABLE
        # Keep the whole callback serialized so its archive reads and writes
        # observe one consistent state across several repository calls.
        with db.operation():
            return fn(db)

    return await deps.offload(_run)


async def run_exclusive_job(deps: ToolDepsProto, fn: Callable[[], str]) -> str:
    """Offload an ingest or maintenance job, refusing it while another one is running."""

    def _run() -> str:
        lock = getattr(deps, "job_lock", None) or threading.Lock()
        if not lock.acquire(blocking=False):
            return json_error("Another ingest or maintenance job is running")
        try:
            return fn()
        finally:
            lock.release()

    return await deps.offload(_run)


async def run_with_retriever(deps: ToolDepsProto, fn: Callable[..., str]) -> str:
    """Offload ``fn(retriever)`` to a thread."""
    return await deps.offload(lambda: fn(deps.get_retriever()))


def _sanitize_floats(obj: Any) -> Any:
    """Replace NaN/Inf float values with None to produce valid JSON."""
    import math

    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize_floats(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_floats(v) for v in obj]
    return obj


def json_response(data: Any, *, max_chars: int | None = None, **kwargs: Any) -> str:
    """Standardized JSON serialization with optional size guard.

    If the serialized JSON exceeds *max_chars* (default from
    ``mcp_max_json_response_chars`` setting), the largest top-level lists and
    then the largest strings are shortened. The first shortened field is
    described in ``_truncated``, further ones in ``_also_truncated``. From
    ``MIN_STRUCTURED_JSON_CHARS`` on, every top-level key is kept.
    """
    data = _sanitize_floats(data)
    raw = _serialize_json(data, pretty=True, **kwargs)

    if max_chars is None:
        from mailarium.platform.settings import get_settings

        max_chars = get_settings().mcp_max_json_response_chars

    if max_chars > 0 and len(raw) > max_chars:
        return _truncate_json(data, raw, max_chars, **kwargs)
    return raw


def scan_response(scan_id: str | None, payload: dict[str, Any], rows: Sequence[Any] | None = None) -> str:
    """Serialize search ``results`` and mark only the emails that survived every size limit as seen in the scan.

    *rows* are the hits before serialization, for callers whose ``results`` may already be shortened.
    """
    text = json_response(payload)
    if not scan_id:
        return text
    from mailarium.retrieval.scan_session import extract_uid, filter_seen

    response = json.loads(text)
    returned = response.get("results") or []
    # An email can fill several rows. While one of them was cut off, the email has to be offered again,
    # except when that leaves nothing to mark: its rows alone fill a response, and the scan must move on.
    cut_off = {extract_uid(row) for row in (rows if rows is not None else payload.get("results") or [])[len(returned) :]}
    complete = [row for row in returned if extract_uid(row) not in cut_off]
    _new, scan = filter_seen(scan_id, complete or returned)
    if isinstance(response.get("_scan"), dict):
        response["_scan"].update(new_count=len(returned), seen_total=scan["seen_total"])
    return _serialize_json(response, pretty="\n" in text)


def _truncate_json(data: Any, raw: str, max_chars: int, **kwargs: Any) -> str:
    """Shorten *data* until its JSON fits *max_chars*, without mutating the caller's object."""
    if not isinstance(data, dict):
        return _truncate_non_dict(data, raw, max_chars, **kwargs)

    compact_raw = _serialize_json(data, pretty=False, **kwargs)
    if len(compact_raw) <= max_chars:
        return compact_raw

    # Keep at least one item per list before giving a list up entirely.
    for keep in (1, 0):
        shortened, records = _trim_lists(data, max_chars, keep, **kwargs)
        rendered = _render_truncated(shortened, records, **kwargs)
        if len(rendered) <= max_chars:
            return rendered
        fitted = _trim_strings(shortened, records, max_chars, **kwargs)
        if fitted is not None:
            return fitted
    return _empty_skeleton(data, raw, max_chars, **kwargs)


def _render_truncated(data: dict[str, Any], records: list[dict[str, Any]], **kwargs: Any) -> str:
    """Serialize *data* with the description of what was shortened."""
    if not records:
        return _serialize_json(data, pretty=False, **kwargs)
    first = dict(records[0])
    if first.get("shown") == 0:
        first["note"] = "No items fit."
    elif "offset" in data:
        first["note"] = "Response trimmed; use pagination for more."
    else:
        first["note"] = "Response trimmed to fit the size limit; narrow the request for more."
    payload = {**data, "_truncated": first}
    if records[1:]:
        payload["_also_truncated"] = records[1:]
    return _serialize_json(payload, pretty=False, **kwargs)


def _largest_fitting_cap(upper: int, fits: Callable[[int], str | None]) -> str | None:
    """Binary-search the largest per-field size cap whose rendering fits."""
    lo, hi = 0, upper
    best: str | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        rendered = fits(mid)
        if rendered is None:
            hi = mid - 1
        else:
            best = rendered
            lo = mid + 1
    return best


def _iter_collections(data: dict[str, Any], path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], list[Any] | dict]]:
    """Yield every list, and every mapping with too many keys to be a record, that is not inside another one."""
    for key, value in data.items():
        if isinstance(value, list) or (isinstance(value, dict) and len(value) > _RECORD_MAX_KEYS):
            yield (*path, key), value
        elif isinstance(value, dict):
            yield from _iter_collections(value, (*path, key))


def _entries(collection: list[Any] | dict) -> Iterator[Any]:
    """Iterate over list items or one-key mappings."""
    return iter(collection) if isinstance(collection, list) else ({key: value} for key, value in collection.items())


def _head(collection: list[Any] | dict, count: int) -> list[Any] | dict:
    """Return the first *count* entries of a list or mapping."""
    return collection[:count] if isinstance(collection, list) else dict(islice(collection.items(), count))


def _with_value(data: dict[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    """Return a copy of *data* with one nested value replaced; only the mappings on the way are copied."""
    key = path[0]
    return {**data, key: value if len(path) == 1 else _with_value(data[key], path[1:], value)}


def _trim_lists(data: dict[str, Any], max_chars: int, keep: int, **kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Shorten the lists and large mappings with the largest serialized size first, down to *keep* entries."""
    collections = {path: value for path, value in _iter_collections(data) if len(value) > keep}
    sizes = {
        path: list(accumulate(len(_serialize_json(item, pretty=False, **kwargs)) + 1 for item in _entries(value)))
        for path, value in collections.items()
    }
    order = sorted(sizes, key=lambda path: sizes[path][-1], reverse=True)

    def build(cap: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        shortened = dict(data)
        records: list[dict[str, Any]] = []
        for path in order:
            total = len(collections[path])
            shown = max(keep, bisect_right(sizes[path], cap))
            if shown < total:
                shortened = _with_value(shortened, path, _head(collections[path], shown))
                records.append({"field": ".".join(map(str, path)), "shown": shown, "original_count": total})
                _follow_trim(shortened, path, shown, total)
        return shortened, records

    def fits(cap: int) -> str | None:
        rendered = _render_truncated(*build(cap), **kwargs)
        return str(cap) if len(rendered) <= max_chars else None

    cap = _largest_fitting_cap(max((sizes[path][-1] for path in order), default=0), fits)
    return build(int(cap or 0))


def _follow_trim(shortened: dict[str, Any], path: tuple[str, ...], shown: int, total: int) -> None:
    """Keep the counts and flags beside a shortened list true; the mappings on its path are already copies."""
    parent = shortened
    for key in path[:-1]:
        parent = parent[key]
    if parent.get("count") == total:
        parent["count"] = shown
    if parent.get("returned_count") == total:
        parent["returned_count"] = shown
        omitted = parent["omitted_count"] = int(parent.get("omitted_count") or 0) + total - shown
        parent["truncation_note"] = f"{omitted} more result(s) omitted - narrow your search or use email_deep_context"
    for container in (shortened, parent):
        for flag in ("truncated", "results_truncated"):
            if isinstance(container.get(flag), bool):
                container[flag] = True


def _trim_strings(data: dict[str, Any], records: list[dict[str, Any]], max_chars: int, **kwargs: Any) -> str | None:
    """Shorten the largest nested string fields first until the payload fits."""
    paths = [(path, value) for path, value in _iter_string_paths(data) if value]
    paths.sort(key=lambda item: len(item[1]), reverse=True)

    def fits(cap: int) -> str | None:
        shortened = copy.deepcopy(data)
        trimmed = list(records)
        for path, value in paths:
            if len(value) > cap:
                _set_nested_string_field(shortened, path, value[:cap])
                trimmed.append({"field": ".".join(path), "shown_chars": cap, "original_chars": len(value)})
        rendered = _render_truncated(shortened, trimmed, **kwargs)
        return rendered if len(rendered) <= max_chars else None

    return _largest_fitting_cap(len(paths[0][1]), fits) if paths else None


def _empty_skeleton(data: dict[str, Any], raw: str, max_chars: int, **kwargs: Any) -> str:
    """Keep every top-level key and short value; name each container and long string that had to be emptied."""
    skeleton = dict(data)
    records: list[dict[str, Any]] = []
    for key, value in data.items():
        if isinstance(value, list | dict) and value:
            skeleton[key] = type(value)()
            records.append({"field": key, "shown": 0, "original_count": len(value)})
            _follow_trim(skeleton, (key,), 0, len(value))
        elif isinstance(value, str) and len(value) > _SKELETON_STRING_CHARS:
            skeleton[key] = ""
            records.append({"field": key, "shown_chars": 0, "original_chars": len(value)})
    records.sort(key=lambda record: record.get("original_count", 0), reverse=True)
    for payload in (records, records[:1]):
        rendered = _render_truncated(skeleton, payload, **kwargs)
        if payload and len(rendered) <= max_chars:
            return rendered
    rendered = _serialize_json({**skeleton, "_truncated": True}, pretty=False, **kwargs)
    if len(rendered) <= max_chars:
        return rendered
    return _fallback_truncated_json(max_chars, snippet=raw[:max_chars], **kwargs)


def _truncate_non_dict(data: Any, raw: str, max_chars: int, **kwargs: Any) -> str:
    """Wrap list responses for bounded JSON truncation and use a snippet fallback for other values."""
    if isinstance(data, list):
        wrapped = {"results": data}
        compact = _serialize_json(wrapped, pretty=False, **kwargs)
        return compact if len(compact) <= max_chars else _truncate_json(wrapped, compact, max_chars, **kwargs)
    return _fallback_truncated_json(max_chars, snippet=raw[:max_chars], **kwargs)


def json_error(message: str) -> str:
    """Serialize an error in the ``{\"error\": message, \"success\": false}`` JSON envelope."""
    return json.dumps({"error": message, "success": False})


_network_lock = threading.Lock()


def _cached_network(db: ArchiveDatabase, revision: tuple[int, int]) -> CommunicationNetwork | None:
    """Return the archive's network if it was built from this revision.

    The entry lives on the archive object itself: the network refers back to the
    archive, so any outside cache holding it would keep a closed archive alive.
    """
    entry = vars(db).get("_communication_network")
    return entry[1] if entry and entry[0] == revision else None


async def run_with_network(deps: ToolDepsProto, fn: Callable[..., str]) -> str:
    """Offload ``fn(db, network)`` with DB guard and cached CommunicationNetwork.

    Thread-safe: uses ``_network_lock`` to prevent concurrent threads from
    both creating a ``CommunicationNetwork`` when there is
    no entry for the archive yet.  The lock only contends during the one-time initialization;
    subsequent calls see the cached instance immediately.
    """

    def _run() -> str:
        db = deps.get_archive_database()
        if not db:
            return deps.DB_UNAVAILABLE
        revision = db.change_revision()
        net = _cached_network(db, revision)
        if net is None:
            with _network_lock:
                # Double-check under lock - another thread may have created it.
                net = _cached_network(db, revision)
                if net is None:
                    from mailarium.investigation.network_analysis import CommunicationNetwork

                    try:
                        net = CommunicationNetwork(db)
                    except Exception as exc:
                        return json_error(f"Network analysis unavailable: {type(exc).__name__}")
                    vars(db)["_communication_network"] = (revision, net)
        return fn(db, net)

    return await deps.offload(_run)
