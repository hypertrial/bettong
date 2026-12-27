"""Project freshly replayed hourly contradictions into deterministic review inputs.

The caller owns the physical bindings and must consume the iterator to completion
before accepting any output. This projection does not authorize a review.
"""

from __future__ import annotations

import time
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from itertools import groupby, islice
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from bettong import review
from bettong.canonical import canonical_json_bytes
from bettong.stream import _CLAIMS, _hash, _require
from bettong.stream_pairs import Pairs
from bettong.stream_reference import reference
from bettong.stream_sample import _Hours


class HistoricalRows:
    """Capture current row hashes for all previously reviewed units, even after a verdict change."""

    def __init__(self, units: set[str]):
        # Two claims, each with at most two flag categories of 100 individual
        # rows and one 20-unit ordinary sample. Only one predecessor is admitted.
        _require(len(units) <= 440 and all(type(u) is str and u for u in units))
        self.units = sorted(units)
        self.found: dict[str, str] = {}

    def within(self, batch: pa.Array) -> pa.Array | None:
        start = bisect_left(self.units, batch[0].as_py())
        end = bisect_right(self.units, batch[-1].as_py())
        if start == end:
            return None
        return pc.is_in(batch, value_set=pa.array(self.units[start:end], type=pa.string()))

    def capture(self, unit: str, rows: dict[str, Any]) -> None:
        if unit in self.units:
            _require(unit not in self.found)
            self.found[unit] = review.row_hash({"rows": rows})

    def complete(self) -> dict[str, str]:
        _require(self.found.keys() == set(self.units))
        return self.found.copy()


def records(
    directory: Path,
    artifact: Path,
    result: dict[str, Any],
    deadline: float,
    *,
    history: HistoricalRows | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield the review-visible rows for UNSAT decisions in one replayed part.

    Only the values of row mappings are consumed by review selection; source
    identity and physical asset checks remain the caller's responsibility.
    The final digest, population and count checks run only on exhaustion.
    """
    units = result["units"]
    pairs = result["pairs"]
    counts = result["counts"]
    digest_expected = result["decision_sha256"]
    _require(type(units) is int and units >= 0 and type(pairs) is int and pairs == 2 * units)
    _require(isinstance(counts, dict) and _hash(digest_expected))
    expected_unsat = {}
    for claim in _CLAIMS:
        count = counts.get(f"{claim}/UNSAT/", 0)
        _require(type(count) is int and 0 <= count <= units)
        expected_unsat[claim] = count
    actual_unsat = dict.fromkeys(_CLAIMS, 0)
    seen = 0
    previous = ""
    with (
        pq.ParquetFile(directory / "daily.parquet") as daily,
        pq.ParquetFile(directory / "hourly.parquet") as hourly,
        pa.input_stream(str(artifact), compression="zstd") as source,
    ):
        _require(daily.schema_arrow.names == ["unit", "mean", "max"])
        _require(hourly.schema_arrow.names == ["unit", "hour", "value", "flag"])
        decisions = Pairs(source, units, digest_expected, deadline)
        cursor = _Hours(hourly, deadline)
        for batch in daily.iter_batches(batch_size=8192, use_threads=False):
            _require(time.monotonic() < deadline and seen + len(batch) <= units)
            daily_keys = batch.column(0)
            answers = decisions.take(daily_keys)
            previous = daily_keys[-1].as_py()
            wanted = pc.or_(pc.equal(answers.maximum, "UNSAT"), pc.equal(answers.mean, "UNSAT"))
            prior = history.within(daily_keys) if history is not None else None
            if prior is not None:
                wanted = pc.or_(wanted, prior)
            selected = pc.indices_nonzero(wanted).to_pylist()
            requests = [(i, daily_keys[i].as_py(), answers.raw(i)) for i in selected]
            keys = [unit for _, unit, _ in requests]
            groups = groupby(cursor.through(previous, keys, batch.column(0)), key=lambda row: row[0])
            current = next(groups, None)
            for index, unit, pair in requests:
                if current is None or current[0] != unit:
                    _require(False)
                    raise AssertionError
                hours = tuple(islice(current[1], 25))
                _require(len(hours) == 24 and all(row[0] == unit for row in hours))
                _require(all(row[1] == f"{i:02d}" for i, row in enumerate(hours)))
                mean = batch.column(1)[index].as_py()
                maximum = batch.column(2)[index].as_py()
                checked = reference(unit, mean, maximum, ((h, v, f) for _, h, v, f in hours))
                _require(tuple(line + b"\n" for line in pair) == checked)
                rows = {
                    "daily": [{"values": {"mean": mean, "max": maximum}}],
                    "hourly": [
                        {"values": {"hour": hour, "value": value, "flag": flag}}
                        for _, hour, value, flag in hours
                    ],
                }
                if history is not None and prior is not None and prior[index].as_py():
                    history.capture(unit, rows)
                for claim, line in zip(_CLAIMS, pair, strict=True):
                    fields = line.split(b"\t")
                    if fields[2] != b"UNSAT":
                        continue
                    actual_unsat[claim] += 1
                    flags = fields[8].decode("ascii").split(",") if fields[8] else []
                    payload = canonical_json_bytes({"review": flags}).decode("utf-8")
                    yield {
                        "verdict": "UNSAT",
                        "subject": {"grain": {"claim_id": claim}, "ref": unit},
                        "rows": rows,
                        "late": [],
                        "derivation": {"kind": "declared", "payload": payload},
                    }
                current = next(groups, None)
            _require(current is None)
            seen += len(batch)
        decisions.finish()
        _require(
            time.monotonic() < deadline
            and seen == units
            and cursor.block is None
            and actual_unsat == expected_unsat
        )
