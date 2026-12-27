"""Bounded decoder for the two hourly decision lines of each ordered daily row.

Use only after full native replay. The grammar check authenticates spelling and
alignment, not mathematical correctness. Exhaust finish() before using results.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from bettong.stream import _CLAIMS, _hash, _require


def _tails() -> tuple[pa.Array, pa.Array]:
    """The entire suffix after claim_id must be one of the closed engine forms."""
    values = [
        "SAT\t\tfits\t\t\t\t\t",
        "SAT\t\tfits\t\t\t\twith_gaps\t",
        "UNSAT\t\tfails\t\tfails\t\t\t",
        "UNSAT\t\tfails\t\tfails\t\twith_gaps\t",
        "UNSAT\t\tfails\t\tfits\t\tfits_wider\t",
        "UNSAT\t\tfails\t\tfits\t\tfits_wider,with_gaps\t",
    ]
    for reason in (
        "no_records",
        "unexpected_records",
        "missing_key",
        "repeated_key",
        "missing_value",
        "unlisted_code",
        "nothing_selected",
    ):
        for verdict in ("UNAVAILABLE", "UNKNOWN"):
            if reason == "no_records" and verdict == "UNKNOWN":
                continue
            values.append(f"{verdict}\t{reason}\tundecided\t{reason}\t\t\t\t")
    return pa.array(values, type=pa.binary()), pa.array([s.partition("\t")[0] for s in values])


_TAILS, _VERDICTS = _tails()


@dataclass(frozen=True)
class Batch:
    maximum: pa.Array
    mean: pa.Array
    _lines: list[bytes]

    def same_rows(self, other: Batch, start: int, stop: int) -> bool:
        """Compare both complete decision lines for the half-open span of units."""
        _require(0 <= start <= stop <= len(self.maximum) == len(other.maximum))
        return self._lines[2 * start : 2 * stop] == other._lines[2 * start : 2 * stop]

    def raw(self, index: int) -> tuple[bytes, bytes]:
        _require(type(index) is int and 0 <= index < len(self.maximum))
        return self._lines[2 * index], self._lines[2 * index + 1]


class Pairs:
    """Keep at most one daily batch and a short decompression block in flight."""

    def __init__(self, source: Any, units: int, expected: str, deadline: float):
        _require(type(units) is int and 0 <= units < 2**63 and _hash(expected))
        _require(time.monotonic() < deadline)
        self._deadline = deadline
        self._digest = hashlib.sha256()
        self._expected = expected
        self._remaining = units
        self._previous = ""
        self._lines = self._read(source, units * 2048)
        self._finished = False

    def _read(self, source: Any, remaining: int) -> Iterator[bytes]:
        tail = b""
        while True:
            _require(time.monotonic() < self._deadline)
            block = source.read(min(262144, remaining + 1))
            if not block:
                break
            remaining -= len(block)
            _require(remaining >= 0)
            self._digest.update(block)
            parts = (tail + block).split(b"\n")
            tail = parts.pop()
            _require(len(tail) < 2048 and max(map(len, parts), default=0) < 2048)
            yield from parts
        _require(not tail)

    def take(self, units: pa.Array) -> Batch:
        n = len(units)
        _require(
            not self._finished
            and time.monotonic() < self._deadline
            and isinstance(units, pa.Array)
            and units.type == pa.string()
            and not units.null_count
            and 0 < n <= min(8192, self._remaining)
        )
        _require(self._previous < units[0].as_py())
        if n > 1:
            _require(pc.all(pc.less(units[:-1], units[1:])).as_py() is True)
        lines = list(islice(self._lines, 2 * n))
        _require(len(lines) == 2 * n)
        # Split only the leading identifiers. Compare the remainder as raw
        # bytes, without CSV quoting, NA recognition or numeric conversion.
        split = pc.split_pattern(pa.array(lines, type=pa.binary()), pattern=b"\t", max_splits=2)
        fields = split.values
        _require(len(fields) == 6 * n)
        keys = units.view(pa.binary())
        for offset, claim in enumerate(_CLAIMS):
            _require(fields[3 * offset :: 6].equals(keys))
            _require(pc.all(pc.equal(fields[3 * offset + 1 :: 6], claim.encode("ascii"))).as_py() is True)
        indexes = pc.index_in(fields[2::3], value_set=_TAILS)
        _require(not indexes.null_count and time.monotonic() < self._deadline)
        self._remaining -= n
        self._previous = units[-1].as_py()
        return Batch(_VERDICTS.take(indexes[::2]), _VERDICTS.take(indexes[1::2]), lines)

    def finish(self) -> None:
        _require(
            not self._finished
            and not self._remaining
            and next(self._lines, None) is None
            and self._digest.hexdigest() == self._expected
            and time.monotonic() < self._deadline
        )
        self._finished = True
