"""Independent streaming reference sample for an already committed edition.

The investigation verifier must supply the authenticated candidate and ledger
head, generate fresh randomness after commitment and record the returned
receipt in its own session. Sampling never substitutes for complete replay.
"""

from __future__ import annotations

import hashlib
import struct
import time
from collections.abc import Callable, Iterable, Iterator
from functools import cache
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


_DAILY_BATCH = 8192


@cache
def _positions() -> tuple[pa.Array, pa.Array]:
    """Only the constant 24-hour layout is shared. No observation or decision is cached."""
    positions = pa.array(range(24 * _DAILY_BATCH), type=pa.int32())
    daily = pc.divide(positions, pa.scalar(24, type=pa.int32()))
    hours = pa.array([f"{h:02d}" for h in range(24)] * _DAILY_BATCH)
    return daily, hours


class _Hours:
    """Bounded merge cursor, filtering only the chosen units into Python."""

    def __init__(self, source: pq.ParquetFile, deadline: float):
        self.blocks = iter(source.iter_batches(batch_size=24 * _DAILY_BATCH, use_threads=False))
        self.pending = None
        self.block = next(self.blocks, None)
        self.deadline = deadline

    def through(
        self, last: str, selected: list[str], daily_keys: pa.Array | None = None
    ) -> Iterator[tuple[str, str, str, str]]:
        _require(time.monotonic() < self.deadline)
        keys = pa.array(selected, type=pa.string())
        if daily_keys is not None:
            _require(
                0 < len(daily_keys) <= _DAILY_BATCH
                and daily_keys.null_count == 0
                and daily_keys[-1].as_py() == last
                and (len(daily_keys) == 1 or pc.all(pc.less(daily_keys[:-1], daily_keys[1:])).as_py() is True)
            )
        # Verify every position, including unselected hours. Missing and repeated
        # records still require the general cursor and its original reason codes.
        if daily_keys is not None and self.block is not None and len(self.block) == 24 * len(daily_keys):
            batch = self.block
            daily_index, expected_hours = _positions()
            regular = batch.column(1).equals(expected_hours.slice(0, len(batch))) and batch.column(0).equals(
                pc.take(daily_keys, daily_index.slice(0, len(batch)))
            )
            if regular:
                following = self.pending if self.pending is not None else next(self.blocks, None)
                self.pending = following
                if following is None or following.column(0)[0].as_py() > last:
                    _require(time.monotonic() < self.deadline)
                    self.block = following
                    self.pending = None
                    if selected:
                        offsets = pc.indices_nonzero(pc.is_in(daily_keys, value_set=keys)).to_pylist()
                        chosen = pa.array(
                            [24 * offset + h for offset in offsets for h in range(24)], type=pa.int32()
                        )
                        kept = batch.take(chosen)
                        yield from zip(*(c.to_pylist() for c in kept.columns), strict=True)
                    return
        while self.block is not None:
            _require(time.monotonic() < self.deadline)
            batch = self.block
            ids = batch.column(0)
            n = len(ids)
            if ids[n - 1].as_py() > last:
                n = pc.sum(pc.less_equal(ids, last)).as_py()
            if not n:
                break
            if daily_keys is not None:
                _require(pc.all(pc.is_in(ids.slice(0, n), value_set=daily_keys)).as_py() is True)
            if selected:
                kept = batch.slice(0, n).filter(pc.is_in(ids.slice(0, n), value_set=keys))
                yield from zip(*(c.to_pylist() for c in kept.columns), strict=True)
            if n == len(ids):
                self.block = self.pending if self.pending is not None else next(self.blocks, None)
                self.pending = None
            else:
                self.block = batch.slice(n)


def _lines(source: Any, digest: Any = None) -> Iterator[bytes]:
    """Split bounded decompression blocks on LF only and reject a partial tail."""
    tail = b""
    while chunk := source.read(262144):
        if digest is not None:
            digest.update(chunk)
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
    decision_sha256: str | None = None,
) -> int:
    _require(decision_sha256 is None or _hash(decision_sha256))
    digest = hashlib.sha256() if decision_sha256 is not None else None
    chosen = next(selected, None)
    matched = rows = 0
    previous = ""
    with (
        pq.ParquetFile(directory / "daily.parquet") as daily,
        pq.ParquetFile(directory / "hourly.parquet") as hourly,
        pa.input_stream(str(artifact), compression="zstd") as source,
    ):
        decisions = _lines(source, digest)
        cursor = _Hours(hourly, deadline)
        for batch in daily.iter_batches(batch_size=_DAILY_BATCH, use_threads=False):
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
            groups = groupby(cursor.through(last, keys, batch.column(0)), key=lambda row: row[0])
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
    _require(digest is None or digest.hexdigest() == decision_sha256)
    return matched


class Sample:
    """Coordinate an ordered sample over already authenticated part assets.

    The caller must authenticate each reader and replayed artifact against the
    committed evidence, and reconcile those bindings before accepting a receipt.
    """

    def __init__(
        self,
        edition: Edition,
        trusted: str,
        evidence: Evidence,
        candidate: str,
        head: str,
        salt: str,
        deadline: float,
        checker_engine: Engine | None,
        *,
        charge: Callable[[int], None] | None = None,
    ) -> None:
        _require(0 < deadline - time.monotonic() <= 3600 and edition.digest() == trusted)
        _require(
            all(
                _hash(x)
                for x in (candidate, head, salt, evidence.agreements, evidence.marker, evidence.results)
            )
        )
        if checker_engine is not None:
            _require(
                checker_engine.sha256 == edition.engine
                and all(f.part.profile == "hourly" for f in edition.parts)
            )
        self.edition, self.trusted, self.candidate, self.head = edition, trusted, candidate, head
        self.salt, self.deadline = salt, deadline
        self.bound = digest_of(
            [trusted, candidate, head, evidence.agreements, evidence.marker, evidence.results]
        )
        self.draw = ordinals(edition.units, self.bound, salt)
        self.next_index = next(self.draw, None)
        self.offset = self.completed = self.index = 0
        self.selected, self.answers = hashlib.sha256(), hashlib.sha256()
        self.checks = CertificateChecks(checker_engine, deadline, charge=charge) if checker_engine else None
        self.closed = False

    def part(self, index: int, primary: ReaderOutput, path: Path, decision_sha256: str) -> None:
        try:
            _require(
                not self.closed and type(index) is int and index == self.index and _hash(decision_sha256)
            )
            _require(index < len(self.edition.parts) and time.monotonic() < self.deadline)
            part = self.edition.parts[index].part
            _require(primary.sources == part.fields()["sources"])
            start, stop = self.offset, self.offset + part.units

            def in_part() -> Iterator[int]:
                while self.next_index is not None and self.next_index < stop:
                    _require(self.next_index >= start)
                    yield self.next_index - start
                    self.next_index = next(self.draw, None)

            self.completed += _check_part(
                primary.directory,
                path,
                part.units,
                part.profile,
                in_part(),
                start,
                self.deadline,
                self.selected,
                self.answers,
                self.checks,
                decision_sha256,
            )
            self.offset = stop
            self.index += 1
        except BaseException:
            self.closed = True
            raise

    def receipt(self) -> dict[str, Any]:
        try:
            _require(not self.closed and time.monotonic() < self.deadline)
            _require(self.index == len(self.edition.parts) and self.offset == self.edition.units)
            _require(self.next_index is None and self.completed == target(self.edition.units))
            lean_receipt = self.checks.receipt() if self.checks else None
            completed = self.completed
            result: dict[str, Any] = {
                "algorithm": _ALGORITHM,
                "lean": lean_receipt,
                "candidate": self.candidate,
                "head": self.head,
                "population": self.trusted,
                "binding": self.bound,
                "salt": self.salt,
                "selected": self.selected.hexdigest(),
                "reference": self.answers.hexdigest(),
                "units": completed,
                "pairs": 2 * completed,
                "by_claim": {
                    name: {"attempted": completed, "completed": completed, "excluded": 0}
                    for name in ("daily-max", "daily-mean")
                },
                "exclusions": [],
            }
            self.closed = True
            return result
        except BaseException:
            self.closed = True
            raise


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
    sample = Sample(edition, trusted, evidence, candidate, head, salt, deadline, checker_engine)
    _private(results.parent)
    _require(_complete(results, edition, deadline) == evidence.results)
    entries = _validated(edition, trusted, readers, agreements, evidence.agreements, deadline)
    manifest = hashlib.sha256()
    files = []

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
            sample.part(i, primary, path, result.get("decision_sha256"))
        _require(not stream.read(1) and manifest.hexdigest() == evidence.results)
    receipt = sample.receipt()
    _reconcile(edition, entries, files, deadline)
    _require(
        _complete(results, edition, deadline) == evidence.results
        and _complete(agreements, edition, deadline) == evidence.agreements
    )
    return receipt
