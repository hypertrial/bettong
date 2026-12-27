import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

ENGINE = Path(
    os.environ.get("BETTONG_ENGINE", Path(__file__).resolve().parents[1] / "target/release/bettong-engine")
)
FIELDS = {
    "daily": ["unit", "mean", "max"],
    "hourly": ["unit", "hour", "value", "flag"],
    "frame": ["unit", "claim"],
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_table(directory, name, rows, fields=None):
    fields = fields or FIELDS[name]
    table = pa.Table.from_arrays(
        [pa.array([row[i] for row in rows], type=pa.string()) for i in range(len(fields))], names=fields
    )
    pq.write_table(table, directory / (name + ".parquet"))


def run(*args, ok=True):
    result = subprocess.run([str(ENGINE), *map(str, args)], capture_output=True, text=True)
    assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
    return result


def fixture(tmp_path, units=1, value="1.0", published="1.0", flag="V"):
    names = [f"u{i:05}" for i in range(units)]
    daily = [(u, published, published) for u in names]
    hourly = [(u, f"{i:02}", value, flag) for u in names for i in range(24)]
    frame = [(u, claim) for u in names for claim in ("daily-max", "daily-mean")]
    sources = {"daily.csv": "a" * 64, "hourly.csv": "b" * 64}
    for reader in ("first", "second"):
        d = tmp_path / reader
        d.mkdir()
        for name, rows in [("daily", daily), ("hourly", hourly), ("frame", frame)]:
            write_table(d, name, rows)
        (d / "source.json").write_bytes(canonical(sources))
    plan = {
        "schema": "bettong.step0/1",
        "part": "p0",
        "contract": "c" * 64,
        "sources": sources,
        "units": units,
        "hourly": len(hourly),
        "first": names[0],
        "last": names[-1],
        "population": sha("".join(u + "\n" for u in names).encode()),
        "history": {"parent": "d" * 64},
    }
    plan_path = tmp_path / "plan.json"
    plan_path.write_bytes(canonical(plan))
    out = tmp_path / "out"
    root = run("decide", tmp_path / "first", tmp_path / "second", plan_path, out).stdout.strip()
    assert root == sha((out / "proof.json").read_bytes())
    return tmp_path / "first", tmp_path / "second", plan_path, out, root


def answers(out):
    return subprocess.run(
        ["zstd", "-q", "-d", "-c", str(out / "answers.zst")], check=True, capture_output=True
    ).stdout


def set_answers(out, data):
    encoded = subprocess.run(["zstd", "-q", "-c"], input=data, check=True, capture_output=True).stdout
    (out / "answers.zst").write_bytes(encoded)


def replay(first, second, plan, out, root, ok):
    run("replay", first, out, plan, root, ok=ok)
    run("attest", first, out, plan, root, second, ok=ok)


def test_positive_and_trusted_root(tmp_path):
    first, second, plan, out, root = fixture(tmp_path)
    replay(first, second, plan, out, root, True)
    replay(first, second, plan, out, "0" * 64, False)
    run("attest", first, out, plan, root, first, ok=False)


@pytest.mark.parametrize(
    "column,replacement", [(2, "UNSAT"), (3, "fabricated"), (4, "fails"), (8, "fits_wider")]
)
def test_mutated_decision_fields(tmp_path, column, replacement):
    first, second, plan, out, root = fixture(tmp_path)
    lines = answers(out).decode().splitlines()
    fields = lines[0].split("\t")
    fields[column] = replacement
    lines[0] = "\t".join(fields)
    set_answers(out, ("\n".join(lines) + "\n").encode())
    replay(first, second, plan, out, root, False)


@pytest.mark.parametrize("mutation", ["truncated", "extra", "proof", "forged_proof"])
def test_output_damage(tmp_path, mutation):
    first, second, plan, out, root = fixture(tmp_path)
    if mutation == "truncated":
        set_answers(out, answers(out)[:-1])
    elif mutation == "extra":
        set_answers(out, answers(out) + b"extra\n")
    else:
        proof_path = out / "proof.json"
        proof = json.loads(proof_path.read_bytes())
        proof["results"]["pairs"] += 1
        proof_path.write_bytes(canonical(proof))
        if mutation == "forged_proof":
            root = sha(proof_path.read_bytes())
    replay(first, second, plan, out, root, False)


@pytest.mark.parametrize(
    "mutation", ["source", "value", "missing_frame", "extra_column", "missing_column", "row_count"]
)
def test_input_damage(tmp_path, mutation):
    first, second, plan, out, root = fixture(tmp_path)
    if mutation == "source":
        (first / "source.json").write_bytes(b"{}")
    else:
        name = "frame" if mutation == "missing_frame" else "hourly"
        table = pq.read_table(first / (name + ".parquet"))
        if mutation == "missing_frame" or mutation == "row_count":
            table = table.slice(0, table.num_rows - 1)
        elif mutation == "value":
            rows = table.to_pylist()
            rows[0]["value"] = "2.0"
            table = pa.Table.from_pylist(rows, schema=table.schema)
        elif mutation == "extra_column":
            table = table.append_column("extra", pa.array(["x"] * table.num_rows))
        else:
            table = table.drop(["flag"])
        pq.write_table(table, first / (name + ".parquet"))
    replay(first, second, plan, out, root, False)


@pytest.mark.parametrize("mutation", ["space", "parent", "population", "contract"])
def test_plan_damage(tmp_path, mutation):
    first, second, plan, out, root = fixture(tmp_path)
    data = json.loads(plan.read_bytes())
    if mutation == "space":
        plan.write_bytes(plan.read_bytes() + b" ")
    else:
        if mutation == "parent":
            data["history"]["parent"] = "e" * 64
        else:
            data[mutation] = "e" * 64
        plan.write_bytes(canonical(data))
    replay(first, second, plan, out, root, False)


def test_chunk_order(tmp_path):
    first, second, plan, out, root = fixture(tmp_path, units=4097)
    rows = answers(out).splitlines(keepends=True)
    set_answers(out, b"".join(rows[8192:] + rows[:8192]))
    replay(first, second, plan, out, root, False)


@pytest.mark.parametrize(
    "value,published,flag,verdict,reason,review",
    [
        ("1.0", "1.1", "V", "SAT", "", ""),
        ("1.0", "1.2", "V", "UNSAT", "", "fits_wider"),
        ("1.0", "1.3", "V", "UNSAT", "", ""),
        ("", "-999", "M", "UNAVAILABLE", "missing_value", ""),
        ("1.0", "1.0", "X", "UNKNOWN", "unlisted_code", ""),
    ],
)
def test_rule_outcomes(tmp_path, value, published, flag, verdict, reason, review):
    first, second, plan, out, root = fixture(tmp_path, value=value, published=published, flag=flag)
    replay(first, second, plan, out, root, True)
    for line in answers(out).decode().splitlines():
        fields = line.split("\t")
        assert (fields[2], fields[3], fields[8]) == (verdict, reason, review)


@pytest.mark.parametrize("bad", ["1", "1.00", "nan", " 1.0", "1e4"])
def test_malformed_number_rejected(tmp_path, bad):
    first, second, plan, out, root = fixture(tmp_path)
    shutil.rmtree(out)
    for directory in (first, second):
        table = pq.read_table(directory / "hourly.parquet")
        rows = table.to_pylist()
        rows[0]["value"] = bad
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), directory / "hourly.parquet")
    run("decide", first, second, plan, out, ok=False)


def test_predecision_rejects_noncanonical_plan_bytes(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path)
    shutil.rmtree(out)
    plan.write_bytes(plan.read_bytes() + b" ")
    result = run("decide", first, second, plan, out, ok=False)
    assert "plan_mismatch" in result.stderr


def test_rejects_reader_disagreement_before_decision(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path)
    shutil.rmtree(out)
    table = pq.read_table(second / "daily.parquet")
    rows = table.to_pylist()
    rows[0]["max"] = "1.1"
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), second / "daily.parquet")
    result = run("decide", first, second, plan, out, ok=False)
    assert "reader_disagreement" in result.stderr


def rewrite_both(first, second, name, transform):
    for directory in (first, second):
        path = directory / (name + ".parquet")
        table = pq.read_table(path)
        pq.write_table(transform(table), path)


def new_decide(first, second, plan, out):
    shutil.rmtree(out)
    return run("decide", first, second, plan, out, ok=False)


def test_one_outer_space_reader_difference(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path)
    path = second / "hourly.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    rows[0]["value"] += " "
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    assert "reader_disagreement" in new_decide(first, second, plan, out).stderr


@pytest.mark.parametrize("which", ["first", "second", "both"])
def test_null_cell_rejected(tmp_path, which):
    first, second, plan, out, _ = fixture(tmp_path)
    for directory in {"first": [first], "second": [second], "both": [first, second]}[which]:
        path = directory / "hourly.parquet"
        table = pq.read_table(path)
        rows = table.to_pylist()
        rows[0]["value"] = None
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    assert "null_cell" in new_decide(first, second, plan, out).stderr


def test_equal_count_substituted_frame(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path)

    def change(table):
        rows = table.to_pylist()
        rows[1]["claim"] = "other"
        return pa.Table.from_pylist(rows, schema=table.schema)

    rewrite_both(first, second, "frame", change)
    assert "frame_pair_mismatch" in new_decide(first, second, plan, out).stderr


def test_unordered_unit(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path, units=3)

    def change(table):
        return table.take(pa.array([0, 2, 1]))

    rewrite_both(first, second, "daily", change)
    assert "orphan_or_unordered" in new_decide(first, second, plan, out).stderr


def test_extra_ordered_hourly_key(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path)

    def change(table):
        return pa.concat_tables(
            [
                table,
                pa.Table.from_pylist(
                    [{"unit": "z", "hour": "00", "value": "1.0", "flag": "V"}], schema=table.schema
                ),
            ]
        )

    rewrite_both(first, second, "hourly", change)
    data = json.loads(plan.read_bytes())
    data["hourly"] += 1
    plan.write_bytes(canonical(data))
    assert "extra_frame_or_row" in new_decide(first, second, plan, out).stderr


@pytest.mark.parametrize("case,reason", [("empty", "no_records"), ("dropped", "nothing_selected")])
def test_empty_or_all_dropped(tmp_path, case, reason):
    first, second, plan, out, _ = fixture(tmp_path)
    if case == "empty":
        rewrite_both(first, second, "hourly", lambda t: t.slice(0, 0))
        data = json.loads(plan.read_bytes())
        data["hourly"] = 0
        plan.write_bytes(canonical(data))
    else:

        def drop(table):
            rows = table.to_pylist()
            for row in rows:
                row["flag"] = "C"
            return pa.Table.from_pylist(rows, schema=table.schema)

        rewrite_both(first, second, "hourly", drop)
    shutil.rmtree(out)
    root = run("decide", first, second, plan, out).stdout.strip()
    replay(first, second, plan, out, root, True)
    for line in answers(out).decode().splitlines():
        assert line.split("\t")[2:4] == [("UNAVAILABLE" if case == "empty" else "UNKNOWN"), reason]


def test_truncated_parquet_rejected(tmp_path):
    first, second, plan, out, _ = fixture(tmp_path)
    path = first / "hourly.parquet"
    path.write_bytes(path.read_bytes()[:20])
    result = new_decide(first, second, plan, out)
    assert "Parquet" in result.stderr or "parquet" in result.stderr


def test_missing_completion_and_new_output_directory(tmp_path):
    first, second, plan, out, root = fixture(tmp_path)
    (out / "proof.json").unlink()
    result = run("replay", first, out, plan, root, ok=False)
    assert "No such file" in result.stderr
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    result = run("replay", first, fresh, plan, root, ok=False)
    assert "No such file" in result.stderr
