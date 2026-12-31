"""Private, content-authenticated transport for first-hourly kit files.

The independently trusted digest covers the entire returned inventory. This module
transports bytes only; it does not establish what files a kit ought to contain.
"""

import ctypes
import errno
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sync_directory
from bettong.errors import ValidationError

MAX_BYTES = 200_000_000_000
MAX_FILES = 600_000
_BLOCK = 1024 * 1024
_NAME = re.compile(r"(?:ledger\.jsonl|assets/[0-9a-f]{64}\.(?:jsonl?|zip)|raw/[0-9a-f]{64})\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def _require(value: object) -> None:
    if not value:
        raise ValidationError("Portable kit transport validation failed.", code="stream_transfer_invalid")


def _time(deadline: float) -> None:
    _require(time.monotonic() < deadline)


def _directory(path: Path) -> None:
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    _require(path.absolute() == path.resolve(strict=True))


def _names(names: Any) -> list[str]:
    values = list(names)
    _require(len(values) <= MAX_FILES and all(type(x) is str and _NAME.fullmatch(x) for x in values))
    _require("ledger.jsonl" in values and len(values) == len(set(values)))
    return sorted(values)


def _read(
    path: Path,
    name: str,
    deadline: float,
    output: Any = None,
    check: Callable[[], None] | None = None,
    expected_size: int | None = None,
) -> tuple[dict[str, Any], tuple[int, int]]:
    item, identity = _read_private(path, deadline, output, check, expected_size)
    if name != "ledger.jsonl":
        _require(name.split("/")[1].split(".")[0] == item["sha256"])
    return item, identity


def _read_private(
    path: Path,
    deadline: float,
    output: Any = None,
    check: Callable[[], None] | None = None,
    expected_size: int | None = None,
) -> tuple[dict[str, Any], tuple[int, int]]:
    """Read one private file. The calling transport authenticates the returned digest."""
    _time(deadline)
    _directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(source.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1)
        _require(not before.st_mode & 0o077 and 0 <= before.st_size < MAX_BYTES)
        if output is not None or expected_size is not None:
            _require(type(expected_size) is int and before.st_size == expected_size)
        digest = hashlib.sha256()
        count = 0
        while True:
            _time(deadline)
            data = source.read(_BLOCK)
            if not data:
                break
            count += len(data)
            _require(count <= before.st_size and count < MAX_BYTES)
            if output is not None:
                _require(expected_size is not None and count <= expected_size)
            digest.update(data)
            if output is not None:
                remaining = memoryview(data)
                while remaining:
                    written = output.write(remaining)
                    _require(type(written) is int and 0 < written <= len(remaining))
                    remaining = remaining[written:]
                    if check is not None:
                        check()
        after = os.fstat(source.fileno())
        _require(
            count == before.st_size
            and all(
                getattr(before, x) == getattr(after, x)
                for x in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_nlink")
            )
        )
        named = path.lstat()
        _require((named.st_dev, named.st_ino) == (after.st_dev, after.st_ino))
        return {"sha256": digest.hexdigest(), "bytes": count}, (before.st_dev, before.st_ino)


def snapshot(files: Mapping[str, Path], *, deadline: float) -> dict[str, dict[str, Any]]:
    """Hash private source files and enforce names, limits, and inode uniqueness."""
    result: dict[str, dict[str, Any]] = {}
    identities: set[tuple[int, int]] = set()
    total = 0
    for name in _names(files):
        item, identity = _read(Path(files[name]), name, deadline)
        _require(identity not in identities)
        identities.add(identity)
        total += item["bytes"]
        _require(total < MAX_BYTES)
        result[name] = item
    _time(deadline)
    return result


def verify(root: Path, *, trusted: str, deadline: float) -> dict[str, dict[str, Any]]:
    """Rescan the complete strict layout and authenticate it against an external digest."""
    _require(type(trusted) is str and _HASH.fullmatch(trusted))
    root = Path(root)
    _directory(root)
    files: dict[str, Path] = {}
    for entry in os.scandir(root):
        _time(deadline)
        if entry.name == "ledger.jsonl":
            files[entry.name] = Path(entry.path)
        elif entry.name in ("assets", "raw"):
            folder = Path(entry.path)
            _directory(folder)
            count = 0
            for child in os.scandir(folder):
                _time(deadline)
                name = f"{entry.name}/{child.name}"
                _require(_NAME.fullmatch(name) and len(files) < MAX_FILES)
                files[name] = Path(child.path)
                count += 1
            _require(count > 0)
        else:
            _require(False)
    result = snapshot(files, deadline=deadline)
    _require(digest_of(result) == trusted)
    return result


def _publish(source: Path, target: Path, *, parent_fd: int | None = None) -> None:
    """Atomic no-replace directory rename; refuse unsupported platforms."""
    libc = ctypes.CDLL(None, use_errno=True)
    args: tuple[Any, ...]
    if parent_fd is not None:
        _require(
            source.parent == target.parent
            and source.name not in ("", ".", "..")
            and target.name not in ("", ".", "..")
        )
        source, target = Path(source.name), Path(target.name)
    if sys.platform == "darwin" and parent_fd is not None:
        call = libc.renameatx_np
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        args = (parent_fd, os.fsencode(source), parent_fd, os.fsencode(target), 4)
    elif sys.platform == "darwin":
        call = libc.renamex_np
        call.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        args = (os.fsencode(source), os.fsencode(target), 0x00000004)  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        call = libc.renameat2
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fd = -100 if parent_fd is None else parent_fd
        args = (fd, os.fsencode(source), fd, os.fsencode(target), 1)  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename unavailable")
    call.restype = ctypes.c_int
    if call(*args) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def _blocks(info: os.stat_result) -> int:
    blocks = getattr(info, "st_blocks", None)
    if type(blocks) is not int or blocks < 0:
        _require(False)
        raise AssertionError("unreachable")
    return blocks * 512


def _identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode))
    return info.st_dev, info.st_ino


def export(
    files: Mapping[str, Path],
    destination: Path,
    *,
    trusted: str,
    deadline: float,
    reserve: Callable[[int], None],
) -> None:
    """Copy and sync a verified kit to a private same-parent staging directory, then publish once.

    ``reserve`` is called once before staging, with each file rounded up to 4 KiB,
    plus 64 KiB per file and 1 MiB for directories/metadata. The caller must enforce
    aggregate capacity and hold that reservation until staging is gone.
    """
    _require(type(trusted) is str and _HASH.fullmatch(trusted))
    inventory = snapshot(files, deadline=deadline)
    _require(digest_of(inventory) == trusted)
    destination = Path(destination)
    _require(destination.name not in ("", ".", ".."))
    parent = destination.parent
    _directory(parent)
    _require(not destination.exists() and not destination.is_symlink())
    budget = sum((item["bytes"] + 4095) // 4096 * 4096 for item in inventory.values())
    budget += 65536 * len(inventory) + 1048576
    reserve(budget)
    _time(deadline)
    stage = Path(tempfile.mkdtemp(prefix=".bettong-transfer-", dir=parent))
    identity = _identity(stage)
    published = False
    allocated = 0
    try:
        for group in ("assets", "raw"):
            if any(name.startswith(group + "/") for name in inventory):
                (stage / group).mkdir(mode=0o700)

        def check_space(current: int = 0) -> None:
            _require(_identity(stage) == identity)
            directories = [stage, *(stage / group for group in ("assets", "raw") if (stage / group).exists())]
            _require(allocated + current + sum(_blocks(path.lstat()) for path in directories) < budget)

        check_space()
        for name in inventory:
            _time(deadline)
            target = stage / name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb", buffering=0) as out:
                actual, _ = _read(
                    Path(files[name]),
                    name,
                    deadline,
                    out,
                    lambda: check_space(_blocks(os.fstat(out.fileno()))),
                    inventory[name]["bytes"],
                )
                _require(actual == inventory[name])
                os.fsync(out.fileno())
                allocated += _blocks(os.fstat(out.fileno()))
                check_space()
        for group in ("assets", "raw"):
            if (stage / group).exists():
                sync_directory(stage / group)
        sync_directory(stage)
        _require(verify(stage, trusted=trusted, deadline=deadline) == inventory)
        allocated = 0
        for name in inventory:
            _time(deadline)
            allocated += _blocks((stage / name).lstat())
            check_space()
        _require(snapshot(files, deadline=deadline) == inventory)
        check_space()
        _time(deadline)
        _publish(stage, destination)
        published = True
        sync_directory(parent)
    finally:
        if not published and stage.exists() and _identity(stage) == identity:
            shutil.rmtree(stage)
