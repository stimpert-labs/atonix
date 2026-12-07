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

429 and 5xx responses are retried with backoff before an exception is raised. Set the number of
attempts with `max_retries` on the client (default 3; `0` or `1` turns retries off). Every request is
attempted at least once.

Retries never send a request twice when the first attempt could already have taken effect:

- A **429** or a **failed connection** (connect error or timeout, connection pool timeout) is
  retried for every request, because the server never processed it.
- A **5xx**, a **read timeout** or a **dropped connection** is retried only for idempotent requests:
  `GET`, `PUT`, `DELETE`, plus the library calls that are safe to repeat (`patch_issue`, process data
  reads and writes). Calls that create something, such as `create_issue`, `add_keyword` and
  `create_discussion_entry`, raise instead, so check whether the item was created before calling
  again.

For your own calls through `client.request()` (or `get`/`post`/...), pass `idempotent=True` to allow
retries on a `POST` you know is safe to repeat, or `idempotent=False` to turn them off for one request.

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
