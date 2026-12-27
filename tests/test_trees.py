"""Format vectors and independent column framing checks."""

import itertools

import pytest

from bettong.trees import ABSENT, encode_field, encode_record, root


@pytest.mark.parametrize(
    ("units", "records", "expected"),
    [
        (False, [], "731426b1c4407c402fdceade2f18cb06f518aa785ea6975159851a9879b0f5a7"),
        (False, [b""], "8f46f4ba78bc7b8bd189f364655db305bffadf7d9ad555a7357a2a623b1607e5"),
        (False, [b"a", b"b"], "089c0c7771ceb7703fb88754c920cb929bbca26ab36df5a88efd21d1d57f8352"),
        (True, [b"a", b"b"], "86750145f9dff052474ea579630458021c05856730e70115cf248053b6f31bc2"),
        (
            True,
            itertools.repeat(b"x", 8193),
            "451ac7379ea0766b619f72fb3c0ca9f9b57a713a31528d7fc789d66edbd53a4a",
        ),
        (
            False,
            itertools.repeat(b"x", 65537),
            "e918cc41da99072f791b6e2460e36cc0208d9d6d76e5c5a555058a9c02b694b1",
        ),
    ],
)
def test_documented_roots(units: bool, records: object, expected: str) -> None:
    assert root("rows", records, units=units) == expected


def test_column_bytes_null_absent_empty_and_exact_text() -> None:
    prefix = bytes.fromhex("000000000000000178010000000000")
    assert encode_field("x", "text", ABSENT) == prefix + bytes.fromhex("000000000000000000")
    assert encode_field("x", "text", None) == prefix + bytes.fromhex("010000000000000000")
    assert encode_field("x", "text", "") == prefix + bytes.fromhex("020000000000000000")
    assert len({encode_field("x", "text", v) for v in ("a", " a", "a ")}) == 3
    fields = [encode_field("a", "text", "x"), encode_field("b", "int", -1, width=1, scale=-1)]
    assert encode_record("t", "p", fields) != encode_record("t", "p", fields[::-1])


def test_order_domain_and_chunk_edge_tampering() -> None:
    records = [b"x"] * 4097
    original = root("rows", iter(records), units=True)
    records[4096] = b"y"
    assert original != root("rows", records, units=True)
    assert root("rows", [b"a", b"b"]) != root("rows", [b"b", b"a"])
    assert root("rows", [b"a"]) != root("other", [b"a"])


@pytest.mark.parametrize(
    ("kind", "value", "kwargs"),
    [
        ("int", 128, {"width": 1}),
        ("uint", -1, {"width": 1}),
        ("floatbits", b"xx", {"width": 4}),
        ("text", "x", {"width": 1}),
    ],
)
def test_invalid_encodings_refused(kind: str, value: object, kwargs: dict) -> None:
    with pytest.raises((ValueError, TypeError)):
        encode_field("x", kind, value, **kwargs)
