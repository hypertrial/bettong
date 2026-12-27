"""Independent streaming reference sample for an already committed edition.

The investigation verifier must supply the authenticated candidate and ledger
head, generate fresh randomness after commitment and record the returned
receipt in its own session. Sampling never substitutes for complete replay.
"""

from __future__ import annotations

import hashlib
import struct
import time
from collections.abc import Iterable, Iterator
from itertools import groupby, islice
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.engine import Engine
from bettong.stream import ReaderOutput, _digest, _hash, _private, _require
from bettong.stream_lean import CertificateChecks
from bettong.stream_phase import _LINE, Edition, Evidence, _complete, _reconcile, _validated
from bettong.stream_reference import reference

_ALGORITHM = "bettong.uniform-ordinal-shake256/1"
_WORDS = 1 << 64


def target(population: int) -> int:
    _require(type(population) is int and 0 <= population < 2**63)
    return min(population, max(10_000, (population + 99) // 100))


def _words(seed: bytes) -> Iterator[int]:
    block = 0
    while True:
        raw = hashlib.shake_256(seed + block.to_bytes(8, "big")).digest(65536)
        for (value,) in struct.iter_unpack(">Q", raw):
            yield value
        block += 1


def ordinals(population: int, candidate: str, salt: str) -> Iterator[int]:
    """Draw k distinct ordinals in source order in fixed space.

    With r items outstanding and k choices left, accept the next item with
    probability k/r. Rejection of the low tail removes modulo bias.
    """
    remaining = target(population)
    _require(_hash(candidate) and _hash(salt))
    words = _words(canonical_json_bytes([_ALGORITHM, population, candidate, salt]))
    for index in range(population):
        available = population - index
        if remaining == available:
            yield from range(index, population)
            return
        if remaining == 0:
            return
        word = next(words)
        if word < available:
            threshold = _WORDS % available
            while word < threshold:
                word = next(words)
        if word % available < remaining:
            remaining -= 1
            yield index


class _Hours:
    """Bounded merge cursor, filtering only the chosen units into Python."""

    def __init__(self, source: pq.ParquetFile, deadline: float):
        self.blocks = iter(source.iter_batches(batch_size=65536, use_threads=False))
        self.block = next(self.blocks, None)
        self.deadline = deadline

    def through(self, last: str, selected: list[str]) -> Iterator[tuple[str, str, str, str]]:
        keys = pa.array(selected, type=pa.string())
        while self.block is not None:
            _require(time.monotonic() < self.deadline)
            batch = self.block
            ids = batch.column(0)
            n = len(ids)
            if ids[n - 1].as_py() > last:
                n = pc.sum(pc.less_equal(ids, last)).as_py()
            if not n:
                break
            if selected:
                kept = batch.slice(0, n).filter(pc.is_in(ids.slice(0, n), value_set=keys))
                yield from zip(*(c.to_pylist() for c in kept.columns), strict=True)
            self.block = next(self.blocks, None) if n == len(ids) else batch.slice(n)


def _lines(source: Any) -> Iterator[bytes]:
    """Split bounded decompression blocks on LF only and reject a partial tail."""
    tail = b""
    while chunk := source.read(262144):
        lines = (tail + chunk).split(b"\n")
        tail = lines.pop()
        _require(len(tail) < 2048 and max(map(len, lines), default=0) < 2048)
        yield from lines
    _require(not tail)


def _check_part(
    directory: Path,
    artifact: Path,
    expected: int,
    profile: str,
    selected: Iterator[int],
    start: int,
    deadline: float,
    selection: Any,
    answers: Any,
    checks: CertificateChecks | None = None,
) -> int:
    chosen = next(selected, None)
    matched = rows = 0
    previous = ""
    with (
        pq.ParquetFile(directory / "daily.parquet") as daily,
        pq.ParquetFile(directory / "hourly.parquet") as hourly,
        pa.input_stream(str(artifact), compression="zstd") as source,
    ):
        decisions = _lines(source)
        cursor = _Hours(hourly, deadline)
        for batch in daily.iter_batches(batch_size=8192, use_threads=False):
            _require(time.monotonic() < deadline and rows + len(batch) <= expected)
            last = batch.column(0)[len(batch) - 1].as_py()
            offsets = []
            while chosen is not None and chosen < rows + len(batch):
                _require(chosen >= rows)
                offsets.append(chosen - rows)
                chosen = next(selected, None)
            positions = set(offsets)
            requests = []
            for i in range(len(batch)):
                first, second = next(decisions, None), next(decisions, None)
                if not first or not second:
                    _require(False)
                    raise AssertionError
                lean = checks.allocate(first, second) if checks else ()
                if i in positions or lean:
                    requests.append((i, first, second, lean))
            daily_rows = batch.take(pa.array([r[0] for r in requests], type=pa.int64()))
            keys = daily_rows.column(0).to_pylist()
            groups = groupby(cursor.through(last, keys), key=lambda row: row[0])
            current = next(groups, None)
            for offset, (i, first, second, lean) in enumerate(requests):
                unit = keys[offset]
                _require(previous < unit and (current is None or current[0] >= unit))
                present = current is not None and current[0] == unit
                values = () if current is None or current[0] != unit else current[1]
                mean = daily_rows.column(1)[offset].as_py()
                maximum = daily_rows.column(2)[offset].as_py()
                hours = ((hour, value, flag) for _, hour, value, flag in values)
                if checks and lean:
                    bounded = tuple(islice(hours, 25))
                    _require(len(bounded) == 24)
                    result = reference(unit, mean, maximum, bounded, profile=profile)
                    checks.submit(unit, mean, maximum, bounded, result, lean)
                else:
                    result = reference(unit, mean, maximum, hours, profile=profile)
                _require((first + b"\n", second + b"\n") == result)
                if i in positions:
                    selection.update(canonical_json_bytes([start + rows + i, unit]) + b"\n")
                    for line in result:
                        answers.update(line)
                    matched += 1
                previous = unit
                if present:
                    current = next(groups, None)
            _require(current is None)
            rows += len(batch)
        _require(
            rows == expected and chosen is None and cursor.block is None and next(decisions, None) is None
        )
    return matched


def check_sample(
    edition: Edition,
    trusted: str,
    readers: Iterable[ReaderOutput],
    *,
    agreements: Path,
    results: Path,
    evidence: Evidence,
    candidate: str,
    head: str,
    salt: str,
    deadline: float,
    checker_engine: Engine | None = None,
) -> dict[str, Any]:
    """Check both claims for every selected ordinal after full replay of these assets."""
    _require(0 < deadline - time.monotonic() <= 3600 and edition.digest() == trusted)
    _require(
        all(_hash(x) for x in (candidate, head, salt, evidence.agreements, evidence.marker, evidence.results))
    )
    if checker_engine is not None:
        _require(
            checker_engine.sha256 == edition.engine and all(f.part.profile == "hourly" for f in edition.parts)
        )
    checks = CertificateChecks(checker_engine, deadline) if checker_engine else None
    _private(results.parent)
    _require(_complete(results, edition, deadline) == evidence.results)
    entries = _validated(edition, trusted, readers, agreements, evidence.agreements, deadline)
    bound = digest_of([trusted, candidate, head, evidence.agreements, evidence.marker, evidence.results])
    draw = ordinals(edition.units, bound, salt)
    next_index = next(draw, None)
    offset = completed = 0
    selected = hashlib.sha256()
    answers = hashlib.sha256()
    manifest = hashlib.sha256()
    files = []

    def in_part(start: int, stop: int) -> Iterator[int]:
        nonlocal next_index
        while next_index is not None and next_index < stop:
            _require(next_index >= start)
            yield next_index - start
            next_index = next(draw, None)

    with results.open("rb") as stream:
        for i, (primary, row) in enumerate(entries):
            part = edition.parts[i].part
            line = stream.readline(_LINE + 1)
            _require(0 < len(line) <= _LINE)
            manifest.update(line)
            record = loads_strict(line)
            _require(
                record["marker"] == evidence.marker
                and record["edition"] == trusted
                and record["agreements"] == evidence.agreements
            )
            result = record["result"]
            _require(result["roots"] == row["agreement"]["roots"] and result["part"] == part.part)
            path = results.parent / f"part-{i:06d}" / "decisions.tsv.zst"
            _private(path.parent)
            sha = _digest(path, part.units * 2048)
            _require(sha == result["artifact"]["sha256"])
            files.append((path, sha))
            completed += _check_part(
                primary.directory,
                path,
                part.units,
                part.profile,
                in_part(offset, offset + part.units),
                offset,
                deadline,
                selected,
                answers,
                checks,
            )
            offset += part.units
        _require(not stream.read(1) and manifest.hexdigest() == evidence.results)
    _require(next_index is None and completed == target(edition.units) and offset == edition.units)
    lean_receipt = checks.receipt() if checks else None
    _reconcile(edition, entries, files, deadline)
    _require(
        _complete(results, edition, deadline) == evidence.results
        and _complete(agreements, edition, deadline) == evidence.agreements
    )
    return {
        "algorithm": _ALGORITHM,
        "lean": lean_receipt,
        "candidate": candidate,
        "head": head,
        "population": trusted,
        "binding": bound,
        "salt": salt,
        "selected": selected.hexdigest(),
        "reference": answers.hexdigest(),
        "units": completed,
        "pairs": 2 * completed,
        "by_claim": {
            name: {"attempted": completed, "completed": completed, "excluded": 0}
            for name in ("daily-max", "daily-mean")
        },
        "exclusions": [],
    }
