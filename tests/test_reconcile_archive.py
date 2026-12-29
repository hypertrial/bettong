import gzip
import io
import random
import stat
import struct
import zipfile

import pytest

from bettong.reconcile_archive import unpack


def archive(entries: list[tuple[str, bytes]], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", compression=compression) as output:
        for name, data in entries:
            output.writestr(name, data)
    return target.getvalue()


def test_gzip_and_zip_roundtrip() -> None:
    data = b"widget,value\na,1\n"
    assert unpack(gzip.compress(data), "gz", None) == data
    for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raw = archive([("first.csv", data), ("other.json", b"{}")], compression)
        assert unpack(raw, "zip", "first.csv") == data


@pytest.mark.parametrize(
    "raw",
    [
        gzip.compress(b"x", mtime=0)[:-1],
        gzip.compress(b"x", mtime=0) + b"x",
        gzip.compress(b"x", mtime=0) * 2,
        gzip.compress(b"x" * 100000, mtime=0),
    ],
)
def test_bad_gzip(raw: bytes) -> None:
    with pytest.raises(ValueError):
        unpack(raw, "gz", None)


@pytest.mark.parametrize("name", ["a/b.csv", "a\\b.csv", ".hidden.csv", "a..b.csv", "a.zip", "a.csv/"])
def test_unsafe_zip_names(name: str) -> None:
    with pytest.raises(ValueError):
        unpack(archive([(name, b"x")]), "zip", "a.csv")


def test_ambiguous_names_and_too_many_members() -> None:
    for entries in [[("a.csv", b"a"), ("A.csv", b"b")], [(f"a{i}.csv", b"x") for i in range(33)]]:
        with pytest.raises(ValueError):
            unpack(archive(entries), "zip", entries[0][0])


def test_zip_malformed_and_expansion() -> None:
    raw = archive([("a.csv", b"x")])
    for bad in (raw[:-1], raw + b"x", b"prefix" + raw, archive([("a.csv", b"x" * 100000)])):
        with pytest.raises(ValueError):
            unpack(bad, "zip", "a.csv")
    damaged = bytearray(raw)
    damaged[35] ^= 1
    with pytest.raises(ValueError):
        unpack(bytes(damaged), "zip", "a.csv")


@pytest.mark.parametrize("creator", [3, 19])
def test_zip_rejects_symlink(creator: int) -> None:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as output:
        info = zipfile.ZipInfo("a.csv")
        info.create_system = creator
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        output.writestr(info, b"target")
    with pytest.raises(ValueError):
        unpack(target.getvalue(), "zip", "a.csv")


def test_zip_rejects_encryption_flag() -> None:
    raw = bytearray(archive([("a.csv", b"x")]))
    struct.pack_into("<H", raw, 6, 1)
    with pytest.raises(ValueError):
        unpack(bytes(raw), "zip", "a.csv")


def test_invalid_arguments_and_raw_limit() -> None:
    for raw, kind, member in [
        (b"", "tar", None),
        (b"", "gz", "a.csv"),
        (b"", "zip", None),
        (b"x" * (2 * 1024 * 1024 + 1), "gz", None),
    ]:
        with pytest.raises(ValueError):
            unpack(raw, kind, member)


def test_aggregate_limit_and_unselected_member_corruption() -> None:
    source = random.Random(1).randbytes(1_100_000)
    expanded = b"".join(bytes((byte, byte)) for byte in source)
    raw = archive([("a.csv", expanded[:1_100_000]), ("b.csv", expanded[1_100_000:])])
    assert len(raw) < 2 * 1024 * 1024
    with pytest.raises(ValueError):
        unpack(raw, "zip", "a.csv")
    raw = bytearray(archive([("a.csv", b"a"), ("b.csv", b"b")], zipfile.ZIP_STORED))
    second = raw.index(b"PK\x03\x04", 4)
    raw[second + 30 + len("b.csv")] ^= 1
    with pytest.raises(ValueError):
        unpack(bytes(raw), "zip", "a.csv")


def test_local_directory_mismatch_and_extra_fields() -> None:
    raw = bytearray(archive([("a.csv", b"a")]))
    struct.pack_into("<L", raw, 18, 0)
    with pytest.raises(ValueError):
        unpack(bytes(raw), "zip", "a.csv")
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as output:
        info = zipfile.ZipInfo("a.csv")
        info.extra = b"\x01\x00\x00\x00"
        output.writestr(info, b"a")
    with pytest.raises(ValueError):
        unpack(target.getvalue(), "zip", "a.csv")


@pytest.mark.parametrize(
    "nested", [gzip.compress(b"a,b\n", mtime=0), archive([("inner.csv", b"a,b\n")])], ids=["gzip", "zip"]
)
def test_rejects_disguised_archives_even_in_unselected_members(nested: bytes) -> None:
    raw = archive([("first.csv", b"a,b\n"), ("second.csv", nested)])
    for member in ("first.csv", "second.csv"):
        with pytest.raises(ValueError):
            unpack(raw, "zip", member)
    with pytest.raises(ValueError):
        unpack(gzip.compress(nested), "gz", None)
