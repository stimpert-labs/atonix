# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""Retry and backoff policy for the Atonix clients."""

from __future__ import annotations

import random
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime

import httpx

DEFAULT_RETRY_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
"""HTTP statuses retried by default: rate limiting and transient server errors."""


IDEMPOTENT_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
"""Methods RFC 9110 defines as idempotent: sending one twice has the same effect as once."""

# Statuses that mean the server rejected the request without processing it, so retrying is safe
# for any method.
_UNPROCESSED_STATUSES = frozenset({429})

# Errors raised before the request reached the server, so retrying them can't duplicate anything.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _is_idempotent(method: str, idempotent: bool | None) -> bool:
    """Resolve a request's ``idempotent`` flag, defaulting from its HTTP method."""
    return method.upper() in IDEMPOTENT_METHODS if idempotent is None else idempotent


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta-seconds or HTTP-date), or ``None``."""
    value = response.headers.get("Retry-After")
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - time.time())


@dataclass(frozen=True)
class RetryPolicy:
    """How a client retries failed requests and how long it waits between attempts.

    Pass one to ``AtonixClient(retry=...)`` or ``AsyncAtonixClient(retry=...)``. The defaults
    retry 429 and 5xx responses and network errors up to 3 attempts in total, waiting a
    jittered exponential backoff between them, or the server's ``Retry-After`` when it sends one.

    A request that isn't idempotent (a ``POST`` that creates something, by default) is never
    sent again once the server may have acted on it: it is retried only after a 429 or a failed
    connection, which the server never processed. A 5xx, read timeout or dropped connection is
    retried only for idempotent requests. See ``AtonixClient.request`` for how a request's
    ``idempotent`` flag is set.

    The wait before retry ``n`` (``n = 1`` after the first failed attempt) is
    ``min(max_backoff, backoff_factor * 2 ** (n - 1))``. With ``jitter`` on (the default) a
    random delay between 0 and that value is used instead ("full jitter"), so many clients that
    fail at once don't retry in lockstep.

    For custom behavior, subclass and override ``should_retry`` and/or ``get_delay``.

    Attributes:
        max_attempts: Total attempts per request, including the first. ``1`` disables retries.
        backoff_factor: Base delay in seconds for the exponential backoff.
        max_backoff: Upper bound in seconds on the computed backoff (before jitter).
        jitter: Randomize each backoff between 0 and its computed value.
        retry_statuses: HTTP statuses that are retried.
        retry_network_errors: Retry connection errors, timeouts and other transport failures.
        respect_retry_after: Wait as long as a ``Retry-After`` header says, when a retried
            response has one, instead of the computed backoff. No jitter is added.
        max_retry_after: Upper bound in seconds on a ``Retry-After`` wait.
    """

    max_attempts: int = 3
    backoff_factor: float = 1.0
    max_backoff: float = 30.0
    jitter: bool = True
    retry_statuses: Collection[int] = field(default=DEFAULT_RETRY_STATUSES)
    retry_network_errors: bool = True
    respect_retry_after: bool = True
    max_retry_after: float = 60.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        for name in ("backoff_factor", "max_backoff", "max_retry_after"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        # Accept any collection of status codes, but store an immutable set.
        object.__setattr__(self, "retry_statuses", frozenset(self.retry_statuses))

    @classmethod
    def disabled(cls) -> RetryPolicy:
        """A policy that never retries: every request is attempted exactly once."""
        return cls(max_attempts=1)

    def should_retry(
        self,
        attempt: int,
        method: str,
        response: httpx.Response | None = None,
        error: Exception | None = None,
        *,
        idempotent: bool | None = None,
    ) -> bool:
        """Decide whether to retry after a failed attempt.

        Args:
            attempt: The number of the attempt that just failed, starting at 1.
            method: The request's HTTP method, upper-case.
            response: The error response, when the server answered.
            error: The transport error (an ``httpx.RequestError``), when it didn't.
            idempotent: Whether the request is safe to send more than once. ``None`` decides
                from ``method`` (GET, HEAD, OPTIONS, PUT and DELETE are). The client always
                passes the request's resolved value.

        Returns:
            True to retry, False to raise the error now.
        """
        if attempt >= self.max_attempts:
            return False
        safe_to_repeat = _is_idempotent(method, idempotent)
        if response is not None:
            if response.status_code not in self.retry_statuses:
                return False
            # A 5xx can come back after the server already acted on the request.
            return safe_to_repeat or response.status_code in _UNPROCESSED_STATUSES
        if not self.retry_network_errors:
            return False
        # A read timeout or dropped connection can happen after the server processed the request.
        return safe_to_repeat or isinstance(error, _NOT_SENT_ERRORS)

    def get_delay(self, attempt: int, response: httpx.Response | None = None) -> float:
        """Return how many seconds to wait before the next attempt.

        Args:
            attempt: The number of the attempt that just failed, starting at 1.
            response: The error response, when the server answered.
        """
        if self.respect_retry_after and response is not None:
            retry_after = _parse_retry_after(response)
            if retry_after is not None:
                return min(retry_after, self.max_retry_after)
        delay = min(self.max_backoff, self.backoff_factor * 2.0 ** (attempt - 1))
        return random.uniform(0, delay) if self.jitter else delay  # noqa: S311  # jitter, not crypto
