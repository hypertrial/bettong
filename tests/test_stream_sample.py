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


@pytest.fixture
def coordinator(monkeypatch):
    import time
    from pathlib import Path

    from bettong import stream_sample
    from bettong.stream import Part, ReaderOutput
    from bettong.stream_phase import Edition, Evidence, FrozenPart

    parts = tuple(
        Part("a" * 64, f"p{i}", "hourly", 1, 0, f"u{i}", f"u{i}", "b" * 64, "c" * 64) for i in (1, 2)
    )
    edition = Edition("a" * 64, "d" * 64, tuple(FrozenPart(p, "e" * 64) for p in parts), 2, 0)
    evidence = Evidence("1" * 64, "2" * 64, "3" * 64)
    reader = ReaderOutput(Path("/synthetic"), {"daily": "b" * 64, "hourly": "c" * 64})

    def check(
        directory,
        path,
        expected,
        profile,
        selected,
        start,
        deadline,
        selection,
        answers,
        checks,
        decision_sha256,
    ):
        assert decision_sha256 == "9" * 64
        selected = list(selected)
        for i in selected:
            selection.update(f"{start + i}".encode())
            answers.update(b"both claims")
        return len(selected)

    monkeypatch.setattr(stream_sample, "_check_part", check)

    def make(e=evidence, candidate="4" * 64, head="5" * 64, salt="6" * 64):
        return stream_sample.Sample(
            edition, edition.digest(), e, candidate, head, salt, time.monotonic() + 30, None
        )

    return make, reader, evidence


def test_sample_requires_each_part_once_in_order_and_binds_receipt(coordinator):
    from pathlib import Path

    from bettong.canonical import digest_of

    make, reader, evidence = coordinator
    sample = make()
    sample.part(0, reader, Path("/ignored"), "9" * 64)
    sample.part(1, reader, Path("/ignored"), "9" * 64)
    receipt = sample.receipt()
    assert receipt["units"] == 2 and receipt["pairs"] == 4
    assert all(v == {"attempted": 2, "completed": 2, "excluded": 0} for v in receipt["by_claim"].values())
    assert receipt["binding"] == digest_of(
        [sample.trusted, "4" * 64, "5" * 64, evidence.agreements, evidence.marker, evidence.results]
    )
    assert receipt["salt"] == "6" * 64
    with pytest.raises(ValidationError):
        sample.receipt()


@pytest.mark.parametrize("fault", ["partial", "reordered", "repeated", "source"])
def test_sample_rejects_incomplete_reordered_repeated_or_unbound_part(coordinator, fault):
    from pathlib import Path

    from bettong.stream import ReaderOutput

    make, reader, _ = coordinator
    sample = make()
    if fault == "partial":
        sample.part(0, reader, Path("/ignored"), "9" * 64)
        with pytest.raises(ValidationError):
            sample.receipt()
    else:
        if fault == "repeated":
            sample.part(0, reader, Path("/ignored"), "9" * 64)
        if fault == "source":
            reader = ReaderOutput(reader.directory, {"daily": "0" * 64, "hourly": "c" * 64})
        with pytest.raises(ValidationError):
            sample.part(1 if fault == "reordered" else 0, reader, Path("/ignored"), "9" * 64)
    with pytest.raises(ValidationError):
        sample.receipt()


def test_sample_binding_changes_with_committed_evidence(coordinator):
    from dataclasses import replace

    make, _, evidence = coordinator
    baseline = make().bound
    assert make(candidate="7" * 64).bound != baseline
    assert make(head="7" * 64).bound != baseline
    for field in ("agreements", "marker", "results"):
        assert make(e=replace(evidence, **{field: "7" * 64})).bound != baseline


def test_transient_unselected_decision_substitution_rejected_before_final_hash(tmp_path, monkeypatch):
    import time

    import pyarrow as pa
    import pyarrow.parquet as pq

    from bettong import stream_sample
    from bettong.stream import Part, ReaderOutput
    from bettong.stream_phase import Edition, Evidence, FrozenPart

    directory = tmp_path / "reader"
    directory.mkdir(mode=0o700)
    units = ["a/day", "b/day"]
    pq.write_table(
        pa.table({"unit": units, "mean": ["1.0"] * 2, "max": ["1.0"] * 2}), directory / "daily.parquet"
    )
    hourly = [(unit, hour, value, flag) for unit in units for hour, value, flag in hours()]
    pq.write_table(
        pa.table(
            {name: [row[i] for row in hourly] for i, name in enumerate(("unit", "hour", "value", "flag"))}
        ),
        directory / "hourly.parquet",
    )
    original = b"".join(line for unit in units for line in reference(unit, "1.0", "1.0", hours()))
    lines = original.splitlines(keepends=True)
    # The second unit is not sampled: alter its verdict, changing Lean eligibility.
    lines[2] = lines[2].replace(b"\tSAT\t", b"\tUNKNOWN\t", 1)
    altered = b"".join(lines)
    assert altered != original
    artifact = tmp_path / "decisions.tsv.zst"
    with pa.output_stream(str(artifact), compression="zstd") as output:
        output.write(original)
    physical = artifact.read_bytes()
    physical_sha = hashlib.sha256(physical).hexdigest()
    part = Part("a" * 64, "p1", "hourly", 2, 48, units[0], units[1], "b" * 64, "c" * 64)
    edition = Edition("a" * 64, "d" * 64, (FrozenPart(part, "e" * 64),), 2, 48)
    evidence = Evidence("1" * 64, "2" * 64, "3" * 64)
    monkeypatch.setattr(stream_sample, "ordinals", lambda *args: iter([0]))
    real_check = stream_sample._check_part
    primary = ReaderOutput(directory, {"daily": "b" * 64, "hourly": "c" * 64})
    baseline = stream_sample.Sample(
        edition, edition.digest(), evidence, "4" * 64, "5" * 64, "6" * 64, time.monotonic() + 30, None
    )
    baseline.part(0, primary, artifact, hashlib.sha256(original).hexdigest())

    def replace_temporarily(*args, **kwargs):
        with pa.output_stream(str(artifact), compression="zstd") as output:
            output.write(altered)
        try:
            return real_check(*args, **kwargs)
        finally:
            artifact.write_bytes(physical)

    monkeypatch.setattr(stream_sample, "_check_part", replace_temporarily)
    sample = stream_sample.Sample(
        edition, edition.digest(), evidence, "4" * 64, "5" * 64, "6" * 64, time.monotonic() + 30, None
    )
    with pytest.raises(ValidationError):
        sample.part(
            0,
            ReaderOutput(directory, {"daily": "b" * 64, "hourly": "c" * 64}),
            artifact,
            hashlib.sha256(original).hexdigest(),
        )
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == physical_sha
    with pytest.raises(ValidationError):
        sample.receipt()
