"""Private hourly CSV must match the established publication projection."""

import hashlib
import time
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong import publication, rules, stream_csv
from bettong.errors import ValidationError


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _answer(unit, claim, verdict):
    tails = {
        "SAT": ("", "fits", "", "", "", "", ""),
        "UNSAT": ("", "fails", "", "fails", "", "", ""),
        "UNKNOWN": ("unexpected_records", "undecided", "unexpected_records", "", "", "", ""),
        "UNAVAILABLE": ("missing_value", "undecided", "missing_value", "", "", "", ""),
    }
    return ("\t".join((unit, claim, verdict, *tails[verdict])) + "\n").encode()


@pytest.fixture
def case(tmp_path, monkeypatch):
    # Each part has real Parquet and a real compressed decision stream. Only
    # the already-authenticated acquisition/edition bindings are substituted.
    field = SimpleNamespace(number=True, missing=["", "-999"])
    compiled = SimpleNamespace(
        claims={"daily-max": object(), "daily-mean": object()},
        tables={"daily": SimpleNamespace(fields={"max": field, "mean": field})},
    )
    monkeypatch.setattr(stream_csv.documents, "rules_of", lambda *args: compiled)
    columns = [
        "claim_id",
        "unit_ref",
        "verdict",
        "reported.daily.max",
        "reported.daily.mean",
        "reported.other.none",
    ]
    contract = {"tables": [], "claims": [], "publication": {"csv_columns": columns}}
    inputs = [
        [("-cmd/day", "-0.50", "1.20", "SAT", "UNSAT"), ("a/day", "-999", "", "UNKNOWN", "UNAVAILABLE")],
        [("z/day", "0002.00", "-3", "UNSAT", "SAT")],
    ]
    paths = {}
    records = []
    parts = []
    for i, group in enumerate(inputs):
        daily = tmp_path / f"daily-{i}.parquet"
        pq.write_table(
            pa.table(
                {"unit": [x[0] for x in group], "mean": [x[1] for x in group], "max": [x[2] for x in group]}
            ),
            daily,
        )
        daily_sha = _sha(daily.read_bytes())
        logical = b"".join(
            _answer(unit, claim, verdict)
            for unit, _, _, vmax, vmean in group
            for claim, verdict in (("daily-max", vmax), ("daily-mean", vmean))
        )
        artifact = tmp_path / f"decisions-{i}.zst"
        with pa.output_stream(str(artifact), compression="zstd") as output:
            output.write(logical)
        artifact_sha = _sha(artifact.read_bytes())
        paths.update({daily_sha: daily, artifact_sha: artifact})
        parts.append(
            SimpleNamespace(part=SimpleNamespace(units=len(group), first=group[0][0], last=group[-1][0]))
        )
        records.append(
            (
                {"readers": [{"daily": daily_sha}]},
                {"artifact": {"sha256": artifact_sha}, "decision_sha256": _sha(logical)},
            )
        )
    edition = SimpleNamespace(parts=tuple(parts), units=sum(map(len, inputs)))
    monkeypatch.setattr(stream_csv, "retained_edition", lambda *args: edition)
    monkeypatch.setattr(stream_csv, "_raw", lambda store, sha: paths[sha])
    monkeypatch.setattr(stream_csv.stream_decisions, "_records", lambda *args: iter(records))
    return SimpleNamespace(
        contract=contract, inputs=inputs, field=field, paths=paths, records=records, edition=edition
    )


def _pieces(case):
    return b"".join(
        stream_csv.pieces(
            None,
            case.contract,
            {"results_started": "a", "stream_results": "b"},
            deadline=time.monotonic() + 30,
        )
    )


def test_csv_matches_canonical_publication_across_parts(case):
    rows = []
    for claim, index in (("daily-max", 2), ("daily-mean", 1)):
        for group in case.inputs:
            for item in group:
                unit, mean, maximum, vmax, vmean = item
                rows.append(
                    {
                        "claim_id": claim,
                        "unit_ref": unit,
                        "verdict": vmax if claim == "daily-max" else vmean,
                        "reported.daily.max": rules._entry(case.field, maximum)["value"]
                        if index == 2
                        else "not used",
                        "reported.daily.mean": rules._entry(case.field, mean)["value"]
                        if index == 1
                        else "not used",
                    }
                )
    expected = publication.build_evidence_csv(rows, case.contract["publication"]["csv_columns"])
    actual = _pieces(case)
    assert actual == expected
    assert b"'-cmd/day" in actual
    assert b"-1/2" in actual and b"6/5" in actual
    assert b"unavailable" in actual and b"not used" in actual
    descriptor = stream_csv.descriptor(
        None, case.contract, {"results_started": "a", "stream_results": "b"}, deadline=time.monotonic() + 30
    )
    assert descriptor == {"sha256": _sha(expected), "bytes": len(expected)}


def test_unknown_column_refused(case):
    case.contract["publication"]["csv_columns"].append("recomputed.missing")
    with pytest.raises(ValidationError) as error:
        _pieces(case)
    assert error.value.code == "csv_column_unknown"


@pytest.mark.parametrize(
    "damage",
    ["changed_answer", "missing_answer", "extra_answer", "missing_newline", "wrong_unit", "wrong_claim"],
)
def test_decision_damage_refused(case, damage):
    result = case.records[0][1]
    path = case.paths[result["artifact"]["sha256"]]
    with pa.input_stream(str(path), compression="zstd") as source:
        original = source.read()
    if damage == "changed_answer":
        altered = original.replace(b"\tSAT\t", b"\tUNSAT\t", 1)
    elif damage == "missing_answer":
        altered = original.split(b"\n", 1)[1]
    elif damage == "extra_answer":
        altered = original + _answer("z/day", "daily-max", "SAT")
    elif damage == "missing_newline":
        altered = original[:-1]
    elif damage == "wrong_unit":
        altered = original.replace(b"-cmd/day", b"bad/day", 1)
    else:
        altered = original.replace(b"daily-max", b"daily-mean", 1)
    with pa.output_stream(str(path), compression="zstd") as output:
        output.write(altered)
    # For structural faults, even a rebound logical/physical digest must fail.
    if damage != "changed_answer":
        result["decision_sha256"] = _sha(altered)
    new_sha = _sha(path.read_bytes())
    case.paths[new_sha] = path
    result["artifact"]["sha256"] = new_sha
    with pytest.raises(ValidationError):
        _pieces(case)


def test_expired_deadline_refused(case):
    with pytest.raises(ValidationError):
        list(
            stream_csv.pieces(
                None,
                case.contract,
                {"results_started": "a", "stream_results": "b"},
                deadline=time.monotonic() - 1,
            )
        )


@pytest.mark.parametrize("damage", ["schema", "reordered", "missing_row", "extra_row", "changed_value"])
def test_daily_damage_refused(case, damage):
    agreement = case.records[0][0]
    daily_sha = agreement["readers"][0]["daily"]
    path = case.paths[daily_sha]
    table = pq.read_table(path)
    if damage == "schema":
        table = table.rename_columns(["unit", "mean", "unexpected"])
    elif damage == "reordered":
        table = table.take(pa.array([1, 0]))
    elif damage == "missing_row":
        table = table.slice(0, 1)
    elif damage == "extra_row":
        table = pa.concat_tables([table, table.slice(1, 1)])
    else:
        table = table.set_column(1, "mean", pa.array(["99", "-999"]))
    pq.write_table(table, path)
    if damage != "changed_value":
        # Structural errors remain errors even if upstream identity is rebound.
        new_sha = _sha(path.read_bytes())
        case.paths[new_sha] = path
        agreement["readers"][0]["daily"] = new_sha
    with pytest.raises(ValidationError):
        _pieces(case)


def test_transient_daily_path_substitution_is_refused(case, monkeypatch, tmp_path):
    """A matching-key impostor cannot be hidden by restoring the original path."""
    import os

    daily_sha = case.records[0][0]["readers"][0]["daily"]
    path = case.paths[daily_sha]
    original = path.read_bytes()
    impostor = tmp_path / "impostor.parquet"
    table = pq.read_table(path)
    table = table.set_column(2, "max", pa.array(["99", ""]))
    pq.write_table(table, impostor)
    assert impostor.read_bytes() != original
    parked = tmp_path / "parked.parquet"
    actual_open = pq.ParquetFile
    swaps = []

    def swap_around_open(*args, **kwargs):
        if not swaps:
            swaps.append(True)
            os.replace(path, parked)
            os.replace(impostor, path)
            try:
                return actual_open(*args, **kwargs)
            finally:
                os.replace(path, impostor)
                os.replace(parked, path)
        return actual_open(*args, **kwargs)

    monkeypatch.setattr(pq, "ParquetFile", swap_around_open)
    with pytest.raises(ValidationError):
        _pieces(case)
    assert swaps and path.read_bytes() == original


def test_multibatch_csv_matches_publication_oracle(case, tmp_path):
    units = [f"-site/{n:05d}" for n in range(8200)]
    means = ["-0.50" if n % 2 else "0002.00" for n in range(len(units))]
    maxima = ["1.20" if n % 2 else "-3" for n in range(len(units))]
    path = tmp_path / "multibatch.parquet"
    pq.write_table(pa.table({"unit": units, "mean": means, "max": maxima}), path)
    daily_sha = _sha(path.read_bytes())
    logical = b"".join(_answer(unit, claim, "SAT") for unit in units for claim in ("daily-max", "daily-mean"))
    artifact = tmp_path / "multibatch.zst"
    with pa.output_stream(str(artifact), compression="zstd") as output:
        output.write(logical)
    artifact_sha = _sha(artifact.read_bytes())
    case.paths.update({daily_sha: path, artifact_sha: artifact})
    case.records[:] = [
        (
            {"readers": [{"daily": daily_sha}]},
            {"artifact": {"sha256": artifact_sha}, "decision_sha256": _sha(logical)},
        )
    ]
    case.edition.parts = (
        SimpleNamespace(part=SimpleNamespace(units=len(units), first=units[0], last=units[-1])),
    )
    case.edition.units = len(units)
    rows = []
    for claim in ("daily-max", "daily-mean"):
        for unit, mean, maximum in zip(units, means, maxima, strict=True):
            rows.append(
                {
                    "claim_id": claim,
                    "unit_ref": unit,
                    "verdict": "SAT",
                    "reported.daily.max": rules._entry(case.field, maximum)["value"]
                    if claim == "daily-max"
                    else "not used",
                    "reported.daily.mean": rules._entry(case.field, mean)["value"]
                    if claim == "daily-mean"
                    else "not used",
                }
            )
    assert _pieces(case) == publication.build_evidence_csv(rows, case.contract["publication"]["csv_columns"])
