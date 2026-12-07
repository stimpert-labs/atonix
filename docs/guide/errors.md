# Error handling

Everything the library raises for an API call derives from [`AtonixError`][atonix.AtonixError], so
one `except` catches it all. Failures map to specific subclasses. The API sometimes reports an error
inside an HTTP 200 response (`"Success": false` with a code in `Results`); that code is mapped the
same way as an HTTP status, so a 404 or 429 in the body raises `NotFoundError` or `RateLimitError`.

| Exception                                                 | Raised for                                                      |
| --------------------------------------------------------- | --------------------------------------------------------------- |
| [`AuthenticationError`][atonix.AuthenticationError]       | 401: bad API key, bad signature, or [clock skew](../getting-started/authentication.md#clock-synchronization) |
| [`PermissionDeniedError`][atonix.PermissionDeniedError]   | 403                                                             |
| [`NotFoundError`][atonix.NotFoundError]                   | 404                                                             |
| [`NoResultsError`][atonix.NoResultsError]                 | A single-item lookup (asset, issue, tag, model config, archive) that came back empty. A `NotFoundError` |
| [`RateLimitError`][atonix.RateLimitError]                 | 429, after all retries                                          |
| [`ServerError`][atonix.ServerError]                       | 5xx, after all retries                                          |
| [`APIError`][atonix.APIError]                             | Other non-success responses and network failures                |
| [`UnexpectedResponseError`][atonix.UnexpectedResponseError] | A success response whose content isn't what the endpoint returns. An `APIError` |
| [`QuerySizeError`][atonix.QuerySizeError]                 | A process data read over the point limit with `chunk=False`     |
| [`TagDataError`][atonix.TagDataError]                     | A process data read where some tags failed, with `raise_on_tag_error=True` ([details](process-data.md#per-tag-errors)). An `APIError` |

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

Retries never send a request twice when the first attempt could already have taken effect:

- A **429** or a **failed connection** (connect error or timeout, connection pool timeout) is
  retried for every request, because the server never processed it.
- A **5xx**, a **read timeout** or a **dropped connection** is retried only for idempotent requests:
  `GET`, `PUT`, `DELETE`, plus the library calls that are safe to repeat (`patch_issue`, `set_cause_types`,
  process data reads, including `get_adjacent_record`, and writes). Calls that create something, such as `create_issue`, `add_keyword` and
  `create_discussion_entry`, raise instead, so check whether the item was created before calling
  again.

For your own calls through `client.request()` (or `get`/`post`/...), pass `idempotent=True` to allow
retries on a `POST` you know is safe to repeat, or `idempotent=False` to turn them off for one request.

Pass a [`RetryPolicy`][atonix.RetryPolicy] as `retry` to change the number of attempts, the backoff,
or which failures are retried:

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
`should_retry` gets the attempt number, the HTTP method, the response or network error, and the
request's resolved `idempotent` flag. Call `super().should_retry(...)` to keep the rules above.

The older `max_retries` argument still works as a shorthand for
`RetryPolicy(max_attempts=max_retries)`. Despite its name it counts total attempts, so `0` and `1`
both turn retries off. Don't pass both.

## Inspecting an error

Every `AtonixError` raised for a response carries its context:

- `status_code`: the HTTP status (`None` for network errors and checks made before sending)
- `response_content`: the raw response body
- `code`: the error code from the body's `Results`, when there is one. For an error reported
  inside an HTTP 200, `status_code` is `200` and `code` holds the real failure, such as `"404"`.

[`RateLimitError`][atonix.RateLimitError] also has `retry_after`, the seconds the server asked you
to wait (from the `Retry-After` header), or `None`.

```python
import time

from atonix import AtonixError, RateLimitError

try:
    ...
except RateLimitError as e:
    time.sleep(e.retry_after or 30)
except AtonixError as e:
    print(type(e).__name__, e.status_code, e.code, e.response_content)
```

## `ValueError` compatibility

[`NoResultsError`][atonix.NoResultsError], [`UnexpectedResponseError`][atonix.UnexpectedResponseError]
and [`QuerySizeError`][atonix.QuerySizeError] also subclass `ValueError`, because those situations
used to raise a bare `ValueError` (or a `pydantic.ValidationError`, which is one). Older code that
caught `ValueError` keeps working. New code should catch the Atonix classes.
