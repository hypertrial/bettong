"""Boundary and independent-truth checks for the streaming verifier helpers."""

import hashlib
import tracemalloc

import pytest

from bettong.errors import ValidationError
from bettong.stream_reference import reference
from bettong.stream_sample import ordinals, target

CANDIDATE = "1" * 64
SALT = "a" * 64


def line(claim, verdict, reason="", reading="fits", reading_reason="", wider="", review=""):
    return (
        "\t".join(("widget/day", claim, verdict, reason, reading, reading_reason, wider, "", review, ""))
        + "\n"
    ).encode()


def hours(value="1.0", flag="V"):
    return [(f"{i:02}", value, flag) for i in range(24)]


@pytest.mark.parametrize(
    ("population", "expected"),
    [
        (0, 0),
        (1, 1),
        (9999, 9999),
        (10000, 10000),
        (10001, 10000),
        (1_000_000, 10000),
        (1_000_001, 10001),
        (1_000_100, 10001),
        (1_000_101, 10002),
        (10**18 + 1, 10**16 + 1),
    ],
)
def test_target_integer_boundaries(population, expected):
    assert target(population) == expected


@pytest.mark.parametrize("population", [-1, -100, 2**63, True, 1.5, "100"])
def test_negative_population_refused(population):
    with pytest.raises(ValidationError):
        target(population)
    with pytest.raises(ValidationError):
        list(ordinals(population, CANDIDATE, SALT))


@pytest.mark.parametrize("population", [0, 1, 9999, 10000, 10001, 1_000_001])
def test_selection_size_order_uniqueness_and_range(population):
    selected = list(ordinals(population, CANDIDATE, SALT))
    assert len(selected) == min(population, max(10000, (population + 99) // 100))
    assert selected == sorted(set(selected))
    assert all(0 <= n < population for n in selected)
    if population <= 10000:
        assert selected == list(range(population))


def test_selection_is_reproducible_and_bound_to_candidate_and_salt():
    baseline = list(ordinals(50_000, CANDIDATE, SALT))
    assert baseline == list(ordinals(50_000, CANDIDATE, SALT))
    assert baseline != list(ordinals(50_000, "2" * 64, SALT))
    assert baseline != list(ordinals(50_000, CANDIDATE, "b" * 64))


def test_selection_algorithm_has_stable_vector():
    encoded = b"".join(n.to_bytes(8, "big") for n in ordinals(20_001, CANDIDATE, SALT))
    assert (
        hashlib.sha256(encoded).hexdigest()
        == "89fabf37170c9e4484a32d10c8d5f69b984de5e2628be79330d45f448e16a97e"
    )


def test_selection_covers_entire_population_without_partition_bias():
    selected = list(ordinals(1_000_000, CANDIDATE, SALT))
    buckets = [0] * 20
    for ordinal in selected:
        buckets[ordinal // 50_000] += 1
    # Wide deterministic sanity bounds catch fixed-prefix and partition-local selection;
    # this is not a proof of statistical uniformity.
    assert all(350 <= count <= 650 for count in buckets)


@pytest.mark.parametrize("bad", ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, " " + "a" * 64])
@pytest.mark.parametrize("field", ["candidate", "salt"])
def test_invalid_binding_refused_even_for_empty_population(bad, field):
    candidate = bad if field == "candidate" else CANDIDATE
    salt = bad if field == "salt" else SALT
    with pytest.raises(ValidationError):
        list(ordinals(1, candidate, salt))


def test_selection_memory_is_bounded_by_sample_not_population():
    tracemalloc.start()
    try:
        assert sum(1 for _ in ordinals(1_000_001, CANDIDATE, SALT)) == 10001
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 16_000_000


def test_reference_exact_lines_and_gap_with_wider():
    rows = hours()
    rows[0] = ("00", "", "M")
    assert reference("widget/day", "1.0", "1.2", iter(rows)) == (
        line("daily-max", "UNSAT", reading="fails", wider="fits", review="fits_wider,with_gaps"),
        line("daily-mean", "SAT", review="with_gaps"),
    )


@pytest.mark.parametrize(
    ("published", "expected"),
    [
        ("1.1", line("daily-max", "SAT")),
        ("1.2", line("daily-max", "UNSAT", reading="fails", wider="fits", review="fits_wider")),
        ("1.3", line("daily-max", "UNSAT", reading="fails", wider="fails")),
        ("-0.1", line("daily-max", "SAT")),
    ],
)
def test_reference_rounding_closed_boundaries(published, expected):
    value = "0.0" if published == "-0.1" else "1.0"
    assert reference("widget/day", published, published, hours(value))[0] == expected


@pytest.mark.parametrize(
    ("rows", "verdict", "reason"),
    [
        ([], "UNAVAILABLE", "no_records"),
        ([("00", "1.0", "V")] * 2, "UNKNOWN", "repeated_key"),
        (hours()[:-1], "UNKNOWN", "unexpected_records"),
        (hours("1.0", ""), "UNKNOWN", "missing_value"),
        (hours("1.0", "X"), "UNKNOWN", "unlisted_code"),
        (hours("1.0", "C"), "UNKNOWN", "nothing_selected"),
        (hours("-999", "M"), "UNAVAILABLE", "nothing_selected"),
    ],
)
def test_reference_reason_and_verdict_precedence(rows, verdict, reason):
    result = reference("widget/day", "1.0", "1.0", iter(rows))
    assert result == tuple(
        line(claim, verdict, reason, "undecided", reason) for claim in ("daily-max", "daily-mean")
    )


def test_reference_rejects_out_of_order_and_series_gap():
    rows = hours()
    rows[3], rows[4] = rows[4], rows[3]
    with pytest.raises(ValueError):
        reference("widget/day", "1.0", "1.0", iter(rows))
    with pytest.raises(ValueError):
        reference(
            "widget/day",
            "1.0",
            "1.0",
            [("000000000000", "1.0", "V"), ("000000000002", "1.0", "V")],
            profile="series",
        )


@pytest.mark.parametrize("value", ["1", "1.00", "+1.0", "NaN", "10000000000000000.0"])
def test_reference_rejects_unsupported_numeric_spelling(value):
    with pytest.raises(ValueError):
        reference("widget/day", value, "1.0", hours())
    with pytest.raises(ValueError):
        reference("widget/day", "1.0", "1.0", hours(value))


def test_reference_streams_one_shot_long_unit():
    def rows():
        for i in range(100_000):
            yield f"{i:012}", "1.0", "V"

    tracemalloc.start()
    try:
        result = reference("widget/day", "1.0", "1.0", rows(), profile="series")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == (line("daily-max", "SAT"), line("daily-mean", "SAT"))
    assert peak < 2_000_000
