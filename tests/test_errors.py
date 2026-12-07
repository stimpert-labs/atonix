# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""One error model for every failure path (#14)."""

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
import respx
from httpx import Response

from atonix import (
    APIError,
    AtonixError,
    AuthenticationError,
    NoResultsError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServerError,
    UnexpectedResponseError,
)
from atonix.client import _exception_for_code
from atonix.object_models.issues import IssueCreate
from tests.conftest import BASE_URL, make_api_response

ASSET_ID = "00000000-0000-0000-0000-000000000001"
MODEL_ID = "22222222-2222-2222-2222-222222222222"
SERVER_ID = "33333333-3333-3333-3333-333333333333"


def _failure_body(code, message="Something went wrong"):
    return {"Success": False, "StatusCode": 200, "Results": [{"Code": code, "Message": message}]}


class TestExceptionForCode:
    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            (401, AuthenticationError),
            ("401", AuthenticationError),
            (403, PermissionDeniedError),
            (404, NotFoundError),
            (429, RateLimitError),
            ("429", RateLimitError),
            (500, ServerError),
            (503, ServerError),
            ("599", ServerError),
            (400, APIError),
            (422, APIError),
            ("E1234", APIError),
            (None, APIError),
        ],
    )
    def test_mapping(self, code, expected):
        assert _exception_for_code(code) is expected


class TestHTTPStatusErrors:
    """Every exception raised for an HTTP failure carries the response's context."""

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (400, APIError),
            (401, AuthenticationError),
            (403, PermissionDeniedError),
            (404, NotFoundError),
            (429, RateLimitError),
            (500, ServerError),
            (503, ServerError),
        ],
    )
    @respx.mock
    def test_status_and_body_on_every_exception(self, mock_client, status, expected):
        body = {"Success": False, "Results": [{"Code": "E42", "Message": "Nope"}]}
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(status, json=body))

        with pytest.raises(expected) as excinfo:
            mock_client.get("/v1/assets")

        err = excinfo.value
        assert type(err) is expected
        assert err.status_code == status
        assert json.loads(err.response_content) == body
        assert err.code == "E42"
        assert "Nope" in str(err)

    @respx.mock
    def test_non_object_error_body_is_handled(self, mock_client):
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(400, json=["not", "an", "object"]))

        with pytest.raises(APIError) as excinfo:
            mock_client.get("/v1/assets")
        assert excinfo.value.status_code == 400
        assert excinfo.value.code is None

    @respx.mock
    def test_retry_after_seconds(self, mock_client):
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(429, headers={"Retry-After": "12"}))

        with pytest.raises(RateLimitError) as excinfo:
            mock_client.get("/v1/assets")
        assert excinfo.value.retry_after == 12.0

    @respx.mock
    def test_retry_after_http_date(self, mock_client):
        when = datetime.now(UTC) + timedelta(seconds=120)
        respx.get(f"{BASE_URL}/v1/assets").mock(
            return_value=Response(429, headers={"Retry-After": format_datetime(when, usegmt=True)})
        )

        with pytest.raises(RateLimitError) as excinfo:
            mock_client.get("/v1/assets")
        retry_after = excinfo.value.retry_after
        assert retry_after is not None
        assert 100 < retry_after <= 120

    @pytest.mark.parametrize("header", [None, "soon"])
    @respx.mock
    def test_retry_after_missing_or_unreadable(self, mock_client, header):
        headers = {"Retry-After": header} if header else {}
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(429, headers=headers))

        with pytest.raises(RateLimitError) as excinfo:
            mock_client.get("/v1/assets")
        assert excinfo.value.retry_after is None


class TestInBodyErrors:
    """An HTTP 200 with ``Success: false`` maps its body code exactly like an HTTP status."""

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            (401, AuthenticationError),
            (403, PermissionDeniedError),
            (404, NotFoundError),
            (429, RateLimitError),
            ("429", RateLimitError),
            (500, ServerError),
            (503, ServerError),
            (400, APIError),
            ("E1234", APIError),
        ],
    )
    @respx.mock
    def test_body_code_mapping(self, mock_client, code, expected):
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(200, json=_failure_body(code)))

        with pytest.raises(expected) as excinfo:
            mock_client.get("/v1/assets")

        err = excinfo.value
        assert type(err) is expected
        assert err.status_code == 200
        assert err.code == code
        assert err.response_content
        assert str(err).startswith(f"{code}: Something went wrong")

    @respx.mock
    def test_failure_without_code_is_api_error(self, mock_client):
        body = {"Success": False, "Results": [{"Message": "Something went wrong"}]}
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(200, json=body))

        with pytest.raises(APIError) as excinfo:
            mock_client.get("/v1/assets")
        assert type(excinfo.value) is APIError
        assert excinfo.value.code is None
        assert str(excinfo.value).startswith("200: Something went wrong")

    @respx.mock
    def test_failure_without_results_is_api_error(self, mock_client):
        respx.get(f"{BASE_URL}/v1/assets").mock(return_value=Response(200, json={"Success": False}))

        with pytest.raises(APIError) as excinfo:
            mock_client.get("/v1/assets")
        assert excinfo.value.status_code == 200
        assert excinfo.value.code is None


class TestNoResults:
    """An empty single-item lookup raises NoResultsError: a NotFoundError that is also a ValueError."""

    @staticmethod
    def _assert_no_results(err):
        assert isinstance(err, NotFoundError)
        assert isinstance(err, AtonixError)
        assert isinstance(err, ValueError)

    @respx.mock
    def test_single_item_lookup(self, mock_client):
        respx.get(f"{BASE_URL}/v1/assets/{ASSET_ID}").mock(return_value=Response(200, json=make_api_response([])))

        with pytest.raises(NoResultsError) as excinfo:
            mock_client.assets.get_asset_details(ASSET_ID)
        self._assert_no_results(excinfo.value)

    @respx.mock
    def test_model_config_was_index_error(self, mock_client):
        respx.get(f"{BASE_URL}/v1/models/{MODEL_ID}/config").mock(
            return_value=Response(200, json=make_api_response([], type_name="ModelConfiguration"))
        )

        with pytest.raises(NoResultsError) as excinfo:
            mock_client.models.get_model_config(MODEL_ID)
        self._assert_no_results(excinfo.value)

    @respx.mock
    def test_unknown_archive(self, mock_client):
        respx.get(f"{BASE_URL}/v1/processdata/servers/{SERVER_ID}/archives").mock(
            return_value=Response(200, json=make_api_response([{"Name": "1hour", "Interval": 3600}]))
        )

        start = datetime(2024, 1, 1, tzinfo=UTC)
        with pytest.raises(NoResultsError, match="Archive `1min` not found"):
            mock_client.process_data.get_data_for_range(SERVER_ID, start, start + timedelta(hours=1), ["tag-1"], "1min")


class TestUnexpectedResponses:
    """A success response with the wrong content raises UnexpectedResponseError: an APIError and a ValueError."""

    @staticmethod
    def _assert_unexpected(err):
        assert isinstance(err, APIError)
        assert isinstance(err, ValueError)

    @respx.mock
    def test_body_that_does_not_match_the_model(self, mock_client):
        respx.get(f"{BASE_URL}/v1/assets/{ASSET_ID}").mock(
            return_value=Response(200, json=make_api_response([{"Unrelated": "shape"}]))
        )

        with pytest.raises(UnexpectedResponseError) as excinfo:
            mock_client.assets.get_asset_details(ASSET_ID)
        self._assert_unexpected(excinfo.value)

    @respx.mock
    def test_create_without_result(self, mock_client):
        respx.post(f"{BASE_URL}/v1/issues").mock(return_value=Response(200, json=make_api_response([])))

        issue = IssueCreate(asset_id=ASSET_ID, title="t", category_desc="c", issue_class_type_desc="m")
        with pytest.raises(UnexpectedResponseError) as excinfo:
            mock_client.issues.create_issue(issue)
        self._assert_unexpected(excinfo.value)

    @respx.mock
    def test_process_data_response_without_success_flag(self, mock_client):
        respx.get(f"{BASE_URL}/v1/processdata/servers/{SERVER_ID}/archives").mock(
            return_value=Response(200, json=make_api_response([{"Name": "1min", "Interval": 60}]))
        )
        respx.post(f"{BASE_URL}/v1/processdata/query").mock(return_value=Response(200, json={"Results": []}))

        start = datetime(2024, 1, 1, tzinfo=UTC)
        with pytest.raises(UnexpectedResponseError) as excinfo:
            mock_client.process_data.get_data_for_range(SERVER_ID, start, start + timedelta(hours=1), ["tag-1"], "1min")
        self._assert_unexpected(excinfo.value)


class TestStrictGetModel:
    """get_model(strict=True) documents AtonixError; every failure it can raise now is one."""

    @respx.mock
    def test_empty_config(self, mock_client):
        respx.get(f"{BASE_URL}/v1/models/{MODEL_ID}/config").mock(
            return_value=Response(200, json=make_api_response([]))
        )

        with pytest.raises(AtonixError):
            mock_client.models.get_model(MODEL_ID, include_config=True, strict=True)

    @respx.mock
    def test_malformed_config(self, mock_client):
        respx.get(f"{BASE_URL}/v1/models/{MODEL_ID}/config").mock(
            return_value=Response(200, json=make_api_response([{"Active": "not-a-bool"}]))
        )

        with pytest.raises(AtonixError):
            mock_client.models.get_model(MODEL_ID, include_config=True, strict=True)

    @respx.mock
    def test_non_strict_still_swallows(self, mock_client):
        respx.get(f"{BASE_URL}/v1/models/{MODEL_ID}/config").mock(
            return_value=Response(200, json=make_api_response([]))
        )

        assert mock_client.models.get_model(MODEL_ID, include_config=True).config is None


class TestBackwardCompatibility:
    def test_api_error_positional_arguments(self):
        err = APIError("boom", 418, "body")
        assert (err.status_code, err.response_content, err.code) == (418, "body", None)
        assert str(err) == "boom (Status: 418)"

    def test_message_only_exceptions_still_work(self):
        err = NotFoundError("missing")
        assert str(err) == "missing"
        assert err.status_code is None
