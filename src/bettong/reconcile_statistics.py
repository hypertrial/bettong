"""Bounded exact calculations conditional on an authenticated ordered population.

These internal calculations do not authenticate a roster, qualify a generator, or prove a
sampling model. Those are separate obligations of the caller.
"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from bettong.canonical import digest_of
from bettong.exact import format_rational, parse_rational

_MAX_ROWS = 4096
_MAX_DRAWS = 4096
_MAX_INDEXES = 1_000_000
_MAX_RATIONAL = 64
_MAX_BITS = 4096


def _rational(value: Any) -> Fraction:
    if type(value) is not str or len(value) > _MAX_RATIONAL:
        raise ValueError("invalid rational")
    try:
        result = parse_rational(value)
        if format_rational(result) != value:
            raise ValueError("noncanonical rational")
        return result
    except Exception as exc:
        raise ValueError("invalid rational") from exc


def _bounded(value: Fraction) -> Fraction:
    if value.numerator.bit_length() > _MAX_BITS or value.denominator.bit_length() > _MAX_BITS:
        raise ValueError("arithmetic limit")
    return value


def _sum(values: Any) -> Fraction:
    total = Fraction()
    for value in values:
        total = _bounded(total + value)
    return total


def _name(value: Any) -> bool:
    return type(value) is str and 0 < len(value) <= 128 and value.isprintable() and bool(value.strip())


def _row(row: Any, groups: dict[str, list[dict[str, Any]]]) -> tuple[Fraction | None, Fraction | None]:
    if (
        type(row) is not dict
        or len(row) != 5
        or set(row) != {"id", "left", "right", "eligible", "partition"}
        or not _name(row["id"])
        or type(row["eligible"]) is not bool
        or not _name(row["partition"])
        or row["partition"] not in groups
    ):
        raise ValueError("invalid population row")
    values: list[Fraction | None] = []
    for value in (row["left"], row["right"]):
        if value is None and not row["eligible"]:
            values.append(None)
        else:
            values.append(_rational(value))
    return values[0], values[1]


@dataclass(frozen=True)
class Population:
    roster_digest: str
    rows: tuple[tuple[str, Fraction, Fraction], ...]
    excluded: tuple[str, ...]


def population(
    roster: list[dict[str, Any]],
    partitions: list[dict[str, Any]],
    *,
    roster_digest: str,
    partition_names: list[str],
) -> Population:
    """Validate complete ordered partitions against the caller-authenticated roster digest."""
    if (
        type(roster) is not list
        or not 1 <= len(roster) <= _MAX_ROWS
        or type(partition_names) is not list
        or not 1 <= len(partition_names) <= _MAX_ROWS
        or any(not _name(name) for name in partition_names)
        or len(set(partition_names)) != len(partition_names)
        or type(partitions) is not list
        or len(partitions) != len(partition_names)
        or type(roster_digest) is not str
    ):
        raise ValueError("invalid population binding")
    selected = []
    excluded = []
    seen: set[str] = set()
    grouped: dict[str, list[dict[str, Any]]] = {name: [] for name in partition_names}
    for row in roster:
        left, right = _row(row, grouped)
        if row["id"] in seen:
            raise ValueError("duplicate population row")
        seen.add(row["id"])
        grouped[row["partition"]].append(row)
        if row["eligible"]:
            assert left is not None and right is not None
            selected.append((row["id"], left, right))
        else:
            excluded.append(row["id"])
    for name, part in zip(partition_names, partitions, strict=True):
        if (
            type(part) is not dict
            or len(part) != 2
            or set(part) != {"name", "rows"}
            or type(part["name"]) is not str
            or part["name"] != name
            or type(part["rows"]) is not list
            or len(part["rows"]) != len(grouped[name])
        ):
            raise ValueError("partition mismatch")
        for actual, expected in zip(part["rows"], grouped[name], strict=True):
            _row(actual, grouped)
            if actual != expected:
                raise ValueError("partition mismatch")
    if digest_of(roster) != roster_digest:
        raise ValueError("invalid population binding")
    return Population(roster_digest, tuple(selected), tuple(excluded))


def summarize(pop: Population, *, operand: str, threshold: str) -> dict[str, Any]:
    """Calculate exact count, sum, stable ranks and the inclusive threshold count."""
    if type(pop) is not Population or operand not in ("left", "right"):
        raise ValueError("invalid population or operand")
    limit = _rational(threshold)
    values = [(identity, left if operand == "left" else right) for identity, left, right in pop.rows]
    ordered = sorted(enumerate(values), key=lambda item: (item[1][1], item[0]))
    return {
        "roster_digest": pop.roster_digest,
        "operand": operand,
        "count": len(values),
        "sum": format_rational(_sum(v for _, v in values)),
        "threshold": threshold,
        "at_or_above": sum(v >= limit for _, v in values),
        "ranks": [{"id": pair[0], "value": format_rational(pair[1])} for _, pair in ordered],
        "excluded": list(pop.excluded),
        "qualification": "pending",
    }


def _round(value: Fraction, places: int) -> str:
    scale = 10**places
    scaled = abs(value) * scale
    whole, remainder = divmod(scaled.numerator, scaled.denominator)
    if 2 * remainder > scaled.denominator or (2 * remainder == scaled.denominator and whole % 2):
        whole += 1
    sign = "-" if value < 0 and whole else ""
    if not places:
        return sign + str(whole)
    integer, fraction = divmod(whole, scale)
    return f"{sign}{integer}.{fraction:0{places}d}"


def paired_blocks(
    pop: Population,
    starts: list[list[int]],
    *,
    block_length: int,
    draws: int,
    quantiles: list[str],
    places: int,
    independent_starts: list[list[int]],
    generator: dict[str, str],
) -> dict[str, Any]:
    """Calculate circular paired block means conditional on two matching index streams.

    Quantiles use linear interpolation at p*(draws-1); display uses half-even rounding.
    Matching streams alone cannot establish generator conformance or independent qualification.
    """
    if type(pop) is not Population or not pop.rows:
        raise ValueError("empty population")
    if (
        type(generator) is not dict
        or set(generator) != {"algorithm", "version", "seed"}
        or any(not _name(value) for value in generator.values())
    ):
        raise ValueError("invalid generator binding")
    n = len(pop.rows)
    if (
        type(block_length) is not int
        or not 1 <= block_length <= n
        or type(draws) is not int
        or not 1 <= draws <= _MAX_DRAWS
        or type(places) is not int
        or not 0 <= places <= 12
        or type(quantiles) is not list
        or not 1 <= len(quantiles) <= 64
    ):
        raise ValueError("invalid calculation bounds")
    blocks = (n + block_length - 1) // block_length
    if draws * n > _MAX_INDEXES or draws * blocks > _MAX_INDEXES:
        raise ValueError("calculation limit")
    probs = [_rational(q) for q in quantiles]
    if any(q < 0 or q > 1 for q in probs) or len(set(probs)) != len(probs):
        raise ValueError("invalid quantiles")
    for stream in (starts, independent_starts):
        if type(stream) is not list or len(stream) != draws:
            raise ValueError("invalid index stream")
        for draw in stream:
            if (
                type(draw) is not list
                or len(draw) != blocks
                or any(type(index) is not int or not 0 <= index < n for index in draw)
            ):
                raise ValueError("invalid index stream")
    if starts != independent_starts:
        raise ValueError("index stream mismatch")
    differences = [_bounded(left - right) for _, left, right in pop.rows]
    results = []
    for draw in starts:
        indices = [(start + offset) % n for start in draw for offset in range(block_length)][:n]
        results.append(_bounded(_sum(differences[index] for index in indices) / n))
    ordered = sorted(results)
    output = []
    for text, p in zip(quantiles, probs, strict=True):
        position = p * (draws - 1)
        lower = position.numerator // position.denominator
        fraction = position - lower
        value = (
            ordered[lower]
            if not fraction
            else ordered[lower] * (1 - fraction) + ordered[lower + 1] * fraction
        )
        value = _bounded(value)
        output.append({"p": text, "exact": format_rational(value), "display": _round(value, places)})
    return {
        "roster_digest": pop.roster_digest,
        "index_stream_digest": digest_of(starts),
        "generator": dict(generator),
        "block_length": block_length,
        "draw_count": draws,
        "population_count": n,
        "excluded": list(pop.excluded),
        "operation": "left-minus-right mean; circular blocks; trim to population count",
        "quantile_definition": "linear interpolation at p*(draws-1)",
        "rounding": {"mode": "half-even", "places": places},
        "draws": [format_rational(value) for value in results],
        "quantiles": output,
        "generator_qualification": "pending",
        "independent_calculation": "pending",
    }
