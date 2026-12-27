"""Decision stream parser rejects incomplete, reordered and malformed pairs."""

import hashlib
import io
import time

import pyarrow as pa
import pytest

from bettong.errors import BettongError
from bettong.stream_pairs import Pairs
from bettong.stream_reference import reference


def records(unit, mean="1.0", maximum="1.0", hours=None):
    if hours is None:
        hours = [(f"{i:02d}", "1.0", "V") for i in range(24)]
    return reference(unit, mean, maximum, hours)


def make(data, units, *, source=None, digest=None, deadline=None):
    return Pairs(
        source if source is not None else io.BytesIO(data),
        units,
        digest if digest is not None else hashlib.sha256(data).hexdigest(),
        deadline if deadline is not None else time.monotonic() + 30,
    )


def test_ordered_batches_and_exact_raw_bytes():
    keys = ["-site/day", "a/day", "z/day"]
    pairs = [records(keys[0]), records(keys[1], maximum="1.2"), records(keys[2], mean="-999")]
    data = b"".join(line for pair in pairs for line in pair)
    reader = make(data, len(keys))
    first = reader.take(pa.array(keys[:1], type=pa.string()))
    rest = reader.take(pa.array(keys[1:], type=pa.string()))
    assert first.maximum.to_pylist() == ["SAT"]
    assert rest.maximum.to_pylist() == ["UNSAT", "SAT"]
    assert rest.mean.to_pylist() == ["SAT", "UNAVAILABLE"]
    assert first.raw(0) == tuple(line[:-1] for line in pairs[0])
    assert rest.raw(0) == tuple(line[:-1] for line in pairs[1])
    assert rest.raw(1) == tuple(line[:-1] for line in pairs[2])
    reader.finish()


class ShortReads(io.BytesIO):
    def read(self, n=-1):
        return super().read(min(n, 7) if n >= 0 else 7)


def test_decisions_split_at_arbitrary_read_boundaries():
    pair = records("a/day")
    data = b"".join(pair)
    reader = make(data, 1, source=ShortReads(data))
    result = reader.take(pa.array(["a/day"]))
    assert result.raw(0) == tuple(line[:-1] for line in pair)
    reader.finish()


@pytest.mark.parametrize(
    "fault",
    [
        "key",
        "claim",
        "claim_order",
        "duplicate",
        "truncated",
        "no_newline",
        "trailing",
        "hash",
        "reason",
        "flags",
        "wider",
        "oversized",
    ],
)
def test_malformed_or_unbound_stream_refused(fault):
    first = records("a/day")
    second = records("b/day")
    data = b"".join((*first, *second))
    if fault == "key":
        data = data.replace(b"a/day", b"x/day", 1)
    elif fault == "claim":
        data = data.replace(b"daily-max", b"daily-nope", 1)
    elif fault == "claim_order":
        data = first[1] + first[0] + b"".join(second)
    elif fault == "duplicate":
        data = b"".join((*first, *first))
    elif fault == "truncated":
        data = data[:-20]
    elif fault == "no_newline":
        data = data[:-1]
    elif fault == "trailing":
        data += b"extra"
    elif fault == "reason":
        data = data.replace(b"\tSAT\t\tfits", b"\tSAT\tbad\tfits", 1)
    elif fault == "flags":
        data = data.replace(b"\tSAT\t\tfits\t\t\t\t\t", b"\tSAT\t\tfits\t\t\t\tbogus\t", 1)
    elif fault == "wider":
        data = data.replace(b"\tSAT\t\tfits\t\t\t", b"\tSAT\t\tfits\t\tfits\t", 1)
    elif fault == "oversized":
        data = b"x" * 4096 + b"\n" + data
    digest = "0" * 64 if fault == "hash" else None
    reader = make(data, 2, digest=digest)
    with pytest.raises(BettongError):
        reader.take(pa.array(["a/day", "b/day"]))
        reader.finish()


@pytest.mark.parametrize("keys", [[None], ["a/day", "a/day"], ["b/day", "a/day"]])
def test_null_duplicate_or_unordered_requested_units_refused(keys):
    data = b"".join((*records("a/day"), *records("b/day")))
    reader = make(data, 2)
    with pytest.raises(BettongError):
        reader.take(pa.array(keys, type=pa.string()))
        reader.finish()


def test_expired_and_incomplete_reader_refused():
    data = b"".join(records("a/day"))
    with pytest.raises(BettongError):
        reader = make(data, 1, deadline=time.monotonic() - 1)
        reader.take(pa.array(["a/day"]))
        reader.finish()
    reader = make(data, 1)
    with pytest.raises(BettongError):
        reader.finish()


def test_valid_wider_and_gap_decisions_preserve_exact_lines():
    hours = [(f"{i:02d}", "1.0", "V") for i in range(24)]
    hours[0] = ("00", "", "M")
    pair = records("a/day", maximum="1.2", hours=hours)
    assert b"fits_wider,with_gaps" in pair[0]
    data = b"".join(pair)
    reader = make(data, 1)
    batch = reader.take(pa.array(["a/day"]))
    assert batch.raw(0) == tuple(line[:-1] for line in pair)
    reader.finish()


def test_finish_refuses_extra_pair_even_with_correct_logical_digest():
    data = b"".join((*records("a/day"), *records("b/day")))
    reader = make(data, 1)
    with pytest.raises(BettongError):
        reader.take(pa.array(["a/day"]))
        reader.finish()
