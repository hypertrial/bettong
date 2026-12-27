"""Exact descriptive changes under paired substitutions on a fixed population."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from bettong.errors import ValidationError

Vector = tuple[int, ...]
Pair = tuple[str, Vector, Vector, bool]


@dataclass(frozen=True)
class Sensitivity:
    """Sums and signed changes. Divide by count for changes in the mean."""

    count: int
    selected: int
    totals: Vector
    shift: Vector
    lower: Vector
    upper: Vector
    agrees: bool


def _require(ok: bool, problem: str) -> None:
    if not ok:
        raise ValidationError(problem, code="sensitivity_invalid")


def _vector(value: Vector) -> bool:
    return (
        type(value) is tuple
        and 1 <= len(value) <= 64
        and all(type(v) is int and v.bit_length() <= 4096 for v in value)
    )


def _read(rows: Iterator[Pair], key: str, width: int) -> Pair:
    row = next(rows, None)
    if row is None or type(row) is not tuple or len(row) != 4:
        raise ValidationError("Missing or malformed pair.", code="sensitivity_invalid")
    name, original, alternative, selected = row
    _require(type(name) is str and name == key and type(selected) is bool, "Invalid key, order or selection.")
    _require(
        _vector(original) and _vector(alternative) and len(original) == len(alternative) == width,
        "Invalid paired vectors.",
    )
    return row


def substitution(
    frame: tuple[str, ...],
    primary: Iterable[Pair],
    secondary: Iterable[Pair],
    *,
    published: Vector,
    tolerance: int,
) -> Sensitivity:
    """Test original means against strict tolerances and sum changes on selected rows.

    Supply (key, original, alternative, selected) from two readers. Use the same
    integer scale per field for the two vectors, published means and tolerance.
    The adapter establishes raw agreement, selection, units and eligibility.
    Lower and upper changes are extrema over subsets for each field separately.
    """
    _require(
        type(frame) is tuple
        and 1 <= len(frame) <= 1024
        and all(type(k) is str and 0 < len(k) <= 512 and bool(k.strip()) for k in frame)
        and len(set(frame)) == len(frame),
        "Invalid population.",
    )
    _require(
        _vector(published) and type(tolerance) is int and tolerance > 0 and tolerance.bit_length() <= 4096,
        "Invalid means or tolerance.",
    )
    width = len(published)
    a, b = iter(primary), iter(secondary)
    pairs = []
    for key in frame:
        row = _read(a, key, width)
        _require(row == _read(b, key, width), "Readers disagree on a pair.")
        pairs.append(row)
    sentinel = object()
    _require(next(a, sentinel) is sentinel and next(b, sentinel) is sentinel, "Unexpected extra pair.")
    totals, lower, upper = [0] * width, [0] * width, [0] * width
    selected = 0
    for _, original, alternative, use in pairs:
        selected += int(use)
        for i, value in enumerate(original):
            totals[i] += value
            if use:
                delta = alternative[i] - value
                lower[i] += min(0, delta)
                upper[i] += max(0, delta)
    n = len(frame)
    return Sensitivity(
        n,
        selected,
        tuple(totals),
        tuple(x + y for x, y in zip(lower, upper, strict=True)),
        tuple(lower),
        tuple(upper),
        all(abs(total - n * mean) < n * tolerance for total, mean in zip(totals, published, strict=True)),
    )
