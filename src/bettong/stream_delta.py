"""Authenticated deltas for independently pinned synthetic 24-hour Parquet files.

Only use inputs from the frozen generator. File and group limits are admission
checks, not a sandbox for arbitrary compressed pages. The codec rematerializes
one file. A caller qualifying the workload must also check both inventories,
the independent selection and full population totals before accepting it.
"""

from __future__ import annotations

import base64
import ctypes
import errno
import hashlib
import io
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

from bettong import stream, stream_transfer
from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.stream_csv import _daily_file

_MAX_FILE = 128_000_000
_MAX_PATCH = 1_000_000
_MAX_GROUP = 240_000
_MAX_DECODED_GROUP = 64_000_000
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_PART = re.compile(r"p[0-9]{6}\Z")
_TENTH = re.compile(r"(?:0|[1-9][0-9]*)\.[0-9]\Z")
_FIELDS = {
    "schema",
    "table",
    "part",
    "base",
    "target",
    "base_size",
    "target_size",
    "units",
    "arrow",
    "metadata",
    "edits",
}


def _check(condition: object) -> None:
    stream._require(condition)


def _args(table: str, part: str, base: str, target: str, units: int, deadline: float) -> None:
    _check(table in ("daily", "hourly") and type(part) is str and _PART.fullmatch(part))
    _check(type(base) is str and _HEX.fullmatch(base) and type(target) is str and _HEX.fullmatch(target))
    _check(type(units) is int and 0 < units <= 100_000 and units % 100 == 0 and time.monotonic() < deadline)


def _increment(value: str, new: str) -> bool:
    if (
        type(value) is not str
        or type(new) is not str
        or not _TENTH.fullmatch(value)
        or not _TENTH.fullmatch(new)
    ):
        return False
    if len(value) > 20 or len(new) > 20:
        return False
    return int(new.replace(".", "")) == int(value.replace(".", "")) + 1


def _open_parquet(handle: Any, table: str, units: int) -> Any:
    import pyarrow as pa
    import pyarrow.parquet as pq

    size = os.fstat(handle.fileno()).st_size
    _check(0 < size <= _MAX_FILE)
    p = pq.ParquetFile(handle, thrift_string_size_limit=1_000_000, thrift_container_size_limit=100_000)
    names = ["unit", "mean", "max"] if table == "daily" else ["unit", "hour", "value", "flag"]
    schema = p.schema_arrow
    _check(
        schema.names == names and all(field.type == pa.string() and not field.nullable for field in schema)
    )
    _check(
        schema.metadata is not None
        and set(schema.metadata) == {b"step0"}
        and len(schema.metadata[b"step0"]) <= 8192
    )
    rows = units if table == "daily" else units * 24
    group = units if table == "daily" else _MAX_GROUP
    _check(p.metadata.num_rows == rows and p.num_row_groups == (rows + group - 1) // group)
    for i in range(p.num_row_groups):
        rg = p.metadata.row_group(i)
        _check(
            rg.num_rows == min(group, rows - i * group)
            and 0 < rg.total_byte_size <= _MAX_DECODED_GROUP
            and all(
                0 < rg.column(j).total_uncompressed_size <= _MAX_DECODED_GROUP for j in range(rg.num_columns)
            )
        )
    return p


def _metadata(schema: Any) -> str:
    return base64.b64encode(schema.metadata[b"step0"]).decode("ascii")


def _schema(p: Any, encoded: str) -> Any:
    _check(type(encoded) is str and len(encoded) <= 12000)
    data = base64.b64decode(encoded, validate=True)
    _check(len(data) <= 8192 and base64.b64encode(data).decode("ascii") == encoded)
    return p.schema_arrow.with_metadata({b"step0": data})


def _read_group(p: Any, group: int) -> Any:
    result = p.read_row_group(group)
    _check(result.nbytes <= _MAX_DECODED_GROUP)
    return result


@cache
def _hour_layout() -> tuple[Any, Any, Any]:
    """Fixed indices for a full row group. Never retain source data or validation results."""
    import pyarrow as pa
    import pyarrow.compute as pc

    first = pa.array(range(0, _MAX_GROUP, 24), type=pa.int32())
    rows = pa.array(range(_MAX_GROUP), type=pa.int32())
    daily = pc.divide(rows, pa.scalar(24, type=pa.int32()))
    hours = pa.array([f"{h:02d}" for h in range(24)] * (_MAX_GROUP // 24))
    return first, daily, hours


def _shape(t: Any, table: str, previous: str) -> str:
    import pyarrow.compute as pc

    _check(all(c.null_count == 0 for c in t.columns))
    ids = t.column("unit").combine_chunks()
    if table == "hourly":
        _check(0 < len(ids) <= _MAX_GROUP and len(ids) % 24 == 0)
        first, daily, hours = _hour_layout()
        keys = pc.take(ids, first.slice(0, len(ids) // 24))
        _check(ids.equals(pc.take(keys, daily.slice(0, len(ids)))))
        _check(t.column("hour").combine_chunks().equals(hours.slice(0, len(ids))))
    else:
        keys = ids
    _check(len(keys) > 0 and pc.max(pc.binary_length(keys)).as_py() <= 128)
    _check(pc.all(pc.match_substring_regex(keys, r"^[\x00-\x7f]*$")).as_py())
    first, last = keys[0].as_py(), keys[-1].as_py()
    _check(
        previous < first
        and (len(keys) == 1 or pc.all(pc.less(keys.slice(0, len(keys) - 1), keys.slice(1))).as_py())
    )
    return last


def encode(
    original: Path,
    corrected: Path,
    *,
    table: str,
    part: str,
    base_sha: str,
    target_sha: str,
    units: int,
    deadline: float,
) -> bytes:
    """Compare all cells and serialize the permitted changes under authenticated file bindings."""
    import pyarrow as pa
    import pyarrow.compute as pc

    _args(table, part, base_sha, target_sha, units, deadline)
    edits: list[list[Any]] = []
    with _daily_file(original, base_sha, deadline) as a, _daily_file(corrected, target_sha, deadline) as b:
        old, new = _open_parquet(a, table, units), _open_parquet(b, table, units)
        _check(old.schema_arrow.remove_metadata() == new.schema_arrow.remove_metadata())
        previous = ""
        for group in range(old.num_row_groups):
            _check(time.monotonic() < deadline)
            x, y = _read_group(old, group), _read_group(new, group)
            previous = _shape(x, table, previous)
            if table == "daily":
                _check(x.replace_schema_metadata(None).equals(y.replace_schema_metadata(None)))
                continue
            for name in ("unit", "hour", "flag"):
                _check(x.column(name).equals(y.column(name)))
            av, bv = x.column("value"), y.column("value")
            _check(av.null_count == 0 and bv.null_count == 0)
            differences = pc.not_equal(av, bv)
            count = pc.sum(pc.cast(differences, pa.int64())).as_py()
            _check(len(edits) + count <= units // 100)
            changed = pc.indices_nonzero(differences).to_pylist()
            for row in changed:
                left, right = av[row].as_py(), bv[row].as_py()
                _check(row % 24 == 0 and _increment(left, right))
                edits.append([group * (_MAX_GROUP // 24) + row // 24, right])
            _check(len(edits) <= units // 100)
        payload = {
            "schema": "bettong.synthetic-delta/1",
            "table": table,
            "part": part,
            "base": base_sha,
            "target": target_sha,
            "base_size": os.fstat(a.fileno()).st_size,
            "target_size": os.fstat(b.fileno()).st_size,
            "units": units,
            "arrow": pa.__version__,
            "metadata": _metadata(new.schema_arrow),
            "edits": edits,
        }
        result = canonical_json_bytes(payload)
        _check(len(result) <= _MAX_PATCH)
    return result


class _Limited(io.BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def write(self, data: Any) -> int:
        _check(self.tell() + len(data) <= self.limit)
        return super().write(data)


def _parent(path: Path) -> int:
    _check(path.is_absolute() and path.name not in ("", ".", "..") and ".." not in path.parts)
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parent.parts[1:]:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_parent(path: Path, fd: int, original: os.stat_result) -> None:
    other = _parent(path)
    try:
        current = os.fstat(fd)
        _check(os.path.samestat(original, current) and os.path.samestat(original, os.fstat(other)))
        _check(
            stat.S_ISDIR(current.st_mode) and current.st_uid == os.getuid() and current.st_mode & 0o077 == 0
        )
    finally:
        os.close(other)


def _rename_exclusive(parent: int, source: str, target: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        fn = libc.renameatx_np
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        flags = 4
    elif sys.platform.startswith("linux"):
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        flags = 1
    else:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    fn.restype = ctypes.c_int
    if fn(parent, os.fsencode(source), parent, os.fsencode(target), flags) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def reconstruct(
    original: Path,
    patch: bytes,
    destination: Path,
    *,
    trusted_patch: str,
    table: str,
    part: str,
    base_sha: str,
    target_sha: str,
    units: int,
    deadline: float,
    reserve: Callable[[int], None],
    selected_sha: str | None = None,
) -> None:
    """Verify a trusted patch, reconstruct its target, and publish an exclusive private file."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    _args(table, part, base_sha, target_sha, units, deadline)
    _check(
        type(patch) is bytes
        and 0 < len(patch) <= _MAX_PATCH
        and type(trusted_patch) is str
        and _HEX.fullmatch(trusted_patch)
    )
    _check(hashlib.sha256(patch).hexdigest() == trusted_patch)
    obj = loads_strict(patch)
    _check(type(obj) is dict and set(obj) == _FIELDS and canonical_json_bytes(obj) == patch)
    _check(obj["schema"] == "bettong.synthetic-delta/1" and obj["table"] == table and obj["part"] == part)
    _check(
        obj["base"] == base_sha
        and obj["target"] == target_sha
        and type(obj["units"]) is int
        and obj["units"] == units
        and obj["arrow"] == pa.__version__
    )
    _check(
        type(obj["base_size"]) is int
        and 0 < obj["base_size"] <= _MAX_FILE
        and type(obj["target_size"]) is int
        and 0 < obj["target_size"] <= _MAX_FILE
    )
    edits = obj["edits"]
    _check(type(edits) is list and len(edits) <= units // 100 and (table == "hourly" or not edits))
    if selected_sha is not None:
        _check(table == "hourly" and stream._hash(selected_sha) and len(edits) * 100 == units)
    selected = hashlib.sha256(b"bettong.changed-sites/1\n")
    last = -1
    for entry in edits:
        _check(
            type(entry) is list
            and len(entry) == 2
            and type(entry[0]) is int
            and last < entry[0] < units
            and type(entry[1]) is str
            and _TENTH.fullmatch(entry[1])
            and len(entry[1]) <= 20
        )
        last = entry[0]
    with _daily_file(original, base_sha, deadline) as f:
        _check(os.fstat(f.fileno()).st_size == obj["base_size"])
        old = _open_parquet(f, table, units)
        schema = _schema(old, obj["metadata"])
        output = _Limited(obj["target_size"])
        previous = ""
        with pq.ParquetWriter(output, schema, compression="zstd") as writer:
            at = 0
            for group in range(old.num_row_groups):
                _check(time.monotonic() < deadline)
                t = _read_group(old, group).replace_schema_metadata(schema.metadata)
                previous = _shape(t, table, previous)
                if table == "hourly":
                    values = t.column("value").combine_chunks()
                    start = group * (_MAX_GROUP // 24)
                    end = start + len(values) // 24
                    bits = bytearray((len(values) + 7) // 8)
                    replacements: list[str] = []
                    while at < len(edits) and edits[at][0] < end:
                        n, value = edits[at]
                        position = (n - start) * 24
                        _check(n >= start and _increment(values[position].as_py(), value))
                        key = t.column("unit")[position].as_py()
                        _check("\n" not in key and "\r" not in key)
                        selected.update((key + "\n").encode("ascii"))
                        # Edits are strictly increasing and _shape requires 24 rows
                        # per unit. Arrow consumes replacements in this same order.
                        bits[position // 8] |= 1 << (position % 8)
                        replacements.append(value)
                        at += 1
                    if replacements:
                        mask = pa.Array.from_buffers(pa.bool_(), len(values), [None, pa.py_buffer(bits)])
                        replaced = pc.replace_with_mask(
                            values, mask, pa.array(replacements, type=pa.string())
                        )
                        t = t.set_column(t.schema.get_field_index("value"), t.schema.field("value"), replaced)
                writer.write_table(t, row_group_size=_MAX_GROUP if table == "hourly" else None)
            _check(at == len(edits))
            _check(selected_sha is None or selected.hexdigest() == selected_sha)
        data = output.getvalue()
        _check(
            len(data) == obj["target_size"]
            and hashlib.sha256(data).hexdigest() == target_sha
            and time.monotonic() < deadline
        )
    # APFS may reserve a larger extent while writing, before the final sync.
    budget = ((len(data) + 4095) // 4096) * 4096 + 65536 + (32 << 20)
    reserve(budget)
    _check(time.monotonic() < deadline)
    parent = _parent(destination)
    try:
        directory = os.fstat(parent)
        _check(directory.st_uid == os.getuid() and directory.st_mode & 0o077 == 0)
    except BaseException:
        os.close(parent)
        raise
    temporary = ".bettong-delta-" + secrets.token_hex(16)
    fd = -1
    identity = None

    def capacity(info: os.stat_result) -> None:
        growth = max(0, stream_transfer._blocks(os.fstat(parent)) - stream_transfer._blocks(directory))
        _check(stream_transfer._blocks(info) + growth < budget and time.monotonic() < deadline)

    try:
        fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        identity = os.fstat(fd)
        # Retain the open descriptor through cleanup so its inode cannot be reused.
        with os.fdopen(fd, "r+b", buffering=0, closefd=False) as out:
            os.ftruncate(fd, len(data))
            capacity(os.fstat(fd))
            remaining = memoryview(data)
            while remaining:
                n = out.write(remaining[: 1 << 20])
                _check(type(n) is int and 0 < n <= len(remaining))
                remaining = remaining[n:]
                capacity(os.fstat(fd))
            os.fsync(fd)
            identity = os.fstat(fd)
            capacity(identity)
            out.seek(0)
            _check(hashlib.file_digest(out, "sha256").hexdigest() == target_sha)
            _check_parent(destination, parent, directory)
            stage = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
            _check(
                os.path.samestat(identity, stage)
                and stage.st_ctime_ns == identity.st_ctime_ns
                and stat.S_ISREG(stage.st_mode)
                and stage.st_nlink == 1
                and stage.st_size == len(data)
                and not stage.st_mode & 0o077
            )
            capacity(stage)
            _rename_exclusive(parent, temporary, destination.name)
            os.fsync(parent)
            _check_parent(destination, parent, directory)
            final = os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
            _check(
                os.path.samestat(identity, final)
                and final.st_uid == os.getuid()
                and not final.st_mode & 0o077
                and final.st_nlink == 1
                and final.st_size == len(data)
            )
            capacity(final)
            out.seek(0)
            _check(hashlib.file_digest(out, "sha256").hexdigest() == target_sha)
            _check_parent(destination, parent, directory)
            after = os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
            _check(os.path.samestat(identity, after) and after.st_ctime_ns == final.st_ctime_ns)
            capacity(after)
    except BaseException:
        if identity is not None:
            # A signal can arrive after the rename syscall but before Python
            # learns that it succeeded. Neither name alone is authoritative.
            for name in (temporary, destination.name):
                try:
                    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if os.path.samestat(identity, current):
                        os.unlink(name, dir_fd=parent)
                        os.fsync(parent)
                except FileNotFoundError:
                    pass
        raise
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent)
