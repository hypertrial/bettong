"""Bounded seekable compression for independently held population streams.

The caller owns files, path immutability and checks before and after each use.
Discard a destination if encoding fails.  Deadlines use time.monotonic().
"""

import hashlib
import re
import time
import zlib
from collections import OrderedDict
from typing import BinaryIO

CHUNK = 1 << 20
MAX_SIZE = 8 << 30
MAX_READ = 8 << 20


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid population chunk stream")


def _time(deadline: float) -> None:
    _check(type(deadline) in (float, int) and time.monotonic() < deadline)


def _pin(size: int, digest: str) -> None:
    _check(
        type(size) is int
        and 0 <= size <= MAX_SIZE
        and type(digest) is str
        and re.fullmatch("[0-9a-f]{64}", digest) is not None
    )


def _write(sink: BinaryIO, data: bytes) -> None:
    _check(sink.write(data) == len(data))


def encode(source: BinaryIO, sink: BinaryIO, *, size: int, sha256: str, deadline: float) -> dict:
    _pin(size, sha256)
    _time(deadline)
    _check(source is not sink and sink.seek(0, 2) == 0)
    source.seek(0)
    chunks = []
    physical = hashlib.sha256()
    logical = hashlib.sha256()
    offset = 0
    remaining = size
    while remaining:
        _time(deadline)
        wanted = min(CHUNK, remaining)
        pieces = []
        got = 0
        while got < wanted:
            part = source.read(wanted - got)
            _check(isinstance(part, bytes) and 0 < len(part) <= wanted - got)
            pieces.append(part)
            got += len(part)
            _time(deadline)
        block = b"".join(pieces)
        compressed = zlib.compress(block)
        _write(sink, compressed)
        physical.update(compressed)
        logical.update(block)
        chunks.append(
            {
                "offset": offset,
                "compressed_size": len(compressed),
                "size": len(block),
                "sha256": hashlib.sha256(block).hexdigest(),
                "compressed_sha256": hashlib.sha256(compressed).hexdigest(),
            }
        )
        offset += len(compressed)
        remaining -= len(block)
    _check(source.read(1) == b"" and logical.hexdigest() == sha256)
    _time(deadline)
    sink.flush()
    return {
        "schema": "bettong.population-chunks/1",
        "chunk_size": CHUNK,
        "size": size,
        "sha256": sha256,
        "compressed_size": offset,
        "compressed_sha256": physical.hexdigest(),
        "chunks": chunks,
    }


class ChunkReader:
    """Seekable logical view; verify() is an explicit complete fresh pass."""

    def __init__(self, source: BinaryIO, metadata: dict, *, size: int, sha256: str, deadline: float):
        _pin(size, sha256)
        _time(deadline)
        _check(
            type(metadata) is dict
            and set(metadata)
            == {"schema", "chunk_size", "size", "sha256", "compressed_size", "compressed_sha256", "chunks"}
        )
        _check(
            metadata["schema"] == "bettong.population-chunks/1"
            and type(metadata["chunk_size"]) is int
            and metadata["chunk_size"] == CHUNK
            and metadata["size"] == size
            and type(metadata["size"]) is int
            and metadata["sha256"] == sha256
        )
        _check(
            type(metadata["compressed_size"]) is int
            and 0 <= metadata["compressed_size"] <= MAX_SIZE + (MAX_SIZE // CHUNK + 1) * 1024
        )
        _pin(0, metadata["compressed_sha256"])
        entries = metadata["chunks"]
        _check(type(entries) is list and len(entries) == (size + CHUNK - 1) // CHUNK)
        offset = 0
        for i, entry in enumerate(entries):
            _check(
                type(entry) is dict
                and set(entry) == {"offset", "compressed_size", "size", "sha256", "compressed_sha256"}
            )
            expected = min(CHUNK, size - i * CHUNK)
            _check(
                type(entry["offset"]) is int
                and entry["offset"] == offset
                and type(entry["size"]) is int
                and entry["size"] == expected
            )
            _check(type(entry["compressed_size"]) is int and 0 < entry["compressed_size"] <= CHUNK + 1024)
            _pin(0, entry["sha256"])
            _pin(0, entry["compressed_sha256"])
            offset += entry["compressed_size"]
        _check(offset == metadata["compressed_size"])
        self._source = source
        self._entries = [dict(x) for x in entries]
        self._physical_size = offset
        self._physical_hash = metadata["compressed_sha256"]
        self._size = size
        self._hash = sha256
        self._deadline = deadline
        self._pos = 0
        self._cache: OrderedDict[int, bytes] = OrderedDict()

    def _chunk(self, index: int, *, fresh: bool = False) -> bytes:
        _time(self._deadline)
        if not fresh and index in self._cache:
            self._cache.move_to_end(index)
            return self._cache[index]
        e = self._entries[index]
        self._source.seek(e["offset"])
        data = self._source.read(e["compressed_size"])
        _check(
            isinstance(data, bytes)
            and len(data) == e["compressed_size"]
            and hashlib.sha256(data).hexdigest() == e["compressed_sha256"]
        )
        dec = zlib.decompressobj()
        try:
            block = dec.decompress(data, e["size"] + 1)
        except zlib.error as exc:
            raise ValueError("invalid population chunk stream") from exc
        _check(
            len(block) == e["size"]
            and dec.eof
            and not dec.unused_data
            and not dec.unconsumed_tail
            and hashlib.sha256(block).hexdigest() == e["sha256"]
        )
        if not fresh:
            self._cache[index] = block
            self._cache.move_to_end(index)
            if len(self._cache) > 8:
                self._cache.popitem(last=False)
        return block

    def read(self, n: int) -> bytes:
        _time(self._deadline)
        _check(type(n) is int and 0 <= n <= MAX_READ)
        remaining = min(n, self._size - self._pos)
        parts = []
        while remaining:
            index, offset = divmod(self._pos, CHUNK)
            block = self._chunk(index)
            take = min(remaining, len(block) - offset)
            _check(take > 0)
            parts.append(block[offset : offset + take])
            self._pos += take
            remaining -= take
        return b"".join(parts)

    def readline(self, n: int) -> bytes:
        _check(type(n) is int and 0 <= n <= MAX_READ)
        parts = []
        remaining = n
        while remaining and self._pos < self._size:
            index, offset = divmod(self._pos, CHUNK)
            block = self._chunk(index)
            end = min(len(block), offset + remaining)
            newline = block.find(b"\n", offset, end)
            if newline >= 0:
                end = newline + 1
            part = block[offset:end]
            parts.append(part)
            self._pos += len(part)
            remaining -= len(part)
            if newline >= 0:
                break
        _time(self._deadline)
        return b"".join(parts)

    def seek(self, offset: int, whence: int = 0) -> int:
        _time(self._deadline)
        _check(type(offset) is int and whence in (0, 1, 2))
        position = offset + (self._pos if whence == 1 else self._size if whence == 2 else 0)
        _check(0 <= position <= self._size)
        self._pos = position
        return position

    def tell(self) -> int:
        _time(self._deadline)
        return self._pos

    def verify(self) -> None:
        self._cache.clear()
        logical = hashlib.sha256()
        physical = hashlib.sha256()
        for i, entry in enumerate(self._entries):
            block = self._chunk(i, fresh=True)
            logical.update(block)
            self._source.seek(entry["offset"])
            data = self._source.read(entry["compressed_size"])
            _check(
                isinstance(data, bytes)
                and len(data) == entry["compressed_size"]
                and hashlib.sha256(data).hexdigest() == entry["compressed_sha256"]
            )
            physical.update(data)
        self._source.seek(self._physical_size)
        _check(
            self._source.read(1) == b""
            and logical.hexdigest() == self._hash
            and physical.hexdigest() == self._physical_hash
        )
        _time(self._deadline)
