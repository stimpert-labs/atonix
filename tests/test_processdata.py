# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""Tests for the ProcessData resource."""

import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest
import respx
from httpx import Response

from atonix.client import AsyncAtonixClient, AtonixClient
from atonix.exceptions import APIError, AtonixError, NoResultsError, QuerySizeError, TagDataError
from atonix.object_models.processdata import Archive, Server, Tag, TagData, TagRecord
from atonix.processdata import (
    _READ_CHUNK_LIMIT,
    ProcessData,
    _merge_tag_results,
    _plan_read_chunks,
    _validate_query_size,
)
from tests.conftest import (
    BASE_URL,
    make_api_response,
    make_archive,
    make_archives,
    make_servers,
    make_tag,
    make_tags,
    query_echo_side_effect,
)


class TestGetServers:
    """Tests for ProcessData.get_servers()."""

    @respx.mock
    def test_get_servers_single_page(self, mock_client):
        """get_servers should return servers when count < take."""
        servers_data = make_servers(10)
        respx.get(f"{BASE_URL}/v1/processdata/servers").mock(
            return_value=Response(200, json=make_api_response(servers_data, count=10, type_name="ListServerResult"))
        )

        pd_api = ProcessData(mock_client)
        result = list(pd_api.get_servers())

        assert len(result) == 10
        assert all(isinstance(s, Server) for s in result)


class TestGetTagsList:
    """Tests for ProcessData.get_tags_list()."""

    @respx.mock
    def test_get_tags_list(self, mock_client):
        """get_tags_list should return tags."""
        server_id = "33333333-3333-3333-3333-333333333333"
        tags_data = make_tags(10)
        respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/tags").mock(
            return_value=Response(200, json=make_api_response(tags_data, count=10, type_name="ListTagResult"))
        )

        pd_api = ProcessData(mock_client)
        result = list(pd_api.get_tags_list(server_id))

        assert len(result) == 10

    @respx.mock
    def test_get_tags_list_pagination(self, mock_client):
        """get_tags_list should fetch all tags across multiple pages."""
        # Atonix default take for tags is 50.
        # We'll mock a total of 60 tags across two pages.
        server_id = "33333333-3333-3333-3333-333333333333"

        page1_tags = make_tags(50, start_index=0)
        page2_tags = make_tags(10, start_index=50)

        # Mock first call (skip=0, take=50)
        route1 = respx.get(
            f"{BASE_URL}/v1/processdata/servers/{server_id}/tags", params={"skip": "0", "take": "50"}
        ).mock(return_value=Response(200, json=make_api_response(page1_tags, count=60)))

        # Mock second call (skip=50, take=50)
        route2 = respx.get(
            f"{BASE_URL}/v1/processdata/servers/{server_id}/tags", params={"skip": "50", "take": "50"}
        ).mock(return_value=Response(200, json=make_api_response(page2_tags, count=60)))

        pd_api = ProcessData(mock_client)
        result = list(pd_api.get_tags_list(server_id))

        assert len(result) == 60
        assert result[0].name == "Tag0"
        assert result[59].name == "Tag59"
        assert route1.called
        assert route2.called
        assert len(respx.calls) == 2


class TestGetDataForRange:
    """Tests for ProcessData.get_data_for_range()."""

    @respx.mock
    def test_get_data_for_range_basic(self, mock_client):
        """get_data_for_range should return tag data."""
        server_id = "33333333-3333-3333-3333-333333333333"
        tag_ids = ["44444444-4444-4444-4444-444444444444"]

        # Mock archives
        respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/archives").mock(
            return_value=Response(
                200,
                json=make_api_response([{"Name": "1min", "Interval": 60}], count=1, type_name="ListArchiveResult"),
            )
        )

        data_response = {
            "Success": True,
            "StatusCode": 200,
            "Results": [
                {
                    "TagId": tag_ids[0],
                    "HttpCode": 200,
                    "Data": {
                        "Timestamps": ["2024-01-15T12:00:00.000Z", "2024-01-15T12:01:00.000Z"],
                        "Values": [100.0, 101.0],
                        "Statuses": [0, 0],
                    },
                }
            ],
        }
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(return_value=Response(200, json=data_response))

        pd_api = ProcessData(mock_client)
        result = pd_api.get_data_for_range(
            server_id=server_id,
            start_time=datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
            end_time=datetime(2024, 1, 15, 12, 30, 0, tzinfo=UTC),
            tag_ids=tag_ids,
            archive="1min",
        )

        assert len(result) == 1
        assert isinstance(result[0], TagData)
        assert result[0].tag_id == tag_ids[0]

    @respx.mock
    def test_get_data_for_range_missing_http_code(self, mock_client):
        """get_data_for_range should tolerate tag results that omit HttpCode."""
        server_id = "33333333-3333-3333-3333-333333333333"
        tag_ids = ["44444444-4444-4444-4444-444444444444"]

        respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/archives").mock(
            return_value=Response(
                200,
                json=make_api_response([{"Name": "1min", "Interval": 60}], count=1, type_name="ListArchiveResult"),
            )
        )
        data_response = {
            "Success": True,
            "StatusCode": 200,
            "Results": [{"TagId": tag_ids[0], "Data": {"Timestamps": [], "Values": [], "Statuses": []}}],
        }
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(return_value=Response(200, json=data_response))

        result = ProcessData(mock_client).get_data_for_range(
            server_id=server_id,
            start_time=datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
            end_time=datetime(2024, 1, 15, 12, 30, 0, tzinfo=UTC),
            tag_ids=tag_ids,
            archive="1min",
        )

        assert len(result) == 1
        assert result[0].http_code is None


class TestWriteTagData:
    """Tests for ProcessData.write_tag_data()."""

    @respx.mock
    def test_write_tag_data_basic(self, mock_client):
        """write_tag_data should send tag data to API."""
        server_id = "33333333-3333-3333-3333-333333333333"

        respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([{"TagId": "tag1", "HttpCode": 200}], count=1))
        )

        pd_api = ProcessData(mock_client)
        tag_data = [TagData(tag_id="tag1", timestamps=[datetime.now(UTC)], values=[100.0], statuses=[0])]
        pd_api.write_tag_data(server_id, "1min", tag_data)

        assert len(respx.calls) == 1
        request = respx.calls[0].request
        import json

        payload = json.loads(request.content)
        assert "Data" in payload["TagData"][0]
        assert "Timestamps" in payload["TagData"][0]["Data"]

    @respx.mock
    def test_write_tag_data_packs_multiple_tags(self, mock_client):
        """write_tag_data should pack many small TagData entries into a single POST."""
        server_id = "33333333-3333-3333-3333-333333333333"

        route = respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([], count=0))
        )

        pd_api = ProcessData(mock_client)
        now = datetime.now(UTC)
        # 100 tiny tags, one point each — well under the 30k chunk limit.
        tag_data = [TagData(tag_id=f"tag-{n}", timestamps=[now], values=[float(n)], statuses=[0]) for n in range(100)]

        pd_api.write_tag_data(server_id, "1min", tag_data)

        assert len(respx.calls) == 1
        import json

        payload = json.loads(route.calls[0].request.content)
        assert len(payload["TagData"]) == 100
        assert payload["TagData"][0]["TagId"] == "tag-0"
        assert payload["TagData"][-1]["TagId"] == "tag-99"

    @respx.mock
    def test_write_tag_data_flushes_at_batch_limit(self, mock_client):
        """write_tag_data should flush the current batch when adding the next chunk would exceed the limit."""
        server_id = "33333333-3333-3333-3333-333333333333"

        route = respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([], count=0))
        )

        pd_api = ProcessData(mock_client)
        now = datetime.now(UTC)
        # Four tags of 10,000 points each = 40,000 total points.
        # Chunk limit is 30,000:
        #   tag-0 -> batch=10k
        #   tag-1 -> batch=20k
        #   tag-2 -> batch=30k (fits exactly, no flush)
        #   tag-3 -> would push to 40k > 30k -> flush prior (3 tags), then add tag-3
        #   end -> flush trailing (1 tag)
        # Expected: 2 POSTs, with 3 + 1 tags respectively.
        tag_data = []
        for n in range(4):
            ts = [now + timedelta(seconds=i) for i in range(10_000)]
            tag_data.append(TagData(tag_id=f"tag-{n}", timestamps=ts, values=[0.0] * 10_000, statuses=[0] * 10_000))

        pd_api.write_tag_data(server_id, "1min", tag_data)

        assert len(respx.calls) == 2
        import json

        first = json.loads(route.calls[0].request.content)
        second = json.loads(route.calls[1].request.content)
        assert len(first["TagData"]) == 3
        assert len(second["TagData"]) == 1
        assert [t["TagId"] for t in first["TagData"]] == ["tag-0", "tag-1", "tag-2"]
        assert second["TagData"][0]["TagId"] == "tag-3"

    @respx.mock
    def test_write_tag_data_empty_list_makes_no_requests(self, mock_client):
        """write_tag_data with empty data should not POST anything."""
        respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([], count=0))
        )
        pd_api = ProcessData(mock_client)
        pd_api.write_tag_data("server", "1min", [])
        assert len(respx.calls) == 0

    @respx.mock
    def test_write_tag_data_missing_values_raises(self, mock_client):
        """write_tag_data should reject TagData without timestamps/values before sending anything."""
        respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([], count=0))
        )
        tag_data = [TagData(tag_id="tag1", timestamps=[datetime.now(UTC)], values=None)]

        with pytest.raises(ValueError, match="tag1"):
            ProcessData(mock_client).write_tag_data("server", "1min", tag_data)
        assert len(respx.calls) == 0

        server_id = "33333333-3333-3333-3333-333333333333"
        tags_data = make_tags(5)
        route = respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/tags").mock(
            return_value=Response(200, json=make_api_response(tags_data, count=5))
        )

        pd_api = ProcessData(mock_client)
        changed_after = datetime(2024, 1, 1, tzinfo=UTC)
        changed_before = datetime(2024, 2, 1, tzinfo=UTC)
        result = list(pd_api.get_tags_list(server_id, changed_after=changed_after, changed_before=changed_before))

        assert len(result) == 5
        params = route.calls.last.request.url.params
        assert "changedAfter" in params
        assert "changedBefore" in params


class TestGetTagDetails:
    """Tests for ProcessData.get_tag_details()."""

    @respx.mock
    def test_get_tag_details(self, mock_client):
        """get_tag_details should return a single Tag object."""
        tag_id = "44444444-4444-4444-4444-444444444444"
        tag_data = make_tag(tag_id=tag_id, name="PressureTag")
        respx.get(f"{BASE_URL}/v1/processdata/tags/{tag_id}").mock(
            return_value=Response(200, json=make_api_response([tag_data], count=1, type_name="Tag"))
        )

        pd_api = ProcessData(mock_client)
        result = pd_api.get_tag_details(tag_id)

        assert isinstance(result, Tag)
        assert result.tag_id == tag_id
        assert result.name == "PressureTag"


class TestValidateQuerySize:
    """Tests for the _validate_query_size helper."""

    def test_zero_interval_skips_size_check(self):
        """_validate_query_size should return True (skip check) when interval <= 0 (raw data)."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 12, 31, tzinfo=UTC)
        # interval=0 represents raw data — no size limit applies
        assert _validate_query_size(tag_count=1000, start_time=start, end_time=end, interval=0) is True

    @respx.mock
    def test_write_tag_data_chunks(self, mock_client):
        """write_tag_data should chunk data when exceeding limit."""
        server_id = "33333333-3333-3333-3333-333333333333"

        respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([{"TagId": "tag1", "HttpCode": 200}], count=1))
        )

        pd_api = ProcessData(mock_client)

        now = datetime.now(UTC)
        # 35000 points, chunk limit is 30000 -> 2 chunks
        timestamps = [now + timedelta(minutes=i) for i in range(35000)]
        values = [float(i) for i in range(35000)]
        statuses = [0] * 35000

        tag_data = [TagData(tag_id="tag1", timestamps=timestamps, values=values, statuses=statuses)]

        pd_api.write_tag_data(server_id, "1min", tag_data)

        assert len(respx.calls) == 2


class TestGetDataForRangeEdgeCases:
    """Tests for ProcessData.get_data_for_range() error paths."""

    def _mock_archives(self, server_id: str, name: str = "1min", interval: int = 60):
        respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/archives").mock(
            return_value=Response(
                200,
                json=make_api_response([{"Name": name, "Interval": interval}], count=1, type_name="ListArchiveResult"),
            )
        )

    def test_invalid_time_range_raises(self, mock_client):
        """get_data_for_range should raise ValueError when start > end."""
        pd_api = ProcessData(mock_client)
        start = datetime(2024, 2, 1, tzinfo=UTC)
        end = datetime(2024, 1, 1, tzinfo=UTC)

        with pytest.raises(ValueError, match="Start time must be before end time"):
            pd_api.get_data_for_range("server-id", start, end, ["tag-id"], "1min")

    @respx.mock
    def test_archive_not_found_raises(self, mock_client):
        """get_data_for_range should raise ValueError when the archive name is not found."""
        server_id = "33333333-3333-3333-3333-333333333333"
        # Mock archives with a different archive name than requested
        respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/archives").mock(
            return_value=Response(
                200,
                json=make_api_response([{"Name": "60min", "Interval": 3600}], count=1),
            )
        )

        pd_api = ProcessData(mock_client)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 2, tzinfo=UTC)

        with pytest.raises(ValueError, match="Archive `1min` not found"):
            pd_api.get_data_for_range(server_id, start, end, ["tag-id"], "1min")

    @respx.mock
    def test_query_too_large_raises_when_chunking_disabled(self, mock_client):
        """get_data_for_range(chunk=False) should raise QuerySizeError when point count exceeds limit."""
        server_id = "33333333-3333-3333-3333-333333333333"
        # interval=60s, 1 day range, 500 tags → 720,000 points, over the 250,000 limit
        self._mock_archives(server_id, name="1min", interval=60)
        query_route = respx.post(f"{BASE_URL}/v1/processdata/query")

        pd_api = ProcessData(mock_client)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 2, tzinfo=UTC)
        tag_ids = [f"tag-{i}" for i in range(500)]

        with pytest.raises(QuerySizeError, match="Query size exceeds limit") as exc_info:
            pd_api.get_data_for_range(server_id, start, end, tag_ids, "1min", chunk=False)

        err = exc_info.value
        # Typed, but still catchable by pre-existing `except ValueError` handlers.
        assert isinstance(err, AtonixError)
        assert isinstance(err, ValueError)
        assert err.limit == _READ_CHUNK_LIMIT
        assert err.tag_count == 500
        assert err.timestamps_per_tag == 1440
        assert err.total_points == 720_000
        assert not query_route.called

    @respx.mock
    def test_query_too_large_chunks_and_reassembles(self, mock_client):
        """get_data_for_range should split an oversized query into sub-queries under the limit and merge them."""
        server_id = "33333333-3333-3333-3333-333333333333"
        self._mock_archives(server_id, name="1min", interval=60)
        route = respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=query_echo_side_effect)

        pd_api = ProcessData(mock_client)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=45_000)
        tag_ids = [f"tag-{i}" for i in range(500)]

        result = pd_api.get_data_for_range(server_id, start, end, tag_ids, "1min")

        # 500 tags x 45,001 points = 22.5M → 91 queries is the minimum possible.
        assert route.call_count == 91
        for call in route.calls:
            payload = json.loads(call.request.content)
            span = datetime.fromisoformat(payload["End"]) - datetime.fromisoformat(payload["Start"])
            assert (span.total_seconds() / 60 + 1) * len(payload["TagIds"]) <= _READ_CHUNK_LIMIT
        assert [r.tag_id for r in result] == tag_ids
        assert all(r.timestamps and r.timestamps[0] == start and r.timestamps[-1] == end for r in result)

    @respx.mock
    def test_query_too_large_chunks_by_time_and_merges(self, mock_client):
        """A single tag over the limit should be split into time windows and reassembled without duplicates."""
        server_id = "33333333-3333-3333-3333-333333333333"
        self._mock_archives(server_id, name="1min", interval=60)
        route = respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=query_echo_side_effect)

        pd_api = ProcessData(mock_client)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=300_000)

        result = pd_api.get_data_for_range(server_id, start, end, ["tag-0"], "1min")

        assert route.call_count == 2
        payloads = [json.loads(c.request.content) for c in route.calls]
        assert payloads[0]["Start"] == "2024-01-01T00:00:00.000Z"
        assert payloads[0]["End"] == payloads[1]["Start"]
        assert datetime.fromisoformat(payloads[1]["End"]) == end

        assert len(result) == 1
        boundary = datetime.fromisoformat(payloads[0]["End"])
        # Shared boundary point appears once.
        assert result[0].timestamps == [start, boundary, end]
        assert result[0].values == [1.0, 2.0, 2.0]
        assert result[0].statuses == [0, 0, 0]

    @respx.mock
    def test_api_failure_response_raises(self, mock_client):
        """get_data_for_range should propagate error when the API returns Success=False.

        The AtonixClient._handle_response intercepts Success=False on HTTP 200 and raises
        APIError before the response data reaches processdata, so APIError is what propagates.
        """
        from atonix.exceptions import APIError

        server_id = "33333333-3333-3333-3333-333333333333"
        self._mock_archives(server_id)

        respx.post(f"{BASE_URL}/v1/processdata/query").mock(
            return_value=Response(200, json={"Success": False, "Message": "Query failed", "Results": []})
        )

        pd_api = ProcessData(mock_client)
        start = datetime(2024, 1, 15, tzinfo=UTC)
        end = datetime(2024, 1, 15, 1, tzinfo=UTC)

        with pytest.raises(APIError):
            pd_api.get_data_for_range(server_id, start, end, ["tag-id"], "1min")

    @respx.mock
    def test_non_2xx_tag_http_code_is_logged(self, mock_client):
        """get_data_for_range should log but not raise when a tag returns non-2xx http_code."""
        server_id = "33333333-3333-3333-3333-333333333333"
        tag_id = "44444444-4444-4444-4444-444444444444"
        self._mock_archives(server_id)

        data_response = {
            "Success": True,
            "StatusCode": 200,
            "Results": [
                {
                    "TagId": tag_id,
                    "HttpCode": 404,
                    "Data": {"Timestamps": [], "Values": [], "Statuses": []},
                }
            ],
        }
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(return_value=Response(200, json=data_response))

        pd_api = ProcessData(mock_client)
        start = datetime(2024, 1, 15, tzinfo=UTC)
        end = datetime(2024, 1, 15, 1, tzinfo=UTC)

        # Should not raise — just logs the error
        result = pd_api.get_data_for_range(server_id, start, end, [tag_id], "1min")
        assert len(result) == 1
        assert result[0].http_code == 404


class TestPayloadLogging:
    """Tests for time-series payload logging redaction (issue #43)."""

    def _mock_archives(self, server_id: str) -> None:
        respx.get(f"{BASE_URL}/v1/processdata/servers/{server_id}/archives").mock(
            return_value=Response(
                200,
                json=make_api_response([{"Name": "1min", "Interval": 60}], count=1, type_name="ListArchiveResult"),
            )
        )

    def _mock_query(self, tag_id: str) -> None:
        data_response = {
            "Success": True,
            "StatusCode": 200,
            "Results": [
                {
                    "TagId": tag_id,
                    "HttpCode": 200,
                    "Data": {
                        "Timestamps": [
                            "2024-01-15T12:00:00.000Z",
                            "2024-01-15T12:01:00.000Z",
                            "2024-01-15T12:02:00.000Z",
                        ],
                        "Values": [123456.789, 234567.89, 345678.901],
                        "Statuses": [0, 0, 0],
                    },
                }
            ],
        }
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(return_value=Response(200, json=data_response))

    @respx.mock
    def test_default_logs_summary_not_raw_values(self, mock_client, monkeypatch, caplog):
        """By default, DEBUG logs must not contain raw timestamps/values."""
        monkeypatch.delenv("ATONIX_LOG_PAYLOADS", raising=False)
        server_id = "33333333-3333-3333-3333-333333333333"
        tag_id = "44444444-4444-4444-4444-444444444444"
        self._mock_archives(server_id)
        self._mock_query(tag_id)

        pd_api = ProcessData(mock_client)
        with caplog.at_level("DEBUG", logger="atonix.processdata"):
            pd_api.get_data_for_range(
                server_id,
                datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
                datetime(2024, 1, 15, 12, 30, 0, tzinfo=UTC),
                [tag_id],
                "1min",
            )

        log_text = "\n".join(r.getMessage() for r in caplog.records)
        # Raw values must not leak.
        assert "123456.789" not in log_text
        assert "234567.89" not in log_text
        assert "2024-01-15T12:00:00" not in log_text
        # Summary must include counts.
        assert "tags=1" in log_text
        assert "points=3" in log_text

    @respx.mock
    def test_opt_in_logs_full_payload(self, mock_client, monkeypatch, caplog):
        """With ATONIX_LOG_PAYLOADS=1, the full payload is logged at DEBUG."""
        monkeypatch.setenv("ATONIX_LOG_PAYLOADS", "1")
        server_id = "33333333-3333-3333-3333-333333333333"
        tag_id = "44444444-4444-4444-4444-444444444444"
        self._mock_archives(server_id)
        self._mock_query(tag_id)

        pd_api = ProcessData(mock_client)
        with caplog.at_level("DEBUG", logger="atonix.processdata"):
            pd_api.get_data_for_range(
                server_id,
                datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
                datetime(2024, 1, 15, 12, 30, 0, tzinfo=UTC),
                [tag_id],
                "1min",
            )

        log_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "123456.789" in log_text

    def test_payload_logging_enabled_truthy_values(self, monkeypatch):
        from atonix.processdata import _payload_logging_enabled

        for val in ["1", "true", "TRUE", "Yes", "on"]:
            monkeypatch.setenv("ATONIX_LOG_PAYLOADS", val)
            assert _payload_logging_enabled() is True, val

        for val in ["0", "false", "no", "off", ""]:
            monkeypatch.setenv("ATONIX_LOG_PAYLOADS", val)
            assert _payload_logging_enabled() is False, val

        monkeypatch.delenv("ATONIX_LOG_PAYLOADS", raising=False)
        assert _payload_logging_enabled() is False


class TestPlanReadChunks:
    """Tests for the _plan_read_chunks helper."""

    @staticmethod
    def _assert_within_limit(chunks, interval):
        for tags, start, end in chunks:
            points_per_tag = (end - start).total_seconds() / interval + 1
            assert points_per_tag * len(tags) <= _READ_CHUNK_LIMIT

    def test_wide_short_query_splits_by_tag_only(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=60)
        tag_ids = [f"tag-{i}" for i in range(7500)]

        chunks = _plan_read_chunks(tag_ids, start, end, 60)

        self._assert_within_limit(chunks, 60)
        assert all((s, e) == (start, end) for _, s, e in chunks)
        assert [len(tags) for tags, _, _ in chunks] == [3750, 3750]
        assert [t for tags, _, _ in chunks for t in tags] == tag_ids

    @pytest.mark.parametrize(
        ("tag_count", "minutes", "expected"),
        [
            (7500, 60, 2),
            (7500, 1440, 44),
            (500, 45_000, 91),
            (2, 527_040, 5),
            (100, 525_600, 211),
            (7500, 525_600, 15_780),
        ],
    )
    def test_request_count_is_minimal(self, tag_count, minutes, expected):
        """Both wide-and-short and narrow-and-long queries should pack into the fewest requests."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = start + timedelta(minutes=minutes)

        chunks = _plan_read_chunks([f"tag-{i}" for i in range(tag_count)], start, end, 60)

        self._assert_within_limit(chunks, 60)
        assert len(chunks) == expected

    def test_long_query_splits_by_time(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2025, 1, 1, tzinfo=UTC)  # 527,040 minutes

        chunks = _plan_read_chunks(["tag-0", "tag-1"], start, end, 60)

        self._assert_within_limit(chunks, 60)
        windows = sorted({(s, e) for _, s, e in chunks})
        assert windows[0][0] == start
        assert windows[-1][1] == end
        # Windows are contiguous.
        assert all(a[1] == b[0] for a, b in pairwise(windows))
        # Every tag is queried in every window.
        for window in windows:
            assert sorted(t for tags, s, e in chunks if (s, e) == window for t in tags) == ["tag-0", "tag-1"]


class TestMergeTagResults:
    """Tests for the _merge_tag_results helper."""

    def test_preserves_request_order_and_keeps_errors(self):
        t0 = datetime(2024, 1, 1, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=1)
        t2 = t0 + timedelta(minutes=2)
        chunk_a = [
            TagData(tag_id="b", http_code=200, timestamps=[t0, t1], values=[1.0, 2.0], statuses=[0, 0]),
            TagData(tag_id="a", http_code=200, timestamps=[t0], values=[5.0], statuses=[0]),
        ]
        chunk_b = [
            TagData(tag_id="b", http_code=200, timestamps=[t1, t2], values=[2.0, 3.0], statuses=[0, 1]),
            TagData(tag_id="a", http_code=404, error="not found"),
        ]

        merged = _merge_tag_results(["a", "b"], [chunk_a, chunk_b])

        assert [m.tag_id for m in merged] == ["a", "b"]
        assert merged[0].http_code == 404
        assert merged[0].error == "not found"
        assert merged[0].values == [5.0]
        assert merged[1].timestamps == [t0, t1, t2]
        assert merged[1].values == [1.0, 2.0, 3.0]
        assert merged[1].statuses == [0, 0, 1]
        # Inputs are not mutated.
        assert chunk_a[0].timestamps == [t0, t1]


class TestTagErrors:
    """Per-tag failures from /v1/processdata/query: TagData.ok and raise_on_tag_error (#99)."""

    SERVER_ID = "33333333-3333-3333-3333-333333333333"
    GOOD = "44444444-4444-4444-4444-444444444444"
    BAD = "55555555-5555-5555-5555-555555555555"
    FORBIDDEN = "66666666-6666-6666-6666-666666666666"
    START = datetime(2024, 1, 15, tzinfo=UTC)
    END = datetime(2024, 1, 15, 1, tzinfo=UTC)

    @staticmethod
    def _query_side_effect(failures: dict[str, tuple[int, str | None]]):
        """Echo query results, failing the tags in ``failures`` with (HttpCode, Error)."""

        def side_effect(request):
            payload = json.loads(request.content)
            results = []
            for tag_id in payload["TagIds"]:
                if tag_id in failures:
                    code, error = failures[tag_id]
                    results.append({"TagId": tag_id, "HttpCode": code, "Error": error})
                else:
                    results.append(
                        {
                            "TagId": tag_id,
                            "HttpCode": 200,
                            "Data": {"Timestamps": [payload["Start"]], "Values": [1.0], "Statuses": [0]},
                        }
                    )
            return Response(200, json={"Success": True, "StatusCode": 200, "Results": results})

        return side_effect

    def _mock(self, failures: dict[str, tuple[int, str | None]]) -> respx.Route:
        respx.get(f"{BASE_URL}/v1/processdata/servers/{self.SERVER_ID}/archives").mock(
            return_value=Response(200, json=make_api_response(make_archives(4)))
        )
        return respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=self._query_side_effect(failures))

    @pytest.mark.parametrize(
        ("http_code", "ok"),
        [(None, True), (200, True), (204, True), (299, True), (199, False), (300, False), (404, False), (500, False)],
    )
    def test_ok(self, http_code, ok):
        assert TagData(tag_id="t", http_code=http_code).ok is ok

    def test_ok_is_not_serialized(self):
        assert "ok" not in TagData(tag_id="t", http_code=404).model_dump()

    @respx.mock
    def test_default_returns_failed_tags(self, mock_client):
        self._mock({self.BAD: (404, "Tag not found")})

        result = ProcessData(mock_client).get_data_for_range(
            self.SERVER_ID, self.START, self.END, [self.GOOD, self.BAD], "1min"
        )

        assert [r.ok for r in result] == [True, False]
        assert result[1].http_code == 404
        assert result[1].error == "Tag not found"
        assert result[1].timestamps is None

    @respx.mock
    def test_raise_on_tag_error_lists_every_failure(self, mock_client):
        self._mock({self.BAD: (404, "Tag not found"), self.FORBIDDEN: (403, None)})

        with pytest.raises(TagDataError) as exc_info:
            ProcessData(mock_client).get_data_for_range(
                self.SERVER_ID,
                self.START,
                self.END,
                [self.BAD, self.GOOD, self.FORBIDDEN],
                "1min",
                raise_on_tag_error=True,
            )

        err = exc_info.value
        assert [(f.tag_id, f.http_code, f.error) for f in err.failures] == [
            (self.BAD, 404, "Tag not found"),
            (self.FORBIDDEN, 403, None),
        ]
        assert [r.tag_id for r in err.results] == [self.BAD, self.GOOD, self.FORBIDDEN]
        assert err.results[1].values == [1.0]
        assert str(err) == (
            f"Process data read failed for 2 of 3 tag(s): {self.BAD}: HTTP 404 (Tag not found); "
            f"{self.FORBIDDEN}: HTTP 403"
        )
        assert isinstance(err, APIError)
        assert isinstance(err, AtonixError)

    @respx.mock
    def test_raise_on_tag_error_passes_when_all_ok(self, mock_client):
        self._mock({})

        result = ProcessData(mock_client).get_data_for_range(
            self.SERVER_ID, self.START, self.END, [self.GOOD], "1min", raise_on_tag_error=True
        )

        assert len(result) == 1
        assert result[0].ok

    @respx.mock
    def test_missing_http_code_is_not_an_error(self, mock_client):
        respx.get(f"{BASE_URL}/v1/processdata/servers/{self.SERVER_ID}/archives").mock(
            return_value=Response(200, json=make_api_response(make_archives(4)))
        )
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(
            return_value=Response(200, json={"Success": True, "StatusCode": 200, "Results": [{"TagId": self.GOOD}]})
        )

        result = ProcessData(mock_client).get_data_for_range(
            self.SERVER_ID, self.START, self.END, [self.GOOD], "1min", raise_on_tag_error=True
        )

        assert result[0].http_code is None

    @respx.mock
    def test_chunked_read_reports_each_failed_tag_once(self, mock_client):
        """A tag failing in every time window is listed once, after the chunks are merged."""
        route = self._mock({self.BAD: (404, "Tag not found")})
        start = datetime(2024, 1, 1, tzinfo=UTC)

        with pytest.raises(TagDataError) as exc_info:
            ProcessData(mock_client).get_data_for_range(
                self.SERVER_ID,
                start,
                start + timedelta(days=200),
                [self.GOOD, self.BAD],
                "1min",
                raise_on_tag_error=True,
            )

        assert route.call_count > 1
        assert [f.tag_id for f in exc_info.value.failures] == [self.BAD]

    @respx.mock
    def test_chunked_read_reports_failure_in_a_later_window(self, mock_client):
        """A tag that fails only in one chunk is still reported."""
        calls = {"n": 0}
        echo = self._query_side_effect({})
        fail = self._query_side_effect({self.GOOD: (500, "historian timeout")})

        def side_effect(request):
            calls["n"] += 1
            return fail(request) if calls["n"] == 2 else echo(request)

        respx.get(f"{BASE_URL}/v1/processdata/servers/{self.SERVER_ID}/archives").mock(
            return_value=Response(200, json=make_api_response(make_archives(4)))
        )
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=side_effect)
        start = datetime(2024, 1, 1, tzinfo=UTC)

        with pytest.raises(TagDataError) as exc_info:
            ProcessData(mock_client).get_data_for_range(
                self.SERVER_ID, start, start + timedelta(days=200), [self.GOOD], "1min", raise_on_tag_error=True
            )

        (failure,) = exc_info.value.failures
        assert (failure.tag_id, failure.http_code, failure.error) == (self.GOOD, 500, "historian timeout")
        assert failure.timestamps  # data from the windows that succeeded is kept

    @pytest.mark.anyio
    @respx.mock
    async def test_async_raise_on_tag_error(self, mock_private_key):
        self._mock({self.BAD: (404, "Tag not found")})
        async with AsyncAtonixClient(api_key="testkey", private_key=mock_private_key, max_retries=1) as client:
            result = await client.process_data.get_data_for_range(
                self.SERVER_ID, self.START, self.END, [self.GOOD, self.BAD], "1min"
            )
            assert [r.ok for r in result] == [True, False]

            with pytest.raises(TagDataError) as exc_info:
                await client.process_data.get_data_for_range(
                    self.SERVER_ID, self.START, self.END, [self.GOOD, self.BAD], "1min", raise_on_tag_error=True
                )

        assert [f.tag_id for f in exc_info.value.failures] == [self.BAD]


class TestGetAdjacentRecord:
    """Tests for ProcessData.get_adjacent_record() (POST /v1/processdata/query/archiverecord)."""

    SERVER_ID = "33333333-3333-3333-3333-333333333333"
    TAG_A = "44444444-4444-4444-4444-444444444444"
    TAG_B = "55555555-5555-5555-5555-555555555555"
    AT = datetime(2024, 1, 15, 12, 0, tzinfo=UTC)
    URL = f"{BASE_URL}/v1/processdata/query/archiverecord"

    def _response(self, results: list[dict]) -> Response:
        return Response(200, json=make_api_response(results, type_name="TagDataArchiveRecordResult"))

    @respx.mock
    def test_sends_spec_payload(self, mock_client):
        route = respx.post(self.URL).mock(return_value=self._response([]))

        ProcessData(mock_client).get_adjacent_record(self.SERVER_ID, [self.TAG_A, self.TAG_B], self.AT, "1min")

        assert json.loads(route.calls.last.request.content) == {
            "ServerId": self.SERVER_ID,
            "Archive": "1min",
            "TagIds": [self.TAG_A, self.TAG_B],
            "Timestamp": "2024-01-15T12:00:00.000Z",
            "Mode": "previous",
        }

    @respx.mock
    def test_timestamp_is_sent_as_utc(self, mock_client):
        """Like every other outgoing datetime (#96): aware values convert to UTC, naive ones are UTC."""
        from datetime import timezone

        route = respx.post(self.URL).mock(return_value=self._response([]))
        pd_api = ProcessData(mock_client)

        pd_api.get_adjacent_record(
            self.SERVER_ID, [self.TAG_A], datetime(2024, 1, 15, 7, tzinfo=timezone(timedelta(hours=-5))), "1min"
        )
        pd_api.get_adjacent_record(self.SERVER_ID, [self.TAG_A], datetime(2024, 1, 15, 12), "1min")

        assert [json.loads(c.request.content)["Timestamp"] for c in route.calls] == ["2024-01-15T12:00:00.000Z"] * 2

    @respx.mock
    def test_next_mode(self, mock_client):
        route = respx.post(self.URL).mock(return_value=self._response([]))

        ProcessData(mock_client).get_adjacent_record(self.SERVER_ID, [self.TAG_A], self.AT, "raw", mode="next")

        assert json.loads(route.calls.last.request.content)["Mode"] == "next"

    def test_invalid_mode_raises_without_request(self, mock_client):
        with respx.mock(assert_all_called=False) as router:
            route = router.post(self.URL)
            pd_api = ProcessData(mock_client)
            with pytest.raises(ValueError, match="mode must be 'previous' or 'next'"):
                # A bad mode is a type error too; this checks the runtime guard for untyped callers.
                pd_api.get_adjacent_record(self.SERVER_ID, [self.TAG_A], self.AT, "1min", mode="last")  # ty: ignore[invalid-argument-type]
            assert not route.called

    @respx.mock
    def test_parses_records_and_per_tag_errors(self, mock_client, caplog):
        respx.post(self.URL).mock(
            return_value=self._response(
                [
                    {
                        "TagId": self.TAG_A,
                        "HttpCode": 200,
                        "Data": {"Timestamp": "2024-01-15T11:59:00Z", "Value": 42.5, "Status": 0},
                    },
                    {"TagId": self.TAG_B, "HttpCode": 404, "Error": "Tag not found", "Data": None},
                ]
            )
        )

        with caplog.at_level("ERROR", logger="atonix.processdata"):
            a, b = ProcessData(mock_client).get_adjacent_record(
                self.SERVER_ID, [self.TAG_A, self.TAG_B], self.AT, "1min"
            )

        assert isinstance(a, TagRecord)
        assert (a.tag_id, a.timestamp, a.value, a.status, a.ok) == (
            self.TAG_A,
            datetime(2024, 1, 15, 11, 59, tzinfo=UTC),
            42.5,
            0,
            True,
        )
        assert (b.tag_id, b.http_code, b.error, b.timestamp, b.value, b.ok) == (
            self.TAG_B,
            404,
            "Tag not found",
            None,
            None,
            False,
        )
        assert f"Failed to retrieve archive record for tag {self.TAG_B}: Code 404" in caplog.text

    @respx.mock
    def test_api_failure_raises(self, mock_client):
        respx.post(self.URL).mock(
            return_value=Response(
                200, json={"Success": False, "StatusCode": 400, "Results": [{"Message": "Bad archive", "Code": 400}]}
            )
        )

        with pytest.raises(AtonixError, match="Bad archive"):
            ProcessData(mock_client).get_adjacent_record(self.SERVER_ID, [self.TAG_A], self.AT, "nope")


class TestArchiveCache:
    """get_data_for_range caches archive intervals per server on the resource (#25)."""

    SERVER_ID = "33333333-3333-3333-3333-333333333333"
    OTHER_SERVER_ID = "55555555-5555-5555-5555-555555555555"
    TAG_ID = "44444444-4444-4444-4444-444444444444"
    START = datetime(2024, 1, 15, 12, 0, tzinfo=UTC)
    END = datetime(2024, 1, 15, 12, 30, tzinfo=UTC)

    def _mock(self, *server_ids: str) -> list[respx.Route]:
        routes = [
            respx.get(f"{BASE_URL}/v1/processdata/servers/{sid}/archives").mock(
                return_value=Response(200, json=make_api_response(make_archives(4)))
            )
            for sid in server_ids
        ]
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=query_echo_side_effect)
        return routes

    def _read(self, pd_api: ProcessData, archive, server_id: str = SERVER_ID) -> list[TagData]:
        return pd_api.get_data_for_range(server_id, self.START, self.END, [self.TAG_ID], archive)

    @respx.mock
    def test_repeated_reads_look_up_archives_once(self, mock_client):
        (archives,) = self._mock(self.SERVER_ID)
        pd_api = ProcessData(mock_client)

        for _ in range(3):
            self._read(pd_api, "1min")

        assert archives.call_count == 1
        assert respx.calls.call_count == 4  # 1 lookup + 3 queries

    @respx.mock
    def test_other_archive_on_same_server_is_served_from_cache(self, mock_client):
        """One lookup caches every archive on the server, matched case-insensitively."""
        (archives,) = self._mock(self.SERVER_ID)
        pd_api = ProcessData(mock_client)

        self._read(pd_api, "1min")
        self._read(pd_api, "60MIN")

        assert archives.call_count == 1
        assert json.loads(respx.calls[-1].request.content)["Archive"] == "60MIN"

    @respx.mock
    def test_cache_is_per_server(self, mock_client):
        first, second = self._mock(self.SERVER_ID, self.OTHER_SERVER_ID)
        pd_api = ProcessData(mock_client)

        self._read(pd_api, "1min")
        self._read(pd_api, "1min", server_id=self.OTHER_SERVER_ID)
        self._read(pd_api, "1min", server_id=self.OTHER_SERVER_ID)

        assert first.call_count == 1
        assert second.call_count == 1

    @respx.mock
    def test_cache_is_per_resource_instance(self, mock_private_key):
        """Each client starts with an empty cache."""
        (archives,) = self._mock(self.SERVER_ID)
        for _ in range(2):
            client = AtonixClient(api_key="testkey", private_key=mock_private_key, max_retries=1)
            self._read(client.process_data, "1min")
            client.close()

        assert archives.call_count == 2

    @respx.mock
    def test_archive_object_skips_lookup(self, mock_client):
        (archives,) = self._mock(self.SERVER_ID)

        self._read(ProcessData(mock_client), Archive(Name="5min", Interval=300))

        assert archives.call_count == 0
        assert json.loads(respx.calls.last.request.content)["Archive"] == "5min"

    @respx.mock
    def test_archive_object_interval_sizes_the_query(self, mock_client):
        """The interval comes from the Archive object, so it drives chunking without a lookup."""
        self._mock(self.SERVER_ID)
        start = datetime(2024, 1, 1, tzinfo=UTC)

        ProcessData(mock_client).get_data_for_range(
            self.SERVER_ID, start, start + timedelta(days=200), [self.TAG_ID], Archive(Name="1min", Interval=60)
        )

        assert respx.calls.call_count == 2  # 288,001 points at 60s: two time windows, no lookup

    @respx.mock
    def test_unknown_archive_refetches_and_raises(self, mock_client):
        """A name missing from the cache triggers a fresh lookup, in case the archive is new."""
        (archives,) = self._mock(self.SERVER_ID)
        pd_api = ProcessData(mock_client)
        self._read(pd_api, "1min")

        for _ in range(2):
            with pytest.raises(NoResultsError, match="Archive `7min` not found"):
                self._read(pd_api, "7min")

        assert archives.call_count == 3

    @respx.mock
    def test_new_archive_found_after_refetch(self, mock_client):
        respx.get(f"{BASE_URL}/v1/processdata/servers/{self.SERVER_ID}/archives").mock(
            side_effect=[
                Response(200, json=make_api_response([make_archive("1min", 60)])),
                Response(200, json=make_api_response([make_archive("1min", 60), make_archive("10min", 600)])),
            ]
        )
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=query_echo_side_effect)
        pd_api = ProcessData(mock_client)

        self._read(pd_api, "1min")
        self._read(pd_api, "10min")
        self._read(pd_api, "10min")
        self._read(pd_api, "1min")

        assert respx.routes[0].call_count == 2

    @respx.mock
    def test_lookup_reads_every_page(self, mock_client):
        """Archives past the first page (take=50) are found and cached too."""
        first_page = [make_archive(f"a{i}", 60) for i in range(50)]
        route = respx.get(f"{BASE_URL}/v1/processdata/servers/{self.SERVER_ID}/archives").mock(
            side_effect=[
                Response(200, json=make_api_response(first_page)),
                Response(200, json=make_api_response([make_archive("late", 3600)])),
            ]
        )
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=query_echo_side_effect)
        pd_api = ProcessData(mock_client)

        self._read(pd_api, "late")
        self._read(pd_api, "a0")

        assert route.call_count == 2
        assert [c.request.url.params["skip"] for c in route.calls] == ["0", "50"]

    @respx.mock
    def test_failed_lookup_is_not_cached(self, mock_client):
        route = respx.get(f"{BASE_URL}/v1/processdata/servers/{self.SERVER_ID}/archives").mock(
            side_effect=[
                Response(500, json={"Results": [{"Message": "boom"}]}),
                Response(200, json=make_api_response(make_archives(4))),
            ]
        )
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(side_effect=query_echo_side_effect)
        pd_api = ProcessData(mock_client)

        with pytest.raises(AtonixError):
            self._read(pd_api, "1min")
        self._read(pd_api, "1min")

        assert route.call_count == 2

    @pytest.mark.anyio
    @respx.mock
    async def test_async_repeated_reads_look_up_archives_once(self, mock_private_key):
        (archives,) = self._mock(self.SERVER_ID)
        async with AsyncAtonixClient(api_key="testkey", private_key=mock_private_key, max_retries=1) as client:
            for archive in ("1min", "1MIN", "5min"):
                await client.process_data.get_data_for_range(
                    self.SERVER_ID, self.START, self.END, [self.TAG_ID], archive
                )
            await client.process_data.get_data_for_range(
                self.SERVER_ID, self.START, self.END, [self.TAG_ID], Archive(Name="raw", Interval=0)
            )

        assert archives.call_count == 1
        assert respx.calls.call_count == 5
