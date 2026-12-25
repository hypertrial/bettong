"""Fetch: URL refusals, redirects, budgets, body checks and secret handling (SPEC 9, 15 suite 5, 17).

Everything runs on a stub transport, or on urllib with its connection step replaced by a local socket pair;
time is a hand-moved clock. No test uses the network or sleeps. Assertions use error codes.
"""

import hashlib
import http.client
import socket
import ssl
import time
import traceback
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from instances import contract
from transport import StubResponse, StubTransport

from bettong import fetch
from bettong.errors import BettongError, BlockedError, PolicyDeniedError
from bettong.fetch import fetch_url, ingest_bytes
from bettong.policy import Policy, Usage
from bettong.store import Store

HOST = "feed.example"
URL = f"https://{HOST}/data"
MIRROR = "https://a.mirror.example/data"
SECRET = "hunter2-token"
SECRET_URL = f"{URL}?key={SECRET}"
POLICY = replace(
    Policy.from_contract(contract()),
    allowed_hosts=(HOST, "*.mirror.example"),
    max_total_bytes=100,
    max_objects=10,
    max_runtime_seconds=60,
)
CHUNKED = {"Transfer-Encoding": "chunked"}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "data") as opened:
        yield opened


def raw_names(store: Store) -> list[str]:
    return sorted(path.name for path in (store.root / "raw").iterdir())  # leftovers of a failure included


def https(rest: str) -> str:
    return "https:" + "//" + rest  # joined here so that odd hosts are not literal URLs in this file


def redirect(location: str, status: int = 302) -> StubResponse:
    return StubResponse(status=status, headers={"Location": location})


def credentials(host: str) -> Mapping[str, str]:
    return {"Authorization": SECRET}


def failure(
    store: Store, *script: StubResponse | Exception, url: str = URL, policy: Policy = POLICY, **options: Any
) -> tuple[BettongError, StubTransport]:
    """Fetch, expect an error, and check what holds for every failure: nothing stored, responses closed."""
    transport = StubTransport(*script)
    before = raw_names(store)
    with pytest.raises(BettongError) as info:
        fetch_url(url, policy, store, transport=transport, **options)
    assert info.value.next_action
    assert raw_names(store) == before
    assert len(transport.requests) <= len(script), "unscripted request"
    for index, item in enumerate(script):
        if isinstance(item, StubResponse):
            assert item.closed == (index < len(transport.requests))
    return info.value, transport


def test_success_stores_the_body_and_reports_it(store: Store) -> None:
    response = StubResponse(b"a,b\n1,2\n", headers={"ETag": '"v1"', "Content-Length": "8"}, piece=3)
    transport, usage = StubTransport(response), Usage()
    result = fetch_url(
        "https://FEED.example:443?q=1#part",
        POLICY,
        store,
        "text/csv",
        usage=usage,
        timeout=7,
        transport=transport,
    )
    digest = hashlib.sha256(b"a,b\n1,2\n").hexdigest()
    assert (result.sha256, result.size, result.etag) == (digest, 8, '"v1"')
    assert result.final_url == f"https://{HOST}/?q=1"
    assert store.raw_path(digest).read_bytes() == b"a,b\n1,2\n"
    [request] = transport.requests
    assert (request.url, request.timeout) == (result.final_url, 7)
    assert request.headers == {"Accept-Encoding": "identity", "Accept": "text/csv"}
    assert usage == Usage(total_bytes=8, objects=1)
    assert response.closed == 1


def test_ingest_bytes_returns_the_digest(store: Store) -> None:
    digest = ingest_bytes(b"abc", store)
    assert digest == hashlib.sha256(b"abc").hexdigest()
    assert store.raw_path(digest).read_bytes() == b"abc"


# (code, URL or redirect Location), each refused before any request goes to it.
BAD_TARGETS = [
    ("url_not_https", f"http://{HOST}/data"),
    ("url_not_https", f"file://{HOST}/data"),
    ("url_userinfo", https(f"user:pw@{HOST}/")),
    ("url_userinfo", https(f"@{HOST}/")),
    ("url_userinfo", https(f"{HOST}@other.example/")),
    ("port_not_allowed", https(f"{HOST}:8443/")),
    ("port_not_allowed", https(f"{HOST}:0/")),
    ("host_not_allowed", https("other.example/")),
    ("host_not_allowed", https("mirror.example/")),
    ("host_not_allowed", https("evilmirror.example/")),
    ("host_not_allowed", https(f"{HOST}./")),
    ("host_not_allowed", https(f"{HOST}%2eother.example/")),
    ("host_not_allowed", https("127.0.0.1/")),
    ("host_not_allowed", https("[::1]/")),
    ("url_invalid", https(f"{HOST}\\@other.example/")),
    ("url_invalid", https(f"{HOST}/a\tb")),
    ("url_invalid", https(f"{HOST}/a\r\nX-Extra: 1")),
    ("url_invalid", https(f"{HOST}/a\x00")),
    ("url_invalid", https(f"{HOST}/a b")),
    ("url_invalid", " " + URL),
    ("url_invalid", https(f"{HOST}/\u00e9")),
    ("url_invalid", https(f"[{HOST}/")),
    ("url_invalid", https(f"{HOST}:port/")),
]


@pytest.mark.parametrize(
    ("code", "url"),
    [
        *BAD_TARGETS,
        ("url_invalid", ""),
        ("url_not_https", f"{HOST}/data"),
        ("url_not_https", f"//{HOST}/data"),
    ],
)
def test_refused_urls_make_no_request(store: Store, code: str, url: str) -> None:
    asked: list[str] = []

    def record(host: str) -> Mapping[str, str]:
        asked.append(host)
        return {}

    error, transport = failure(store, url=url, credentials=record)
    assert isinstance(error, PolicyDeniedError)
    assert (error.code, error.retryable) == (code, False)
    assert transport.requests == []
    assert asked == []


@pytest.mark.parametrize(
    ("code", "location"),
    [*BAD_TARGETS, ("host_not_allowed", "//other.example/data"), ("url_invalid", "/\\other.example/")],
)
def test_refused_redirect_targets_are_never_requested(store: Store, code: str, location: str) -> None:
    error, transport = failure(store, redirect(location), StubResponse(b"never"))
    assert isinstance(error, PolicyDeniedError)
    assert error.code == code
    assert [request.url for request in transport.requests] == [URL]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_followed_to_allowed_hosts(store: Store, status: int) -> None:
    hops = [redirect(MIRROR, status), redirect("next?p=2", status)]
    transport, usage = StubTransport(*hops, StubResponse(b"abc")), Usage()
    result = fetch_url(URL, POLICY, store, usage=usage, transport=transport)
    assert result.final_url == "https://a.mirror.example/next?p=2"
    assert [request.url for request in transport.requests] == [URL, MIRROR, result.final_url]
    assert [hop.closed for hop in hops] == [1, 1]
    assert usage == Usage(total_bytes=3, objects=1)


def test_redirect_limit_is_five(store: Store) -> None:
    fetch_url(URL, POLICY, store, transport=StubTransport(*[redirect("/x")] * 5, StubResponse(b"abc")))
    error, transport = failure(store, *(redirect("/x") for _ in range(6)), StubResponse(b"never"))
    assert isinstance(error, BlockedError)
    assert (error.code, error.retryable) == ("redirect_limit", False)
    assert len(transport.requests) == 6


def test_credentials_stay_on_the_original_host(store: Store) -> None:
    asked: list[str] = []

    def record(host: str) -> Mapping[str, str]:
        asked.append(host)
        return credentials(host)

    transport = StubTransport(redirect("/same"), redirect(MIRROR), redirect(URL), StubResponse(b"abc"))
    fetch_url(URL, POLICY, store, "text/csv", credentials=record, transport=transport)
    sent = [request.headers.get("Authorization") for request in transport.requests]
    assert sent == [SECRET, SECRET, None, None]  # not restored when a redirect returns to the first host
    assert asked == [HOST]
    assert {request.headers["Accept"] for request in transport.requests} == {"text/csv"}


@pytest.mark.parametrize("budget", ["max_total_bytes", "max_objects", "max_runtime_seconds"])
def test_zero_budget_makes_no_request(store: Store, budget: str) -> None:
    usage = Usage()
    error, transport = failure(store, policy=replace(POLICY, **{budget: 0}), usage=usage)
    assert isinstance(error, PolicyDeniedError)
    assert error.code == "budget_exceeded"
    assert transport.requests == []
    assert usage == Usage()


def test_byte_budget_is_cumulative_across_calls(store: Store) -> None:
    policy, usage = replace(POLICY, max_total_bytes=5), Usage()
    fetch_url(URL, policy, store, usage=usage, transport=StubTransport(StubResponse(b"abc")))
    fetch_url(URL, policy, store, transport=StubTransport(StubResponse(b"defgh")))  # its own fresh usage
    error, _ = failure(store, StubResponse(b"ijk", headers=CHUNKED), policy=policy, usage=usage)
    assert error.code == "object_too_large"
    assert usage == Usage(total_bytes=5, objects=2)
    error, transport = failure(store, policy=policy, usage=usage)
    assert error.code == "budget_exceeded"
    assert transport.requests == []


def test_failed_calls_still_charge(store: Store) -> None:
    policy, usage = replace(POLICY, max_objects=3), Usage()
    failure(store, StubResponse(status=404), policy=policy, usage=usage)
    failure(store, OSError("down"), policy=policy, usage=usage)
    broken = StubResponse(b"ab", headers=CHUNKED, error=OSError("reset"))
    failure(store, broken, policy=policy, usage=usage)
    assert usage == Usage(total_bytes=2, objects=3)
    error, transport = failure(store, policy=policy, usage=usage)
    assert error.code == "budget_exceeded"
    assert transport.requests == []


def test_content_length_over_budget_is_refused_before_reading(store: Store) -> None:
    at_cap = StubResponse(b"x" * 100, headers={"Content-Length": "100"})
    fetch_url(URL, POLICY, store, transport=StubTransport(at_cap))
    response, usage = StubResponse(b"y" * 101, headers={"Content-Length": "101"}), Usage()
    error, _ = failure(store, response, usage=usage)
    assert isinstance(error, PolicyDeniedError)
    assert error.code == "budget_exceeded"
    assert response.reads == 0
    assert usage.total_bytes == 0


@pytest.mark.parametrize("headers", [CHUNKED, {"Content-Length": "50"}])
def test_body_over_budget_stops_mid_stream(store: Store, headers: dict[str, str]) -> None:
    response, usage = StubResponse(b"x" * 1000, headers=headers, piece=10), Usage()
    error, _ = failure(store, response, usage=usage)
    assert isinstance(error, PolicyDeniedError)
    assert error.code == "object_too_large"
    assert response.reads == 11
    assert usage.total_bytes == 100


def test_store_cap_passes_through(tmp_path: Path) -> None:
    with Store(tmp_path / "small", max_total_bytes=2) as small:
        error, _ = failure(small, StubResponse(b"abc"))
    assert error.code == "store_cap_exceeded"


@pytest.mark.parametrize(
    ("status", "headers", "body", "retryable"),
    [
        (200, {"Content-Length": "3"}, b"ab", True),
        (200, {"Content-Length": "3"}, b"", True),
        (200, {"Content-Length": "3"}, b"abcd", True),
        (200, {"Content-Length": "three"}, b"abc", False),
        (200, {"Content-Length": "-3"}, b"abc", False),
        (200, {"Content-Length": "3", "content-length": "4"}, b"abc", False),
        (200, {"Content-Encoding": "gzip"}, b"abc", False),
        (200, {"Content-Encoding": "gzip", "content-encoding": "identity"}, b"abc", False),
        (200, {"Transfer-Encoding": "gzip, chunked"}, b"abc", False),
        (200, {"Transfer-Encoding": "identity"}, b"abc", False),
        (200, {"Transfer-Encoding": "chunked "}, b"abc", False),  # http.client would not decode it
        (200, {"Transfer-Encoding": "gzip", "Content-Length": "3"}, b"abc", False),
        (200, {"Transfer-Encoding": "chunked", "transfer-encoding": "chunked"}, b"abc", False),
        (302, {}, b"", False),  # no Location
        (204, {}, b"", False),
        (206, {}, b"abc", False),
        (304, {}, b"", False),
        (403, {}, b"abc", False),
        (404, {}, b"abc", False),
        (429, {}, b"abc", True),
        (500, {}, b"abc", True),
        (503, {}, b"abc", True),
    ],
)
def test_bad_responses(
    store: Store, status: int, headers: dict[str, str], body: bytes, retryable: bool
) -> None:
    error, _ = failure(store, StubResponse(body, status=status, headers=headers))
    assert isinstance(error, BlockedError)
    assert (error.code, error.retryable) == ("fetch_failed", retryable)


def test_an_unframed_body_is_refused(store: Store) -> None:
    error, _ = failure(store, StubResponse(b"abc", sized=False))  # its end cannot be told from a cut
    assert isinstance(error, BlockedError)
    assert error.code == "fetch_failed"


def test_a_chunked_body_is_accepted(store: Store) -> None:
    transport = StubTransport(StubResponse(b"abc", headers=CHUNKED))
    assert fetch_url(URL, POLICY, store, transport=transport).size == 3


def test_transport_errors_are_retryable(store: Store) -> None:
    for item in (OSError("down"), StubResponse(b"ab", headers=CHUNKED, error=OSError("reset"))):
        error, _ = failure(store, item)
        assert isinstance(error, BlockedError)
        assert (error.code, error.retryable) == ("fetch_failed", True)


def test_identity_encoding_and_an_empty_body_are_accepted(store: Store) -> None:
    response = StubResponse(headers={"Content-Encoding": "Identity", "Content-Length": "0"})
    assert fetch_url(URL, POLICY, store, transport=StubTransport(response)).size == 0


class Clock:
    """Stands in for time.monotonic; only the test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    return clock


class SlowResponse(StubResponse):
    """A response whose every read takes the given seconds."""

    def __init__(self, clock: Clock, seconds: float, body: bytes, **options: Any) -> None:
        super().__init__(body, **options)
        self.clock, self.seconds = clock, seconds

    def read(self, n: int, /) -> bytes:
        self.clock.now += self.seconds
        return super().read(n)


TEN_SECONDS = replace(POLICY, max_runtime_seconds=10)


def test_a_dripping_body_is_cut_at_the_deadline(store: Store, clock: Clock) -> None:
    response, usage = SlowResponse(clock, 3, b"x" * 50, piece=1), Usage()
    error, _ = failure(store, response, policy=TEN_SECONDS, usage=usage)
    assert isinstance(error, PolicyDeniedError)
    assert error.code == "budget_exceeded"
    assert response.reads == 4  # each wait is far below timeout; only the sum passes the deadline
    assert usage.total_bytes == 4
    assert usage.runtime_seconds == 0  # the caller charges runtime


def test_a_complete_body_that_arrives_late_is_not_installed(store: Store, clock: Clock) -> None:
    error, _ = failure(store, SlowResponse(clock, 11, b"abc"), policy=TEN_SECONDS)
    assert error.code == "budget_exceeded"


def test_a_slow_body_within_the_deadline_is_stored(store: Store, clock: Clock) -> None:
    response = SlowResponse(clock, 2, b"abc", piece=1)  # three bytes and the end of the body: 8 seconds
    assert fetch_url(URL, TEN_SECONDS, store, transport=StubTransport(response)).size == 3


def test_deadline_counts_runtime_already_used(store: Store, clock: Clock) -> None:
    usage = Usage(runtime_seconds=8)
    error, transport = failure(store, SlowResponse(clock, 3, b"abc"), policy=TEN_SECONDS, usage=usage)
    assert error.code == "budget_exceeded"
    assert transport.requests[0].timeout == 2
    usage = Usage(runtime_seconds=10)
    error, transport = failure(store, policy=TEN_SECONDS, usage=usage)
    assert error.code == "budget_exceeded"
    assert transport.requests == []


def test_deadline_spans_redirects_and_bounds_each_timeout(store: Store, clock: Clock) -> None:
    class SlowTransport(StubTransport):
        def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> StubResponse:
            response = super().__call__(url, headers, timeout)
            clock.now += 4
            return response

    transport = SlowTransport(redirect("/b"), redirect("/c"), redirect("/d"), StubResponse(b"never"))
    with pytest.raises(PolicyDeniedError) as info:
        fetch_url(URL, TEN_SECONDS, store, transport=transport, timeout=7)
    assert info.value.code == "budget_exceeded"
    assert [request.timeout for request in transport.requests] == [7, 6, 2]
    assert raw_names(store) == []


def test_a_request_cut_short_by_the_deadline_is_not_retryable(store: Store, clock: Clock) -> None:
    class TimedOut(StubTransport):
        def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> StubResponse:
            clock.now += timeout
            return super().__call__(url, headers, timeout)

    with pytest.raises(PolicyDeniedError) as info:
        fetch_url(URL, TEN_SECONDS, store, transport=TimedOut(TimeoutError()))
    assert (info.value.code, info.value.retryable) == ("budget_exceeded", False)


def test_slow_credentials_count_against_the_deadline(store: Store, clock: Clock) -> None:
    def slow(host: str) -> Mapping[str, str]:
        clock.now += 11
        return {}

    error, transport = failure(store, policy=TEN_SECONDS, credentials=slow)
    assert error.code == "budget_exceeded"
    assert transport.requests == []


def broken_credentials(host: str) -> Mapping[str, str]:
    raise RuntimeError(SECRET)


def loop() -> list[StubResponse]:
    return [redirect(f"/x?key={SECRET}") for _ in range(6)]


# Scripts are built inside the test, because a response is used up by one call.
@pytest.mark.parametrize(
    ("script", "options"),
    [
        pytest.param(lambda: [OSError(SECRET)], {}, id="transport"),
        pytest.param(lambda: [redirect(MIRROR), OSError(SECRET)], {}, id="transport-after-redirect"),
        pytest.param(lambda: [StubResponse(b"ab", headers=CHUNKED, error=OSError(SECRET))], {}, id="read"),
        pytest.param(list, {"credentials": broken_credentials}, id="credentials-callable"),
        pytest.param(lambda: [StubResponse(status=403, headers={"X-Echo": SECRET})], {}, id="status"),
        pytest.param(lambda: [StubResponse(headers={"Content-Length": SECRET})], {}, id="content-length"),
        pytest.param(lambda: [StubResponse(headers={"Content-Encoding": SECRET})], {}, id="encoding"),
        pytest.param(lambda: [StubResponse(b"ab", headers={"Content-Length": "3"})], {}, id="short-body"),
        pytest.param(lambda: [StubResponse(status=302)], {}, id="no-location"),
        pytest.param(loop, {}, id="redirect-limit"),
        pytest.param(lambda: [redirect(https(f"other.example/?key={SECRET}"))], {}, id="redirect-host"),
        pytest.param(lambda: [redirect(https(f"user:{SECRET}@{HOST}/"))], {}, id="redirect-userinfo"),
        pytest.param(list, {"url": https(f"user:{SECRET}@{HOST}/")}, id="userinfo"),
        pytest.param(list, {"url": https(f"{HOST}:{SECRET}/")}, id="port"),
        pytest.param(list, {"url": https(f"{HOST}/ ?key={SECRET}")}, id="space"),
        pytest.param(list, {"policy": replace(POLICY, max_objects=0)}, id="budget"),
    ],
)
def test_secrets_never_reach_an_error(store: Store, script: Any, options: dict[str, Any]) -> None:
    error, _ = failure(store, *script(), **({"url": SECRET_URL, "credentials": credentials} | options))
    assert SECRET not in f"{error} {error!r} {error.to_dict()}"
    assert SECRET not in "".join(traceback.format_exception(error))
    assert (error.__cause__, error.__context__) == (None, None)


def test_a_failing_close_changes_nothing(store: Store) -> None:
    class BadClose(StubResponse):
        def close(self) -> None:
            super().close()
            raise OSError(SECRET)

    assert fetch_url(URL, POLICY, store, transport=StubTransport(BadClose(b"abc"))).size == 3
    error, _ = failure(store, BadClose(status=404))
    assert error.code == "fetch_failed"
    assert error.__context__ is None


class Wire:
    """Replaces urllib's connection step: sends reply through a socket pair and lists what was opened."""

    def __init__(self) -> None:
        self.reply = f"HTTP/1.1 302 Found\r\nLocation: {MIRROR}\r\nContent-Length: 0\r\n\r\n".encode()
        self.hang_up = True  # False keeps the server side open after the reply
        self.opened: list[tuple[urllib.request.Request, dict[str, Any]]] = []
        self.sockets: list[socket.socket] = []

    def do_open(self, http_class: Any, req: urllib.request.Request, **connection: Any) -> Any:
        self.opened.append((req, connection))
        client, server = socket.socketpair()
        self.sockets += [client, server]
        client.settimeout(2)  # turns a read that waits for more into a failure
        server.sendall(self.reply)
        if self.hang_up:
            server.close()
        response: Any = http.client.HTTPResponse(client)
        response.begin()
        response.msg = response.reason  # as urllib does
        return response


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[Wire]:
    wire = Wire()
    monkeypatch.setattr(
        urllib.request.AbstractHTTPHandler,
        "do_open",
        lambda _, *args, **options: wire.do_open(*args, **options),
    )
    monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
    yield wire
    for end in wire.sockets:
        end.close()


def test_default_transport_returns_redirects_unfollowed(wire: Wire) -> None:
    response = fetch._https_transport(URL, {"Accept": "text/csv"}, 7)
    assert (response.status, response.headers["Location"]) == (302, MIRROR)
    [(request, connection)] = wire.opened
    assert (request.full_url, request.host, request.timeout) == (URL, HOST, 7)  # host: no proxy in between
    assert request.get_header("Accept") == "text/csv"
    assert connection["context"].verify_mode is ssl.CERT_REQUIRED
    assert connection["context"].check_hostname


def test_default_transport_is_used_and_each_hop_is_checked(store: Store, wire: Wire) -> None:
    with pytest.raises(PolicyDeniedError) as info:
        fetch_url(URL, replace(POLICY, allowed_hosts=(HOST,)), store)
    assert info.value.code == "host_not_allowed"
    assert [request.full_url for request, _ in wire.opened] == [URL]


def test_default_transport_has_no_plain_http_handler(wire: Wire) -> None:
    with pytest.raises((AttributeError, OSError)):
        fetch._https_transport("http://localhost/data", {}, 1)
    assert wire.opened == []


def test_default_transport_hands_over_bytes_as_they_arrive(wire: Wire) -> None:
    wire.reply, wire.hang_up = b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nab", False
    assert fetch._https_transport(URL, {}, 7).read(1 << 16) == b"ab"  # waiting for all 9 would hide a drip


CHUNKED_REPLY = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n"


def test_default_transport_decodes_a_chunked_body(store: Store, wire: Wire) -> None:
    wire.reply = CHUNKED_REPLY + b"2\r\nde\r\n0\r\n\r\n"
    result = fetch_url(URL, POLICY, store)
    assert store.raw_path(result.sha256).read_bytes() == b"abcde"


@pytest.mark.parametrize(
    "reply",
    [CHUNKED_REPLY, CHUNKED_REPLY + b"5\r\nde", b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nab"],
)
def test_default_transport_notices_a_cut_body(store: Store, wire: Wire, reply: bytes) -> None:
    wire.reply = reply
    with pytest.raises(BlockedError) as info:
        fetch_url(URL, POLICY, store)
    assert (info.value.code, info.value.retryable) == ("fetch_failed", True)
    assert raw_names(store) == []
