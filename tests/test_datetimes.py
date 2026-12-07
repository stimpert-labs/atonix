# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""Every outgoing datetime uses one rule: aware is converted to UTC, naive is taken as UTC (#96)."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
import respx
from httpx import Response

from atonix._datetime import as_utc, to_wire
from atonix.object_models.issues import IssueCreate, IssuePatch
from atonix.object_models.processdata import TagData
from tests.conftest import BASE_URL, make_api_response, make_issue

ASSET_ID = "00000000-0000-0000-0000-000000000001"
ISSUE_ID = "11111111-1111-1111-1111-111111111111"
MODEL_ID = "22222222-2222-2222-2222-222222222222"
SERVER_ID = "33333333-3333-3333-3333-333333333333"

EXPECTED = "2024-01-01T12:00:00.000Z"
# One instant, written three ways. All three must reach the API as EXPECTED.
SAME_INSTANT = {
    "naive": datetime(2024, 1, 1, 12),
    "utc": datetime(2024, 1, 1, 12, tzinfo=UTC),
    "utc-6": datetime(2024, 1, 1, 6, tzinfo=timezone(timedelta(hours=-6))),
}
FORMS = pytest.mark.parametrize("dt", SAME_INSTANT.values(), ids=SAME_INSTANT.keys())


class TestHelpers:
    def test_naive_is_taken_as_utc(self):
        assert as_utc(datetime(2024, 1, 1, 12)) == datetime(2024, 1, 1, 12, tzinfo=UTC)

    def test_aware_is_converted_to_utc(self):
        converted = as_utc(SAME_INSTANT["utc-6"])
        assert converted.tzinfo is UTC
        assert converted == datetime(2024, 1, 1, 12, tzinfo=UTC)

    @FORMS
    def test_to_wire_always_has_z_offset(self, dt):
        assert to_wire(dt) == EXPECTED

    def test_to_wire_keeps_milliseconds(self):
        assert to_wire(datetime(2024, 1, 1, 12, 0, 0, 123000)) == "2024-01-01T12:00:00.123Z"

    def test_to_wire_keeps_sub_millisecond_precision(self):
        assert to_wire(datetime(2024, 1, 1, 12, 0, 0, 123456)) == "2024-01-01T12:00:00.123456Z"


class TestQueryParams:
    @FORMS
    @respx.mock
    def test_assets_get_children(self, mock_client, dt):
        route = respx.get(f"{BASE_URL}/v1/assets/{ASSET_ID}/assets").mock(
            return_value=Response(200, json=make_api_response([]))
        )
        list(mock_client.assets.get_children(ASSET_ID, changed_after=dt, changed_before=dt))
        params = route.calls.last.request.url.params
        assert params["changedAfter"] == params["changedBefore"] == EXPECTED

    @FORMS
    @respx.mock
    def test_issues_get_issues(self, mock_client, dt):
        route = respx.get(f"{BASE_URL}/v1/issues").mock(return_value=Response(200, json=make_api_response([])))
        list(mock_client.issues.get_issues(ASSET_ID, changed_after=dt, changed_before=dt))
        params = route.calls.last.request.url.params
        assert params["changedAfter"] == params["changedBefore"] == EXPECTED

    @FORMS
    @respx.mock
    def test_models_get_model_actions(self, mock_client, dt):
        route = respx.get(f"{BASE_URL}/v1/models/{MODEL_ID}/actions").mock(
            return_value=Response(200, json=make_api_response([]))
        )
        list(mock_client.models.get_model_actions(MODEL_ID, changed_after=dt, changed_before=dt))
        params = route.calls.last.request.url.params
        assert params["changedAfter"] == params["changedBefore"] == EXPECTED

    @FORMS
    @respx.mock
    def test_process_data_get_tags_list(self, mock_client, dt):
        route = respx.get(f"{BASE_URL}/v1/processdata/servers/{SERVER_ID}/tags").mock(
            return_value=Response(200, json=make_api_response([]))
        )
        list(mock_client.process_data.get_tags_list(SERVER_ID, changed_after=dt, changed_before=dt))
        params = route.calls.last.request.url.params
        assert params["changedAfter"] == params["changedBefore"] == EXPECTED


class TestRequestBodies:
    @staticmethod
    def _mock_archives():
        respx.get(f"{BASE_URL}/v1/processdata/servers/{SERVER_ID}/archives").mock(
            return_value=Response(200, json=make_api_response([{"Name": "1min", "Interval": 60}]))
        )

    @FORMS
    @respx.mock
    def test_process_data_query_window(self, mock_client, dt):
        self._mock_archives()
        route = respx.post(f"{BASE_URL}/v1/processdata/query").mock(
            return_value=Response(200, json=make_api_response([]))
        )
        mock_client.process_data.get_data_for_range(SERVER_ID, dt, dt + timedelta(hours=1), ["tag-1"], "1min")
        payload = json.loads(route.calls.last.request.content)
        assert payload["Start"] == EXPECTED
        assert payload["End"] == "2024-01-01T13:00:00.000Z"

    @respx.mock
    def test_process_data_query_accepts_naive_and_aware_mixed(self, mock_client):
        """Mixing naive and aware bounds used to fail with a raw TypeError from the comparison."""
        self._mock_archives()
        route = respx.post(f"{BASE_URL}/v1/processdata/query").mock(
            return_value=Response(200, json=make_api_response([]))
        )
        start = datetime(2024, 1, 1, 12)
        end = datetime(2024, 1, 1, 13, tzinfo=UTC)
        mock_client.process_data.get_data_for_range(SERVER_ID, start, end, ["tag-1"], "1min")
        payload = json.loads(route.calls.last.request.content)
        assert (payload["Start"], payload["End"]) == (EXPECTED, "2024-01-01T13:00:00.000Z")

    def test_process_data_query_mixed_reversed_range_raises_value_error(self, mock_client):
        with pytest.raises(ValueError, match="Start time must be before end time"):
            mock_client.process_data.get_data_for_range(
                SERVER_ID, datetime(2024, 1, 1, 13), datetime(2024, 1, 1, 12, tzinfo=UTC), ["tag-1"], "1min"
            )

    @FORMS
    @respx.mock
    def test_process_data_write_timestamps(self, mock_client, dt):
        route = respx.post(f"{BASE_URL}/v1/processdata/write").mock(
            return_value=Response(200, json=make_api_response([]))
        )
        data = [TagData(tag_id="tag-1", timestamps=[dt], values=[1.0], statuses=[0])]
        mock_client.process_data.write_tag_data(SERVER_ID, "1min", data)
        payload = json.loads(route.calls.last.request.content)
        assert payload["TagData"][0]["Data"]["Timestamps"] == [EXPECTED]

    @FORMS
    @respx.mock
    def test_create_issue_resolve_by_date(self, mock_client, dt):
        """A datetime in a JSON body used to fail with 'datetime is not JSON serializable'."""
        route = respx.post(f"{BASE_URL}/v1/issues").mock(
            return_value=Response(200, json=make_api_response([make_issue()], type_name="Issue"))
        )
        issue = IssueCreate(
            asset_id=ASSET_ID,
            title="New Issue",
            category_desc="Maintenance",
            issue_class_type_desc="Mechanical",
            resolve_by_date=dt,
        )
        mock_client.issues.create_issue(issue)
        assert json.loads(route.calls.last.request.content)["ResolveByDate"] == EXPECTED

    @FORMS
    @respx.mock
    def test_patch_issue_resolve_by_date(self, mock_client, dt):
        route = respx.patch(f"{BASE_URL}/v1/issues/{ISSUE_ID}").mock(
            return_value=Response(200, json=make_api_response([make_issue()], type_name="Issue"))
        )
        mock_client.issues.patch_issue(ISSUE_ID, IssuePatch(resolve_by_date=dt))
        assert json.loads(route.calls.last.request.content)["ResolveByDate"] == EXPECTED

    def test_python_model_dump_still_returns_datetime(self):
        """The JSON serializer must not change model_dump() for callers using the models directly."""
        patch = IssuePatch(resolve_by_date=SAME_INSTANT["naive"])
        assert patch.model_dump()["resolve_by_date"] == SAME_INSTANT["naive"]
