"""Streaming engine contract: independent readers, commitments and fresh replay."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong.trees import root

ROOT = Path(__file__).resolve().parents[1]
PLAN = "a" * 64
PART = "p000001"


@pytest.fixture(scope="session")
def stream_engine() -> Path:
    configured = os.environ.get("BETTONG_STREAM_ENGINE")
    if configured:
        return Path(configured).resolve(strict=True)
    target = ROOT / "build" / "rust"
    subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--offline",
            "--release",
            "--manifest-path",
            str(ROOT / "engine" / "Cargo.toml"),
            "--target-dir",
            str(target),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return target / "release" / "bettong-engine"


COLUMNS = {
    "frame": ("unit", "claim"),
    "daily": ("unit", "mean", "max"),
    "hourly": ("unit", "hour", "value", "flag"),
}


def fixture_rows() -> dict[str, list[tuple[str, ...]]]:
    return {
        "frame": [(u, claim) for u in ("a", "b") for claim in ("daily-max", "daily-mean")],
        "daily": [("a", "1.0", "1.0"), ("b", "0.0", "0.0")],
        "hourly": [("a", f"{hour:02}", "1.0", "V") for hour in range(24)],
    }


def write_tables(directory: Path, rows: dict, *, row_group: int = 4) -> None:
    directory.mkdir()
    for name, columns in COLUMNS.items():
        schema = pa.schema([pa.field(c, pa.string(), nullable=False) for c in columns])
        data = {c: [row[i] for row in rows[name]] for i, c in enumerate(columns)}
        pq.write_table(
            pa.Table.from_pydict(data, schema=schema),
            directory / f"{name}.parquet",
            row_group_size=row_group,
            use_dictionary=False,
        )


def encoded(fields: tuple[str, ...]) -> bytes:
    result = b""
    for field in fields:
        data = field.encode("utf-8")
        result += len(data).to_bytes(4, "big") + data
    return result


def expected_root(table: str, rows: list[tuple[str, ...]]) -> str:
    records = [encoded(row) for row in rows]
    if table in ("frame", "decisions"):
        records = [records[i] + records[i + 1] for i in range(0, len(records), 2)]
    return root(f"stream/1/{PART}/{table}", records, units=table != "hourly")


def request(primary: Path, second: Path | None, operation: str, roots: dict | None = None) -> dict:
    return {
        "schema": "bettong.stream/1",
        "operation": operation,
        "plan": PLAN,
        "part": PART,
        "profile": "hourly",
        "sources": {"daily": "b" * 64, "hourly": "c" * 64},
        "units": 2,
        "rows": 24,
        "first": "a",
        "last": "b",
        "primary": str(primary),
        "second": str(second) if second is not None else None,
        "roots": roots,
    }


def invoke(engine: Path, work: Path, payload: dict) -> tuple[subprocess.CompletedProcess, Path]:
    work.mkdir()
    source, output = work / "request.json", work / "reply.json"
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    source.write_bytes(raw)
    proc = subprocess.run([str(engine), str(source), str(output)], capture_output=True, text=True)
    if proc.returncode == 0:
        assert json.loads(output.read_text())["request_sha256"] == hashlib.sha256(raw).hexdigest()
    return proc, output


def success(engine: Path, work: Path, payload: dict) -> dict:
    proc, output = invoke(engine, work, payload)
    assert proc.returncode == 0, proc.stderr
    return json.loads(output.read_text())


def refused(engine: Path, work: Path, payload: dict) -> None:
    proc, output = invoke(engine, work, payload)
    assert proc.returncode != 0
    assert not output.exists()
    error = json.loads(proc.stderr)
    assert isinstance(error.get("code"), str) and error["code"]


def test_compare_decide_and_fresh_replay_are_layout_independent(stream_engine: Path, tmp_path: Path) -> None:
    rows = fixture_rows()
    primary, second = tmp_path / "one", tmp_path / "two"
    write_tables(primary, rows, row_group=1)
    write_tables(second, rows, row_group=11)
    compared = success(stream_engine, tmp_path / "compare", request(primary, second, "compare"))
    roots = {name: expected_root(name, records) for name, records in rows.items()}
    assert compared["roots"] == roots
    assert (compared["units"], compared["rows"], compared["pairs"], compared["largest"]) == (2, 24, 4, 24)
    assert compared["decisions"] is None and compared["decision_sha256"] is None
    assert compared["counts"] == {}

    decided = success(stream_engine, tmp_path / "decide", request(primary, None, "decide", roots))
    decisions = [
        ("a", "daily-max", "SAT", "", "fits", "", "", "", "", ""),
        ("a", "daily-mean", "SAT", "", "fits", "", "", "", "", ""),
        ("b", "daily-max", "UNAVAILABLE", "no_records", "undecided", "no_records", "", "", "", ""),
        ("b", "daily-mean", "UNAVAILABLE", "no_records", "undecided", "no_records", "", "", "", ""),
    ]
    expected = b"".join(("\t".join(row) + "\n").encode() for row in decisions)
    actual = (tmp_path / "decide" / "decisions.tsv").read_bytes()
    assert actual == expected
    assert decided["decisions"] == expected_root("decisions", decisions)
    assert decided["decision_sha256"] == hashlib.sha256(expected).hexdigest()
    assert decided["roots"] == roots
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    (replay_dir / "decisions.tsv").write_bytes(expected)
    # invoke creates its work directory, so replay must use an already prepared directory.
    payload = request(second, None, "replay", roots)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    (replay_dir / "request.json").write_bytes(raw)
    proc = subprocess.run(
        [str(stream_engine), str(replay_dir / "request.json"), str(replay_dir / "reply.json")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    replayed = json.loads((replay_dir / "reply.json").read_text())
    assert replayed["roots"] == roots and replayed["decisions"] == decided["decisions"]
    assert replayed["decision_sha256"] == decided["decision_sha256"]
    assert (replay_dir / "decisions.tsv").read_bytes() == expected


@pytest.mark.parametrize("damage", ["value", "different_spelling", "frame", "missing_hour", "out_of_order"])
def test_comparison_rejects_reader_disagreement_and_bad_order(
    stream_engine: Path, tmp_path: Path, damage: str
) -> None:
    rows = fixture_rows()
    damaged = {name: list(values) for name, values in rows.items()}
    if damage == "value":
        damaged["hourly"][0] = ("a", "00", "1.1", "V")
    elif damage == "different_spelling":
        damaged["hourly"][0] = ("a", "00", "01.0", "V")
    elif damage == "frame":
        damaged["frame"][0] = ("a", "daily-mean")
    elif damage == "missing_hour":
        damaged["hourly"].pop()
    else:
        damaged["hourly"][0], damaged["hourly"][1] = damaged["hourly"][1], damaged["hourly"][0]
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", damaged)
    refused(stream_engine, tmp_path / "run", request(tmp_path / "one", tmp_path / "two", "compare"))


@pytest.mark.parametrize("case", ["wrong_root", "wrong_count", "uppercase_plan", "bad_operation", "extra"])
def test_invalid_binding_is_rejected_before_decisions(stream_engine: Path, tmp_path: Path, case: str) -> None:
    rows = fixture_rows()
    primary = tmp_path / "one"
    write_tables(primary, rows)
    roots = {name: expected_root(name, values) for name, values in rows.items()}
    payload = request(primary, None, "decide", roots)
    if case == "wrong_root":
        roots["hourly"] = "0" * 64
    elif case == "wrong_count":
        payload["rows"] = 23
    elif case == "uppercase_plan":
        payload["plan"] = "A" * 64
    elif case == "bad_operation":
        payload["operation"] = "unknown"
    else:
        payload["extra"] = True
    refused(stream_engine, tmp_path / "run", payload)
    assert not (tmp_path / "run" / "decisions.tsv").exists()


def test_replay_rejects_damaged_or_extended_decisions(stream_engine: Path, tmp_path: Path) -> None:
    rows = fixture_rows()
    primary = tmp_path / "one"
    write_tables(primary, rows)
    roots = {name: expected_root(name, values) for name, values in rows.items()}
    success(stream_engine, tmp_path / "decide", request(primary, None, "decide", roots))
    original = (tmp_path / "decide" / "decisions.tsv").read_bytes()
    for i, damaged in enumerate((original[:-1], original + b"x", original.replace(b"SAT", b"BAD", 1))):
        work = tmp_path / f"replay-{i}"
        work.mkdir()
        (work / "decisions.tsv").write_bytes(damaged)
        raw = json.dumps(
            request(primary, None, "replay", roots), sort_keys=True, separators=(",", ":")
        ).encode()
        (work / "request.json").write_bytes(raw)
        proc = subprocess.run(
            [str(stream_engine), str(work / "request.json"), str(work / "reply.json")],
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert not (work / "reply.json").exists()
        assert (work / "decisions.tsv").read_bytes() == damaged


def test_identical_unordered_readers_are_still_rejected(stream_engine: Path, tmp_path: Path) -> None:
    rows = fixture_rows()
    rows["hourly"][0], rows["hourly"][1] = rows["hourly"][1], rows["hourly"][0]
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows, row_group=11)
    refused(stream_engine, tmp_path / "run", request(tmp_path / "one", tmp_path / "two", "compare"))


@pytest.mark.parametrize(
    ("published", "value", "flag", "fields"),
    [
        ("1.1", "1.0", "V", ("SAT", "", "fits", "", "", "", "", "")),
        ("1.2", "1.0", "V", ("UNSAT", "", "fails", "", "fits", "", "fits_wider", "")),
        ("1.3", "1.0", "V", ("UNSAT", "", "fails", "", "fails", "", "", "")),
        ("1.0", "1.0", "X", ("UNKNOWN", "unlisted_code", "undecided", "unlisted_code", "", "", "", "")),
        ("1.0", "1.0", "C", ("UNKNOWN", "nothing_selected", "undecided", "nothing_selected", "", "", "", "")),
        (
            "1.0",
            "-999",
            "M",
            ("UNAVAILABLE", "nothing_selected", "undecided", "nothing_selected", "", "", "", ""),
        ),
    ],
)
def test_series_boundaries_reasons_and_wider(
    stream_engine: Path, tmp_path: Path, published: str, value: str, flag: str, fields: tuple[str, ...]
) -> None:
    rows = {
        "frame": [("a", "daily-max"), ("a", "daily-mean")],
        "daily": [("a", published, published)],
        "hourly": [("a", f"{i:012}", value, flag) for i in range(3)],
    }
    write_tables(tmp_path / "one", rows, row_group=1)
    write_tables(tmp_path / "two", rows, row_group=2)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload.update(profile="series", units=1, rows=3, last="a")
    compared = success(stream_engine, tmp_path / "compare", payload)
    roots = {name: expected_root(name, values) for name, values in rows.items()}
    assert compared["roots"] == roots
    payload.update(operation="decide", second=None, roots=roots)
    result = success(stream_engine, tmp_path / "decide", payload)
    decisions = [("a", claim, *fields) for claim in ("daily-max", "daily-mean")]
    expected = b"".join(("\t".join(row) + "\n").encode() for row in decisions)
    assert (tmp_path / "decide" / "decisions.tsv").read_bytes() == expected
    assert result["decisions"] == expected_root("decisions", decisions)
    assert result["decision_sha256"] == hashlib.sha256(expected).hexdigest()
    assert result["counts"] == {
        f"{claim}/{fields[0]}/{fields[1]}": 1 for claim in ("daily-max", "daily-mean")
    }


@pytest.mark.parametrize("damage", ["nullable", "null", "extra_column", "wrong_type"])
def test_refuses_invalid_parquet_schema_or_nulls(stream_engine: Path, tmp_path: Path, damage: str) -> None:
    rows = fixture_rows()
    primary, second = tmp_path / "one", tmp_path / "two"
    write_tables(primary, rows)
    write_tables(second, rows)
    path = second / "hourly.parquet"
    data = {c: [row[i] for row in rows["hourly"]] for i, c in enumerate(COLUMNS["hourly"])}
    if damage == "null":
        data["value"][0] = None
    if damage == "extra_column":
        data["extra"] = ["x"] * 24
    if damage == "wrong_type":
        data["value"] = [1] * 24
    fields = [
        pa.field(
            name,
            pa.int64() if damage == "wrong_type" and name == "value" else pa.string(),
            nullable=damage in ("nullable", "null"),
        )
        for name in data
    ]
    pq.write_table(pa.Table.from_pydict(data, schema=pa.schema(fields)), path)
    refused(stream_engine, tmp_path / "run", request(primary, second, "compare"))


def test_single_unit_crosses_arrow_batch_and_row_group_boundaries(
    stream_engine: Path, tmp_path: Path
) -> None:
    rows = {
        "frame": [("a", "daily-max"), ("a", "daily-mean")],
        "daily": [("a", "1.0", "1.0")],
        "hourly": [("a", f"{i:012}", "1.0", "V") for i in range(4097)],
    }
    write_tables(tmp_path / "one", rows, row_group=17)
    write_tables(tmp_path / "two", rows, row_group=4096)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload.update(profile="series", units=1, rows=4097, last="a")
    compared = success(stream_engine, tmp_path / "compare", payload)
    roots = {name: expected_root(name, values) for name, values in rows.items()}
    assert compared["roots"] == roots
    assert compared["largest"] == 4097
    payload.update(operation="decide", second=None, roots=roots)
    decided = success(stream_engine, tmp_path / "decide", payload)
    expected = [("a", claim, "SAT", "", "fits", "", "", "", "", "") for claim in ("daily-max", "daily-mean")]
    assert decided["decisions"] == expected_root("decisions", expected)
    assert (tmp_path / "decide" / "decisions.tsv").read_bytes() == b"".join(
        ("\t".join(row) + "\n").encode() for row in expected
    )


@pytest.mark.parametrize(
    ("published", "verdict", "label"), [("1.0", "SAT", "with_gaps"), ("1.2", "UNSAT", "fits_wider,with_gaps")]
)
def test_missing_filtered_values_are_bound_to_review_and_counts(
    stream_engine, tmp_path, published, verdict, label
):
    rows = fixture_rows()
    rows["hourly"][17] = ("a", "17", "-999", "M")
    rows["daily"][0] = ("a", published, published)
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows, row_group=13)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    compared = success(stream_engine, tmp_path / "compare", payload)
    payload.update(operation="decide", second=None, roots=compared["roots"])
    result = success(stream_engine, tmp_path / "decide", payload)
    lines = (tmp_path / "decide" / "decisions.tsv").read_text().splitlines()
    assert len(lines) == 4
    for row, claim in zip(lines[:2], ("daily-max", "daily-mean"), strict=True):
        assert result["counts"][f"{claim}/decided_with_gaps"] == 1
        assert row.split("\t")[2] == verdict
        assert row.split("\t")[8] == label
    assert all("with_gaps" not in row for row in lines[2:])
    payload.update(operation="replay")
    replay = tmp_path / "replay"
    replay.mkdir()
    data = ("\n".join(lines) + "\n").encode()
    (replay / "decisions.tsv").write_bytes(data)
    (replay / "request.json").write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    command = [stream_engine, replay / "request.json", replay / "reply.json"]
    subprocess.run(command, capture_output=True, check=True)
    assert json.loads((replay / "reply.json").read_bytes())["decisions"] == result["decisions"]
    (replay / "reply.json").unlink()
    (replay / "decisions.tsv").write_bytes(data.replace(b"with_gaps", b"no_gaps"))
    completed = subprocess.run(command, capture_output=True)
    assert completed.returncode != 0 and not (replay / "reply.json").exists()


@pytest.mark.parametrize("unit", [".", ".."])
@pytest.mark.parametrize("boundary", [True, False])
def test_refuse_dot_units_at_all_positions(stream_engine, tmp_path, unit, boundary):
    ids = [unit, "b"] if boundary else ["-", unit, "b"]
    rows = {
        "daily": [(item, "1.0", "1.0") for item in ids],
        "hourly": [],
        "frame": [(item, claim) for item in ids for claim in ("daily-max", "daily-mean")],
    }
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload.update(first=ids[0], last=ids[-1], units=len(ids), rows=0)
    refused(stream_engine, tmp_path / "run", payload)


@pytest.mark.parametrize("level", [1, 3, 5])
def test_compressed_decisions_replay_and_damage(stream_engine: Path, tmp_path: Path, level: int) -> None:
    rows = {
        "frame": [("widget/2023-01-19", claim) for claim in ("daily-max", "daily-mean")],
        "daily": [("widget/2023-01-19", "1.0", "1.2")],
        "hourly": [
            ("widget/2023-01-19", f"{i:02}", "" if i == 0 else "1.0", "M" if i == 0 else "V")
            for i in range(24)
        ],
    }
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows, row_group=11)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload.update(units=1, first="widget/2023-01-19", last="widget/2023-01-19", compression=level)
    comparison = success(stream_engine, tmp_path / "compare", payload)
    roots = {name: expected_root(name, values) for name, values in rows.items()}
    assert comparison["roots"] == roots
    payload.update(operation="decide", second=None, roots=roots)
    result = success(stream_engine, tmp_path / "decide", payload)
    expected_rows = [
        ("widget/2023-01-19", "daily-max", "UNSAT", "", "fails", "", "fits", "", "fits_wider,with_gaps", ""),
        ("widget/2023-01-19", "daily-mean", "SAT", "", "fits", "", "", "", "with_gaps", ""),
    ]
    expected = b"".join(("\t".join(row) + "\n").encode() for row in expected_rows)
    compressed = (tmp_path / "decide" / "decisions.tsv.zst").read_bytes()
    assert compressed[:4] == b"\x28\xb5\x2f\xfd" and compressed[4] & 4
    assert pa.decompress(compressed, decompressed_size=len(expected), codec="zstd").to_pybytes() == expected
    assert result["decisions"] == expected_root("decisions", expected_rows)
    assert result["decision_sha256"] == hashlib.sha256(expected).hexdigest()
    assert result["counts"] == {
        "daily-max/UNSAT/": 1,
        "daily-mean/SAT/": 1,
        "daily-max/decided_with_gaps": 1,
        "daily-mean/decided_with_gaps": 1,
    }
    payload["operation"] = "replay"
    variants = [
        compressed,
        compressed[:-1],
        compressed + b"x",
        compressed + compressed,
        compressed[:-1] + bytes([compressed[-1] ^ 1]),
    ]
    for i, data in enumerate(variants):
        work = tmp_path / f"replay-{i}"
        work.mkdir()
        (work / "decisions.tsv.zst").write_bytes(data)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        (work / "request.json").write_bytes(raw)
        proc = subprocess.run(
            [str(stream_engine), str(work / "request.json"), str(work / "reply.json")],
            capture_output=True,
            text=True,
        )
        if i == 0:
            assert proc.returncode == 0, proc.stderr
            reply = json.loads((work / "reply.json").read_text())
            assert reply["decisions"] == result["decisions"]
            assert reply["decision_sha256"] == result["decision_sha256"]
        else:
            assert proc.returncode != 0
            assert not (work / "reply.json").exists()
        assert (work / "decisions.tsv.zst").read_bytes() == data


@pytest.mark.parametrize("level", [0, 2, 4, 6, -1, True, "3", None])
def test_invalid_compression_refused(stream_engine: Path, tmp_path: Path, level: object) -> None:
    rows = fixture_rows()
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload["compression"] = level
    refused(stream_engine, tmp_path / "run", payload)


@pytest.mark.parametrize(
    "unit", ["S0000001/2023-01-19", "S0000001/2023-01-19-000000000001", "stress/" + "a" * 121, "a/b"]
)
def test_unit_keys_accept_valid_components(stream_engine: Path, tmp_path: Path, unit: str) -> None:
    rows = {
        "frame": [(unit, claim) for claim in ("daily-max", "daily-mean")],
        "daily": [(unit, "1.0", "1.0")],
        "hourly": [],
    }
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload.update(units=1, rows=0, first=unit, last=unit)
    reply = success(stream_engine, tmp_path / "run", payload)
    assert reply["roots"] == {name: expected_root(name, values) for name, values in rows.items()}


@pytest.mark.parametrize("unit", ["/a", "a/", "a/b/c", "../a", "a/..", "a b/c", "a/" + "b" * 127])
def test_unsafe_unit_keys_refused(stream_engine: Path, tmp_path: Path, unit: str) -> None:
    rows = {
        "frame": [(unit, claim) for claim in ("daily-max", "daily-mean")],
        "daily": [(unit, "1.0", "1.0")],
        "hourly": [],
    }
    write_tables(tmp_path / "one", rows)
    write_tables(tmp_path / "two", rows)
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload.update(units=1, rows=0, first=unit, last=unit)
    refused(stream_engine, tmp_path / "run", payload)


def test_part_id_cannot_contain_slash(stream_engine: Path, tmp_path: Path) -> None:
    write_tables(tmp_path / "one", fixture_rows())
    write_tables(tmp_path / "two", fixture_rows())
    payload = request(tmp_path / "one", tmp_path / "two", "compare")
    payload["part"] = "a/b"
    refused(stream_engine, tmp_path / "run", payload)


def test_inspection_reads_primary_without_agreement_or_decisions(stream_engine, tmp_path):
    rows = fixture_rows()
    primary = tmp_path / "one"
    write_tables(primary, rows)
    payload = request(primary, None, "inspect")
    reply = success(stream_engine, tmp_path / "inspect", payload)
    assert reply["roots"] == {name: expected_root(name, values) for name, values in rows.items()}
    assert reply["largest"] == 24
    assert reply["counts"] == {} and reply["decisions"] is None and reply["decision_sha256"] is None
    assert not (tmp_path / "inspect" / "decisions.tsv").exists()
    for i, changes in enumerate(({"second": str(primary)}, {"roots": reply["roots"]})):
        refused(stream_engine, tmp_path / f"invalid-inspect-{i}", {**payload, **changes})


def test_inspection_rejects_bad_primary_without_comparison(stream_engine, tmp_path):
    rows = fixture_rows()
    rows["hourly"][0], rows["hourly"][1] = rows["hourly"][1], rows["hourly"][0]
    primary = tmp_path / "one"
    write_tables(primary, rows)
    refused(stream_engine, tmp_path / "inspect", request(primary, None, "inspect"))
    assert not (tmp_path / "inspect" / "decisions.tsv").exists()


@pytest.mark.parametrize(
    "damage", ["none", "input", "proof", "decision_file", "decision_reply", "wrong_request"]
)
def test_inspect_primary_wrapper_rechecks_inputs_and_refuses_decisions(tmp_path, monkeypatch, damage):
    import time

    from bettong import stream
    from bettong.errors import ValidationError

    primary_dir = tmp_path / "primary"
    write_tables(primary_dir, fixture_rows())
    primary_dir.chmod(0o700)
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    part = stream.Part(PLAN, PART, "hourly", 2, 24, "a", "b", "b" * 64, "c" * 64)
    primary = stream.ReaderOutput(primary_dir, part.fields()["sources"])
    proof = {"digest": "proof"}
    monkeypatch.setattr(stream, "installed_proof", lambda _: dict(proof))
    roots = {name: expected_root(name, values) for name, values in fixture_rows().items()}

    def run(engine, directory, data, deadline):
        payload = json.loads(data)
        assert payload == {
            **part.fields(),
            "schema": "bettong.stream/1",
            "operation": "inspect",
            "primary": str(primary_dir),
            "second": None,
            "roots": None,
        }
        (directory / "request.json").write_bytes(data)
        (directory / "response.json").write_bytes(b"response")
        if damage == "input":
            (primary_dir / "daily.parquet").write_bytes(b"changed")
        if damage == "proof":
            proof["digest"] = "changed"
        if damage == "decision_file":
            (directory / "decisions.tsv").write_bytes(b"decision")
        return {
            "schema": "bettong.stream-reply/1",
            "request_sha256": "0" * 64 if damage == "wrong_request" else hashlib.sha256(data).hexdigest(),
            "plan": PLAN,
            "roots": roots,
            "units": 2,
            "rows": 24,
            "pairs": 4,
            "largest": 24,
            "decisions": "f" * 64 if damage == "decision_reply" else None,
            "decision_sha256": None,
            "counts": {},
        }

    monkeypatch.setattr(stream, "_run", run)
    if damage == "none":
        assert stream.inspect_primary(object(), part, primary, work, deadline=time.monotonic() + 30) == (
            roots,
            24,
        )
    else:
        with pytest.raises(ValidationError):
            stream.inspect_primary(object(), part, primary, work, deadline=time.monotonic() + 30)
