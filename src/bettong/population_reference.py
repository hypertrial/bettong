"""Independent ordered recount of a population search's stored results."""

import hashlib
import json
from dataclasses import asdict
from typing import BinaryIO

from bettong.canonical import digest_of
from bettong.errors import ValidationError
from bettong.population import Projection, Search

Row = tuple[int, bytes, bytes, tuple[int, ...]]


def _check(condition: bool) -> None:
    if not condition:
        raise ValidationError(
            "Invalid population, search or allocation.",
            code="population_invalid",
            next_action="Reconcile both complete projections and check the frozen bounds.",
        )


def _number(value: bytes) -> bool:
    if value == b"0":
        return True
    digits = value[1:] if value.startswith(b"-") else value
    return 1 <= len(digits) <= 40 and digits[0:1] in b"123456789" and all(48 <= c <= 57 for c in digits)


def _key(value: bytes) -> bool:
    return 1 <= len(value) <= 256 and all(33 <= c <= 126 for c in value)


class _Cursor:
    """Keep an independent position and validation state on a shared input stream."""

    def __init__(self, stream: BinaryIO, pin: Projection, fields: int, target: bool) -> None:
        self.stream, self.pin, self.fields, self.target = stream, pin, fields, target
        self.position = self.count = self.group = 0
        self.previous: tuple[int, bytes] | None = None
        self.digest = hashlib.sha256()
        self.finished = False

    def next(self) -> Row | None:
        _check(not self.finished)
        self.stream.seek(self.position)
        line = self.stream.readline(4097)
        self.position += len(line)
        if not line:
            self.finished = True
            _check(
                (self.position, self.count, self.digest.hexdigest())
                == (self.pin.size, self.pin.rows, self.pin.sha256)
            )
            return None
        self.count += 1
        _check(
            self.position <= self.pin.size
            and self.count <= self.pin.rows
            and len(line) <= 4096
            and line.endswith(b"\n")
        )
        self.digest.update(line)
        columns = line[:-1].split(b"\t")
        _check(len(columns) == self.fields + 3)
        stamp, key, subject, *values = columns
        _check(_number(stamp) and _key(key) and _key(subject))
        minute = int(stamp)
        _check(abs(minute) < 2**53 and (self.previous is None or self.previous < (minute, key)))
        self.group = self.group + 1 if self.previous is not None and self.previous[0] == minute else 1
        _check(self.group <= 65536)
        self.previous = minute, key
        _check(all(_number(x) or (not self.target and x == b"") for x in values))
        return minute, key, subject, () if b"" in values else tuple(int(x) for x in values)


def recount(spec: Search, targets: BinaryIO, candidates: BinaryIO, stored: BinaryIO) -> dict[str, int | str]:
    """Independently recompute and compare every ordered result and both input pins."""
    stored.seek(0)
    cursors = [_Cursor(targets, spec.targets, spec.fields, True) for _ in spec.shifts]
    current = [cursor.next() for cursor in cursors]
    reader = _Cursor(candidates, spec.candidates, spec.fields, False)
    candidate = reader.next()
    count = size = zero = one = tied = missing = 0
    digest = hashlib.sha256()
    while any(row is not None for row in current):
        minute = min(row[0] + spec.shifts[i] for i, row in enumerate(current) if row is not None)
        while candidate is not None and candidate[0] < minute:
            missing += not candidate[3]
            candidate = reader.next()
        # The group stays bounded by the projection's per-minute limit.
        group: dict[tuple[int, ...], list[tuple[bytes, bytes]]] = {}
        while candidate is not None and candidate[0] == minute:
            if candidate[3]:
                group.setdefault(candidate[3], []).append((candidate[1], candidate[2]))
            else:
                missing += 1
            candidate = reader.next()
        for i, shift in enumerate(spec.shifts):
            row = current[i]
            while row is not None and row[0] + shift == minute:
                stamp, key, subject, values = row
                matches = [
                    [k.decode("ascii"), s.decode("ascii")] for k, s in group.get(values, []) if s != subject
                ]
                zero += not matches
                one += len(matches) == 1
                tied += len(matches) > 1
                line = (
                    json.dumps(
                        [stamp, key.decode("ascii"), subject.decode("ascii"), shift, matches],
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    + "\n"
                ).encode("utf-8")
                size += len(line)
                _check(size <= spec.output_bytes)
                for offset in range(0, len(line), 1048576):
                    segment = line[offset : offset + 1048576]
                    _check(stored.read(len(segment)) == segment)
                digest.update(line)
                count += 1
                row = cursors[i].next()
            current[i] = row
    while candidate is not None:
        missing += not candidate[3]
        candidate = reader.next()
    _check(stored.read(1) == b"" and count == spec.targets.rows * len(spec.shifts))
    return dict(
        schema="bettong.population-result/1",
        contract=digest_of({"schema": "bettong.population/1", **asdict(spec)}),
        sha256=digest.hexdigest(),
        size=size,
        rows=count,
        none=zero,
        unique=one,
        tied=tied,
        incomplete_candidates=missing,
    )
