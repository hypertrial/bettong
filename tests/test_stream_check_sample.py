"""Actual column/decision reads on both sides of the sample integration boundary."""

import hashlib
import io
import time

import pyarrow as pa
import pytest
from test_stream_protocol import fixture_rows, write_tables

from bettong.errors import ValidationError
from bettong.stream_sample import _check_part, _lines


@pytest.mark.parametrize("change", ["none", "claim", "tail", "order", "flags", "extra", "missing"])
def test_sample_checks_both_claims_and_empty_hours(tmp_path, change):
    folder = tmp_path / "inputs"
    rows = fixture_rows()
    write_tables(folder, rows, row_group=3)
    data = [
        b"a\tdaily-max\tSAT\t\tfits\t\t\t\t\t\n",
        b"a\tdaily-mean\tSAT\t\tfits\t\t\t\t\t\n",
        b"b\tdaily-max\tUNAVAILABLE\tno_records\tundecided\tno_records\t\t\t\t\n",
        b"b\tdaily-mean\tUNAVAILABLE\tno_records\tundecided\tno_records\t\t\t\t\n",
    ]
    if change == "claim":
        data[2] = data[3]
    elif change == "tail":
        data[3] = data[3][:-1]
    elif change == "order":
        data.reverse()
    elif change == "flags":
        data[1] = data[1][:-2] + b"with_gaps\t\n"
    elif change == "extra":
        data.append(data[0])
    elif change == "missing":
        data.pop()
    artifact = tmp_path / "results.zst"
    with pa.output_stream(str(artifact), compression="zstd") as stream:
        stream.write(b"".join(data))

    def check():
        return _check_part(
            folder,
            artifact,
            2,
            "hourly",
            iter((0, 1)),
            0,
            time.monotonic() + 10,
            hashlib.sha256(),
            hashlib.sha256(),
        )

    if change == "none":
        assert check() == 2
    else:
        with pytest.raises(ValidationError):
            check()


def test_bounded_decompression_lines():
    data = b"x" * 2047 + b"\n"
    assert list(_lines(io.BytesIO(data * 128 + b"y\n"))) == [data[:-1]] * 128 + [b"y"]
    with pytest.raises(ValidationError):
        list(_lines(io.BytesIO(b"x" * 2048 + b"\n")))
    with pytest.raises(ValidationError):
        list(_lines(io.BytesIO(b"line with no LF")))
