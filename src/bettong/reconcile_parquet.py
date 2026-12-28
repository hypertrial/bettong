"""Read only canonical Parquet exports reproducible from agreed text rows.

This is not a general Parquet reader. The exact encoding depends on the installed
PyArrow writer. Foreign versions or writer settings may produce different bytes
and are rejected. Both projections use the same underlying Arrow decoder.
"""

import pyarrow as pa
import pyarrow.parquet as pq

_MAX_BYTES = 2 * 1024 * 1024
_MAX_TEXT_BYTES = 8 * 1024 * 1024


def read_rows(raw: bytes, columns: list[str], reference: list[list[str]], group_size: int) -> list[list[str]]:
    """Regenerate a bounded text-only export before decoding and comparing it.

    Columns must be unique flat names. Files must exactly match the installed
    PyArrow writer using uncompressed, plain-encoded UTF-8 strings, no statistics
    or stored Arrow schema, Parquet 2.6 and data page format 1.0. Reject anything
    else with ValueError. Row groups and column chunks are also bounded.
    """
    if (
        not isinstance(raw, bytes)
        or len(raw) > _MAX_BYTES
        or not isinstance(columns, list)
        or not columns
        or len(columns) > 1000
        or not isinstance(reference, list)
        or len(reference) > 10_000
        or len(reference) * len(columns) > 100_000
        or type(group_size) is not int
        or not 1 <= group_size <= 10_000
    ):
        raise ValueError("invalid input size")
    groups = max(1, (len(reference) + group_size - 1) // group_size)
    if groups > 256 or groups * len(columns) > 10_000:
        raise ValueError("too many row groups or column chunks")
    if any(not isinstance(c, str) or not c or len(c) > 128 or "." in c for c in columns):
        raise ValueError("invalid column name")
    if len(set(columns)) != len(columns):
        raise ValueError("duplicate column")
    total_bytes = 0
    try:
        for name in columns:
            total_bytes += len(name.encode("utf-8"))
        for row in reference:
            if not isinstance(row, list) or len(row) != len(columns):
                raise ValueError("invalid reference row")
            for value in row:
                if not isinstance(value, str) or len(value) > 128:
                    raise ValueError("invalid reference value")
                total_bytes += len(value.encode("utf-8"))
                if total_bytes > _MAX_TEXT_BYTES:
                    raise ValueError("reference too large")
    except UnicodeEncodeError as exc:
        raise ValueError("invalid UTF-8 text") from exc
    if total_bytes > _MAX_TEXT_BYTES:
        raise ValueError("reference too large")

    try:
        arrays = [pa.array([row[i] for row in reference], type=pa.string()) for i in range(len(columns))]
        table = pa.Table.from_arrays(arrays, names=columns)
        sink = pa.BufferOutputStream()
        pq.write_table(
            table,
            sink,
            row_group_size=group_size,
            version="2.6",
            compression="NONE",
            use_dictionary=False,
            write_statistics=False,
            data_page_version="1.0",
            store_schema=False,
        )
        canonical = sink.getvalue().to_pybytes()
        if len(canonical) > _MAX_BYTES or canonical != raw:
            raise ValueError("noncanonical parquet")
        # Only the locally generated, byte-matched data reach the decoder.
        reader = pq.ParquetFile(pa.BufferReader(canonical), pre_buffer=False)
        by_group = []
        for group in range(reader.num_row_groups):
            data = reader.read_row_group(group, columns=columns, use_threads=False).to_pydict()
            by_group.extend([list(row) for row in zip(*(data[c] for c in columns), strict=True)])
        by_batch = []
        for batch in reader.iter_batches(batch_size=256, columns=columns, use_threads=False):
            data = batch.to_pydict()
            by_batch.extend([list(row) for row in zip(*(data[c] for c in columns), strict=True)])
        if by_group != reference or by_batch != reference:
            raise ValueError("parquet projection disagrees with reference")
        return by_batch
    except (pa.ArrowException, OSError, OverflowError) as exc:
        raise ValueError("invalid parquet") from exc
