# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""Tests for RetryPolicy and how the clients apply it (#9)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
import respx
from httpx import Response

from atonix import AsyncAtonixClient, AtonixClient, RetryPolicy
from atonix.exceptions import APIError, NotFoundError, RateLimitError, ServerError
from atonix.retry import DEFAULT_RETRY_STATUSES, _parse_retry_after
from tests.conftest import BASE_URL, make_api_response

URL = f"{BASE_URL}/v1/assets"


def _resp(status: int, **headers: str) -> httpx.Response:
    return httpx.Response(status, headers=headers)


class TestRetryPolicy:
    def test_defaults(self):
        policy = RetryPolicy()
        assert policy.max_attempts == 3
        assert policy.jitter is True
        assert policy.retry_statuses == DEFAULT_RETRY_STATUSES == {429, 500, 502, 503, 504}
        assert policy.respect_retry_after is True

    def test_disabled(self):
        policy = RetryPolicy.disabled()
        assert policy.max_attempts == 1
        assert not policy.should_retry(1, "GET", response=_resp(503))
        assert not policy.should_retry(1, "GET", error=httpx.ConnectError("boom"))

    def test_retry_statuses_are_frozen(self):
        policy = RetryPolicy(retry_statuses=[503, 429, 503])
        assert policy.retry_statuses == frozenset({429, 503})
        assert isinstance(policy.retry_statuses, frozenset)
        hash(policy)  # frozen dataclass stays hashable

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"max_attempts": 0}, "max_attempts"),
            ({"backoff_factor": -1}, "backoff_factor"),
            ({"max_backoff": -0.1}, "max_backoff"),
            ({"max_retry_after": -5}, "max_retry_after"),
        ],
    )
    def test_validation(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            RetryPolicy(**kwargs)

    def test_should_retry_stops_at_max_attempts(self):
        policy = RetryPolicy(max_attempts=3)
        assert policy.should_retry(1, "GET", response=_resp(503))
        assert policy.should_retry(2, "GET", response=_resp(503))
        assert not policy.should_retry(3, "GET", response=_resp(503))

    @pytest.mark.parametrize(("status", "retried"), [(429, True), (500, True), (504, True), (400, False), (404, False)])
    def test_should_retry_by_status(self, status, retried):
        assert RetryPolicy().should_retry(1, "GET", response=_resp(status)) is retried

    def test_custom_retry_statuses(self):
        policy = RetryPolicy(retry_statuses={409})
        assert policy.should_retry(1, "GET", response=_resp(409))
        assert not policy.should_retry(1, "GET", response=_resp(503))

    def test_network_errors_can_be_excluded(self):
        error = httpx.ConnectError("boom")
        assert RetryPolicy().should_retry(1, "GET", error=error)
        assert not RetryPolicy(retry_network_errors=False).should_retry(1, "GET", error=error)

    @pytest.mark.parametrize(
        ("method", "idempotent", "status", "retried"),
        [
            ("POST", None, 503, False),  # may have been processed
            ("POST", None, 429, True),  # rejected unprocessed
            ("PATCH", None, 500, False),
            ("POST", True, 503, True),  # caller vouches it's safe
            ("GET", False, 503, False),  # caller opts out
            ("GET", False, 429, True),
            ("put", None, 502, True),
        ],
    )
    def test_should_retry_status_by_idempotency(self, method, idempotent, status, retried):
        policy = RetryPolicy()
        assert policy.should_retry(1, method, response=_resp(status), idempotent=idempotent) is retried

    @pytest.mark.parametrize(
        ("error", "retried"),
        [
            (httpx.ConnectError("refused"), True),
            (httpx.ConnectTimeout("slow connect"), True),
            (httpx.PoolTimeout("pool"), True),
            (httpx.ReadTimeout("slow read"), False),
            (httpx.RemoteProtocolError("disconnected"), False),
        ],
    )
    def test_should_retry_post_errors_only_if_not_sent(self, error, retried):
        assert RetryPolicy().should_retry(1, "POST", error=error) is retried

    def test_429_not_retried_when_excluded_from_statuses(self):
        assert not RetryPolicy(retry_statuses={503}).should_retry(1, "POST", response=_resp(429))

    def test_backoff_without_jitter_doubles_and_caps(self):
        policy = RetryPolicy(jitter=False, backoff_factor=0.5, max_backoff=3)
        assert [policy.get_delay(n) for n in range(1, 6)] == [0.5, 1.0, 2.0, 3.0, 3.0]

    def test_full_jitter_draws_between_zero_and_backoff(self, monkeypatch):
        calls = []
        monkeypatch.setattr("atonix.retry.random.uniform", lambda lo, hi: calls.append((lo, hi)) or hi / 2)
        policy = RetryPolicy(backoff_factor=1, max_backoff=30)

        assert policy.get_delay(3) == 2.0
        assert calls == [(0, 4)]

    def test_jitter_stays_in_range(self):
        policy = RetryPolicy(backoff_factor=2, max_backoff=5)
        delays = [policy.get_delay(4) for _ in range(200)]
        assert all(0 <= d <= 5 for d in delays)
        assert len(set(delays)) > 1

    def test_retry_after_seconds(self):
        assert RetryPolicy().get_delay(1, response=_resp(429, **{"Retry-After": "7"})) == 7.0

    def test_retry_after_http_date(self):
        when = datetime.now(UTC) + timedelta(seconds=20)
        delay = RetryPolicy().get_delay(1, response=_resp(503, **{"Retry-After": format_datetime(when, usegmt=True)}))
        assert 18 <= delay <= 20

    def test_retry_after_is_capped(self):
        policy = RetryPolicy(max_retry_after=10)
        assert policy.get_delay(1, response=_resp(429, **{"Retry-After": "3600"})) == 10

    def test_retry_after_can_be_ignored(self):
        policy = RetryPolicy(respect_retry_after=False, jitter=False)
        assert policy.get_delay(2, response=_resp(429, **{"Retry-After": "30"})) == 2.0

    def test_invalid_retry_after_falls_back_to_backoff(self):
        policy = RetryPolicy(jitter=False)
        assert policy.get_delay(1, response=_resp(429, **{"Retry-After": "soon"})) == 1.0

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, None), ("", None), ("0", 0.0), ("2.5", 2.5), (" 4 ", 4.0), ("-3", 0.0), ("garbage", None)],
    )
    def test_parse_retry_after(self, value, expected):
        headers = {} if value is None else {"Retry-After": value}
        assert _parse_retry_after(_resp(429, **headers)) == expected

    def test_parse_retry_after_past_date_is_zero(self):
        assert _parse_retry_after(_resp(503, **{"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})) == 0.0


class TestClientConfiguration:
    def test_default_policy(self, mock_private_key):
        client = AtonixClient(api_key="k", private_key=mock_private_key)
        assert client.retry == RetryPolicy()

    def test_retry_argument(self, mock_private_key):
        policy = RetryPolicy(max_attempts=5, jitter=False)
        assert AtonixClient(api_key="k", private_key=mock_private_key, retry=policy).retry is policy

    @pytest.mark.parametrize(("max_retries", "attempts"), [(0, 1), (1, 1), (2, 2), (5, 5)])
    def test_max_retries_alias(self, mock_private_key, max_retries, attempts):
        client = AtonixClient(api_key="k", private_key=mock_private_key, max_retries=max_retries)
        assert client.retry == RetryPolicy(max_attempts=attempts)

    def test_max_retries_and_retry_conflict(self, mock_private_key):
        with pytest.raises(ValueError, match="not both"):
            AtonixClient(api_key="k", private_key=mock_private_key, max_retries=2, retry=RetryPolicy())

    @pytest.mark.anyio
    async def test_async_client_takes_retry(self, mock_private_key):
        policy = RetryPolicy.disabled()
        async with AsyncAtonixClient(api_key="k", private_key=mock_private_key, retry=policy) as client:
            assert client.retry is policy


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """Record sync sleeps instead of waiting."""
    recorded: list[float] = []
    monkeypatch.setattr("atonix.client.time.sleep", recorded.append)
    return recorded


@pytest.fixture
def async_sleeps(monkeypatch) -> list[float]:
    """Record async sleeps instead of waiting."""
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


class TestSyncClientRetries:
    def _client(self, mock_private_key, **policy) -> AtonixClient:
        return AtonixClient(api_key="k", private_key=mock_private_key, retry=RetryPolicy(**policy))

    @respx.mock
    def test_sleeps_policy_backoff_between_attempts(self, mock_private_key, sleeps):
        route = respx.get(URL).mock(
            side_effect=[Response(500), Response(502), Response(200, json=make_api_response([]))]
        )

        self._client(mock_private_key, max_attempts=4, jitter=False, backoff_factor=0.25).get("/v1/assets")

        assert route.call_count == 3
        assert sleeps == [0.25, 0.5]

    @respx.mock
    def test_retry_after_is_respected(self, mock_private_key, sleeps):
        respx.get(URL).mock(
            side_effect=[Response(429, headers={"Retry-After": "4"}), Response(200, json=make_api_response([]))]
        )

        self._client(mock_private_key, jitter=False).get("/v1/assets")

        assert sleeps == [4.0]

    @respx.mock
    def test_gives_up_after_max_attempts(self, mock_private_key, sleeps):
        route = respx.get(URL).mock(return_value=Response(429))

        with pytest.raises(RateLimitError):
            self._client(mock_private_key, max_attempts=3, jitter=False).get("/v1/assets")

        assert route.call_count == 3
        assert sleeps == [1.0, 2.0]

    @respx.mock
    def test_disabled_policy_makes_one_attempt(self, mock_private_key, sleeps):
        route = respx.get(URL).mock(return_value=Response(503))

        with pytest.raises(ServerError):
            AtonixClient(api_key="k", private_key=mock_private_key, retry=RetryPolicy.disabled()).get("/v1/assets")

        assert route.call_count == 1
        assert sleeps == []

    @respx.mock
    def test_network_errors_use_backoff(self, mock_private_key, sleeps):
        """Network errors used to wait a fixed 1s; they now follow the policy's backoff."""
        route = respx.get(URL).mock(
            side_effect=[httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), Response(200, json={})]
        )

        self._client(mock_private_key, jitter=False, backoff_factor=0.1).get("/v1/assets")

        assert route.call_count == 3
        assert sleeps == [0.1, 0.2]

    @respx.mock
    def test_network_errors_not_retried_when_disabled(self, mock_private_key, sleeps):
        route = respx.get(URL).mock(side_effect=httpx.ConnectError("refused"))

        with pytest.raises(APIError, match="Network error"):
            self._client(mock_private_key, retry_network_errors=False).get("/v1/assets")

        assert route.call_count == 1

    @respx.mock
    def test_non_retryable_status_raises_immediately(self, mock_private_key, sleeps):
        route = respx.get(URL).mock(return_value=Response(404, json={"Results": [{"Message": "nope"}]}))

        with pytest.raises(NotFoundError):
            self._client(mock_private_key).get("/v1/assets")

        assert route.call_count == 1

    @respx.mock
    def test_post_waits_retry_after_on_429_but_not_5xx(self, mock_private_key, sleeps):
        route = respx.post(URL).mock(
            side_effect=[Response(429, headers={"Retry-After": "2"}), Response(502), Response(200, json={})]
        )
        client = self._client(mock_private_key, max_attempts=5, jitter=False)

        with pytest.raises(ServerError):
            client.post("/v1/assets", json={})

        assert route.call_count == 2
        assert sleeps == [2.0]

    @respx.mock
    def test_custom_policy_subclass(self, mock_private_key, sleeps):
        """A subclass can override should_retry/get_delay, and sees the HTTP method."""
        seen = []

        class OnlyGets(RetryPolicy):
            def should_retry(self, attempt, method, response=None, error=None, *, idempotent=None):
                seen.append((attempt, method, idempotent))
                return method == "GET" and super().should_retry(
                    attempt, method, response=response, error=error, idempotent=idempotent
                )

            def get_delay(self, attempt, response=None):
                return 0.01 * attempt

        respx.get(URL).mock(side_effect=[Response(503), Response(200, json={})])
        post = respx.post(URL).mock(return_value=Response(503))
        client = AtonixClient(api_key="k", private_key=mock_private_key, retry=OnlyGets())

        client.get("/v1/assets")
        with pytest.raises(ServerError):
            client.request("post", "/v1/assets", json={})

        assert seen == [(1, "GET", True), (1, "POST", False)]
        assert post.call_count == 1
        assert sleeps == [0.01]


class TestAsyncClientRetries:
    @pytest.mark.anyio
    @respx.mock
    async def test_sleeps_policy_backoff_and_retry_after(self, mock_private_key, async_sleeps):
        route = respx.get(URL).mock(
            side_effect=[
                Response(503),
                httpx.ConnectError("refused"),
                Response(429, headers={"Retry-After": "3"}),
                Response(200, json=make_api_response([])),
            ]
        )
        policy = RetryPolicy(max_attempts=4, jitter=False, backoff_factor=0.5)
        async with AsyncAtonixClient(api_key="k", private_key=mock_private_key, retry=policy) as client:
            await client.get("/v1/assets")

        assert route.call_count == 4
        assert async_sleeps == [0.5, 1.0, 3.0]

    @pytest.mark.anyio
    @respx.mock
    async def test_disabled_policy(self, mock_private_key, async_sleeps):
        route = respx.get(URL).mock(return_value=Response(500))
        async with AsyncAtonixClient(api_key="k", private_key=mock_private_key, retry=RetryPolicy.disabled()) as client:
            with pytest.raises(ServerError):
                await client.get("/v1/assets")

        assert route.call_count == 1
        assert async_sleeps == []

    @pytest.mark.anyio
    @respx.mock
    async def test_network_error_exhausts_attempts(self, mock_private_key, async_sleeps):
        route = respx.get(URL).mock(side_effect=httpx.ConnectError("refused"))
        policy = RetryPolicy(max_attempts=2, jitter=False)
        async with AsyncAtonixClient(api_key="k", private_key=mock_private_key, retry=policy) as client:
            with pytest.raises(APIError, match="Network error"):
                await client.get("/v1/assets")

        assert route.call_count == 2
        assert async_sleeps == [1.0]
