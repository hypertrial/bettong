"""Bounded chunk codec and independent recount regressions."""

import copy
import hashlib
import io
import time

import pytest

from bettong.errors import BettongError
from bettong.population import Projection, Search, search
from bettong.population_codec import ChunkReader, encode
from bettong.population_reference import recount


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pack(raw):
    output = io.BytesIO()
    metadata = encode(io.BytesIO(raw), output, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10)
    return output.getvalue(), metadata


def reader(raw):
    packed, metadata = pack(raw)
    return ChunkReader(
        io.BytesIO(packed), metadata, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10
    )


def test_roundtrip_chunk_boundary_and_shifted_seeks():
    raw = b"A" * (1024 * 1024 - 2) + b"ab\nsecond\n" + b"Z" * 123
    stream = reader(raw)
    assert stream.read(8) == raw[:8]
    assert stream.tell() == 8
    stream.seek(1024 * 1024 - 4)
    assert stream.read(12) == raw[1024 * 1024 - 4 : 1024 * 1024 + 8]
    stream.seek(1024 * 1024 - 3)
    assert stream.readline(10) == raw[1024 * 1024 - 3 : 1024 * 1024 + 1]
    stream.seek(0)
    assert stream.read(len(raw) + 1) == raw
    assert stream.read(1) == b""
    stream.verify()


def test_empty_input_roundtrips():
    stream = reader(b"")
    assert stream.read(1) == b""
    stream.verify()


@pytest.mark.parametrize("fault", ["short", "extra", "digest", "expired"])
def test_encode_checks_entire_source_and_deadline(fault):
    raw = b"synthetic records\n"
    source = raw[:-1] if fault == "short" else raw + b"x" if fault == "extra" else raw
    expected = "0" * 64 if fault == "digest" else sha(raw)
    deadline = time.monotonic() - 1 if fault == "expired" else time.monotonic() + 10
    with pytest.raises((BettongError, ValueError, OSError, TimeoutError)):
        encode(io.BytesIO(source), io.BytesIO(), size=len(raw), sha256=expected, deadline=deadline)


@pytest.mark.parametrize("fault", ["truncated", "extra", "changed"])
def test_corrupt_physical_chunks_refused_on_verify(fault):
    raw = b"hello\n" * 300
    packed, metadata = pack(raw)
    if fault == "truncated":
        damaged = packed[:-1]
    elif fault == "extra":
        damaged = packed + b"extra"
    else:
        damaged = (
            packed[: len(packed) // 2]
            + bytes([packed[len(packed) // 2] ^ 1])
            + packed[len(packed) // 2 + 1 :]
        )
    with pytest.raises((BettongError, ValueError, OSError)):
        stream = ChunkReader(
            io.BytesIO(damaged), metadata, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10
        )
        stream.verify()


def test_index_tamper_and_invalid_deadline_rejected():
    raw = b"abc\ndef\n"
    packed, metadata = pack(raw)
    altered = copy.deepcopy(metadata)
    altered["unexpected"] = 1
    with pytest.raises((BettongError, ValueError, OSError)):
        ChunkReader(
            io.BytesIO(packed), altered, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10
        ).verify()
    with pytest.raises((BettongError, ValueError, OSError, TimeoutError)):
        ChunkReader(
            io.BytesIO(packed), metadata, size=len(raw), sha256=sha(raw), deadline=time.monotonic() - 1
        ).verify()


def test_recount_with_compressed_cursors_matches_independent_plain_result():
    target = b"0\tt1\ts1\t1\t2\n1\tt2\ts2\t1\t2\n"
    candidates = b"0\ta\ts1\t1\t2\n0\tb\ts3\t1\t2\n0\tc\ts3\t1\t2\n1\td\ts4\t\t2\n"
    spec = Search(
        "a" * 64,
        Projection(sha(target), len(target), 2),
        Projection(sha(candidates), len(candidates), 4),
        2,
        (-1, 0, 1),
        10000,
    )
    output = io.BytesIO()
    result = search(
        spec,
        (io.BytesIO(target), io.BytesIO(target)),
        (io.BytesIO(candidates), io.BytesIO(candidates)),
        lambda binding: None,
        output,
    )
    plain = recount(spec, io.BytesIO(target), io.BytesIO(candidates), io.BytesIO(output.getvalue()))
    compressed = recount(spec, reader(target), reader(candidates), reader(output.getvalue()))
    assert compressed == plain == result


@pytest.mark.parametrize(
    "fault",
    [
        "offset",
        "logical_size",
        "compressed_size",
        "raw_hash",
        "compressed_hash",
        "missing_chunk",
        "reordered",
    ],
)
def test_chunk_index_tampering_is_refused(fault):
    raw = b"x" * (1024 * 1024) + b"y" * 7
    packed, metadata = pack(raw)
    altered = copy.deepcopy(metadata)
    if fault == "offset":
        altered["chunks"][1]["offset"] += 1
    elif fault == "logical_size":
        altered["chunks"][0]["size"] -= 1
    elif fault == "compressed_size":
        altered["chunks"][0]["compressed_size"] -= 1
    elif fault == "raw_hash":
        altered["chunks"][0]["sha256"] = "0" * 64
    elif fault == "compressed_hash":
        altered["chunks"][0]["compressed_sha256"] = "0" * 64
    elif fault == "missing_chunk":
        altered["chunks"].pop()
    else:
        altered["chunks"].reverse()
    with pytest.raises((BettongError, ValueError, OSError)):
        ChunkReader(
            io.BytesIO(packed), altered, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10
        ).verify()


def test_verify_rereads_after_cached_chunk_is_changed():
    raw = b"example\n"
    packed, metadata = pack(raw)
    source = io.BytesIO(packed)
    stream = ChunkReader(source, metadata, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10)
    assert stream.read(len(raw)) == raw
    source.seek(0)
    source.write(bytes([packed[0] ^ 1]))
    with pytest.raises((BettongError, ValueError, OSError)):
        stream.verify()


def test_zlib_stream_with_authenticated_trailing_bytes_is_rejected():
    raw = b"example\n"
    packed, metadata = pack(raw)
    altered = packed + b"extra"
    metadata = copy.deepcopy(metadata)
    metadata["compressed_size"] = len(altered)
    metadata["compressed_sha256"] = sha(altered)
    metadata["chunks"][0]["compressed_size"] = len(altered)
    metadata["chunks"][0]["compressed_sha256"] = sha(altered)
    with pytest.raises((BettongError, ValueError, OSError)):
        ChunkReader(
            io.BytesIO(altered), metadata, size=len(raw), sha256=sha(raw), deadline=time.monotonic() + 10
        ).verify()


@pytest.mark.parametrize("operation", ["negative_read", "too_large_read", "negative_seek", "past_end_seek"])
def test_invalid_cursor_operations_refused(operation):
    stream = reader(b"abc")
    with pytest.raises((BettongError, ValueError, OSError)):
        if operation == "negative_read":
            stream.read(-1)
        elif operation == "too_large_read":
            stream.read(8 * 1024 * 1024 + 1)
        elif operation == "negative_seek":
            stream.seek(-1)
        else:
            stream.seek(4)
