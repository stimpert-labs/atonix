# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from atonix.object_models.processdata import TagData


class AtonixError(Exception):
    """Base exception for all Atonix library errors."""

    pass


class AuthenticationError(AtonixError):
    """Raised when authentication fails or the API key is invalid (401)."""

    pass


class PermissionDeniedError(AtonixError):
    """Raised when the user does not have permission to access a resource (403)."""

    pass


class NotFoundError(AtonixError):
    """Raised when a requested resource (Asset, Tag, etc.) is not found (404)."""

    pass


class RateLimitError(AtonixError):
    """Raised when the API rate limit is exceeded (429) after all retry attempts."""

    pass


class ServerError(AtonixError):
    """Raised when the Atonix server returns an internal error (5xx)."""

    pass


class APIError(AtonixError):
    """
    Raised for other non-success API responses or network-related issues.

    Attributes:
        status_code: The HTTP status code returned by the API.
        response_content: The raw response body from the server.
    """

    def __init__(self, message: str, status_code: int | None = None, response_content: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_content = response_content

    def __str__(self):
        if self.status_code:
            return f"{super().__str__()} (Status: {self.status_code})"
        return super().__str__()


class QuerySizeError(AtonixError, ValueError):
    """
    Raised when a process data read exceeds the per-query point limit and chunking is disabled.

    Also subclasses ``ValueError`` for backward compatibility with code that caught the
    bare ``ValueError`` previously raised in this situation.

    Attributes:
        limit: Maximum tag x timestamp points allowed per query.
        tag_count: Number of tags requested.
        timestamps_per_tag: Estimated number of timestamps per tag for the requested range.
        total_points: Estimated total points (``tag_count * timestamps_per_tag``).
    """

    def __init__(self, limit: int, tag_count: int, timestamps_per_tag: float):
        self.limit = limit
        self.tag_count = tag_count
        self.timestamps_per_tag = timestamps_per_tag
        self.total_points = tag_count * timestamps_per_tag
        super().__init__(
            f"Query size exceeds limit of {limit} points: {tag_count} tags x "
            f"{timestamps_per_tag:.0f} timestamps per tag = {self.total_points:.0f} points."
        )


class TagDataError(APIError):
    """
    Raised by ``get_data_for_range(..., raise_on_tag_error=True)`` when the API reports a failure for one or more tags.

    The query as a whole succeeded, but ``/v1/processdata/query`` reports success per tag,
    and at least one tag came back with a non-2xx ``HttpCode``.

    Attributes:
        failures: The failed tags' ``TagData`` entries, each with ``tag_id``, ``http_code`` and ``error``.
        results: Every tag's ``TagData``, failed and successful, as ``get_data_for_range`` would
            have returned them, so the successful series aren't lost.
    """

    def __init__(self, failures: list[TagData], results: list[TagData]):
        self.failures = failures
        self.results = results
        details = "; ".join(f"{t.tag_id}: HTTP {t.http_code}" + (f" ({t.error})" if t.error else "") for t in failures)
        super().__init__(f"Process data read failed for {len(failures)} of {len(results)} tag(s): {details}")
