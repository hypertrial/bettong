"""Ordered part manifests for the Python investigation owner.

The caller supplies the independently frozen edition digest and frame roots,
the trusted reader outputs, and the ledger transaction which starts exposure.
No verdict-bearing operation runs during agreement. An interrupted output
directory is never a resumable or committed phase.
"""

import hashlib
import os
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, loads_strict, sync_directory
from bettong.engine import Engine
from bettong.stream import (
    Job,
    Parallelism,
    Part,
    ReaderOutput,
    _bound_agreement,
    _digest,
    _hash,
    _hashes,
    _private,
    _require,
    execute_batch,
    execute_part,
)

_MAX_PARTS = 100_000
_LINE = 16384
_TABLES = {"daily", "hourly", "frame"}


@dataclass(frozen=True)
class FrozenPart:
    part: Part
    frame: str


@dataclass(frozen=True)
class Edition:
    plan: str
    engine: str
    parts: tuple[FrozenPart, ...]
    units: int
    rows: int

    def digest(self) -> str:
        _require(_hash(self.plan) and _hash(self.engine))
        _require(type(self.parts) is tuple and 0 < len(self.parts) <= _MAX_PARTS)
        _require(type(self.units) is int and 0 < self.units < 2**63)
        _require(type(self.rows) is int and 0 <= self.rows < 2**64)
        header = ["bettong.stream-edition/1", self.plan, self.engine, len(self.parts), self.units, self.rows]
        digest = hashlib.sha256(canonical_json_bytes(header) + b"\n")
        units = rows = 0
        previous = last = ""
        for frozen in self.parts:
            part = frozen.part
            fields = part.fields()
            _require(_hash(frozen.frame) and part.plan == self.plan)
            _require(
                part.profile == self.parts[0].part.profile and part.part > previous and part.first > last
            )
            previous, last = part.part, part.last
            units += part.units
            rows += part.rows
            digest.update(canonical_json_bytes([fields, frozen.frame]) + b"\n")
        _require(units == self.units and rows == self.rows)
        return digest.hexdigest()


def _start(engine: Engine, edition: Edition, trusted: str, work: Path, deadline: float) -> None:
    _require(0 < deadline - time.monotonic() <= 3600)
    _require(edition.digest() == trusted and engine.sha256 == edition.engine)
    _private(work)
    _require(not any(work.iterdir()))


def _stage(work: Path, index: int) -> Path:
    path = work / f"part-{index:06d}"
    path.mkdir(mode=0o700)
    return path


_END = object()


def _take[T](items: Iterator[T]) -> T:
    try:
        return next(items)
    except StopIteration:
        _require(False)
        raise AssertionError from None


@contextmanager
def _manifest(
    path: Path, deadline: float
) -> Iterator[tuple[Callable[[dict[str, Any]], None], Callable[[], str]]]:
    stage = path.with_suffix(".pending")
    digest = hashlib.sha256()
    with stage.open("xb", buffering=0) as output:

        def emit(record: dict[str, Any]) -> None:
            line = canonical_json_bytes(record) + b"\n"
            _require(len(line) <= _LINE and output.write(line) == len(line))
            digest.update(line)

        yield emit, digest.hexdigest
        os.fchmod(output.fileno(), 0o400)
        os.fsync(output.fileno())
    _require(_digest(stage, _MAX_PARTS * _LINE) == digest.hexdigest())
    _require(time.monotonic() < deadline)
    os.link(stage, path)
    stage.unlink()
    sync_directory(path.parent)
    _require(_digest(path, _MAX_PARTS * _LINE) == digest.hexdigest())


def _complete(path: Path, edition: Edition, deadline: float) -> str:
    digest = _digest(path, len(edition.parts) * _LINE)
    _require(time.monotonic() < deadline)
    return digest


def _groups(edition: Edition, size: int) -> Iterator[range]:
    for start in range(0, len(edition.parts), size):
        yield range(start, min(start + size, len(edition.parts)))


def _dispatch(
    engine: Engine,
    jobs: tuple[Job, ...],
    work: Path,
    start: int,
    deadline: float,
    parallel: Parallelism | None,
) -> list[dict[str, Any]]:
    if len(jobs) == 1 and parallel is None:
        job = jobs[0]
        return [
            execute_part(
                engine,
                job.part,
                job.primary,
                _stage(work, start),
                deadline=deadline,
                second=job.second,
                agreement=job.agreement,
                replay=job.replay,
                compression=job.compression,
                trusted_artifact=job.trusted_artifact,
            )
        ]
    batch = work / f"batch-{start:06d}"
    batch.mkdir(mode=0o700)
    replies = execute_batch(engine, jobs, batch, deadline=deadline, parallel=parallel)
    _require(len(replies) == len(jobs))
    if jobs[0].operation == "decide":
        for index in range(len(jobs)):
            source = batch / f"part-{index:06d}"
            _private(source)
            destination = work / f"part-{start + index:06d}"
            _require(not destination.exists())
            source.rename(destination)
        sync_directory(batch)
        sync_directory(work)
    batch.rmdir()
    return replies


def compare(
    engine: Engine,
    edition: Edition,
    trusted: str,
    readers: Iterable[tuple[ReaderOutput, ReaderOutput]],
    work: Path,
    *,
    deadline: float,
    batch_size: int = 1,
    parallel: Parallelism | None = None,
) -> str:
    """Compare complete independent readers against a previously frozen inventory."""
    _require(type(batch_size) is int and 1 <= batch_size <= 100)
    _require(parallel is None or type(parallel) is Parallelism)
    _start(engine, edition, trusted, work, deadline)
    path = work / "agreement.jsonl"
    pairs = iter(readers)
    checked = []
    with _manifest(path, deadline) as (output, expected):
        for group in _groups(edition, batch_size):
            group_pairs = [_take(pairs) for _ in group]
            _require(
                all(
                    type(pair) is tuple
                    and len(pair) == 2
                    and all(isinstance(reader, ReaderOutput) for reader in pair)
                    for pair in group_pairs
                )
            )
            jobs = tuple(
                Job(edition.parts[i].part, primary, second=second)
                for i, (primary, second) in zip(group, group_pairs, strict=True)
            )
            snapshots = [job.inventory() for job in jobs]
            replies = _dispatch(engine, jobs, work, group.start, deadline, parallel)
            for i, pair, inventories, result in zip(group, group_pairs, snapshots, replies, strict=True):
                frozen = edition.parts[i]
                part = frozen.part
                _bound_agreement(part, result)
                _require(result["roots"]["frame"] == frozen.frame)
                _require(inventories == [reader.inventory(part) for reader in pair])
                checked.append((part, pair, inventories))
                output({"edition": trusted, "agreement": result, "readers": inventories})
        _require(next(pairs, _END) is _END and edition.digest() == trusted)
        for part, pair, inventories in checked:
            _require(
                time.monotonic() < deadline and inventories == [reader.inventory(part) for reader in pair]
            )
    _require(_complete(path, edition, deadline) == expected())
    return expected()


def _validated(
    edition: Edition,
    trusted: str,
    readers: Iterable[ReaderOutput],
    path: Path,
    sha: str,
    deadline: float,
) -> list[tuple[ReaderOutput, dict[str, Any]]]:
    _private(path.parent)
    _require(_hash(sha) and _complete(path, edition, deadline) == sha)
    entries = []
    source = iter(readers)
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        for frozen in edition.parts:
            line = handle.readline(_LINE + 1)
            _require(0 < len(line) <= _LINE and time.monotonic() < deadline)
            digest.update(line)
            row = loads_strict(line)
            _require(type(row) is dict and row.keys() == {"edition", "agreement", "readers"})
            _require(row["edition"] == trusted and line == canonical_json_bytes(row) + b"\n")
            agreement = row["agreement"]
            _require(type(agreement) is dict)
            _bound_agreement(frozen.part, agreement)
            _require(agreement["roots"]["frame"] == frozen.frame)
            inventories = row["readers"]
            _require(
                type(inventories) is list
                and len(inventories) == 2
                and all(_hashes(d, _TABLES) for d in inventories)
            )
            primary = _take(source)
            _require(primary.inventory(frozen.part) == inventories[0])
            entries.append((primary, row))
        _require(not handle.read(1) and digest.hexdigest() == sha and next(source, _END) is _END)
    _require(_complete(path, edition, deadline) == sha and edition.digest() == trusted)
    return entries


def _reconcile(
    edition: Edition,
    entries: list[tuple[ReaderOutput, dict[str, Any]]],
    files: list[tuple[Path, str]],
    deadline: float,
) -> None:
    for frozen, (reader, row), (file, sha) in zip(edition.parts, entries, files, strict=True):
        _private(file.parent)
        _require(time.monotonic() < deadline and _digest(file, frozen.part.units * 2048) == sha)
        _require(reader.inventory(frozen.part) == row["readers"][0])


def decide(
    engine: Engine,
    edition: Edition,
    trusted: str,
    readers: Iterable[ReaderOutput],
    work: Path,
    *,
    deadline: float,
    agreements: Path,
    agreement_sha: str,
    begin: Callable[[], str],
    batch_size: int = 1,
    parallel: Parallelism | None = None,
) -> str:
    """Begin exactly once after checking the whole committed agreement inventory.

    The callback must sync the investigation marker under the expected head.
    The owner retains that marker on *any* subsequent failure.
    """
    _require(type(batch_size) is int and 1 <= batch_size <= 100)
    _require(parallel is None or type(parallel) is Parallelism)
    _start(engine, edition, trusted, work, deadline)
    entries = _validated(edition, trusted, readers, agreements, agreement_sha, deadline)
    path = work / "results.jsonl"
    _require(time.monotonic() < deadline)
    files: list[tuple[Path, str]] = []
    marker = begin()
    _require(_hash(marker) and time.monotonic() < deadline)
    with _manifest(path, deadline) as (output, expected):
        for group in _groups(edition, batch_size):
            jobs = []
            for i in group:
                primary, row = entries[i]
                part = edition.parts[i].part
                _require(primary.inventory(part) == row["readers"][0])
                jobs.append(Job(part, primary, agreement=row["agreement"], compression=3))
            replies = _dispatch(engine, tuple(jobs), work, group.start, deadline, parallel)
            for i, result in zip(group, replies, strict=True):
                files.append((work / f"part-{i:06d}" / "decisions.tsv.zst", result["artifact"]["sha256"]))
                output({"edition": trusted, "marker": marker, "agreements": agreement_sha, "result": result})
        _reconcile(edition, entries, files, deadline)
        _require(_complete(agreements, edition, deadline) == agreement_sha and edition.digest() == trusted)
    _require(_complete(path, edition, deadline) == expected())
    return expected()


@dataclass(frozen=True)
class Evidence:
    """All three hashes must come from the independently authenticated ledger prefix."""

    agreements: str
    marker: str
    results: str


def replay(
    engine: Engine,
    edition: Edition,
    trusted: str,
    readers: Iterable[ReaderOutput],
    work: Path,
    *,
    deadline: float,
    agreements: Path,
    results: Path,
    evidence: Evidence,
    batch_size: int = 1,
    parallel: Parallelism | None = None,
    reread: tuple[Path, str] | None = None,
) -> int:
    """Recompute and compare every result, requiring exact EOF across all streams.

    During attestation, supply a fresh complete agreement from another invocation
    of compare and its fresh primary outputs. Their physical layouts can differ.
    During offline replay, supply the original authenticated primary files.
    This returns the number of recomputed pairs, including inconclusive results.
    """
    _require(type(batch_size) is int and 1 <= batch_size <= 100)
    _require(parallel is None or type(parallel) is Parallelism)
    _start(engine, edition, trusted, work, deadline)
    _require(all(_hash(h) for h in (evidence.agreements, evidence.marker, evidence.results)))
    _private(agreements.parent)
    _private(results.parent)
    _require(_complete(results, edition, deadline) == evidence.results)
    _require(_complete(agreements, edition, deadline) == evidence.agreements)
    active, active_sha = reread if reread is not None else (agreements, evidence.agreements)
    entries = _validated(edition, trusted, readers, active, active_sha, deadline)
    files = []
    verified = 0
    result_hash = hashlib.sha256()
    agreement_hash = hashlib.sha256()
    with (
        os.fdopen(os.open(results, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as records,
        os.fdopen(os.open(agreements, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as original,
    ):
        for group in _groups(edition, batch_size):
            jobs = []
            records_in_group = []
            for index in group:
                primary, row = entries[index]
                part = edition.parts[index].part
                old = original.readline(_LINE + 1)
                _require(0 < len(old) <= _LINE)
                agreement_hash.update(old)
                saved = loads_strict(old)
                _require(type(saved) is dict and saved.get("edition") == trusted)
                _require(
                    canonical_json_bytes(saved.get("agreement")) == canonical_json_bytes(row["agreement"])
                )
                line = records.readline(_LINE + 1)
                _require(0 < len(line) <= _LINE)
                result_hash.update(line)
                record = loads_strict(line)
                _require(type(record) is dict and type(record.get("result")) is dict)
                expected = record["result"]
                _require(_hash(expected.get("digest")) and type(expected.get("artifact")) is dict)
                _require(primary.inventory(part) == row["readers"][0])
                file = results.parent / f"part-{index:06d}" / "decisions.tsv.zst"
                jobs.append(
                    Job(
                        part,
                        primary,
                        agreement=row["agreement"],
                        replay=(file, expected["digest"]),
                        compression=3,
                        trusted_artifact=expected["artifact"],
                    )
                )
                records_in_group.append((file, line))
            replies = _dispatch(engine, tuple(jobs), work, group.start, deadline, parallel)
            for (file, line), recomputed in zip(records_in_group, replies, strict=True):
                body = {
                    "edition": trusted,
                    "marker": evidence.marker,
                    "agreements": evidence.agreements,
                    "result": recomputed,
                }
                _require(canonical_json_bytes(body) + b"\n" == line)
                files.append((file, recomputed["artifact"]["sha256"]))
                verified += recomputed["pairs"]
        _require(not records.read(1) and not original.read(1))
    _reconcile(edition, entries, files, deadline)
    _require(verified == 2 * edition.units and edition.digest() == trusted)
    _require(_complete(results, edition, deadline) == result_hash.hexdigest() == evidence.results)
    _require(_complete(agreements, edition, deadline) == agreement_hash.hexdigest() == evidence.agreements)
    _require(_complete(active, edition, deadline) == active_sha)
    return verified
