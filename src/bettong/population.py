"""Search ordered, independently projected integer reports within a frozen population.

The caller owns raw extraction, independent reader execution, source provenance,
eligibility rules and durable publication. No partial result is evidence.
"""

import hashlib
import heapq
import io
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from itertools import groupby
from operator import itemgetter
from typing import BinaryIO

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import ValidationError


@dataclass(frozen=True)
class Projection:
    """Authenticated projection of ordered occurrences, including incomplete ones."""

    sha256: str
    size: int
    rows: int


@dataclass(frozen=True)
class Search:
    """Frozen input pins, field count, signed minute shifts and output allocation."""

    provenance: str
    targets: Projection
    candidates: Projection
    fields: int
    shifts: tuple[int, ...]
    output_bytes: int


_Row = tuple[int, bytes, bytes, tuple[int, ...]]
_NUMBER = re.compile(rb"(?:0|-?[1-9][0-9]{0,39})")
_KEY = re.compile(rb"[!-~]{1,256}")


def _require(ok: bool) -> None:
    if not ok:
        raise ValidationError(
            "Invalid population, search or allocation.",
            code="population_invalid",
            next_action="Reconcile both complete projections and check the frozen bounds.",
        )


def _validate(spec: Search) -> None:
    for pin in (spec.provenance, spec.targets.sha256, spec.candidates.sha256):
        _require(type(pin) is str and re.fullmatch("[0-9a-f]{64}", pin) is not None)
    for p in (spec.targets, spec.candidates):
        _require(all(type(n) is int and 0 <= n < 2**63 for n in (p.size, p.rows)) and p.rows <= p.size)
    _require(type(spec.fields) is int and 1 <= spec.fields <= 32)
    _require(type(spec.output_bytes) is int and 0 < spec.output_bytes < 2**63)
    _require(
        type(spec.shifts) is tuple
        and 1 <= len(spec.shifts) <= 16
        and all(type(x) is int and abs(x) < 2**31 for x in spec.shifts)
        and tuple(sorted(set(spec.shifts))) == spec.shifts
    )


def _read(
    stream: BinaryIO, pin: Projection, fields: int, target: bool, other: BinaryIO | None = None
) -> Iterator[_Row]:
    digest = hashlib.sha256()
    total = count = group = 0
    previous: tuple[int, bytes] | None = None
    while True:
        line = stream.readline(4097)
        if other is not None:
            _require(line == other.readline(4097))
        if not line:
            break
        total += len(line)
        count += 1
        _require(total <= pin.size and count <= pin.rows and len(line) <= 4096 and line.endswith(b"\n"))
        digest.update(line)
        parts = line[:-1].split(b"\t")
        _require(len(parts) == 3 + fields)
        stamp, key, subject, *raw = parts
        _require(bool(_NUMBER.fullmatch(stamp) and _KEY.fullmatch(key) and _KEY.fullmatch(subject)))
        minute = int(stamp)
        _require(abs(minute) < 2**53 and (previous is None or previous < (minute, key)))
        group = group + 1 if previous and previous[0] == minute else 1
        _require(group <= 65536)
        previous = (minute, key)
        _require(all((not target and x == b"") or _NUMBER.fullmatch(x) for x in raw))
        yield minute, key, subject, () if b"" in raw else tuple(map(int, raw))
    _require((total, count, digest.hexdigest()) == (pin.size, pin.rows, pin.sha256))


def _shifted(stream: BinaryIO, spec: Search, shift: int) -> Iterator[tuple[int, int, _Row]]:
    for row in _read(stream, spec.targets, spec.fields, True):
        yield row[0] + shift, shift, row


def _independent(streams: tuple[BinaryIO, ...]) -> None:
    seen: set[tuple[int, int]] = set()
    for stream in streams:
        if isinstance(stream, io.BytesIO):
            continue
        try:
            meta = os.fstat(stream.fileno())
        except (OSError, ValueError, AttributeError) as exc:
            raise ValidationError("Unverifiable population file.", code="population_invalid") from exc
        identity = meta.st_dev, meta.st_ino
        _require(stat.S_ISREG(meta.st_mode) and meta.st_nlink <= 1 and identity not in seen)
        seen.add(identity)


def search(
    spec: Search,
    targets: tuple[BinaryIO, BinaryIO],
    candidates: tuple[BinaryIO, BinaryIO],
    agreed: Callable[[str], None],
    sink: BinaryIO,
) -> dict[str, int | str]:
    """Check both ordered projections to EOF before invoking the agreement barrier.

    Inputs are seekable binary streams, one independent pair per table. The
    callback must synchronously commit the contract digest or raise. The sink
    must be private, readable and empty. Discard it unless this function returns a receipt.
    Occurrences are keyed by (minute, identifier). Subject equality excludes
    an occurrence. A blank candidate field records an ineligible observation.
    """

    _validate(spec)
    _require(
        len(targets) == len(candidates) == 2 and len({id(x) for x in (*targets, *candidates, sink)}) == 5
    )
    _independent((*targets, *candidates, sink))
    _require(sink.seek(0, 2) == 0)
    for pair, pin, target in ((targets, spec.targets, True), (candidates, spec.candidates, False)):
        for f in pair:
            f.seek(0)
        for _ in _read(pair[0], pin, spec.fields, target, pair[1]):
            pass
    contract = digest_of({"schema": "bettong.population/1", **asdict(spec)})
    agreed(contract)

    # Separate cursors on the same agreed target stream, without opening paths.
    def shifted(shift: int) -> Iterator[tuple[int, int, _Row]]:
        source = targets[0]
        pos = 0
        source.seek(pos)
        for item in _shifted(source, spec, shift):
            pos = source.tell()
            yield item
            source.seek(pos)

    queries = heapq.merge(*(shifted(s) for s in spec.shifts))
    candidates[0].seek(0)
    rows = _read(candidates[0], spec.candidates, spec.fields, False)
    row = next(rows, None)
    missing = total = count = zero = one = ties = 0
    digest = hashlib.sha256()
    for minute, batch in groupby(queries, key=itemgetter(0)):
        index: dict[tuple[int, ...], list[tuple[str, str]]] = {}
        while row is not None and row[0] <= minute:
            if not row[3]:
                missing += 1
            elif row[0] == minute:
                index.setdefault(row[3], []).append((row[1].decode(), row[2].decode()))
            row = next(rows, None)
        for _, shift, (stamp, key, subject, values) in batch:
            name = subject.decode()
            matches = [m for m in index.get(values, []) if m[1] != name]
            zero += not matches
            one += len(matches) == 1
            ties += len(matches) > 1
            line = canonical_json_bytes([stamp, key.decode(), name, shift, matches]) + b"\n"
            total += len(line)
            _require(total <= spec.output_bytes and sink.write(line) == len(line))
            digest.update(line)
            count += 1
    while row is not None:
        missing += not row[3]
        row = next(rows, None)
    _require(count == spec.targets.rows * len(spec.shifts))
    sink.flush()
    _independent((*targets, *candidates, sink))
    # A receipt binds the actual stored bytes, including the independent
    # inputs after the agreement barrier. No newly opened pathname is trusted.
    for stream, size, expected in (
        (sink, total, digest.hexdigest()),
        *((s, spec.targets.size, spec.targets.sha256) for s in targets),
        *((s, spec.candidates.size, spec.candidates.sha256) for s in candidates),
    ):
        stream.seek(0)
        actual = hashlib.sha256()
        left = size
        while left:
            block = stream.read(min(left, 1048576))
            _require(0 < len(block) <= left)
            actual.update(block)
            left -= len(block)
        _require(stream.read(1) == b"" and actual.hexdigest() == expected)
    return dict(
        schema="bettong.population-result/1",
        contract=contract,
        sha256=digest.hexdigest(),
        size=total,
        rows=count,
        none=zero,
        unique=one,
        tied=ties,
        incomplete_candidates=missing,
    )
