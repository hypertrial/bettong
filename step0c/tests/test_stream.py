"""Synthetic regression coverage for the concatenated Arrow IPC interface."""

import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from test_damage import canonical, fixture, run, sha


def ipc_stream(table):
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def write_ipc(path, tables):
    path.write_bytes(b"".join(ipc_stream(table) for table in tables))
    return path


def stream_fixture(tmp_path, *, units=1, start=0, part="p0", change_hourly=None):
    first, second, plan, _, _ = fixture(tmp_path, units=units, start=start, part=part)
    data = json.loads(plan.read_bytes())
    if change_hourly is not None:
        hourly = change_hourly(pq.read_table(first / "hourly.parquet"))
        data["hourly"] = hourly.num_rows
        for directory in (first, second):
            pq.write_table(hourly, directory / "hourly.parquet")
    sources = {f"{name}.parquet": sha((first / f"{name}.parquet").read_bytes())
               for name in ("daily", "hourly")}
    for directory in (first, second):
        (directory / "source.json").write_bytes(canonical(sources))
    data["sources"] = sources
    plan.write_bytes(canonical(data))
    legacy = tmp_path / "legacy"
    root = run("decide", first, second, plan, legacy).stdout.strip()
    run("replay", first, legacy, plan, root)
    tables = [pq.read_table(second / f"{name}.parquet") for name in ("frame", "daily", "hourly")]
    return first, plan, legacy, root, tables


def assert_rejected(first, plan, legacy, root, ipc, out):
    run("stream-decide", first, plan, out, ipc, ok=False)
    run("stream-attest", first, plan, legacy, ipc, root, ok=False)


def test_stream_matches_legacy_decide_and_replay(tmp_path):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)
    ipc = write_ipc(tmp_path / "input.ipc", tables)
    out = tmp_path / "stream-output"
    assert run("stream-decide", first, plan, out, ipc).stdout.strip() == root
    run("replay", first, out, plan, root)
    run("stream-attest", first, plan, out, ipc, root)
    run("stream-attest", first, plan, legacy, ipc, root)
    run("stream-attest", first, plan, out, ipc, "0" * 64, ok=False)


@pytest.mark.parametrize("damage", ["empty", "partial_frame", "frame_only", "partial_hourly"])
def test_incomplete_streams_rejected(tmp_path, damage):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)
    frame, daily, hourly = [ipc_stream(table) for table in tables]
    contents = {
        "empty": b"",
        "partial_frame": frame[:len(frame) // 2],
        "frame_only": frame,
        "partial_hourly": frame + daily + hourly[:len(hourly) // 2],
    }[damage]
    ipc = tmp_path / "input.ipc"
    ipc.write_bytes(contents)
    assert_rejected(first, plan, legacy, root, ipc, tmp_path / "bad-output")


@pytest.mark.parametrize("damage", ["space", "null", "type", "column_order", "stream_order", "frame_pair_order"])
def test_malformed_or_disagreeing_stream_rejected(tmp_path, damage):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)
    frame, daily, hourly = tables
    if damage in ("space", "null"):
        values = hourly.column("value").to_pylist()
        values[0] = values[0] + " " if damage == "space" else None
        hourly = hourly.set_column(2, "value", pa.array(values, type=pa.string()))
    elif damage == "type":
        hourly = hourly.set_column(1, "hour", pa.array(range(hourly.num_rows), type=pa.int64()))
    elif damage == "column_order":
        hourly = hourly.select(["hour", "unit", "value", "flag"])
    elif damage == "frame_pair_order":
        frame = frame.take(pa.array([1, 0]))
    tables = [frame, hourly, daily] if damage == "stream_order" else [frame, daily, hourly]
    ipc = write_ipc(tmp_path / "input.ipc", tables)
    assert_rejected(first, plan, legacy, root, ipc, tmp_path / "bad-output")


@pytest.mark.parametrize("name", ["daily", "hourly"])
def test_changed_first_source_rejected(tmp_path, name):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)
    ipc = write_ipc(tmp_path / "input.ipc", tables)
    path = first / f"{name}.parquet"
    # Preserve every logical row while changing the source file bytes. This
    # checks the source binding independently of reader disagreement.
    before = path.read_bytes()
    pq.write_table(pq.read_table(path), path, compression="NONE")
    assert path.read_bytes() != before
    assert_rejected(first, plan, legacy, root, ipc, tmp_path / "bad-output")


def test_stream_replay(tmp_path):
    first, plan, out, root, _ = stream_fixture(tmp_path)
    assert run("stream-replay", first, plan, out, root).stdout.strip() == root
    assert "untrusted_proof" in run("stream-replay", first, plan, out, "0" * 64, ok=False).stderr


@pytest.mark.parametrize("damage,code", [
    ("missing_eos", "incomplete_ipc"), ("trailing", "extra_ipc"),
    ("missing_row", "missing_reader_rows"), ("extra_row", "extra_reader_rows"),
    ("null", "null_cell"),
])
def test_stream_refusal_codes(tmp_path, damage, code):
    first, plan, out, root, tables = stream_fixture(tmp_path)
    if damage == "missing_row":
        tables[2] = tables[2].slice(0, tables[2].num_rows - 1)
    elif damage == "extra_row":
        tables[2] = pa.concat_tables([tables[2], tables[2].slice(0, 1)])
    elif damage == "null":
        values = tables[2].column("value").to_pylist()
        values[0] = None
        tables[2] = tables[2].set_column(2, "value", pa.array(values, type=pa.string()))
    ipc = write_ipc(tmp_path / "input.ipc", tables)
    if damage == "missing_eos":
        ipc.write_bytes(ipc.read_bytes()[:-8])
    elif damage == "trailing":
        ipc.write_bytes(ipc.read_bytes() + b"x")
    assert code in run("stream-attest", first, plan, out, ipc, root, ok=False).stderr
    assert code in run("stream-decide", first, plan, tmp_path / "bad", ipc, ok=False).stderr


def test_snapshot_profile_limit(tmp_path):
    first, plan, out, root, _ = stream_fixture(tmp_path)
    data = json.loads(plan.read_bytes())
    data["units"] = 100001
    plan.write_bytes(canonical(data))
    assert "outside_snapshot_profile" in run("stream-replay", first, plan, out, root, ok=False).stderr


@pytest.mark.parametrize("damage,code", [
    ("binding", "binding_mismatch"), ("proof", "proof_mismatch"),
    ("decision", "decision_mismatch"),
])
def test_stream_replay_damage_codes(tmp_path, damage, code):
    from test_damage import answers, set_answers

    first, plan, out, root, tables = stream_fixture(tmp_path)
    ipc = write_ipc(tmp_path / "input.ipc", tables)
    if damage in ("binding", "proof"):
        path = out / "proof.json"
        proof = json.loads(path.read_bytes())
        if damage == "binding":
            proof["inputs"][0] = "0" * 64
        else:
            proof["results"]["pairs"] += 1
        path.write_bytes(canonical(proof))
        root = sha(path.read_bytes())
    else:
        data = answers(out)
        set_answers(out, b"X" + data[1:])
    assert code in run("stream-replay", first, plan, out, root, ok=False).stderr
    assert code in run("stream-attest", first, plan, out, ipc, root, ok=False).stderr
