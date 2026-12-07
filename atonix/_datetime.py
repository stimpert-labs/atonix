# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""How the library turns ``datetime`` values into what it sends to the API.

Every outgoing datetime (query parameters, JSON bodies, process data write timestamps)
goes through :func:`to_wire`, so one value always means the same instant on every endpoint.

The rule: a timezone-aware datetime is converted to UTC; a naive datetime (no ``tzinfo``)
is taken to already be in UTC. The result always carries an explicit ``Z`` offset.
"""

from __future__ import annotations

from datetime import UTC, datetime


def as_utc(dt: datetime) -> datetime:
    """Return ``dt`` as an aware UTC datetime, treating a naive one as UTC."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_wire(dt: datetime) -> str:
    """Format ``dt`` as an ISO 8601 UTC string, e.g. ``'2024-01-15T12:00:00.000Z'``.

    Naive datetimes are treated as UTC (see :func:`as_utc`). Milliseconds are always
    written; microseconds are kept only when ``dt`` has sub-millisecond precision, so no
    precision is lost.
    """
    utc = as_utc(dt)
    fraction = f"{utc.microsecond:06d}"
    if fraction.endswith("000"):
        fraction = fraction[:3]
    return f"{utc:%Y-%m-%dT%H:%M:%S}.{fraction}Z"
