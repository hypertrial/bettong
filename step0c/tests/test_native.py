"""Regression tests for the native independent reader and batch replay."""

import json
import shutil

import pyarrow as pa
import pytest

import bettong_native
from test_damage import answers, run
from test_stream import stream_fixture, write_ipc


NAMES = ("frame", "daily", "hourly")


def provider(tables, batch_size=3):
    by_name = dict(zip(NAMES, tables))

    def read(name):
        table = by_name[name]
        return pa.RecordBatchReader.from_batches(table.schema, table.to_batches(max_chunksize=batch_size))

    return read


def test_native_matches_proof_and_attests_without_changing_output(tmp_path):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)
    out = tmp_path / "native"
    assert bettong_native.process(
        columns=first, plan_path=plan, output=out, provider=provider(tables), expected=None
    ) == root
    assert (out / "proof.json").read_bytes() == (legacy / "proof.json").read_bytes()
    assert answers(out) == answers(legacy)
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    assert bettong_native.process(first, plan, out, provider(tables), root) == root
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before
    with pytest.raises(ValueError, match="untrusted_proof"):
        bettong_native.process(first, plan, out, provider(tables), "0" * 64)
    assert bettong_native.process(first, plan, out, provider(tables), root) == root


def test_native_pipe_and_incremental_agree_across_chunks(tmp_path):
    def irregular(table):
        # One gap, one repeated key, and both limits of the signed decimal profile.
        rows = table.slice(0, 96).to_pylist()
        rows[47]["hour"] = "22"
        for row in rows[48:72]:
            row["value"] = "-9999999999999999.9"
        for row in rows[72:]:
            row["value"] = "9999999999999999.9"
        del rows[12]
        return pa.concat_tables([pa.Table.from_pylist(rows, schema=table.schema), table.slice(96)])

    # Cross the 4096-unit, 8192-pair and 65536-hour logical leaf boundaries.
    first, plan, legacy, root, tables = stream_fixture(tmp_path, units=4097, change_hourly=irregular)
    expected = answers(legacy)
    records = [line.split(b"\t") for line in expected.splitlines()]
    assert len(records) == 8194
    assert [row[2:4] for row in records[:8]] == (
        [[b"UNKNOWN", b"unexpected_records"]] * 2
        + [[b"UNKNOWN", b"repeated_key"]] * 2
        + [[b"UNSAT", b""]] * 4
    )
    assert [row[2] for row in records[-2:]] == [b"SAT", b"SAT"]
    native, pipe = tmp_path / "native", tmp_path / "pipe"
    assert bettong_native.process(first, plan, native, provider(tables, 997), None) == root
    assert bettong_native.process(first, plan, native, provider(tables, 4095), root) == root
    ipc = write_ipc(tmp_path / "input.ipc", tables)
    assert run("stream-decide", first, plan, pipe, ipc).stdout.strip() == root
    for out in (native, pipe):
        assert (out / "proof.json").read_bytes() == (legacy / "proof.json").read_bytes()
        assert answers(out) == expected
        assert run("stream-replay", first, plan, out, root).stdout.strip() == root

    # Check both offsets and payload bytes after the first full hourly leaf.
    hourly = tables[2]
    values = hourly.column("value").to_pylist()
    assert values[65536] == "1.0"
    for replacement in ("01.0", "2.0"):
        values[65536] = replacement
        changed = [*tables[:2], hourly.set_column(2, "value", pa.array(values))]
        bad = tmp_path / "bad"
        with pytest.raises(ValueError, match="reader_disagreement"):
            bettong_native.process(first, plan, bad, provider(changed, 997), None)
        assert not bad.exists()
        with pytest.raises(ValueError, match="reader_disagreement"):
            bettong_native.process(first, plan, native, provider(changed, 997), root)


@pytest.mark.parametrize("damage,code", [
    ("spelling", "reader_disagreement"),
    ("ordering", "reader_disagreement"),
    ("truncated", "missing_reader_rows"),
    ("extra", "extra_reader_rows"),
    ("null", "null_cell"),
    ("schema", "ipc_schema_mismatch"),
])
def test_native_rejects_reader_damage_and_recovers(tmp_path, damage, code):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)
    changed = list(tables)
    hourly = changed[2]
    if damage in ("spelling", "null"):
        values = hourly.column("value").to_pylist()
        values[0] = "1.00" if damage == "spelling" else None
        changed[2] = hourly.set_column(2, "value", pa.array(values, type=pa.string()))
    elif damage == "ordering":
        changed[0] = changed[0].take(pa.array([1, 0]))
    elif damage == "truncated":
        changed[2] = hourly.slice(0, hourly.num_rows - 1)
    elif damage == "extra":
        changed[2] = pa.concat_tables([hourly, hourly.slice(0, 1)])
    else:
        changed[2] = hourly.select(["hour", "unit", "value", "flag"])
    bad = tmp_path / "bad"
    with pytest.raises(ValueError, match=code):
        bettong_native.process(first, plan, bad, provider(changed), None)
    assert not bad.exists()
    with pytest.raises(ValueError, match=code):
        bettong_native.process(first, plan, legacy, provider(changed), root)
    assert bettong_native.process(first, plan, legacy, provider(tables), root) == root


def test_native_provider_failure_does_not_poison_later_tasks(tmp_path):
    first, plan, out, root, tables = stream_fixture(tmp_path)

    def broken(name):
        if name == "daily":
            raise RuntimeError("reader failed")
        return provider(tables)(name)

    with pytest.raises(ValueError, match="reader failed"):
        bettong_native.process(first, plan, out, broken, root)
    assert bettong_native.process(first, plan, out, provider(tables), root) == root


def test_native_failure_after_last_row_is_not_end_of_stream(tmp_path):
    first, plan, legacy, root, tables = stream_fixture(tmp_path)

    def failed_batches():
        yield from tables[2].to_batches()
        raise RuntimeError("late reader error")

    def broken(name):
        if name == "hourly":
            return pa.RecordBatchReader.from_batches(tables[2].schema, failed_batches())
        return provider(tables)(name)

    out = tmp_path / "bad"
    with pytest.raises(ValueError, match="late reader error"):
        bettong_native.process(first, plan, out, broken, None)
    assert not out.exists()
    with pytest.raises(ValueError, match="late reader error"):
        bettong_native.process(first, plan, legacy, broken, root)
    assert bettong_native.process(first, plan, legacy, provider(tables), root) == root


def batch(parts, entries, ok=True):
    return run("batch-replay", parts, json.dumps(entries, separators=(",", ":")), ok=ok)


def make_part(tmp_path, index):
    tag = f"{index:06}"
    source = tmp_path / tag
    source.mkdir()
    first, plan, out, root, _ = stream_fixture(source, start=index, part=tag)
    part = tmp_path / "parts" / tag
    part.mkdir(parents=True)
    shutil.copytree(first, part / "columns")
    shutil.copy2(plan, part / "plan.json")
    shutil.copytree(out, part / "result")
    return {"id": tag, "root": root}


def test_batch_replay_roots_and_failure_recovery(tmp_path):
    parts = tmp_path / "parts"
    entry, second = make_part(tmp_path, 0), make_part(tmp_path, 1)
    root = entry["root"]
    assert root != second["root"]
    for order in ([entry, second], [second, entry]):
        assert batch(parts, order).stdout.splitlines() == [item["root"] for item in order]
    failure = batch(parts, [entry, {**second, "root": root}], ok=False)
    assert "untrusted_proof" in failure.stderr
    assert failure.stdout.splitlines() == [root]
    assert "untrusted_proof" in batch(parts, [{**entry, "root": "0" * 64}], ok=False).stderr
    assert batch(parts, [entry]).stdout.strip() == root
    (parts / entry["id"] / "result" / "proof.json").write_bytes(b"{}")
    assert "untrusted_proof" in batch(parts, [entry], ok=False).stderr


@pytest.mark.parametrize("entries,code", [
    ([], "invalid_batch_size"),
    ([{"id": "1", "root": "a" * 64}], "invalid_part_id"),
    ([{"id": "../001", "root": "a" * 64}], "invalid_part_id"),
    ([{"id": "000001", "root": "A" * 64}], "invalid_root"),
    ([{"id": "000001", "root": "a" * 63}], "invalid_root"),
    ([{"id": "000001"}], "invalid_root"),
])
def test_batch_replay_rejects_invalid_entries(tmp_path, entries, code):
    assert code in batch(tmp_path, entries, ok=False).stderr


def test_batch_replay_rejects_duplicate_parts(tmp_path):
    entry = make_part(tmp_path, 0)
    assert "duplicate_part_id" in batch(tmp_path / "parts", [entry, entry], ok=False).stderr
