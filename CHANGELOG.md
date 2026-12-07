# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.11.0] - 2026-12-07

### Added
- `status_code`, `response_content` and a new `code` (the error code from the response body) are
  now on every `AtonixError`, not just `APIError`, so a handler that catches `AtonixError` can tell
  what came back. `RateLimitError` has `retry_after`, parsed from the `Retry-After` header. (#14)
- `NoResultsError` (a `NotFoundError`) for a single-item lookup that comes back empty, and
  `UnexpectedResponseError` (an `APIError`) for a success response with the wrong content. Both
  also subclass `ValueError` for backward compatibility. (#14)
- `ProcessData.get_data_for_range` (sync and async) accepts an `Archive` object as `archive`, as
  well as an archive name. An `Archive` carries its interval, so no lookup is needed. (#25)
- `TagData.ok`: `False` when the API reported a non-2xx `http_code` for that tag. (#99)
- `get_data_for_range` (sync and async) takes `raise_on_tag_error`. When `True`, a read in which
  any tag failed raises the new `TagDataError` (an `APIError`), whose `failures` lists every failed
  tag with its `tag_id`, `http_code` and `error`, and whose `results` keeps all the data. The
  default (`False`) keeps the existing behavior: failed tags are logged and returned. (#99)
- The process data guide documents the per-tag error model. (#99)
- `Issues.set_cause_types(issue_id, cause_types)` (and async) sets an issue's cause types,
  replacing the existing ones (`PATCH /v1/issues/{issueId}/issuecausetypes`). (#98)
- `ProcessData.get_adjacent_record(server_id, tag_ids, timestamp, archive, mode="previous")` (and
  async) returns each tag's stored record just before or after a reference time
  (`POST /v1/processdata/query/archiverecord`), as a new `TagRecord` model. (#98)
- Both new calls count as idempotent, so a 5xx or read timeout is retried: `set_cause_types`
  replaces the whole list, and the archive-record query only reads. (#98)
- `Models.get_models` takes `changed_after` and `changed_before`, and
  `Models.get_model_actions_by_asset` takes `include_inactive`, matching the spec. Sync and async.
  (#98)
- `RetryPolicy`, passed to `AtonixClient` / `AsyncAtonixClient` as `retry`, configures retries:
  `max_attempts`, `backoff_factor`, `max_backoff`, `jitter`, `retry_statuses`,
  `retry_network_errors`, `respect_retry_after` and `max_retry_after`. `RetryPolicy.disabled()`
  turns retries off. Subclass it and override `should_retry` or `get_delay` for custom
  behavior. The client's policy is available as `client.retry`. The default policy keeps the
  idempotency rules from #97: a request that isn't idempotent is retried only after a 429 or a
  failed connection. (#9)

### Changed
- CI type-checks with [ty](https://docs.astral.sh/ty/) instead of mypy, and now covers `tests/`,
  `examples/` and `scripts/` as well as the package. Run it locally with `uv run ty check`.
- **Naive datetimes are now treated as UTC everywhere.** Every datetime the library sends goes
  through one helper and carries an explicit `Z` offset. Previously, Assets, Issues and Models
  filters (`changed_after`, `changed_before`) treated a naive datetime as the machine's local
  time, while process data reads, writes and tag filters sent it with no offset. **If you pass
  naive datetimes to Assets, Issues or Models on a machine that isn't set to UTC, the instant sent
  changes**: pass an aware datetime to keep the old meaning. Aware datetimes are unaffected. (#96)
- An error reported inside an HTTP 200 response (`"Success": false`) is mapped exactly like an HTTP
  status: a 429 code raises `RateLimitError` and a 5xx code raises `ServerError`. Previously only
  401, 403 and 404 were mapped, and anything else was a plain `APIError`. (#14)
- "No result" and malformed-response failures now raise `AtonixError` subclasses (#14):
  - Empty single-item lookups (`get_asset_details`, `get_issue`, `get_tag_details`,
    `get_model_state`) raise `NoResultsError`. Previously this was `ValueError`, which is still
    caught.
  - `get_model_config` with no result raises `NoResultsError`. Previously this was `IndexError`.
  - An unknown archive in `get_data_for_range` raises `NoResultsError`. Previously this was
    `ValueError`, which is still caught.
  - A response that doesn't match its model raises `UnexpectedResponseError`. Previously this was
    `pydantic.ValidationError`, which is still caught as `ValueError`.
  - A process data query response without a success flag raises `UnexpectedResponseError`.
    Previously this was `ValueError`, which is still caught.
  - A create or update that returns no result raises `UnexpectedResponseError`. Previously this
    was `APIError`, which is still caught.

  As a result, `get_model(strict=True)` now raises only `AtonixError`, as documented.
- `get_data_for_range` caches archive intervals per server on the client. The first read from a
  server fetches its archive list; later reads from that server, for any of its archives, skip
  the lookup, so bulk reads send half as many requests. An archive name missing from the cache
  triggers a fresh lookup before `NoResultsError` is raised. (#25)
- Retry waits now use full jitter by default: a random time between 0 and the exponential
  backoff (1s, 2s, ...), instead of exactly that backoff. (#9)
- A 429 or 5xx response with a `Retry-After` header waits as long as the header says (capped at
  60s) instead of the computed backoff. (#9)
- Network errors are retried with the same backoff as error responses, instead of a fixed 1s. (#9)
- `max_retries` is kept as a shorthand for `retry=RetryPolicy(max_attempts=max_retries)`, with the
  same meaning as before (total attempts; `0` and `1` disable retries). Its default is now `None`
  (use the default policy). Passing both `max_retries` and `retry` raises `ValueError`. (#9)

### Fixed
- `examples/basic_usage.py` called `len()` on the iterator returned by `get_children`, which raised
  `TypeError`. Other examples now handle unset environment variables, optional fields, and external
  model configurations instead of failing on them.
- `IssueCreate.resolve_by_date` and `IssuePatch.resolve_by_date` can now be set. Any datetime
  there made `create_issue` / `patch_issue` fail with "Object of type datetime is not JSON
  serializable". (#96)
- `get_data_for_range` accepts a mix of naive and aware `start_time` / `end_time` instead of
  failing with a raw `TypeError`. (#96)
- Retries no longer replay requests the server may already have processed. A 5xx response, read
  timeout or dropped connection is now retried only for idempotent requests (GET, PUT, DELETE,
  `patch_issue`, process data reads and writes), so `create_issue`, `add_keyword` and
  `create_discussion_entry` can no longer create duplicates. 429 responses and failed connections
  are still retried for every request. `AtonixClient.request` and `AsyncAtonixClient.request` (and
  `get`/`post`/...) take an `idempotent` argument to override the default per call. (#97)

## [0.10.0] - 2026-12-04

### Added
- `Models.get_model` and `AsyncModels.get_model` take a `strict` argument. With `strict=True`, an
  error while fetching the config, state, or actions is raised instead of being logged and leaving
  the field as `None`. The default (`False`) keeps the existing behavior. (#16)

### Fixed
- `AsyncAtonixClient` now runs RSA request signing in a worker thread (`asyncio.to_thread`)
  instead of on the event loop, so concurrent requests no longer block other coroutines. (#18)
- Both clients re-sign each retry attempt. Previously a retry resent the first attempt's
  signature, whose timestamp aged by the backoff delay and could be rejected as stale. (#18)

## [0.9.0] - 2026-11-17

### Added
- Python 3.14 is now tested in CI and listed in the package classifiers.
- `ATONIX_ENVIRONMENT` environment variable selects the API target when `environment` isn't
  passed. It takes a hosted region name (`US`, `INDIA`; case-insensitive) or the base URL of any
  other deployment, such as an on-premises install. The `environment` argument now also accepts a
  region name string (e.g. `"india"`). (#22)
- Documentation for custom and on-premises base URLs in the README and the authentication guide. (#22)
- `AtonixClient` and `AsyncAtonixClient` take `verify` and `cert` arguments for TLS. `verify`
  accepts `True`, a CA bundle file or directory (for example a corporate proxy's root CA), an
  `ssl.SSLContext` (for pinning or a custom TLS policy), or `False`. `cert` sets a client
  certificate for mutual TLS. (#11)
- Both clients take `proxy` (a proxy URL or `httpx.Proxy`), `headers` (sent with every request,
  for example a custom `User-Agent`), and `httpx_kwargs`, which passes any other argument through
  to the underlying httpx client (`limits`, `http2`, `event_hooks`, `transport`, ...). (#10)

### Changed
- Internal: each resource's request logic (params, payloads, pagination, parsing) now lives in one
  place shared by the sync and async classes, instead of being duplicated in each. The public API
  and behavior of `AtonixClient` and `AsyncAtonixClient` are unchanged; a new parity test suite
  checks that both send identical requests and return identical results. (#8)
- The `environment` argument of `AtonixClient` and `AsyncAtonixClient` now defaults to `None`
  (resolved from `ATONIX_ENVIRONMENT`, then US) instead of `AtonixEnvironment.US`. Behavior is
  unchanged unless the variable is set. (#22)
- The clients now use the proxy configured in the environment, like httpx does by default:
  `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, and `NO_PROXY`, and on Windows and macOS the system
  proxy settings. Before, these were silently ignored. If a proxy is configured where you run
  atonix, requests now go through it; pass `httpx_kwargs={"trust_env": False}` to keep the old
  behavior. (#10)

## [0.8.0] - 2026-10-28

### Removed
- Python 3.10 support. atonix now requires Python 3.11 or newer. The dev toolchain needs
  `filelock` 4.2.1 or newer to fix three security advisories, and that release requires
  Python 3.11.

## [0.7.0] - 2026-10-09

### Added
- `Issues.create_discussion_entry()` (sync and async) adds a discussion entry to an issue and
  returns the new `IssueDiscussionEntry`, including an `AttachmentUpload` link for each file
  named in `attachment_files`. (#23)
- The package now ships a `py.typed` marker (PEP 561), so `mypy` and `pyright` pick up its type
  hints. (#26)
- `allow_insecure` client option to opt in to a plain `http://` custom environment URL. (#20)

### Fixed
- Requests with a JSON body are now serialized once, and the signature is computed from the
  exact body text that is sent (`Content-Type: application/json`). Before, httpx re-serialized
  the body, so the signed and sent body could differ (always with httpx 0.27, and for non-ASCII
  bodies with 0.28). The bytes sent are unchanged from httpx 0.28's `json=` encoding. (#13)
- Request signing now encodes the challenge string the way the Atonix auth spec does (.NET
  `Encoding.ASCII`, so each non-ASCII character becomes `?`) instead of raising
  `UnicodeEncodeError`. Non-ASCII query values and JSON bodies now sign correctly. (#12)
- `max_retries=0` no longer makes `request()` return `None` without sending anything. Every
  request is attempted at least once, and a negative `max_retries` raises `ValueError`. (#15)
- `Asset.create_date` and `Asset.change_date` are now optional, so a null date no longer breaks
  asset iteration mid-page. (#21)
- `Issues.delete_keywords()` now sends the request body as an array of `IssueKeyword` objects
  (`[{"KeywordDesc": ...}]`), as the API spec defines, instead of bare strings. It also accepts
  `IssueKeyword` objects, and an empty list no longer sends a request. (#27)

### Changed
- **Breaking:** custom environment URLs must use `https://`. `http://` URLs raise `ValueError`
  unless `allow_insecure=True` is passed, and malformed URLs (no scheme or host) are rejected. (#20)
- The `cryptography` requirement no longer has an upper bound (now `cryptography>=48.0.1`), so
  installing `atonix` no longer blocks newer `cryptography` releases in your environment.
- The docs site moved from pdoc to Material for MkDocs. It has a quick start, an authentication
  guide, a "Sync or async?" page, per-resource usage examples with sync/async tabs, pagination
  and error-handling guides, and an API reference grouped into clients, resources, async
  resources, object models, and exceptions.

## [0.6.0] - 2026-10-08

### Added
- `get_data_for_range` (sync and async) now splits reads over the 250,000-point limit into
  sub-queries, by tag group and, when one tag alone is over the limit, by time window, then
  reassembles the per-tag series. Pass `chunk=False` to keep the old strict behavior. (#31)
- `QuerySizeError` (exported from `atonix`) is raised for oversized reads when `chunk=False`.
  It carries `limit`, `tag_count`, `timestamps_per_tag` and `total_points`. It subclasses
  both `AtonixError` and `ValueError`, so existing `except ValueError` handlers still catch it.

## [0.5.3] - 2026-10-08

### Fixed
- Version bumps (`bump-my-version`) now also update the project version recorded in
  `uv.lock`, and CI now runs `uv sync --locked` so a stale lockfile fails the build
  instead of the release workflow.
- updated dependencies for release and ci workflows

## [0.5.2] - 2026-10-08

v0.5.2 was tagged but never released due to issues with ci pipelines

### Added
- API reference documentation is now published to GitHub Pages at
  <https://atonix.stimpert-labs.dev> on each release (`.github/workflows/docs.yml`).

### Fixed
- Resolved the pre-existing mypy baseline in `atonix/base.py`, `atonix/models.py`, and
  `atonix/processdata.py`; the CI `type-check` job is now blocking.
- `get_data_for_range` no longer raises `TypeError` when a tag result omits `HttpCode`.
- `write_tag_data` now raises a descriptive `ValueError` (instead of `TypeError`) when a
  `TagData` entry is missing `timestamps` or `values`.

## [0.5.1] - 2026-10-08

### Fixed
- Updated `AtonixEnvironment` base URLs to the new Prometheus APM hosts:
  `US` → `https://api-us.pgapm.io`, `INDIA` → `https://api-in.pgapm.io`.

## [0.5.0] - 2026-10-07

First open-source release.

### Changed
- **Relicensed under the GNU Lesser General Public License v3.0 or later (LGPL-3.0-or-later).**
  License texts ship as `COPYING` (GPL-3.0) and `COPYING.LESSER` (LGPL-3.0), with a `NOTICE` file
  containing the no-warranty disclaimer and trademark/non-affiliation statement.
- Project moved to [stimpert-labs/atonix](https://github.com/stimpert-labs/atonix).
- README, CONTRIBUTING, and SECURITY updated for public, community-maintained development;
  contributions now require a DCO sign-off (`git commit -s`).
- Added `SUPPORT.md` (best-effort community support) and `AGENTS.md` (development guide).
- Polished `pyproject.toml` metadata (PEP 639 SPDX license expression, classifiers, keywords, URLs).
- Applied `ruff --fix` and `ruff format` across the tree (import ordering, removed unused imports,
  replaced a `lambda` assignment with a `def`, removed an unused local). No behavioral changes.

### Added
- Pre-commit configuration mirroring CI lint/format checks.
- GitHub Actions CI pipeline (ruff, mypy, pytest matrix on Python 3.10–3.13, build, pip-audit).
- CodeQL workflow for Python static analysis.
- Dependabot configuration for `pip` and `github-actions` ecosystems.
- Pull request template and issue templates.
- `bump-my-version` configuration for coordinated version bumps.
- Dormant PyPI release workflow wired for Trusted Publishers (OIDC).

### Known issues
- mypy currently reports ~15 pre-existing errors in `atonix/base.py`, `atonix/models.py`,
  and `atonix/processdata.py`. The CI `type-check` job is non-blocking until these are
  resolved.

## [0.4.5] - 2025-01-01

### Added
- Batched `TagData` writes — `write_tag_data` now packs multiple entries per POST.

### Changed
- Expanded the ruff ruleset to include `S`, `RUF`, and `SIM` checks.
- Documentation updates covering clock-sync auth requirements.

### Fixed
- Avoid logging full request/response payloads to prevent leaking sensitive data.
- Trimmed verbose `processdata` debug logs.
- Removed a double layer of retries that amplified transient failures.
- Corrected an optional type annotation on `tag_id`.

### Security
- Bumped `cryptography` to a patched release.

[Unreleased]: https://github.com/stimpert-labs/atonix/compare/v0.11.0...HEAD
[0.11.0]: https://github.com/stimpert-labs/atonix/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/stimpert-labs/atonix/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/stimpert-labs/atonix/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/stimpert-labs/atonix/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/stimpert-labs/atonix/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/stimpert-labs/atonix/compare/v0.5.3...v0.6.0
[0.5.3]: https://github.com/stimpert-labs/atonix/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/stimpert-labs/atonix/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/stimpert-labs/atonix/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/stimpert-labs/atonix/releases/tag/v0.5.0
