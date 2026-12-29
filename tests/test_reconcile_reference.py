"""Tests for the independent delimited-table reader."""

import pytest

from bettong.reconcile_reference import read_table


def test_records_quotes_and_whitespace() -> None:
    raw = b'first,second,third\r\n"a\r\nb","say ""hi""",\r x, y ,z\n'
    assert read_table(raw, ",") == [
        ["first", "second", "third"],
        ["a\r\nb", 'say "hi"', ""],
        [" x", " y ", "z"],
    ]
    assert read_table('α\tβ\n""\tx'.encode(), "\t") == [["α", "β"], ["", "x"]]
    assert read_table(b"a,b", ",") == [["a", "b"]]


@pytest.mark.parametrize(
    ("raw", "delimiter"),
    [
        (b"", ","),
        (b"\xef\xbb\xbfa", ","),
        (b"\xff", ","),
        (b"a\x00b", ","),
        (b"a", ";"),
        (b"a\n\n", ","),
        (b"\na", ","),
        (b"a,\n", ","),
        (b",b\n", ","),
        (b'a,""\n', ","),
        (b"a,a\n", ","),
        (b"a,b\na,b\n", ","),
        (b"a,b\nx\n", ","),
        (b'a\n"x', ","),
        (b'a\nx"y', ","),
        (b'a\n"x"y', ","),
        (b'a\n"x""', ","),
    ],
)
def test_rejections(raw: bytes, delimiter: str) -> None:
    with pytest.raises(ValueError) as error:
        read_table(raw, delimiter)
    assert str(error.value) == ""


def test_field_and_raw_size_limits() -> None:
    assert len(read_table(b"a\n" + b"x" * 65_536, ",")[1][0]) == 65_536
    with pytest.raises(ValueError):
        read_table(b"a\n" + b"x" * 65_537, ",")
    with pytest.raises(ValueError):
        read_table(b"x" * (2 * 1024 * 1024 + 1), ",")


def test_record_field_and_cell_limits() -> None:
    assert len(read_table(b"a\n" + b"x\n" * 10_000, ",")) == 10_001
    with pytest.raises(ValueError):
        read_table(b"a\n" + b"x\n" * 10_001, ",")
    header = ",".join(f"c{i}" for i in range(64))
    assert len(read_table(header.encode(), ",")[0]) == 64
    with pytest.raises(ValueError):
        read_table((header + ",extra").encode(), ",")
    header = ",".join(f"c{i}" for i in range(10))
    data = ",".join("x" for _ in range(10))
    assert len(read_table((header + "\n" + (data + "\n") * 9999).encode(), ",")) == 10_000
    with pytest.raises(ValueError):
        read_table((header + "\n" + (data + "\n") * 10_000).encode(), ",")
