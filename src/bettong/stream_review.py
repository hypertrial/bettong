"""Project freshly replayed hourly contradictions into deterministic review inputs.

The caller owns the physical bindings and must consume the iterator to completion
before accepting any output. This projection does not authorize a review.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from itertools import groupby, islice
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from bettong.canonical import canonical_json_bytes
from bettong.stream import _CLAIMS, _hash, _require
from bettong.stream_reference import reference
from bettong.stream_sample import _Hours, _lines


def records(
    directory: Path, artifact: Path, result: dict[str, Any], deadline: float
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
    digest = hashlib.sha256()
    seen = 0
    previous = ""
    with (
        pq.ParquetFile(directory / "daily.parquet") as daily,
        pq.ParquetFile(directory / "hourly.parquet") as hourly,
        pa.input_stream(str(artifact), compression="zstd") as source,
    ):
        _require(daily.schema_arrow.names == ["unit", "mean", "max"])
        _require(hourly.schema_arrow.names == ["unit", "hour", "value", "flag"])
        decisions = _lines(source, digest)
        cursor = _Hours(hourly, deadline)
        for batch in daily.iter_batches(batch_size=8192, use_threads=False):
            _require(time.monotonic() < deadline and seen + len(batch) <= units)
            requests = []
            for i, unit in enumerate(batch.column(0).to_pylist()):
                _require(isinstance(unit, str) and previous < unit)
                previous = unit
                first, second = next(decisions, None), next(decisions, None)
                if first is None or second is None:
                    _require(False)
                    raise AssertionError
                pair = (first, second)
                for claim, line in zip(_CLAIMS, pair, strict=True):
                    fields = line.split(b"\t")
                    _require(
                        len(fields) == 10
                        and fields[0] == unit.encode("utf-8")
                        and fields[1] == claim.encode("ascii")
                        and fields[2] in (b"SAT", b"UNSAT", b"UNKNOWN", b"UNAVAILABLE")
                    )
                if any(line.split(b"\t", 3)[2] == b"UNSAT" for line in pair):
                    requests.append((i, unit, pair))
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
        _require(
            time.monotonic() < deadline
            and seen == units
            and cursor.block is None
            and next(decisions, None) is None
            and digest.hexdigest() == digest_expected
            and actual_unsat == expected_unsat
        )
