# Error handling

Everything the library raises derives from [`AtonixError`][atonix.AtonixError], so one `except`
catches it all. HTTP failures map to specific subclasses:

| Exception                                                 | Raised for                                                      |
| --------------------------------------------------------- | --------------------------------------------------------------- |
| [`AuthenticationError`][atonix.AuthenticationError]       | 401: bad API key, bad signature, or [clock skew](../getting-started/authentication.md#clock-synchronization) |
| [`PermissionDeniedError`][atonix.PermissionDeniedError]   | 403                                                             |
| [`NotFoundError`][atonix.NotFoundError]                   | 404                                                             |
| [`RateLimitError`][atonix.RateLimitError]                 | 429, after all retries                                          |
| [`ServerError`][atonix.ServerError]                       | 5xx, after all retries                                          |
| [`APIError`][atonix.APIError]                             | Other non-success responses and network failures                |
| [`QuerySizeError`][atonix.QuerySizeError]                 | A process data read over the point limit with `chunk=False`     |

```python
from atonix import AtonixError, NotFoundError

try:
    details = client.assets.get_asset_details("asset-guid")
except NotFoundError:
    details = None
except AtonixError as e:
    print(f"Atonix call failed: {e}")
    raise
```

## Retries

By default, 429 and 5xx responses and network errors are retried before an exception is raised:
up to 3 attempts in total, with exponential backoff and full jitter (a random wait between 0 and
1s, then 0 and 2s, ...), so a fleet of clients that fail together don't retry in lockstep. When
the server sends `Retry-After`, the client waits that long instead (at most 60s).

Pass a [`RetryPolicy`][atonix.RetryPolicy] as `retry` to change this:

```python
from atonix import AtonixClient, RetryPolicy

# More attempts, slower backoff, capped at 20s.
client = AtonixClient(retry=RetryPolicy(max_attempts=5, backoff_factor=2, max_backoff=20))

# No retries: every request is attempted exactly once.
client = AtonixClient(retry=RetryPolicy.disabled())

# Don't retry network errors, and retry only on 429 and 503.
client = AtonixClient(retry=RetryPolicy(retry_network_errors=False, retry_statuses={429, 503}))
```

| Field                  | Default                   | Meaning                                                       |
| ---------------------- | ------------------------- | ------------------------------------------------------------- |
| `max_attempts`         | `3`                       | Total attempts per request, including the first.              |
| `backoff_factor`       | `1.0`                     | Base delay in seconds; retry `n` waits up to `backoff_factor * 2 ** (n - 1)`. |
| `max_backoff`          | `30.0`                    | Cap on the computed backoff, in seconds.                      |
| `jitter`               | `True`                    | Wait a random time between 0 and the backoff.                 |
| `retry_statuses`       | `{429, 500, 502, 503, 504}` | Statuses that are retried.                                  |
| `retry_network_errors` | `True`                    | Retry connection errors and timeouts.                         |
| `respect_retry_after`  | `True`                    | Use the server's `Retry-After` when present.                  |
| `max_retry_after`      | `60.0`                    | Cap on a `Retry-After` wait, in seconds.                      |

For anything else, subclass `RetryPolicy` and override
[`should_retry`][atonix.RetryPolicy.should_retry] or [`get_delay`][atonix.RetryPolicy.get_delay].
`should_retry` gets the HTTP method, the attempt number, and the response or network error.

The older `max_retries` argument still works as a shorthand for
`RetryPolicy(max_attempts=max_retries)`. Despite its name it counts total attempts, so `0` and `1`
both turn retries off. Don't pass both.

## Inspecting `APIError`

[`APIError`][atonix.APIError] carries the HTTP status and raw body when there is one:

```python
from atonix import APIError

try:
    ...
except APIError as e:
    print(e.status_code, e.response_content)
```

## `QuerySizeError` and `ValueError`

[`QuerySizeError`][atonix.QuerySizeError] also subclasses `ValueError`, so older code that caught
`ValueError` for oversized reads keeps working.
