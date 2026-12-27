"""Adversarial tests for the streaming contradiction review projection."""

import hashlib
import time
from collections import Counter

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong.errors import ValidationError
from bettong.stream_reference import reference


def hourly(gap=False):
    return [(f"{n:02}", "" if gap and n == 0 else "1.0", "M" if gap and n == 0 else "V") for n in range(24)]


def make_case(tmp_path, specs):
    """Specs are ordered (unit, mean, max, hourly rows)."""
    directory = tmp_path / "primary"
    directory.mkdir()
    daily = [(unit, mean, maximum) for unit, mean, maximum, _ in specs]
    hours = [(unit, *row) for unit, _, _, rows in specs for row in rows]
    for name, names, rows in (
        ("daily", ("unit", "mean", "max"), daily),
        ("hourly", ("unit", "hour", "value", "flag"), hours),
    ):
        schema = pa.schema([(column, pa.string()) for column in names])
        pq.write_table(
            pa.Table.from_pylist([dict(zip(names, row, strict=True)) for row in rows], schema=schema),
            directory / f"{name}.parquet",
        )
    data = b"".join(
        line for unit, mean, maximum, rows in specs for line in reference(unit, mean, maximum, rows)
    )
    counts = Counter()
    for line in data.splitlines():
        fields = line.decode().split("\t")
        counts[f"{fields[1]}/{fields[2]}/{fields[3]}"] += 1
        if "with_gaps" in fields[8].split(","):
            counts[f"{fields[1]}/decided_with_gaps"] += 1
    result = {
        "units": len(specs),
        "pairs": 2 * len(specs),
        "counts": dict(counts),
        "decision_sha256": hashlib.sha256(data).hexdigest(),
    }
    artifact = tmp_path / "decisions.tsv.zst"
    write(artifact, data)
    return directory, artifact, result, data


def write(path, data):
    with pa.output_stream(str(path), compression="zstd") as out:
        out.write(data)


def run(directory, artifact, result, deadline=None):
    from bettong.stream_review import records

    return list(records(directory, artifact, result, time.monotonic() + 30 if deadline is None else deadline))


def test_emits_only_contradictions_with_full_rows_and_overlapping_flags(tmp_path):
    specs = [
        ("a/day", "1.0", "1.0", hourly()),
        ("b/day", "1.0", "1.2", hourly(True)),
        ("c/day", "1.3", "1.3", hourly()),
    ]
    directory, artifact, result, _ = make_case(tmp_path, specs)
    records = run(directory, artifact, result)
    assert [(r["subject"]["ref"], r["subject"]["grain"]["claim_id"]) for r in records] == [
        ("b/day", "daily-max"),
        ("c/day", "daily-max"),
        ("c/day", "daily-mean"),
    ]
    from bettong.canonical import loads_strict
    from bettong.review import _rows

    overlap = records[0]
    assert overlap["verdict"] == "UNSAT" and overlap["late"] == []
    assert overlap["derivation"]["kind"] == "declared"
    assert set(loads_strict(overlap["derivation"]["payload"])["review"]) == {"fits_wider", "with_gaps"}
    values = _rows(overlap)
    assert values["daily"] == [{"mean": "1.0", "max": "1.2"}]
    assert sorted(values["hourly"], key=lambda row: row["hour"]) == [
        dict(zip(("hour", "value", "flag"), row, strict=True)) for row in hourly(True)
    ]


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_units",
        "wrong_pairs",
        "wrong_unsat",
        "wrong_digest",
        "reversed_claims",
        "wrong_unit",
        "missing",
        "extra",
        "partial",
        "tampered_verdict",
    ],
)
def test_refuses_unbound_incomplete_or_inconsistent_decisions(tmp_path, fault):
    specs = [("a/day", "1.0", "1.2", hourly()), ("b/day", "1.0", "1.0", hourly())]
    directory, artifact, result, data = make_case(tmp_path, specs)
    lines = data.splitlines(keepends=True)
    if fault == "wrong_units":
        result["units"] += 1
    elif fault == "wrong_pairs":
        result["pairs"] += 1
    elif fault == "wrong_unsat":
        result["counts"]["daily-max/UNSAT/"] += 1
    elif fault == "wrong_digest":
        result["decision_sha256"] = "0" * 64
    elif fault == "reversed_claims":
        data = b"".join([lines[1], lines[0], *lines[2:]])
    elif fault == "wrong_unit":
        data = data.replace(b"a/day\tdaily-max", b"z/day\tdaily-max", 1)
    elif fault == "missing":
        data = b"".join(lines[:-1])
    elif fault == "extra":
        data += lines[-1]
    elif fault == "partial":
        data = data[:-1]
    elif fault == "tampered_verdict":
        data = data.replace(b"\tUNSAT\t", b"\tSAT\t", 1)
    if fault in {"reversed_claims", "wrong_unit", "missing", "extra", "partial", "tampered_verdict"}:
        result["decision_sha256"] = hashlib.sha256(data).hexdigest()
        write(artifact, data)
    with pytest.raises((ValidationError, ValueError)):
        run(directory, artifact, result)


@pytest.mark.parametrize(
    "fault", ["missing_hour", "extra_hour", "duplicate_hour", "wrong_unit", "unsorted_daily"]
)
def test_refuses_bad_contradiction_source_shape_or_keys(tmp_path, fault):
    specs = [("a/day", "1.0", "1.2", hourly()), ("b/day", "1.0", "1.0", hourly())]
    directory, artifact, result, _ = make_case(tmp_path, specs)
    table = "daily" if fault == "unsorted_daily" else "hourly"
    path = directory / f"{table}.parquet"
    rows = pq.read_table(path).to_pylist()
    if fault == "missing_hour":
        del rows[0]
    elif fault == "extra_hour":
        rows.insert(24, {**rows[23], "hour": "24"})
    elif fault == "duplicate_hour":
        rows[1]["hour"] = "00"
    elif fault == "wrong_unit":
        rows[0]["unit"] = "0/day"
    else:
        rows.reverse()
    pq.write_table(pa.Table.from_pylist(rows), path)
    with pytest.raises((ValidationError, ValueError)):
        run(directory, artifact, result)


def test_refuses_expired_deadline(tmp_path):
    directory, artifact, result, _ = make_case(tmp_path, [("a/day", "1.0", "1.2", hourly())])
    with pytest.raises(ValidationError):
        run(directory, artifact, result, time.monotonic() - 1)


@pytest.fixture
def review_contract(monkeypatch):
    from types import SimpleNamespace

    from bettong import review, stream_selection

    claims = ("daily-max", "daily-mean")
    bases = {claim: {"kept-hours": ("a" if claim == "daily-max" else "b") * 64} for claim in claims}
    rules = SimpleNamespace(claims={claim: SimpleNamespace(readings=[]) for claim in claims})
    monkeypatch.setattr(review, "rules_of", lambda *args: rules)
    monkeypatch.setattr(review, "reading_bases", lambda _: bases)
    monkeypatch.setattr(stream_selection, "reading_bases", lambda _: bases)
    monkeypatch.setattr(
        review,
        "missing_inputs",
        lambda rules, claim, record: any(row["values"]["value"] == "" for row in record["rows"]["hourly"]),
    )
    return {"tables": [], "claims": []}


def direct_record(unit, mean, maximum, hours, claim, flags):
    import json

    return {
        "verdict": "UNSAT",
        "subject": {"ref": unit, "grain": {"claim_id": claim}},
        "late": [],
        "derivation": {"kind": "declared", "payload": json.dumps({"review": flags})},
        "rows": {
            "daily": [{"values": {"mean": mean, "max": maximum}}],
            "hourly": [{"values": dict(zip(("hour", "value", "flag"), row, strict=True))} for row in hours],
        },
    }


@pytest.mark.parametrize("number", [20, 100, 101])
@pytest.mark.parametrize("kind", ["sample", "fits_wider", "overlap"])
def test_selection_matches_direct_records_at_group_boundaries(tmp_path, review_contract, number, kind):
    from bettong import review, stream_selection

    gap = kind == "overlap"
    maximum = "1.3" if kind == "sample" else "1.2"
    specs = [(f"u{i:04}/day", "1.0", maximum, hourly(gap)) for i in range(number)]
    directory, artifact, result, _ = make_case(tmp_path, specs)
    flags = [] if kind == "sample" else ["fits_wider"] + (["with_gaps"] if gap else [])
    expected = review.select_entries(
        review_contract,
        (
            direct_record(unit, mean, maximum, hours, "daily-max", flags)
            for unit, mean, maximum, hours in specs
        ),
    )
    selection = stream_selection.Selection(
        review_contract, tmp_path / "selection.db", number, time.monotonic() + 30
    )
    try:
        selection.part(directory, artifact, result)
        assert selection.entries() == expected
        if number == 101 and kind != "sample":
            groups = [entry for entry in expected if entry["group"] == number]
            assert len(groups) == (2 if gap else 1)
    finally:
        selection.close()


def test_group_membership_changes_when_unselected_row_is_edited(tmp_path, review_contract):
    from bettong import review

    rows = [
        direct_record(f"u{i:04}/day", "1.0", "1.2", hourly(), "daily-max", ["fits_wider"]) for i in range(101)
    ]
    before = review.select_entries(review_contract, rows)
    selected = {entry["unit"] for entry in before if entry["unit"] is not None}
    untouched = next(row for row in rows if row["subject"]["ref"] not in selected)
    untouched["rows"]["hourly"][0]["values"]["flag"] = "E"
    after = review.select_entries(review_contract, rows)
    assert next(e for e in before if e["group"])["members"] != next(e for e in after if e["group"])["members"]


def test_rejects_orphan_hour_even_when_selected_units_are_complete(tmp_path):
    directory, artifact, result, _ = make_case(tmp_path, [("b/day", "1.0", "1.2", hourly())])
    path = directory / "hourly.parquet"
    rows = pq.read_table(path).to_pylist()
    rows.insert(0, {"unit": "a/day", "hour": "00", "value": "1.0", "flag": "V"})
    pq.write_table(pa.Table.from_pylist(rows), path)
    with pytest.raises((ValidationError, ValueError)):
        run(directory, artifact, result)


def test_selection_group_binds_unsampled_source_edit(tmp_path, review_contract):
    from bettong import stream_selection

    specs = [(f"u{i:04}/day", "1.0", "1.2", hourly()) for i in range(101)]

    def select(subdir, specs):
        subdir.mkdir()
        directory, artifact, result, _ = make_case(subdir, specs)
        selection = stream_selection.Selection(
            review_contract, subdir / "review.db", 101, time.monotonic() + 30
        )
        try:
            selection.part(directory, artifact, result)
            return selection.entries()
        finally:
            selection.close()

    before = select(tmp_path / "before", specs)
    selected = {e["unit"] for e in before if e["unit"] is not None}
    index = next(i for i, item in enumerate(specs) if item[0] not in selected)
    unit, mean, maximum, hours = specs[index]
    altered = list(hours)
    altered[0] = ("00", "1.0", "E")
    specs[index] = unit, mean, maximum, altered
    after = select(tmp_path / "after", specs)
    assert next(e for e in before if e["group"])["members"] != next(e for e in after if e["group"])["members"]


@pytest.mark.parametrize("damage", ["truncated", "corrupt", "extra_frame"])
def test_refuses_invalid_compressed_artifact(tmp_path, damage):
    directory, artifact, result, _ = make_case(tmp_path, [("a/day", "1.0", "1.2", hourly())])
    encoded = artifact.read_bytes()
    if damage == "truncated":
        encoded = encoded[:-3]
    elif damage == "corrupt":
        encoded = b"broken" + encoded[6:]
    else:
        encoded += encoded
    artifact.write_bytes(encoded)
    with pytest.raises((ValidationError, ValueError, OSError, pa.ArrowException)):
        run(directory, artifact, result)


def test_rechecks_sat_companion_of_contradiction(tmp_path):
    directory, artifact, result, data = make_case(tmp_path, [("a/day", "1.0", "1.2", hourly())])
    lines = data.splitlines(keepends=True)
    assert b"\tSAT\t" in lines[1]
    lines[1] = lines[1].replace(b"\tfits\t", b"\tfails\t", 1)
    altered = b"".join(lines)
    result["decision_sha256"] = hashlib.sha256(altered).hexdigest()
    write(artifact, altered)
    with pytest.raises((ValidationError, ValueError)):
        run(directory, artifact, result)


def test_history_collects_rows_after_verdict_changes_without_adding_reviews(tmp_path):
    from bettong.review import row_hash
    from bettong.stream_review import HistoricalRows, records

    specs = [("a/day", "1.0", "1.0", hourly()), ("b/day", "1.3", "1.3", hourly())]
    directory, artifact, result, _ = make_case(tmp_path, specs)
    history = HistoricalRows({"a/day", "b/day"})
    assert list(records(directory, artifact, result, time.monotonic() + 30, history=history)) == run(
        directory, artifact, result
    )
    assert history.complete() == {
        unit: row_hash(direct_record(unit, mean, maximum, hours, "daily-mean", []))
        for unit, mean, maximum, hours in specs
    }
    with pytest.raises(ValidationError):
        list(records(directory, artifact, result, time.monotonic() + 30, history=history))


def test_unresolved_predecessor_unit_blocks_adjudication(tmp_path):
    from bettong.stream_review import HistoricalRows, records

    directory, artifact, result, _ = make_case(tmp_path, [("a/day", "1.0", "1.0", hourly())])
    history = HistoricalRows({"not-present"})
    assert not list(records(directory, artifact, result, time.monotonic() + 30, history=history))
    with pytest.raises(ValidationError):
        history.complete()
    with pytest.raises(ValidationError):
        HistoricalRows({str(i) for i in range(441)})
