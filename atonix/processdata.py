# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
from __future__ import annotations

import logging
import math
import os
from collections.abc import AsyncIterator, Iterable, Iterator
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from atonix._datetime import as_utc, to_wire
from atonix.base import AsyncBaseResource, BaseResource, Op, Pager, _parse_api_response, call, collect, single
from atonix.exceptions import NoResultsError, QuerySizeError, TagDataError, UnexpectedResponseError
from atonix.object_models.processdata import Archive, Server, Tag, TagData, TagRecord

if TYPE_CHECKING:
    from atonix.client import AsyncAtonixClient, AtonixClient

logger = logging.getLogger(__name__)

# Maximum tag x timestamp points per read query.
_READ_CHUNK_LIMIT = 250_000
# Maximum tag x timestamp points per write request.
_WRITE_CHUNK_LIMIT = 30_000

# Env var that opts in to logging full time-series payloads at DEBUG.
# Off by default: bulk payloads can be large and may contain sensitive
# process values, so production logs only get a short summary.
_PAYLOAD_LOG_ENV = "ATONIX_LOG_PAYLOADS"
_TRUTHY = {"1", "true", "yes", "on"}


def _payload_logging_enabled() -> bool:
    """Return True when full payload logging is opted in via env var."""
    return os.environ.get(_PAYLOAD_LOG_ENV, "").strip().lower() in _TRUTHY


def _summarize_query_response(response_data: Any) -> str:
    """Return a short, value-free summary of a /processdata/query response."""
    if not isinstance(response_data, dict):
        return f"<non-dict response: {type(response_data).__name__}>"
    success = response_data.get("Success")
    results = response_data.get("Results") or []
    tag_count = len(results) if isinstance(results, list) else 0
    point_count = 0
    if isinstance(results, list):
        for r in results:
            if not isinstance(r, dict):
                continue
            data = r.get("Data") or {}
            timestamps = data.get("Timestamps") if isinstance(data, dict) else None
            if isinstance(timestamps, list):
                point_count += len(timestamps)
    return f"Success={success}, tags={tag_count}, points={point_count}"


def _summarize_tag_result(tag_res: TagData) -> str:
    """Return a short, value-free summary of a single TagData result."""
    point_count = len(tag_res.timestamps) if tag_res.timestamps else 0
    return f"tag={tag_res.tag_id} http={tag_res.http_code} points={point_count}"


def _validate_time_range(start_time: datetime, end_time: datetime) -> bool:
    return start_time <= end_time


def _validate_query_size(tag_count: int, start_time: datetime, end_time: datetime, interval: int) -> bool:
    if interval <= 0:
        # Raw data: can't estimate point count, so skip size check.
        return True
    total_points = (end_time - start_time).total_seconds() / interval * tag_count
    return total_points <= _READ_CHUNK_LIMIT


def _timestamps_per_tag(start_time: datetime, end_time: datetime, interval: int) -> float:
    """Estimate the number of timestamps per tag for a range at the given archive interval."""
    return (end_time - start_time).total_seconds() / interval


def _plan_read_chunks(
    tag_ids: list[str], start_time: datetime, end_time: datetime, interval: int
) -> list[tuple[list[str], datetime, datetime]]:
    """Split a read query into (tag_ids, start, end) sub-queries that each fit within _READ_CHUNK_LIMIT.

    Each sub-query covers ``k`` tags over one time window of ``w`` intervals, with
    ``k * (w + 1) <= _READ_CHUNK_LIMIT`` (windows are inclusive at both ends, so ``w``
    intervals is ``w + 1`` points per tag). Every ``k`` is tried and the one giving the
    fewest requests wins, so both wide-and-short and narrow-and-long queries pack tightly.
    Windows and tag groups are then evened out without changing the request count.
    """
    total_intervals = math.ceil(_timestamps_per_tag(start_time, end_time, interval))
    tag_count = len(tag_ids)

    def _layout(tags_per_chunk: int) -> tuple[int, int]:
        """Return (window_count, group_count) when each request carries ``tags_per_chunk`` tags."""
        max_intervals = _READ_CHUNK_LIMIT // tags_per_chunk - 1
        return max(1, math.ceil(total_intervals / max_intervals)), math.ceil(tag_count / tags_per_chunk)

    max_tags_per_chunk = max(1, min(tag_count, _READ_CHUNK_LIMIT // 2))
    window_count, group_count = min(
        (_layout(k) for k in range(1, max_tags_per_chunk + 1)), key=lambda layout: layout[0] * layout[1]
    )

    # Even out windows and groups; each stays within the chosen bounds, so the limit still holds.
    intervals_per_window = max(1, math.ceil(total_intervals / window_count))
    tags_per_chunk = math.ceil(tag_count / group_count)

    window_span = timedelta(seconds=intervals_per_window * interval)
    windows: list[tuple[datetime, datetime]] = []
    window_start = start_time
    while True:
        window_end = min(window_start + window_span, end_time)
        windows.append((window_start, window_end))
        if window_end >= end_time:
            break
        window_start = window_end

    return [
        (tag_ids[i : i + tags_per_chunk], w_start, w_end)
        for w_start, w_end in windows
        for i in range(0, tag_count, tags_per_chunk)
    ]


def _merge_tag_results(tag_ids: list[str], chunk_results: list[list[TagData]]) -> list[TagData]:
    """Reassemble per-chunk TagData results into one TagData per tag.

    ``chunk_results`` must be ordered by time window. Points at or before the last
    timestamp already merged for a tag are dropped, which removes the duplicate point
    shared by adjacent inclusive windows. The first non-2xx ``http_code``/``error`` seen
    for a tag is kept so failures in any chunk remain visible.
    """
    merged: dict[str, TagData] = {}
    for results in chunk_results:
        for res in results:
            existing = merged.get(res.tag_id)
            if existing is None:
                merged[res.tag_id] = res.model_copy(deep=True)
                continue
            if not res.ok and existing.ok:
                existing.http_code = res.http_code
                existing.error = res.error
            if not res.timestamps:
                continue
            if not existing.timestamps:
                existing.timestamps, existing.values, existing.statuses = [], [], []
            last = existing.timestamps[-1] if existing.timestamps else None
            for idx, ts in enumerate(res.timestamps):
                if last is not None and ts <= last:
                    continue
                existing.timestamps.append(ts)
                if existing.values is not None and res.values is not None:
                    existing.values.append(res.values[idx])
                if existing.statuses is not None and res.statuses is not None:
                    existing.statuses.append(res.statuses[idx])

    ordered = [merged.pop(tag_id) for tag_id in dict.fromkeys(tag_ids) if tag_id in merged]
    # Keep any tags the API returned that weren't in the request, rather than dropping them silently.
    ordered.extend(merged.values())
    return ordered


def _check_query_size(tag_ids: list[str], start_time: datetime, end_time: datetime, interval: int, chunk: bool) -> bool:
    """Return True when the query must be chunked; raise QuerySizeError if it's too large and chunking is off."""
    if _validate_query_size(len(tag_ids), start_time, end_time, interval):
        return False
    timestamps_per_tag = _timestamps_per_tag(start_time, end_time, interval)
    if not chunk:
        logger.error(
            "Query limit: %d tag-timestamp pairs. Tag count: %d, Timestamps: %.0f",
            _READ_CHUNK_LIMIT,
            len(tag_ids),
            timestamps_per_tag,
        )
        raise QuerySizeError(_READ_CHUNK_LIMIT, len(tag_ids), timestamps_per_tag)
    return True


def _build_query_payload(
    server_id: str, start_time: datetime, end_time: datetime, tag_ids: list[str], archive: str
) -> dict[str, Any]:
    return {
        "ServerId": server_id,
        "Start": to_wire(start_time),
        "End": to_wire(end_time),
        "Archive": archive,
        "TagIds": tag_ids,
    }


def _parse_query_response(response_data: Any) -> list[TagData]:
    """Log, validate, and parse a /processdata/query response into TagData results."""
    if _payload_logging_enabled():
        logger.debug("Response data: %s", response_data)
    else:
        logger.debug("Response data summary: %s", _summarize_query_response(response_data))
    # The client already raises for an explicit "Success": false, so getting here without a
    # truthy flag means the response isn't a query result at all.
    if not isinstance(response_data, dict) or not response_data.get("Success"):
        results = response_data.get("Results") if isinstance(response_data, dict) else None
        logger.error("Failed to retrieve data: %s", results)
        message = response_data.get("Message") if isinstance(response_data, dict) else None
        raise UnexpectedResponseError(message or "Process data query response did not report success")
    response = _parse_api_response(TagData, response_data)

    for tag_res in response.results:
        if _payload_logging_enabled():
            logger.debug("tag_res: %s", tag_res)
        else:
            logger.debug("tag_res summary: %s", _summarize_tag_result(tag_res))
        if not tag_res.ok:
            logger.error("Failed to retrieve data for tag %s: Code %d", tag_res.tag_id, tag_res.http_code)

    return response.results


def _iter_tag_chunks(data: list[TagData]) -> Iterable[tuple[dict[str, Any], int]]:
    """Yield (tag-entry dict, point count) tuples chunked at _WRITE_CHUNK_LIMIT per series.

    Each yielded entry corresponds to one TagData slice of up to _WRITE_CHUNK_LIMIT
    points, in the wire shape expected inside the ``TagData`` array of a write
    payload. Callers are responsible for packing entries into batches.
    """
    for series in data:
        if series.timestamps is None or series.values is None:
            raise ValueError(f"TagData for tag {series.tag_id} must have both timestamps and values to be written")
        for i in range(0, len(series.timestamps), _WRITE_CHUNK_LIMIT):
            chunk_timestamps = series.timestamps[i : i + _WRITE_CHUNK_LIMIT]
            chunk_values = series.values[i : i + _WRITE_CHUNK_LIMIT]
            chunk_statuses = (
                series.statuses[i : i + _WRITE_CHUNK_LIMIT] if series.statuses else [0] * len(chunk_timestamps)
            )
            entry = {
                "TagId": series.tag_id,
                "Data": {
                    "Timestamps": [to_wire(t) for t in chunk_timestamps],
                    "Values": chunk_values,
                    "Statuses": chunk_statuses,
                },
            }
            yield entry, len(chunk_timestamps)


# --- Shared request logic (used by both ProcessData and AsyncProcessData) ---


def _servers(skip: int, take: int) -> Pager[Server]:
    return Pager("/v1/processdata/servers", Server, skip=skip, take=take)


def _tags_list(
    server_id: str, changed_after: datetime | None, changed_before: datetime | None, skip: int, take: int
) -> Pager[Tag]:
    params: dict[str, Any] = {}
    if changed_after:
        params["changedAfter"] = to_wire(changed_after)
    if changed_before:
        params["changedBefore"] = to_wire(changed_before)
    return Pager(f"/v1/processdata/servers/{server_id}/tags", Tag, params=params, skip=skip, take=take)


def _tag_details(tag_id: str) -> Op[Tag]:
    return single(f"/v1/processdata/tags/{tag_id}", Tag)


def _archives(server_id: str) -> Pager[Archive]:
    return Pager(f"/v1/processdata/servers/{server_id}/archives", Archive, take=50)


_ArchiveCache = dict[str, dict[str, int]]
"""Archive intervals already looked up: ``{server_id: {archive_name_lower: interval_seconds}}``."""


def _archive_interval(server_id: str, archive: str | Archive, cache: _ArchiveCache) -> Op[int]:
    """Operation returning an archive's interval in seconds, fetching the server's archives only on a cache miss.

    An ``Archive`` object carries its own interval, so it never needs a request. On a miss the
    server's whole archive list is fetched and cached, so later reads of any archive on that
    server are free. Archive intervals are fixed in practice, so entries never expire; a miss
    for an unknown name re-fetches in case the archive was added since.
    """
    if isinstance(archive, Archive):
        return archive.interval
    key = archive.lower()
    server_archives = cache.get(server_id)
    if server_archives is None or key not in server_archives:
        server_archives = {a.name.lower(): a.interval for a in (yield from collect(_archives(server_id)))}
        cache[server_id] = server_archives
    if key not in server_archives:
        raise NoResultsError(f"Archive `{archive}` not found on server: {server_id}")
    return server_archives[key]


def _raise_on_tag_errors(results: list[TagData]) -> list[TagData]:
    """Return ``results`` unchanged, or raise ``TagDataError`` listing every tag the API reported as failed."""
    failures = [r for r in results if not r.ok]
    if failures:
        raise TagDataError(failures, results)
    return results


def _data_for_range(
    server_id: str,
    start_time: datetime,
    end_time: datetime,
    tag_ids: list[str],
    archive: str | Archive,
    chunk: bool,
    archive_cache: _ArchiveCache,
    raise_on_tag_error: bool = False,
) -> Op[list[TagData]]:
    results = yield from _read_range(server_id, start_time, end_time, tag_ids, archive, chunk, archive_cache)
    return _raise_on_tag_errors(results) if raise_on_tag_error else results


def _read_range(
    server_id: str,
    start_time: datetime,
    end_time: datetime,
    tag_ids: list[str],
    archive: str | Archive,
    chunk: bool,
    archive_cache: _ArchiveCache,
) -> Op[list[TagData]]:
    # Normalize first so a naive and an aware bound compare (and chunk) as UTC.
    start_time, end_time = as_utc(start_time), as_utc(end_time)
    if not _validate_time_range(start_time, end_time):
        raise ValueError("Start time must be before end time")

    logger.debug("Querying ProcessData range: %s to %s for %d tags", start_time, end_time, len(tag_ids))

    # The archive's interval is needed to size (and, if necessary, split) the query.
    interval = yield from _archive_interval(server_id, archive, archive_cache)
    archive_name = archive.name if isinstance(archive, Archive) else archive

    # The query endpoint is a read sent as POST, so it is safe to retry (idempotent=True).
    if not _check_query_size(tag_ids, start_time, end_time, interval, chunk):
        payload = _build_query_payload(server_id, start_time, end_time, tag_ids, archive_name)
        return _parse_query_response((yield from call("POST", "/v1/processdata/query", json=payload, idempotent=True)))

    chunks = _plan_read_chunks(tag_ids, start_time, end_time, interval)
    logger.info("Query exceeds %d points; splitting into %d sub-queries", _READ_CHUNK_LIMIT, len(chunks))
    chunk_results = []
    for chunk_tags, chunk_start, chunk_end in chunks:
        payload = _build_query_payload(server_id, chunk_start, chunk_end, chunk_tags, archive_name)
        chunk_results.append(
            _parse_query_response((yield from call("POST", "/v1/processdata/query", json=payload, idempotent=True)))
        )
    return _merge_tag_results(tag_ids, chunk_results)


_RECORD_MODES = ("previous", "next")


def _adjacent_record(
    server_id: str, tag_ids: list[str], timestamp: datetime, archive: str, mode: str
) -> Op[list[TagRecord]]:
    if mode not in _RECORD_MODES:
        raise ValueError(f"mode must be 'previous' or 'next', not {mode!r}")
    payload = {
        "ServerId": server_id,
        "Archive": archive,
        "TagIds": tag_ids,
        "Timestamp": to_wire(timestamp),
        "Mode": mode,
    }
    logger.debug("Querying %s archive record for %d tags at %s", mode, len(tag_ids), timestamp)
    # A read sent as POST, so it is safe to retry (idempotent=True).
    data = yield from call("POST", "/v1/processdata/query/archiverecord", json=payload, idempotent=True)
    results = _parse_api_response(TagRecord, data).results
    for record in results:
        if not record.ok:
            logger.error("Failed to retrieve archive record for tag %s: Code %d", record.tag_id, record.http_code)
    return results


def _write_tag_data(server_id: str, archive: str, data: list[TagData]) -> Op[None]:
    logger.debug("Writing process data to server %s, archive %s", server_id, archive)

    def _payload(tag_data: list[dict[str, Any]]) -> dict[str, Any]:
        return {"ServerId": server_id, "Archive": archive, "TagData": tag_data}

    # A write stores values at given timestamps; sending it again overwrites them with the same
    # values, so it is safe to retry (idempotent=True).
    # Pack tag entries into as few POSTs as possible without exceeding _WRITE_CHUNK_LIMIT points each.
    batch: list[dict[str, Any]] = []
    batch_points = 0
    for entry, points in _iter_tag_chunks(data):
        if batch and batch_points + points > _WRITE_CHUNK_LIMIT:
            yield from call("POST", "/v1/processdata/write", json=_payload(batch), idempotent=True)
            batch, batch_points = [], 0
        batch.append(entry)
        batch_points += points

    if batch:
        yield from call("POST", "/v1/processdata/write", json=_payload(batch), idempotent=True)


# --- Public resources ---


class ProcessData(BaseResource):
    """Interface for the Atonix ProcessData (Time-Series) API."""

    def __init__(self, client: AtonixClient):
        """
        Initialize the resource.

        Args:
            client: The AtonixClient instance to use for requests.
        """
        super().__init__(client)
        self._archive_cache: _ArchiveCache = {}

    def get_servers(self, skip: int = 0, take: int = 50) -> Iterator[Server]:
        """
        List all available operational servers (historians).

        Args:
            skip: Offset for pagination.
            take: Number of results per page (expected max 50).

        Yields:
            Server objects one by one.
        """
        return self._iterate(_servers(skip, take))

    def get_tags_list(
        self,
        server_id: str,
        changed_after: datetime | None = None,
        changed_before: datetime | None = None,
        skip: int = 0,
        take: int = 50,
    ) -> Iterator[Tag]:
        """
        List tags available on a specific server.

        Args:
            server_id: The unique identifier (GUID) of the historian server.
            changed_after: Filter tags modified after this date.
            changed_before: Filter tags modified before this date.
            skip: Offset for pagination.
            take: Results per page.

        Yields:
            Tag objects (basic info) one by one.
        """
        return self._iterate(_tags_list(server_id, changed_after, changed_before, skip, take))

    def get_tag_details(self, tag_id: str) -> Tag:
        """
        Get full details for a single tag.

        Args:
            tag_id: The unique identifier (GUID) of the tag.

        Returns:
            A Tag object with all detail fields populated.

        Raises:
            NoResultsError: If the API returns no tag with this ID.
            AtonixError: If the request fails.
        """
        return self._run(_tag_details(tag_id))

    def get_archives(self, server_id: str) -> Iterator[Archive]:
        """
        List available archives (time resolutions) for a server.

        Common archives include '1min', '60min'.

        Args:
            server_id: The unique identifier (GUID) of the server.

        Yields:
            Archive objects one by one.
        """
        return self._iterate(_archives(server_id))

    def get_data_for_range(
        self,
        server_id: str,
        start_time: datetime,
        end_time: datetime,
        tag_ids: list[str],
        archive: str | Archive,
        chunk: bool = True,
        raise_on_tag_error: bool = False,
    ) -> list[TagData]:
        """
        Retrieve time-series data for a set of tags over a date range.

        The archive's interval is needed to size the query. It is looked up with
        ``get_archives`` the first time an archive on a server is used and cached on this
        resource after that, so repeated reads don't repeat the lookup. Pass an ``Archive``
        object (from ``get_archives``) to skip the lookup entirely.
        Queries larger than ``_READ_CHUNK_LIMIT`` (250,000 tag x timestamp points) are split
        into sub-queries by tag group and, when a single tag exceeds the limit, by time window.
        Sub-queries run sequentially and the per-tag series are reassembled before returning.

        Args:
            server_id: The unique identifier (GUID) of the historian server.
            start_time: Start of the query window. A naive datetime is taken as UTC.
            end_time: End of the query window. A naive datetime is taken as UTC.
            tag_ids: List of tag GUIDs to retrieve data for.
            archive: Archive name to query (e.g., '1min', 'raw'), or an ``Archive`` object.
            chunk: When True (default), split oversized queries automatically. When False,
                raise ``QuerySizeError`` instead.
            raise_on_tag_error: The API reports success per tag. By default a failed tag is
                logged and returned with its non-2xx ``http_code`` and ``error`` and no data
                (check ``TagData.ok``). When True, raise ``TagDataError`` listing every failed tag
                instead.

        Returns:
            A list of TagData objects, one per tag requested.

        Raises:
            ValueError: If ``start_time`` is after ``end_time``.
            NoResultsError: If the server has no archive named ``archive``.
            QuerySizeError: If the query exceeds the point limit and ``chunk`` is False.
            TagDataError: If ``raise_on_tag_error`` is True and any tag failed. Its ``results``
                still holds every tag's data.
            AtonixError: If a request fails or returns an unexpected response.
        """
        return self._run(
            _data_for_range(
                server_id, start_time, end_time, tag_ids, archive, chunk, self._archive_cache, raise_on_tag_error
            )
        )

    def get_adjacent_record(
        self,
        server_id: str,
        tag_ids: list[str],
        timestamp: datetime,
        archive: str,
        mode: Literal["previous", "next"] = "previous",
    ) -> list[TagRecord]:
        """
        Find each tag's stored record just before or just after a reference time.

        Useful for "last known value" lookups without guessing a query window. Like
        ``get_data_for_range``, the API reports success per tag: a failed tag is logged and
        returned with a non-2xx ``http_code`` and no data (check ``TagRecord.ok``).

        Args:
            server_id: The unique identifier (GUID) of the historian server.
            tag_ids: List of tag GUIDs to look up.
            timestamp: The reference time. A naive datetime is taken as UTC.
            archive: Archive name to search (e.g., '1min', 'raw').
            mode: ``"previous"`` (default) for the last record before ``timestamp``, or
                ``"next"`` for the first record after it.

        Returns:
            A list of TagRecord objects, one per tag.

        Raises:
            ValueError: If ``mode`` is not ``"previous"`` or ``"next"``.
            AtonixError: If the request fails or returns an unexpected response.
        """
        return self._run(_adjacent_record(server_id, tag_ids, timestamp, archive, mode))

    def write_tag_data(self, server_id: str, archive: str, data: list[TagData]) -> None:
        """
        Write time-series data back to Atonix.

        Handles large payloads by automatically chunking data into manageable sizes
        for the Atonix API (limit approx 30,000 points per call). Multiple tags are
        packed into a single POST whenever their combined point count fits within
        ``_WRITE_CHUNK_LIMIT``, which dramatically reduces request count for
        wide-but-shallow uploads (many tags, few points each).

        Args:
            server_id: The unique identifier (GUID) of the target server.
            archive: The archive to write to.
            data: List of TagData objects containing the data to write.
        """
        self._run(_write_tag_data(server_id, archive, data))


class AsyncProcessData(AsyncBaseResource):
    """Async interface for the Atonix ProcessData (Time-Series) API."""

    def __init__(self, client: AsyncAtonixClient):
        """
        Initialize the async resource.

        Args:
            client: The AsyncAtonixClient instance to use for requests.
        """
        super().__init__(client)
        self._archive_cache: _ArchiveCache = {}

    def get_servers(self, skip: int = 0, take: int = 50) -> AsyncIterator[Server]:
        """
        List all available operational servers (historians).

        Args:
            skip: Offset for pagination.
            take: Number of results per page (expected max 50).

        Returns:
            An async iterator of Server objects.
        """
        return self._iterate(_servers(skip, take))

    def get_tags_list(
        self,
        server_id: str,
        changed_after: datetime | None = None,
        changed_before: datetime | None = None,
        skip: int = 0,
        take: int = 50,
    ) -> AsyncIterator[Tag]:
        """
        List tags available on a specific server.

        Args:
            server_id: The unique identifier (GUID) of the historian server.
            changed_after: Filter tags modified after this date.
            changed_before: Filter tags modified before this date.
            skip: Offset for pagination.
            take: Results per page.

        Returns:
            An async iterator of Tag objects (basic info).
        """
        return self._iterate(_tags_list(server_id, changed_after, changed_before, skip, take))

    async def get_tag_details(self, tag_id: str) -> Tag:
        """
        Get full details for a single tag.

        Args:
            tag_id: The unique identifier (GUID) of the tag.

        Returns:
            A Tag object with all detail fields populated.

        Raises:
            NoResultsError: If the API returns no tag with this ID.
            AtonixError: If the request fails.
        """
        return await self._run(_tag_details(tag_id))

    def get_archives(self, server_id: str) -> AsyncIterator[Archive]:
        """
        List available archives (time resolutions) for a server.

        Common archives include '1min', '60min'.

        Args:
            server_id: The unique identifier (GUID) of the server.

        Returns:
            An async iterator of Archive objects.
        """
        return self._iterate(_archives(server_id))

    async def get_data_for_range(
        self,
        server_id: str,
        start_time: datetime,
        end_time: datetime,
        tag_ids: list[str],
        archive: str | Archive,
        chunk: bool = True,
        raise_on_tag_error: bool = False,
    ) -> list[TagData]:
        """
        Retrieve time-series data for a set of tags over a date range.

        The archive's interval is needed to size the query. It is looked up with
        ``get_archives`` the first time an archive on a server is used and cached on this
        resource after that, so repeated reads don't repeat the lookup. Pass an ``Archive``
        object (from ``get_archives``) to skip the lookup entirely.
        Queries larger than ``_READ_CHUNK_LIMIT`` (250,000 tag x timestamp points) are split
        into sub-queries by tag group and, when a single tag exceeds the limit, by time window.
        Sub-queries run sequentially and the per-tag series are reassembled before returning.

        Args:
            server_id: The unique identifier (GUID) of the historian server.
            start_time: Start of the query window. A naive datetime is taken as UTC.
            end_time: End of the query window. A naive datetime is taken as UTC.
            tag_ids: List of tag GUIDs to retrieve data for.
            archive: Archive name to query (e.g., '1min', 'raw'), or an ``Archive`` object.
            chunk: When True (default), split oversized queries automatically. When False,
                raise ``QuerySizeError`` instead.
            raise_on_tag_error: The API reports success per tag. By default a failed tag is
                logged and returned with its non-2xx ``http_code`` and ``error`` and no data
                (check ``TagData.ok``). When True, raise ``TagDataError`` listing every failed tag
                instead.

        Returns:
            A list of TagData objects, one per tag requested.

        Raises:
            ValueError: If ``start_time`` is after ``end_time``.
            NoResultsError: If the server has no archive named ``archive``.
            QuerySizeError: If the query exceeds the point limit and ``chunk`` is False.
            TagDataError: If ``raise_on_tag_error`` is True and any tag failed. Its ``results``
                still holds every tag's data.
            AtonixError: If a request fails or returns an unexpected response.
        """
        return await self._run(
            _data_for_range(
                server_id, start_time, end_time, tag_ids, archive, chunk, self._archive_cache, raise_on_tag_error
            )
        )

    async def get_adjacent_record(
        self,
        server_id: str,
        tag_ids: list[str],
        timestamp: datetime,
        archive: str,
        mode: Literal["previous", "next"] = "previous",
    ) -> list[TagRecord]:
        """
        Find each tag's stored record just before or just after a reference time.

        Useful for "last known value" lookups without guessing a query window. Like
        ``get_data_for_range``, the API reports success per tag: a failed tag is logged and
        returned with a non-2xx ``http_code`` and no data (check ``TagRecord.ok``).

        Args:
            server_id: The unique identifier (GUID) of the historian server.
            tag_ids: List of tag GUIDs to look up.
            timestamp: The reference time. A naive datetime is taken as UTC.
            archive: Archive name to search (e.g., '1min', 'raw').
            mode: ``"previous"`` (default) for the last record before ``timestamp``, or
                ``"next"`` for the first record after it.

        Returns:
            A list of TagRecord objects, one per tag.

        Raises:
            ValueError: If ``mode`` is not ``"previous"`` or ``"next"``.
            AtonixError: If the request fails or returns an unexpected response.
        """
        return await self._run(_adjacent_record(server_id, tag_ids, timestamp, archive, mode))

    async def write_tag_data(self, server_id: str, archive: str, data: list[TagData]) -> None:
        """
        Write time-series data back to Atonix.

        Handles large payloads by automatically chunking data into manageable sizes
        for the Atonix API (limit approx 30,000 points per call). Multiple tags are
        packed into a single POST whenever their combined point count fits within
        ``_WRITE_CHUNK_LIMIT``, which dramatically reduces request count for
        wide-but-shallow uploads (many tags, few points each).

        Args:
            server_id: The unique identifier (GUID) of the target server.
            archive: The archive to write to.
            data: List of TagData objects containing the data to write.
        """
        await self._run(_write_tag_data(server_id, archive, data))
