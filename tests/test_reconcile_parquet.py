import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong.reconcile_parquet import read_rows


def export(columns, rows, group_size=2, **overrides):
    table = pa.Table.from_arrays(
        [pa.array([row[i] for row in rows], type=pa.string()) for i in range(len(columns))], names=columns
    )
    sink = pa.BufferOutputStream()
    options = dict(
        row_group_size=group_size,
        version="2.6",
        compression="NONE",
        use_dictionary=False,
        write_statistics=False,
        data_page_version="1.0",
        store_schema=False,
    )
    options.update(overrides)
    pq.write_table(table, sink, **options)
    return sink.getvalue().to_pybytes()


def test_multiple_groups_and_exact_large_integer_text():
    columns = ["group", "id", "value"]
    rows = [["a", "one", "18446744073709551615"], ["a", "two", "-999999999999999999999"], ["b", "三", "0"]]
    assert read_rows(export(columns, rows), columns, rows, 2) == rows


def test_empty():
    assert read_rows(export(["x"], []), ["x"], [], 2) == []


@pytest.mark.parametrize("change", ["bytes", "compression", "dictionary", "statistics", "rows", "group_size"])
def test_reject_noncanonical(change):
    columns, rows = ["id", "value"], [["a", "1"], ["b", "2"], ["c", "3"]]
    raw = export(columns, rows)
    if change == "bytes":
        raw = raw[:-1] + bytes([raw[-1] ^ 1])
    if change == "compression":
        raw = export(columns, rows, compression="snappy")
    if change == "dictionary":
        raw = export(columns, rows, use_dictionary=True)
    if change == "statistics":
        raw = export(columns, rows, write_statistics=True)
    if change == "rows":
        rows = [["a", "1"], ["b", "2"], ["c", "4"]]
    with pytest.raises(ValueError):
        read_rows(raw, columns, rows, 1 if change == "group_size" else 2)


@pytest.mark.parametrize(
    ("columns", "rows", "group_size"),
    [
        ([], [], 1),
        (["x", "x"], [], 1),
        (["x.y"], [], 1),
        (["x"], [[None]], 1),
        (["x"], [["x" * 129]], 1),
        (["x"], [["\ud800"]], 1),
        (["x"], [["a", "b"]], 1),
        (["x"], [], 0),
        (["x"], [], True),
        (["x"], [["x"]] * 10001, 10000),
        (["x"], [["x"]] * 257, 1),
    ],
)
def test_invalid_reference(columns, rows, group_size):
    with pytest.raises(ValueError):
        read_rows(b"", columns, rows, group_size)


def test_reject_raw_over_limit():
    with pytest.raises(ValueError):
        read_rows(b"x" * (2 * 1024 * 1024 + 1), ["x"], [], 1)


def test_rejected_bytes_never_reach_decoder(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("decoder reached")

    monkeypatch.setattr(pq, "ParquetFile", fail)
    with pytest.raises(ValueError):
        read_rows(b"hostile", ["x"], [["a"]], 1)


@pytest.mark.parametrize(
    "table",
    [
        pa.table({"x": pa.array([None], type=pa.string())}),
        pa.table({"x": pa.array([1], type=pa.int64())}),
        pa.table({"x": pa.array([1.0], type=pa.float64())}),
        pa.table({"x": pa.array([["1"]])}),
    ],
)
def test_reject_other_physical_types_and_null(table):
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, compression="NONE")
    with pytest.raises(ValueError):
        read_rows(sink.getvalue().to_pybytes(), ["x"], [["1"]], 1)
