# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import time
from base64 import b64encode
from datetime import UTC
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from atonix.assets import Assets, AsyncAssets
from atonix.exceptions import (
    APIError,
    AtonixError,
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServerError,
)
from atonix.issues import AsyncIssues, Issues
from atonix.models import AsyncModels, Models
from atonix.processdata import AsyncProcessData, ProcessData


class AtonixEnvironment(str, Enum):  # noqa: UP042  # StrEnum would change str() output
    """Hosted Atonix API environments.

    These are the regions Prometheus Group hosts. For any other deployment, such as an
    on-premises install, pass its base URL as a string instead, e.g.
    ``AtonixClient(environment="https://apm.example.com")``, or set the
    ``ATONIX_ENVIRONMENT`` environment variable to that URL.
    """

    US = "https://api-us.pgapm.io"
    INDIA = "https://api-in.pgapm.io"


logger = logging.getLogger(__name__)


_CLOCK_SKEW_KEYWORDS = (
    "timestamp",
    "expired",
    "stale",
    "skew",
    "clock",
    "signature",
    "time window",
    "out of date",
)

_CLOCK_SKEW_THRESHOLD_SECONDS = 60.0

_CLOCK_SKEW_HINT = (
    " Hint: Atonix request signatures embed a millisecond timestamp and the server "
    "rejects requests whose clock is too far from server time. Verify the system "
    "clock is synchronized via NTP (UTC) and retry."
)


def _clock_skew_hint(message: str, response: httpx.Response | None) -> str:
    """Return a clock-sync hint string when a 401 looks skew-related, else "".

    Detection is intentionally heuristic so it works without assuming the server
    surfaces a dedicated clock-skew error code:

    * The error message contains any of the ``_CLOCK_SKEW_KEYWORDS``, or
    * The response ``Date`` header differs from local time by more than
      ``_CLOCK_SKEW_THRESHOLD_SECONDS``.
    """
    lowered = (message or "").lower()
    if any(kw in lowered for kw in _CLOCK_SKEW_KEYWORDS):
        return _CLOCK_SKEW_HINT

    if response is not None:
        date_header = response.headers.get("Date")
        if date_header:
            try:
                server_time = parsedate_to_datetime(date_header)
            except (TypeError, ValueError):
                server_time = None
            if server_time is not None:
                if server_time.tzinfo is None or server_time.tzinfo.utcoffset(server_time) is None:
                    server_time = server_time.replace(tzinfo=UTC)
                server_ts = server_time.timestamp()
                if abs(time.time() - server_ts) > _CLOCK_SKEW_THRESHOLD_SECONDS:
                    return _CLOCK_SKEW_HINT

    return ""


# Methods RFC 9110 defines as idempotent: sending one twice has the same effect as once.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# Statuses worth retrying. 429 is safe for any method: the server rejected the request unprocessed.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

# Errors raised before the request reached the server, so retrying them can't duplicate anything.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _is_idempotent(method: str, idempotent: bool | None) -> bool:
    """Resolve a request's ``idempotent`` flag, defaulting from its HTTP method."""
    return method.upper() in _IDEMPOTENT_METHODS if idempotent is None else idempotent


def _should_retry_status(status_code: int, idempotent: bool) -> bool:
    """Whether a failed response may be retried.

    A 5xx can come back after the server already acted on the request, so it is retried
    only for idempotent requests. A 429 is retried for any request.
    """
    if status_code == 429:
        return True
    return idempotent and status_code in _RETRYABLE_STATUSES


def _should_retry_error(error: httpx.RequestError, idempotent: bool) -> bool:
    """Whether a transport error may be retried.

    Read timeouts and protocol errors can happen after the server processed the request,
    so they are retried only for idempotent requests. Connection failures never reached
    the server and are retried for any request.
    """
    return idempotent or isinstance(error, _NOT_SENT_ERRORS)


_CODE_EXCEPTIONS: dict[int, type[AtonixError]] = {
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    429: RateLimitError,
}

_UNKNOWN_ERROR = "Unknown Error"


def _exception_for_code(code: int | str | None) -> type[AtonixError]:
    """Map an HTTP status, or an error code from a response body, to an exception class.

    401, 403, 404 and 429 map to their specific classes and any 5xx to ``ServerError``.
    Everything else, including codes that aren't numbers, is an ``APIError``.
    """
    if code is None:
        return APIError
    try:
        number = int(code)
    except ValueError:
        return APIError
    if number in _CODE_EXCEPTIONS:
        return _CODE_EXCEPTIONS[number]
    if 500 <= number < 600:
        return ServerError
    return APIError


def _is_false(value: object) -> bool:
    """Whether a body's ``Success`` flag says the request failed (``false`` or ``"false"``)."""
    return value is False or (isinstance(value, str) and value.lower() == "false")


def _body_error(data: Any) -> tuple[str, int | str | None] | None:
    """Return ``(message, code)`` from a body's first ``Results`` entry, or ``None`` if there is none."""
    if not isinstance(data, dict):
        return None
    results = data.get("Results")
    if not results or not isinstance(results, list) or not isinstance(results[0], dict):
        return None
    message = results[0].get("Message")
    code = results[0].get("Code")
    return (str(message) if message else _UNKNOWN_ERROR), (code if isinstance(code, (int, str)) else None)


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta-seconds or HTTP-date), or ``None``."""
    value = response.headers.get("Retry-After")
    if not value:
        return None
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


def _build_error(
    exception_cls: type[AtonixError], message: str, response: httpx.Response, code: int | str | None
) -> AtonixError:
    """Create ``exception_cls`` with the response's status, body and error code attached."""
    context: dict[str, Any] = {
        "status_code": response.status_code,
        "response_content": response.text,
        "code": code,
    }
    if issubclass(exception_cls, AuthenticationError):
        message += _clock_skew_hint(message, response)
    if issubclass(exception_cls, RateLimitError):
        return exception_cls(message, retry_after=_parse_retry_after(response), **context)
    return exception_cls(message, **context)


def _encode_json_body(body: Any) -> bytes:
    """Serialize a JSON request body once, to the exact bytes that are signed and sent.

    Compact separators satisfy the auth spec's "all meaningless spaces and newline
    characters must be removed" rule. The output (UTF-8, non-ASCII kept as-is) is
    byte-identical to what httpx >= 0.28 produces for ``json=``.
    """
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _encode_challenge(representation: str) -> bytes:
    """Encode the challenge string the way the server does, with .NET ``Encoding.ASCII``.

    The Atonix auth spec signs ``Encoding.ASCII.GetBytes(challengeString)``, which does
    not raise on non-ASCII text: it replaces every UTF-16 code unit it cannot encode with
    ``?``. A character outside the Basic Multilingual Plane (a surrogate pair) therefore
    becomes ``??``.
    """
    if representation.isascii():
        return representation.encode("ascii")
    return "".join(ch if ch.isascii() else ("??" if ord(ch) > 0xFFFF else "?") for ch in representation).encode("ascii")


class Auth:
    """Internal class to handle Atonix API Authentication signature generation.

    Each request is signed with the user's RSA private key over a canonical
    string that includes a millisecond timestamp (see the ``get_auth_headers``
    method below).
    The Atonix server rejects requests whose timestamp is too far from server
    time, so the host running this client **must keep its system clock
    synchronized with UTC** (e.g. via NTP). A skewed clock typically presents
    as a 401 ``AuthenticationError``.
    """

    def __init__(self, api_key: str, private_key: rsa.RSAPrivateKey):
        """
        Initialize Authentication handler.

        Args:
            api_key: The user's Atonix API Key.
            private_key: The RSA Private Key for signing requests.
        """
        self.api_key = api_key.replace("-", "").lower()
        self.private_key = private_key

    def _represent_request(
        self,
        timestamp: int,
        resource: str,
        method: str,
        params: dict | None = None,
        body: bytes | None = None,
    ) -> str:
        """
        Creates the canonical string representation of the request for signing.

        Args:
            timestamp: Millisecond timestamp.
            resource: API path.
            method: HTTP method.
            params: Query parameters.
            body: Serialized JSON request body, exactly as sent on the wire.

        Returns:
            The canonical representation string.
        """
        parts = [
            self.api_key,
            str(timestamp),
            resource.lower(),
            method.lower(),
        ]

        if params:
            query_parts = []
            for key in sorted(params.keys()):
                value = params[key]
                val_str = "".join(sorted([str(v) for v in value])) if isinstance(value, list) else str(value)
                query_parts.append(f"{key}:{val_str}")

            if query_parts:
                parts.append("\n".join(query_parts))

        if body is not None:
            parts.append(body.decode("utf-8"))

        return "\n".join(parts)

    def _sign(self, representation: str) -> str:
        """Signs the request representation using the private key."""
        signature = self.private_key.sign(
            _encode_challenge(representation),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return b64encode(signature).decode("ascii")

    def get_auth_headers(
        self,
        resource: str,
        method: str,
        params: dict | None = None,
        body: bytes | None = None,
    ) -> dict[str, str]:
        """
        Generates the x-atx-auth and x-api-key headers.

        The ``x-atx-auth`` header has the form ``api_key:timestamp:signature``
        where ``timestamp`` is the current time in **milliseconds since the
        Unix epoch (UTC)**. The Atonix server validates the timestamp is
        within an allowed skew window, so the host clock must be synchronized
        (e.g. via NTP). Significant clock drift will cause requests to be
        rejected with a 401 ``AuthenticationError``.

        Args:
            resource: API path.
            method: HTTP method.
            params: Query parameters.
            body: Serialized JSON request body, exactly as sent on the wire.

        Returns:
            Dictionary containing auth headers.
        """
        timestamp = round(time.time() * 1000)
        representation = self._represent_request(timestamp, resource, method, params, body)
        signature = self._sign(representation)

        auth_string = f"{self.api_key}:{timestamp}:{signature}"

        return {
            "x-atx-auth": auth_string,
            "x-api-key": self.api_key,
        }


def _parse_private_key(data: bytes, password: str | None = None) -> rsa.RSAPrivateKey:
    """Helper to parse RSA private key from PEM bytes.

    Args:
        data: PEM-encoded private key data.
        password: Optional password to decrypt the private key.

    Returns:
        The loaded RSA private key.
    """
    key_password = password.encode() if password else None
    key = serialization.load_pem_private_key(
        data,
        password=key_password,
    )
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("Provided key is not an RSA private key")
    return key


def _load_private_key(path: str, password: str | None = None) -> rsa.RSAPrivateKey:
    """Helper to load RSA private key from file.

    Args:
        path: Path to the private key file.
        password: Optional password to decrypt the private key.

    Returns:
        The loaded RSA private key.
    """
    with open(path, "rb") as key_file:
        return _parse_private_key(key_file.read(), password)


def _validate_base_url(base_url: str, allow_insecure: bool) -> None:
    """Reject base URLs that would send signed requests over plaintext HTTP.

    Raises:
        ValueError: If the URL has no host, or uses a scheme other than ``https``
            (``http`` is accepted only when ``allow_insecure`` is True).
    """
    parts = urlsplit(base_url)
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http") or not parts.netloc:
        raise ValueError(f"Invalid environment URL {base_url!r}: expected an absolute https:// URL.")
    if scheme == "http":
        if not allow_insecure:
            raise ValueError(
                f"Refusing insecure environment URL {base_url!r}: credentials and signed requests "
                "would be sent in plaintext. Use https://, or pass allow_insecure=True to override."
            )
        logger.warning("Using insecure environment URL %s; requests will not be encrypted.", base_url)


def _resolve_base_url(environment: AtonixEnvironment | str | None) -> str:
    """Turn an ``environment`` argument into a base URL without a trailing slash.

    Resolution order: the explicit argument, then the ``ATONIX_ENVIRONMENT`` env var,
    then ``AtonixEnvironment.US``. A string may be a hosted region name (``"US"``,
    ``"india"``; case-insensitive) or a base URL.
    """
    if environment is None:
        environment = os.environ.get("ATONIX_ENVIRONMENT", "").strip() or AtonixEnvironment.US
    if isinstance(environment, AtonixEnvironment):
        return environment.value.rstrip("/")
    value = str(environment).strip()
    member = AtonixEnvironment.__members__.get(value.upper())
    if member is not None:
        return member.value.rstrip("/")
    return value.rstrip("/")


CertTypes = str | tuple[str, str] | tuple[str, str, str]
"""A client certificate: a PEM path holding cert and key, ``(certfile, keyfile)``, or
``(certfile, keyfile, password)``."""


def _build_verify(verify: ssl.SSLContext | str | bool, cert: CertTypes | None) -> ssl.SSLContext | bool:
    """Resolve the user's TLS options into the ``verify`` value for httpx.

    ``True``/``False``/an ``SSLContext`` pass through untouched when no client
    certificate is given, so httpx keeps its defaults (including ``SSL_CERT_FILE``
    and ``SSL_CERT_DIR``). A CA bundle path or a client certificate is turned into
    an ``SSLContext`` here, since httpx deprecates passing either one directly.
    """
    if isinstance(verify, ssl.SSLContext):
        if cert is not None:
            raise ValueError("Pass cert= or an ssl.SSLContext as verify=, not both; load the cert into the context")
        return verify
    if isinstance(verify, bool):
        if cert is None:
            return verify
        ctx = httpx.create_ssl_context(verify=verify)
    elif isinstance(verify, (str, os.PathLike)):
        path = os.fspath(verify)
        if os.path.isdir(path):
            ctx = ssl.create_default_context(capath=path)
        elif os.path.isfile(path):
            ctx = ssl.create_default_context(cafile=path)
        else:
            raise ValueError(f"verify path does not exist: {path!r}")
    else:
        raise TypeError("verify must be a bool, a CA bundle path, or an ssl.SSLContext")

    if cert is not None:
        if isinstance(cert, (str, os.PathLike)):
            ctx.load_cert_chain(certfile=os.fspath(cert))
        elif len(cert) == 2:
            ctx.load_cert_chain(certfile=cert[0], keyfile=cert[1])
        else:
            ctx.load_cert_chain(certfile=cert[0], keyfile=cert[1], password=cert[2])
    return ctx


# Arguments the clients expose by name; passing them through httpx_kwargs would be ambiguous.
_NAMED_CLIENT_ARGS = frozenset({"timeout", "verify", "cert", "proxy", "headers"})


def _build_client_kwargs(
    timeout: float,
    verify: ssl.SSLContext | bool,
    proxy: str | httpx.URL | httpx.Proxy | None,
    headers: dict[str, str] | None,
    httpx_kwargs: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the keyword arguments for ``httpx.Client`` / ``httpx.AsyncClient``."""
    extra = dict(httpx_kwargs or {})
    clashes = sorted(_NAMED_CLIENT_ARGS & extra.keys())
    if clashes:
        raise ValueError(f"Pass {', '.join(clashes)} as named client arguments, not in httpx_kwargs")
    kwargs: dict[str, Any] = {"timeout": timeout, "verify": verify, "proxy": proxy, "headers": headers}
    kwargs.update(extra)
    return kwargs


class _BaseAtonixClient:
    """Shared credential resolution and request handling for Atonix clients."""

    def __init__(
        self,
        api_key: str | None = None,
        private_key: rsa.RSAPrivateKey | None = None,
        private_key_password: str | None = None,
        environment: AtonixEnvironment | str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        allow_insecure: bool = False,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        proxy: str | httpx.URL | httpx.Proxy | None = None,
        headers: dict[str, str] | None = None,
        httpx_kwargs: dict[str, Any] | None = None,
    ):
        api_key = api_key or os.environ.get("ATONIX_API_KEY")
        if not api_key:
            raise ValueError("API Key must be provided or set via ATONIX_API_KEY environment variable")

        if not private_key:
            private_key_content = os.environ.get("ATONIX_PRIVATE_KEY")
            if private_key_content:
                private_key_content = private_key_content.replace("\\n", "\n")
                key_password = private_key_password or os.environ.get("ATONIX_PRIVATE_KEY_PASSWORD")
                private_key = _parse_private_key(private_key_content.encode("utf-8"), key_password)
            else:
                private_key_path = os.environ.get("ATONIX_PRIVATE_KEY_PATH")
                if private_key_path:
                    key_password = private_key_password or os.environ.get("ATONIX_PRIVATE_KEY_PASSWORD")
                    private_key = _load_private_key(private_key_path, key_password)
                else:
                    raise ValueError(
                        "Private key must be provided, or ATONIX_PRIVATE_KEY (contents) "
                        "or ATONIX_PRIVATE_KEY_PATH (file path) must be set."
                    )

        self._base_url = _resolve_base_url(environment)
        _validate_base_url(self._base_url, allow_insecure)

        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self._max_retries = max_retries
        self._auth = Auth(api_key, private_key)
        self._verify = _build_verify(verify, cert)
        self._client_kwargs = _build_client_kwargs(timeout, self._verify, proxy, headers, httpx_kwargs)

    def _prepare_request(
        self,
        method: str,
        endpoint: str,
        params: dict | None = None,
        json_body: Any | None = None,
        headers: dict | None = None,
    ) -> tuple[str, dict, dict, bytes | None]:
        """Internal helper to prepare request components.

        Returns the URL, cleaned query params, headers, and the serialized JSON
        body (``None`` when there is no body). The body bytes are the same bytes
        that were signed and must be sent as-is.
        """
        url = f"{self._base_url}{endpoint}"
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        content = _encode_json_body(json_body) if json_body is not None else None
        auth_headers = self._auth.get_auth_headers(endpoint, method, clean_params, content)

        request_headers = auth_headers.copy()
        if content is not None:
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)

        return url, clean_params, request_headers, content

    @property
    def _attempts(self) -> int:
        """Total attempts per request. Always at least one, even when ``max_retries`` is 0."""
        return max(1, self._max_retries)

    def _handle_response(self, response: httpx.Response, cause: BaseException | None = None) -> Any:
        """Return the parsed body of a successful response, or raise the matching ``AtonixError``.

        A response fails when its HTTP status isn't 2xx, or when it is 2xx but the body says
        ``Success: false``. Both cases are mapped by ``_exception_for_code``: the HTTP status
        for the first, the body's ``Results[0].Code`` for the second.
        """
        if response.is_success:
            try:
                data = response.json()
            except json.JSONDecodeError:
                return response.text
            if isinstance(data, dict) and _is_false(data.get("Success")):
                error = _body_error(data)
                if error is None:
                    raise APIError(
                        f"API Error (HTTP {response.status_code})",
                        status_code=response.status_code,
                        response_content=response.text,
                    ) from cause
                err_msg, err_code = error
                shown_code = response.status_code if err_code is None else err_code
                raise _build_error(
                    _exception_for_code(err_code), f"{shown_code}: {err_msg}", response, err_code
                ) from cause
            return data

        msg = f"{response.status_code} Error: {response.reason_phrase}"
        body_code: int | str | None = None
        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError):
            msg = f"{response.status_code} Error: {response.text}"
        else:
            error = _body_error(data)
            if error is not None:
                err_msg, body_code = error
                if err_msg != _UNKNOWN_ERROR:
                    msg = f"{response.status_code}: {err_msg} (Code: {body_code})"

        raise _build_error(_exception_for_code(response.status_code), msg, response, body_code) from cause


class AtonixClient(_BaseAtonixClient):
    """Synchronous client for interacting with the Atonix OI API.

    Note:
        Authenticated requests are signed with a millisecond UTC timestamp.
        The server rejects requests whose clock is too far from server time,
        so the host running this client must keep its system clock
        synchronized (e.g. via NTP). Significant clock drift surfaces as a
        401 ``AuthenticationError`` — the error message includes a hint when
        a clock-skew cause is suspected.
    """

    def __init__(
        self,
        api_key: str | None = None,
        private_key: rsa.RSAPrivateKey | None = None,
        private_key_password: str | None = None,
        environment: AtonixEnvironment | str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        allow_insecure: bool = False,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        proxy: str | httpx.URL | httpx.Proxy | None = None,
        headers: dict[str, str] | None = None,
        httpx_kwargs: dict[str, Any] | None = None,
    ):
        """
        Initialize the Atonix Client.

        Args:
            api_key: API Key (defaults to ATONIX_API_KEY env var).
            private_key: RSA Private Key (defaults to loading from ATONIX_PRIVATE_KEY_PATH).
            private_key_password: Password for encrypted private key (defaults to ATONIX_PRIVATE_KEY_PASSWORD env var).
            environment: A hosted ``AtonixEnvironment`` (or its name, e.g. ``"INDIA"``), or
                the base URL of any other deployment (e.g. an on-premises install) as an
                ``https://`` string. A trailing slash is ignored; a path prefix is kept.
                Defaults to the ATONIX_ENVIRONMENT env var, then ``AtonixEnvironment.US``.
            timeout: Request timeout in seconds.
            max_retries: Maximum attempts per request for transient errors (429, 5xx, network).
                ``0`` or ``1`` disables retries; every request is always attempted at least once.
                Non-idempotent requests (POST, PATCH) are retried only on 429 or a failed
                connection, never after the server may have processed them.
            allow_insecure: Permit a plain ``http://`` custom environment URL. Only
                intended for local testing; credentials are sent unencrypted.
            verify: TLS server verification. ``True`` (default) uses the certifi CA bundle
                (or ``SSL_CERT_FILE``/``SSL_CERT_DIR``), a path uses that CA file or directory
                (e.g. a corporate proxy's root CA), an ``ssl.SSLContext`` is used as-is (for
                pinning or custom policies), and ``False`` disables verification (unsafe).
            cert: Client certificate for mutual TLS: a PEM path with cert and key,
                ``(certfile, keyfile)``, or ``(certfile, keyfile, password)``. With an
                ``ssl.SSLContext`` as ``verify``, load the certificate into the context instead.
            proxy: Proxy URL for all requests, e.g. ``"http://proxy.corp:8080"`` (credentials
                can go in the URL), or an ``httpx.Proxy``. When unset, the standard proxy
                environment variables (``HTTPS_PROXY``, ``NO_PROXY``, ...) are honored, and on
                Windows and macOS the system proxy settings.
            headers: Extra headers sent with every request, e.g. ``{"User-Agent": "my-app/1.0"}``.
                They can't replace the Atonix auth headers.
            httpx_kwargs: Any other ``httpx.Client`` arguments, passed through as-is (for example
                ``limits``, ``http2``, ``event_hooks``, ``mounts``, ``transport``, or
                ``trust_env=False`` to ignore proxy and CA settings from the environment).
        """
        super().__init__(
            api_key,
            private_key,
            private_key_password,
            environment,
            timeout,
            max_retries,
            allow_insecure=allow_insecure,
            verify=verify,
            cert=cert,
            proxy=proxy,
            headers=headers,
            httpx_kwargs=httpx_kwargs,
        )
        self._client = httpx.Client(**self._client_kwargs)

        self.assets = Assets(self)
        self.issues = Issues(self)
        self.models = Models(self)
        self.process_data = ProcessData(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def close(self):
        """Close the underlying HTTP client."""
        self._client.close()

    def request(self, method: str, endpoint: str, *, idempotent: bool | None = None, **kwargs: Any) -> Any:
        """
        Executes a synchronous HTTP request to the Atonix API with retry logic.

        Retries 429 responses and connection failures for every method. 5xx responses,
        read timeouts and other errors that can occur after the server acted on the request
        are retried only when the request is idempotent, so a ``POST`` that creates something
        is never sent twice.

        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint (e.g., "/v1/assets")
            idempotent: Whether the request is safe to send more than once. Defaults to
                ``True`` for GET, HEAD, OPTIONS, PUT and DELETE and ``False`` otherwise; pass
                ``True`` for a POST or PATCH that only reads or overwrites.
            **kwargs: Additional arguments passed to httpx.Client.request.

        Returns:
            The parsed JSON or text response.

        Raises:
            AtonixError: On API or network errors.
        """
        params = kwargs.pop("params", None)
        json_body = kwargs.pop("json", None)
        extra_headers = kwargs.pop("headers", None)
        idempotent = _is_idempotent(method, idempotent)

        attempts = self._attempts
        for attempt in range(1, attempts + 1):
            # Sign per attempt: the signature embeds a timestamp, so a retry after
            # backoff must not reuse the first attempt's headers.
            url, clean_params, headers, content = self._prepare_request(
                method, endpoint, params=params, json_body=json_body, headers=extra_headers
            )
            if content is not None:
                kwargs["content"] = content
            try:
                response = self._client.request(
                    method=method,
                    url=url,
                    params=clean_params,
                    headers=headers,
                    **kwargs,
                )
                response.raise_for_status()
                return self._handle_response(response)
            except httpx.HTTPStatusError as e:
                if attempt < attempts and _should_retry_status(e.response.status_code, idempotent):
                    wait_time = 2 ** (attempt - 1)
                    logger.warning(
                        "Request failed with %d. Retrying in %ds... (Attempt %d/%d)",
                        e.response.status_code,
                        wait_time,
                        attempt,
                        attempts,
                    )
                    time.sleep(wait_time)
                    continue
                return self._handle_response(e.response, cause=e)
            except httpx.RequestError as e:
                if attempt < attempts and _should_retry_error(e, idempotent):
                    logger.warning("Request error: %s. Retrying...", str(e))
                    time.sleep(1)
                    continue
                raise APIError(f"Network error: {e!s}") from e

    def get(self, endpoint: str, **kwargs) -> Any:
        """Perform a GET request."""
        return self.request("GET", endpoint, **kwargs)

    def post(self, endpoint: str, **kwargs) -> Any:
        """Perform a POST request."""
        return self.request("POST", endpoint, **kwargs)

    def put(self, endpoint: str, **kwargs) -> Any:
        """Perform a PUT request."""
        return self.request("PUT", endpoint, **kwargs)

    def patch(self, endpoint: str, **kwargs) -> Any:
        """Perform a PATCH request."""
        return self.request("PATCH", endpoint, **kwargs)

    def delete(self, endpoint: str, **kwargs) -> Any:
        """Perform a DELETE request."""
        return self.request("DELETE", endpoint, **kwargs)


class AsyncAtonixClient(_BaseAtonixClient):
    """Asynchronous client for interacting with the Atonix OI API.

    Note:
        Authenticated requests are signed with a millisecond UTC timestamp.
        The server rejects requests whose clock is too far from server time,
        so the host running this client must keep its system clock
        synchronized (e.g. via NTP). Significant clock drift surfaces as a
        401 ``AuthenticationError`` — the error message includes a hint when
        a clock-skew cause is suspected.
    """

    def __init__(
        self,
        api_key: str | None = None,
        private_key: rsa.RSAPrivateKey | None = None,
        private_key_password: str | None = None,
        environment: AtonixEnvironment | str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        allow_insecure: bool = False,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        proxy: str | httpx.URL | httpx.Proxy | None = None,
        headers: dict[str, str] | None = None,
        httpx_kwargs: dict[str, Any] | None = None,
    ):
        """
        Initialize the async Atonix Client.

        Args:
            api_key: API Key (defaults to ATONIX_API_KEY env var).
            private_key: RSA Private Key (defaults to loading from ATONIX_PRIVATE_KEY_PATH).
            private_key_password: Password for encrypted private key (defaults to ATONIX_PRIVATE_KEY_PASSWORD env var).
            environment: A hosted ``AtonixEnvironment`` (or its name, e.g. ``"INDIA"``), or
                the base URL of any other deployment (e.g. an on-premises install) as an
                ``https://`` string. A trailing slash is ignored; a path prefix is kept.
                Defaults to the ATONIX_ENVIRONMENT env var, then ``AtonixEnvironment.US``.
            timeout: Request timeout in seconds.
            max_retries: Maximum attempts per request for transient errors (429, 5xx, network).
                ``0`` or ``1`` disables retries; every request is always attempted at least once.
                Non-idempotent requests (POST, PATCH) are retried only on 429 or a failed
                connection, never after the server may have processed them.
            allow_insecure: Permit a plain ``http://`` custom environment URL. Only
                intended for local testing; credentials are sent unencrypted.
            verify: TLS server verification. ``True`` (default) uses the certifi CA bundle
                (or ``SSL_CERT_FILE``/``SSL_CERT_DIR``), a path uses that CA file or directory
                (e.g. a corporate proxy's root CA), an ``ssl.SSLContext`` is used as-is (for
                pinning or custom policies), and ``False`` disables verification (unsafe).
            cert: Client certificate for mutual TLS: a PEM path with cert and key,
                ``(certfile, keyfile)``, or ``(certfile, keyfile, password)``. With an
                ``ssl.SSLContext`` as ``verify``, load the certificate into the context instead.
            proxy: Proxy URL for all requests, e.g. ``"http://proxy.corp:8080"`` (credentials
                can go in the URL), or an ``httpx.Proxy``. When unset, the standard proxy
                environment variables (``HTTPS_PROXY``, ``NO_PROXY``, ...) are honored, and on
                Windows and macOS the system proxy settings.
            headers: Extra headers sent with every request, e.g. ``{"User-Agent": "my-app/1.0"}``.
                They can't replace the Atonix auth headers.
            httpx_kwargs: Any other ``httpx.Client`` arguments, passed through as-is (for example
                ``limits``, ``http2``, ``event_hooks``, ``mounts``, ``transport``, or
                ``trust_env=False`` to ignore proxy and CA settings from the environment).
        """
        super().__init__(
            api_key,
            private_key,
            private_key_password,
            environment,
            timeout,
            max_retries,
            allow_insecure=allow_insecure,
            verify=verify,
            cert=cert,
            proxy=proxy,
            headers=headers,
            httpx_kwargs=httpx_kwargs,
        )
        self._client = httpx.AsyncClient(**self._client_kwargs)

        self.assets = AsyncAssets(self)
        self.issues = AsyncIssues(self)
        self.models = AsyncModels(self)
        self.process_data = AsyncProcessData(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.aclose()

    async def aclose(self):
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def request(self, method: str, endpoint: str, *, idempotent: bool | None = None, **kwargs: Any) -> Any:
        """
        Executes an asynchronous HTTP request to the Atonix API with retry logic.

        Retries 429 responses and connection failures for every method. 5xx responses,
        read timeouts and other errors that can occur after the server acted on the request
        are retried only when the request is idempotent, so a ``POST`` that creates something
        is never sent twice.

        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint (e.g., "/v1/assets")
            idempotent: Whether the request is safe to send more than once. Defaults to
                ``True`` for GET, HEAD, OPTIONS, PUT and DELETE and ``False`` otherwise; pass
                ``True`` for a POST or PATCH that only reads or overwrites.
            **kwargs: Additional arguments passed to httpx.AsyncClient.request.

        Returns:
            The parsed JSON or text response.

        Raises:
            AtonixError: On API or network errors.
        """
        params = kwargs.pop("params", None)
        json_body = kwargs.pop("json", None)
        extra_headers = kwargs.pop("headers", None)
        idempotent = _is_idempotent(method, idempotent)

        attempts = self._attempts
        for attempt in range(1, attempts + 1):
            # RSA signing is CPU-bound; run it in a worker thread so it doesn't block
            # the event loop under concurrent load. Sign per attempt: the signature
            # embeds a timestamp, so a retry after backoff must not reuse old headers.
            url, clean_params, headers, content = await asyncio.to_thread(
                self._prepare_request, method, endpoint, params=params, json_body=json_body, headers=extra_headers
            )
            if content is not None:
                kwargs["content"] = content
            try:
                response = await self._client.request(
                    method=method,
                    url=url,
                    params=clean_params,
                    headers=headers,
                    **kwargs,
                )
                response.raise_for_status()
                return self._handle_response(response)
            except httpx.HTTPStatusError as e:
                if attempt < attempts and _should_retry_status(e.response.status_code, idempotent):
                    wait_time = 2 ** (attempt - 1)
                    logger.warning(
                        "Request failed with %d. Retrying in %ds... (Attempt %d/%d)",
                        e.response.status_code,
                        wait_time,
                        attempt,
                        attempts,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                return self._handle_response(e.response, cause=e)
            except httpx.RequestError as e:
                if attempt < attempts and _should_retry_error(e, idempotent):
                    logger.warning("Request error: %s. Retrying...", str(e))
                    await asyncio.sleep(1)
                    continue
                raise APIError(f"Network error: {e!s}") from e

    async def get(self, endpoint: str, **kwargs) -> Any:
        """Perform a GET request."""
        return await self.request("GET", endpoint, **kwargs)

    async def post(self, endpoint: str, **kwargs) -> Any:
        """Perform a POST request."""
        return await self.request("POST", endpoint, **kwargs)

    async def put(self, endpoint: str, **kwargs) -> Any:
        """Perform a PUT request."""
        return await self.request("PUT", endpoint, **kwargs)

    async def patch(self, endpoint: str, **kwargs) -> Any:
        """Perform a PATCH request."""
        return await self.request("PATCH", endpoint, **kwargs)

    async def delete(self, endpoint: str, **kwargs) -> Any:
        """Perform a DELETE request."""
        return await self.request("DELETE", endpoint, **kwargs)
