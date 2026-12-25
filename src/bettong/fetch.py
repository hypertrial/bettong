"""Policy-checked HTTPS downloads into the content-addressed store."""

import contextlib
import re
import ssl
import time
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import urljoin, urlsplit, urlunsplit

from bettong.errors import BlockedError, PolicyDeniedError
from bettong.policy import Policy, Usage

if TYPE_CHECKING:
    from bettong.store import Store

_MAX_REDIRECTS = 5
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_CHUNK_BYTES = 1 << 16
_URL_CHARS = re.compile(r"[!-\[\]-~]+")  # printable ASCII without space or backslash
_CONTENT_LENGTH = re.compile(r"[0-9]{1,18}")


@dataclass(frozen=True)
class FetchResult:
    """A stored download. final_url keeps its query string, which can hold a secret: do not log it."""

    sha256: str
    size: int
    final_url: str
    etag: str | None


class Response(Protocol):
    """What a transport returns. read(n) gives at most n bytes as soon as any arrive, and b"" at the end."""

    status: int
    headers: Mapping[str, str]

    def read(self, n: int, /) -> bytes:
        """Return up to n bytes of the body, as soon as any arrive, or b"" at its end."""
        ...

    def close(self) -> None:
        """Release the connection."""
        ...


# Called with (url, headers, timeout). Must return redirects as they are, never follow them.
Transport = Callable[[str, Mapping[str, str], float], Response]


def fetch_url(
    url: str,
    policy: Policy,
    store: "Store",
    accept: str | None = None,
    *,
    usage: Usage | None = None,
    credentials: Callable[[str], Mapping[str, str]] | None = None,
    timeout: float = 30,
    transport: Transport | None = None,
) -> FetchResult:
    """Download url into store and return its digest, size, final URL and ETag.

    Params: accept is the Accept header; usage holds the running totals (a fresh one when None);
    credentials maps the original host to extra headers, which are dropped once a redirect leaves that
    host; timeout limits each network wait in seconds, and the runtime budget left in usage limits the
    whole call; transport replaces the built-in HTTPS client, which ignores proxy settings.

    Raises PolicyDeniedError before the request it refuses: url_invalid, url_not_https, url_userinfo,
    port_not_allowed, host_not_allowed, budget_exceeded; and during the body: budget_exceeded,
    object_too_large or store_cap_exceeded. Raises BlockedError: redirect_limit after 5 redirects, and
    fetch_failed, which is retryable for transport errors, short bodies, 429 and 5xx. Store errors pass
    through.

    Side effects: network requests; one stored object on success only; usage is charged one object per
    call and every body byte received, including for calls that then fail. The caller charges
    runtime_seconds.
    """
    started = time.monotonic()
    usage = Usage() if usage is None else usage
    transport = transport or _https_transport

    def time_left() -> float:
        elapsed = time.monotonic() - started
        replace(usage).charge(policy, runtime_seconds=int(elapsed) + 1)  # on a copy: the caller charges it
        return policy.max_runtime_seconds - usage.runtime_seconds - elapsed

    url, host = _check_url(url, "", policy)
    replace(usage).charge(policy, objects=1, total_bytes=1, runtime_seconds=1)  # on a copy
    usage.charge(policy, objects=1)
    secrets: dict[str, str] = {}
    if credentials is not None:
        supplied = _attempt(lambda: dict(credentials(host)))
        if supplied is None:
            raise _failed(f"the credentials callable failed for {host}", retryable=False)
        secrets = supplied
    headers = {"Accept-Encoding": "identity"} | ({} if accept is None else {"Accept": accept})

    for _ in range(_MAX_REDIRECTS + 1):
        shown = url.partition("?")[0]
        response = _attempt(transport, url, secrets | headers, min(timeout, time_left()))
        if response is None:
            time_left()  # a wait cut short by the budget is not a transport fault
            raise _failed(f"request failed: {shown}", retryable=True)
        try:
            reply = _joined_headers(response.headers)
            if response.status == 200:
                sha256, size = _store_body(response, reply, shown, policy, store, usage, time_left)
                return FetchResult(sha256, size, url, reply.get("etag"))
            if response.status not in _REDIRECTS:
                retryable = response.status == 429 or 500 <= response.status <= 599
                raise _failed(f"HTTP status {response.status}: {shown}", retryable=retryable)
        finally:
            with contextlib.suppress(Exception):
                response.close()
        if not reply.get("location"):
            raise _failed(f"redirect without a Location: {shown}", retryable=False)
        url, next_host = _check_url(reply["location"], url, policy)
        if next_host != host:
            secrets = {}
    raise BlockedError(
        f"more than {_MAX_REDIRECTS} redirects, last from {shown}",
        code="redirect_limit",
        next_action="Fetch the final URL directly, if its host is allowed.",
    )


def ingest_bytes(data: bytes, store: "Store") -> str:
    """Store data as one raw object and return its SHA-256.

    store must be open for writing. The caps and errors of Store.ingest_stream apply. Side effect: may add one
    raw object.
    """
    return store.ingest_stream([data])[0]


def _https_transport(url: str, headers: Mapping[str, str], timeout: float) -> Response:
    # A bare opener holds this one handler: no redirects, no proxies, no other schemes, any status returned.
    # shortcut: http.client reads headers and chunk sizes itself, so a server dripping those is held only to
    # the timeout per wait, not to the runtime budget, and a stalled body read can overrun it by one timeout;
    # run the request in a killable process if that matters.
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    raw = opener.open(urllib.request.Request(url, headers=dict(headers)), timeout=timeout)
    # read1 returns what has arrived; read would wait for the full count.
    return cast(
        Response, SimpleNamespace(status=raw.status, headers=raw.headers, read=raw.read1, close=raw.close)
    )


def _attempt[**P, T](call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T | None:
    """Return the result of call, or None when it raises.

    The exception text can hold credentials, body bytes or a query string. Callers raise their own error
    after this returns, so that not even __context__ keeps the original.
    """
    try:
        return call(*args, **kwargs)
    except Exception:
        return None


def _check_url(raw: str, base: str, policy: Policy) -> tuple[str, str]:
    """Resolve raw against base and return the URL rebuilt from its checked parts, and its host."""
    # Checked before parsing, because urljoin and urlsplit silently drop tabs and newlines.
    if not _URL_CHARS.fullmatch(raw):
        raise _refused(
            "url_invalid", "URL is empty or has whitespace, control, backslash or non-ASCII characters"
        )
    parsed = _attempt(lambda: (split := urlsplit(urljoin(base, raw)), split.port))
    if parsed is None:
        raise _refused("url_invalid", "URL cannot be parsed")
    parts, port = parsed
    if parts.scheme != "https":
        raise _refused("url_not_https", "URL scheme is not https")
    if "@" in parts.netloc:
        raise _refused("url_userinfo", "URL carries user information")
    host = parts.hostname or ""
    if port not in (None, 443):
        raise _refused("port_not_allowed", f"port {port} on {host!r} is not 443")
    if not policy.allows_host(host):
        raise _refused("host_not_allowed", f"host {host!r} is not in the allowed hosts")
    return urlunsplit(("https", host, parts.path or "/", parts.query, "")), host


def _joined_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Lower-case the names and join repeated headers, so that a repeat cannot hide another value."""
    joined: dict[str, str] = {}
    for name, value in headers.items():
        name = name.lower()
        joined[name] = f"{joined[name]}, {value}" if name in joined else value
    return joined


def _store_body(
    response: Response,
    headers: Mapping[str, str],
    shown: str,
    policy: Policy,
    store: "Store",
    usage: Usage,
    time_left: Callable[[], float],
) -> tuple[str, int]:
    if headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise _failed(f"body is encoded although identity was requested: {shown}", retryable=False)
    # Not stripped: http.client only decodes the exact word. Without either header a cut body looks complete.
    if headers.get("transfer-encoding", "chunked").lower() != "chunked":
        raise _failed(f"unsupported Transfer-Encoding: {shown}", retryable=False)
    if "transfer-encoding" not in headers and "content-length" not in headers:
        raise _failed(f"body has neither Content-Length nor chunked framing: {shown}", retryable=False)
    declared: int | None = None
    if "content-length" in headers:
        if not _CONTENT_LENGTH.fullmatch(headers["content-length"].strip()):
            raise _failed(f"malformed Content-Length: {shown}", retryable=False)
        declared = int(headers["content-length"])
        replace(usage).charge(policy, total_bytes=declared)  # on a copy: refuse before reading
    remaining = policy.max_total_bytes - usage.total_bytes
    received = 0

    def chunks() -> Iterator[bytes]:
        nonlocal received
        while True:
            chunk = _attempt(response.read, _CHUNK_BYTES)
            received += len(chunk or b"")
            time_left()
            if chunk is None:
                raise _failed(f"transfer failed: {shown}", retryable=True)
            if not chunk:
                break
            yield chunk
        if declared is not None and received != declared:
            raise _failed(f"received {received} of {declared} bytes: {shown}", retryable=True)

    try:
        return store.ingest_stream(chunks(), max_bytes=remaining)
    finally:
        # The chunk that passes the limit was received too, but a total cannot go above its cap.
        usage.charge(policy, total_bytes=min(received, remaining))


def _refused(code: str, message: str) -> PolicyDeniedError:
    return PolicyDeniedError(
        message, code=code, next_action="Use a plain https URL on port 443 of a host in policy.allowed_hosts."
    )


def _failed(message: str, *, retryable: bool) -> BlockedError:
    action = (
        "Retry later."
        if retryable
        else "Check the source and its credentials; the same call will fail again."
    )
    return BlockedError(message, code="fetch_failed", next_action=action, retryable=retryable)
