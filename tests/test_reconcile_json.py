"""Synthetic cases for the independent JSON row projection."""

import pytest

from bettong.reconcile_json import read_rows


def test_projection_and_number_spelling() -> None:
    raw = b'{"outer":{"rows":[{"id":" a ","value":-1.20e+03},{"id":"b","value":" 4 "}]}}'
    assert read_rows(raw, False, ["outer", "rows"], ["id", "value"]) == [
        [" a ", "-1.20e+03"],
        ["b", " 4 "],
    ]
    assert read_rows(b'{"id":"\\ud83d\\ude00","v":0}\r\n{"id":"x","v":1}\n', True, [], ["id", "v"]) == [
        ["😀", "0"],
        ["x", "1"],
    ]
    assert read_rows(b"[]", False, [], ["x"]) == []


@pytest.mark.parametrize(
    "raw, lines, path, columns",
    [
        (b"", False, [], ["x"]),
        (b"\n", True, [], ["x"]),
        (b"{}\n\n{}", True, [], ["x"]),
        (b"{}", True, ["x"], ["x"]),
        (b"[]", False, ["x"] * 9, ["x"]),
        (b"[]", False, [], []),
        (b"{}", False, [], ["x"]),
        (b"[1]", False, [], ["x"]),
        (b"[{}]", False, [], ["x"]),
        (b'[{"x":null}]', False, [], ["x"]),
        (b'[{"x":true}]', False, [], ["x"]),
        (b'[{"x":[]}]', False, [], ["x"]),
        (b'[{"x":1,"y":2}]', False, [], ["x", "y"]),
        (b'[{"x":"ok","other":{"a":1,"a":2}}]', False, [], ["x"]),
        (b'[{"x":"\\ud800"}]', False, [], ["x"]),
        (b'[{"x":"\\udc00"}]', False, [], ["x"]),
        (b'[{"x":"\\u0000"}]', False, [], ["x"]),
        (b"\xef\xbb\xbf[]", False, [], ["x"]),
        (b'["\xff"]', False, [], ["x"]),
        (b"[{} ,]", False, [], ["x"]),
        (b'[{"x":01}]', False, [], ["x"]),
        (b'[{"x":"a"}] garbage', False, [], ["x"]),
    ],
)
def test_rejects_invalid_input(raw: bytes, lines: bool, path: list[str], columns: list[str]) -> None:
    with pytest.raises(ValueError):
        read_rows(raw, lines, path, columns)


def test_resource_limits() -> None:
    assert len(read_rows(b'[{"x":0}]', False, [], ["x"])) == 1
    with pytest.raises(ValueError):
        read_rows(b" " * (2 * 1024 * 1024 + 1), False, [], ["x"])
    with pytest.raises(ValueError):
        read_rows(b'{"x":0}\n' * 10_001, True, [], ["x"])
    with pytest.raises(ValueError):
        read_rows(b"[" + b'{"x":0},' * 10_000 + b'{"x":0}]', False, [], ["x"])
    with pytest.raises(ValueError):
        read_rows(b'[{"x":0}]', False, [], ["x"] * 100_001)
    keys = b",".join(f'"k{i}":0'.encode() for i in range(65))
    with pytest.raises(ValueError):
        read_rows(b"[{" + keys + b"}]", False, [], ["k0"])
    with pytest.raises(ValueError):
        read_rows(b"[" * 17 + b"0" + b"]" * 17, False, [], ["x"])
