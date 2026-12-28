"""Exact comparison within a caller-supplied, bounded frame of reports.

Adapters own parsing and conversion to common units. Reader agreement cannot
establish that those conversions are correct or that the frame is exhaustive.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from bettong.errors import ValidationError

Row = tuple[str, tuple[str, ...], tuple[int, ...]]


@dataclass(frozen=True)
class Comparison:
    """All matching report IDs and signed differences in candidate order."""

    matches: tuple[str, ...]
    differences: tuple[tuple[int, ...], ...]


def _require(ok: bool, problem: str) -> None:
    if not ok:
        raise ValidationError(
            problem,
            code="correspondence_invalid",
            next_action="Check the ordered frame, raw spelling, and exact units of both readers.",
        )


def _row(reader: Iterator[Row], key: str) -> Row:
    row = next(reader, None)
    if row is None or type(row) is not tuple or len(row) != 3:
        raise ValidationError("Missing or malformed report.", code="correspondence_invalid")
    name, raw, values = row
    _require(type(name) is str and name == key, "Unexpected report identity or order.")
    _require(
        type(raw) is tuple
        and type(values) is tuple
        and 0 < len(raw) == len(values) <= 64
        and all(type(x) is str and 0 < len(x) <= 640 and bool(x.strip()) and x.isascii() for x in raw)
        and all(type(n) is int and n.bit_length() <= 4096 for n in values),
        "Invalid report fields.",
    )
    return row


def compare(
    frame: tuple[str, ...],
    primary: Iterable[Row],
    secondary: Iterable[Row],
    *,
    fields: int,
    allow_empty: bool = False,
) -> Comparison:
    """Compare a target to every candidate after checking both complete reader streams.

    The ordered frame starts with the target ID and contains 1 to 1,024 candidate
    IDs. Set allow_empty only for a declared empty candidate set.
    Each row carries its ID, original numeric spellings and integers scaled
    identically across reports for each field. Match the first fields components
    jointly and return target minus candidate for all components, including controls.

    Raises ValidationError (correspondence_invalid) on invalid rows, frame or
    disagreement. Consumes both iterables on success. Reader errors propagate.
    """
    _require(
        type(frame) is tuple
        and type(allow_empty) is bool
        and (1 if allow_empty else 2) <= len(frame) <= 1025
        and all(type(k) is str and 0 < len(k) <= 512 and bool(k.strip()) for k in frame)
        and len(set(frame)) == len(frame),
        "Expected a bounded frame of distinct report IDs.",
    )
    a, b = iter(primary), iter(secondary)
    vectors: list[tuple[int, ...]] = []
    for key in frame:
        row = _row(a, key)
        _require(row == _row(b, key), "Readers disagree on report contents.")
        vectors.append(row[2])
    sentinel = object()
    _require(next(a, sentinel) is sentinel and next(b, sentinel) is sentinel, "Unexpected extra report.")
    target = vectors[0]
    _require(type(fields) is int and 1 <= fields <= len(target), "Invalid comparison width.")
    _require(all(len(v) == len(target) for v in vectors), "Inconsistent report widths.")
    differences = tuple(tuple(x - y for x, y in zip(target, v, strict=True)) for v in vectors[1:])
    matches = tuple(k for k, d in zip(frame[1:], differences, strict=True) if not any(d[:fields]))
    return Comparison(matches, differences)


PositionRow = tuple[str, str, tuple[str, ...], tuple[int | None, ...]]


@dataclass(frozen=True)
class Position:
    """One-based candidate slot, including missing and same-subject reports."""

    position: int
    subject: str
    missing: bool
    hit: bool


def _position_row(reader: Iterator[PositionRow], key: tuple[str, str]) -> PositionRow:
    row = next(reader, None)
    if row is None or type(row) is not tuple or len(row) != 4:
        raise ValidationError("Missing or malformed slot.", code="correspondence_invalid")
    occurrence, subject, raw, values = row
    _require(
        type(occurrence) is str and type(subject) is str and (occurrence, subject) == key,
        "Unexpected slot identity or order.",
    )
    _require(
        type(raw) is tuple
        and type(values) is tuple
        and 0 < len(raw) == len(values) <= 64
        and all(type(x) is str and 0 < len(x) <= 640 and bool(x.strip()) and x.isascii() for x in raw)
        and all(n is None or (type(n) is int and n.bit_length() <= 4096) for n in values),
        "Invalid slot fields.",
    )
    return row


def compare_positions(
    frame: tuple[tuple[str, str], ...],
    primary: Iterable[PositionRow],
    secondary: Iterable[PositionRow],
    *,
    fields: int,
) -> tuple[Position, ...]:
    """Compare different subjects jointly while retaining every slot in input order.

    Frame entries are (unique occurrence, subject), starting with the target.
    An explicit missing value has a raw source token and a converted value of None.
    The target must have all compared values. Adapters establish order and units.
    """
    _require(
        type(frame) is tuple
        and 2 <= len(frame) <= 1025
        and all(
            type(key) is tuple
            and len(key) == 2
            and all(type(s) is str and 0 < len(s) <= 512 and bool(s.strip()) for s in key)
            for key in frame
        )
        and len({key[0] for key in frame}) == len(frame),
        "Expected distinct ordered occurrences and explicit subjects.",
    )
    a, b = iter(primary), iter(secondary)
    vectors = []
    for key in frame:
        row = _position_row(a, key)
        _require(row == _position_row(b, key), "Readers disagree on slot contents.")
        vectors.append(row[3])
    sentinel = object()
    _require(next(a, sentinel) is sentinel and next(b, sentinel) is sentinel, "Unexpected extra slot.")
    target = vectors[0]
    _require(type(fields) is int and 1 <= fields <= len(target), "Invalid comparison width.")
    _require(None not in target[:fields], "Incomplete target.")
    _require(all(len(v) == len(target) for v in vectors), "Inconsistent slot widths.")
    return tuple(
        Position(
            i,
            subject,
            None in vectors[i][:fields],
            subject != frame[0][1] and vectors[i][:fields] == target[:fields],
        )
        for i, (_, subject) in enumerate(frame[1:], 1)
    )


@dataclass(frozen=True, init=False, slots=True)
class PreparedPositions:
    """Immutable, fully agreed ordered candidate group for one fresh pass."""

    rows: tuple[PositionRow, ...]
    occurrences: frozenset[str]
    width: int

    def __init__(self, primary: Iterable[PositionRow], secondary: Iterable[PositionRow]) -> None:
        a, b = iter(primary), iter(secondary)
        sentinel = object()
        rows: list[PositionRow] = []
        seen: set[str] = set()
        for left in a:
            _require(type(left) is tuple and len(left) == 4, "Missing or malformed slot.")
            occurrence, subject = left[:2]
            _require(
                type(occurrence) is str
                and type(subject) is str
                and all(0 < len(s) <= 512 and bool(s.strip()) for s in (occurrence, subject))
                and occurrence not in seen
                and len(rows) < 1024,
                "Expected distinct ordered occurrences and explicit subjects.",
            )
            key = (occurrence, subject)
            validated = _position_row(iter((left,)), key)
            _require(validated == _position_row(b, key), "Readers disagree on slot contents.")
            if rows:
                _require(len(validated[3]) == len(rows[0][3]), "Inconsistent slot widths.")
            rows.append(validated)
            seen.add(occurrence)
        _require(next(b, sentinel) is sentinel, "Readers disagree on slot count.")
        _require(bool(rows), "Expected at least one candidate slot.")
        object.__setattr__(self, "rows", tuple(rows))
        object.__setattr__(self, "occurrences", frozenset(seen))
        object.__setattr__(self, "width", len(rows[0][3]))


def prepare_positions(primary: Iterable[PositionRow], secondary: Iterable[PositionRow]) -> PreparedPositions:
    """Consume and validate both complete bounded candidate streams exactly once."""
    return PreparedPositions(primary, secondary)


def compare_prepared_positions(
    group: PreparedPositions, target: PositionRow, *, fields: int, slots: tuple[int, ...] | None = None
) -> tuple[Position, ...]:
    """Compare the target at all slots or specified one-based slots in request order."""
    _require(type(group) is PreparedPositions, "Invalid prepared group.")
    _require(type(target) is tuple and len(target) == 4, "Missing or malformed slot.")
    occurrence, subject = target[:2]
    _require(
        type(occurrence) is str
        and type(subject) is str
        and all(0 < len(s) <= 512 and bool(s.strip()) for s in (occurrence, subject))
        and occurrence not in group.occurrences,
        "Expected distinct ordered occurrences and explicit subjects.",
    )
    target = _position_row(iter((target,)), (occurrence, subject))
    _require(
        type(fields) is int and 1 <= fields <= group.width == len(target[3]), "Invalid comparison width."
    )
    _require(None not in target[3][:fields], "Incomplete target.")
    if slots is not None:
        _require(
            type(slots) is tuple
            and len(slots) <= 1024
            and all(type(i) is int and 1 <= i <= len(group.rows) for i in slots),
            "Invalid candidate slots.",
        )
    return tuple(
        Position(
            i, row[1], None in row[3][:fields], row[1] != subject and row[3][:fields] == target[3][:fields]
        )
        for i in (range(1, len(group.rows) + 1) if slots is None else slots)
        for row in (group.rows[i - 1],)
    )
