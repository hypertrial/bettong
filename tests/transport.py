"""Stub transport for fetch tests: serves scripted responses in order and records every request."""

from collections.abc import Mapping
from dataclasses import dataclass


class StubResponse:
    """A scripted response that counts its read and close calls.

    A Content-Length that fits the body is added, unless headers already frame it or sized is False.
    read(n) gives at most piece bytes at a time. error, when set, is raised once the body is used up, in
    place of the end of the body.
    """

    def __init__(
        self,
        body: bytes = b"",
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        sized: bool = True,
        piece: int = 1 << 16,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.headers = dict(headers or {})
        if sized and not {name.lower() for name in self.headers} & {"content-length", "transfer-encoding"}:
            self.headers["Content-Length"] = str(len(body))
        self.reads = 0
        self.closed = 0
        self._body = body
        self._piece = piece
        self._error = error

    def read(self, n: int, /) -> bytes:
        self.reads += 1
        if not self._body and self._error is not None:
            raise self._error
        size = min(n, self._piece)
        data, self._body = self._body[:size], self._body[size:]
        return data

    def close(self) -> None:
        self.closed += 1


@dataclass(frozen=True)
class Request:
    """One recorded transport call."""

    url: str
    headers: dict[str, str]
    timeout: float


class StubTransport:
    """Callable transport. Each call is recorded in requests, then takes the next script item.

    An exception in the script is raised instead of returned. A call past the end of the script raises
    AssertionError; fetch_url reports that as fetch_failed, so also check the number of requests.
    """

    def __init__(self, *script: StubResponse | Exception) -> None:
        self.script = script
        self.requests: list[Request] = []

    def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> StubResponse:
        self.requests.append(Request(url, dict(headers), timeout))
        if len(self.requests) > len(self.script):
            raise AssertionError("request past the end of the script")
        item = self.script[len(self.requests) - 1]
        if isinstance(item, Exception):
            raise item
        return item
