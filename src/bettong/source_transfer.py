"""Bounded source-byte transport; caller must enforce a hard external capacity limit.

This transports authenticated bytes and does not establish their scientific provenance.
The caller holds the reservation until the resulting allocation is otherwise charged.
"""

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.stream_transfer import _blocks, _directory, _publish, _require, _time

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_LIMIT = 200_000_000_000


def _manifest(raw: bytes, trusted: str) -> dict:
    _require(type(raw) is bytes and 0 < len(raw) <= 1048576)
    _require(type(trusted) is str and _HASH.fullmatch(trusted))
    _require(hashlib.sha256(raw).hexdigest() == trusted)
    value = loads_strict(raw)
    _require(type(value) is dict and set(value) == {"schema", "investigation", "retrieval", "objects"})
    _require(value["schema"] == "bettong.sources/1")
    _require(type(value["investigation"]) is str and bool(value["investigation"]))
    _require(type(value["retrieval"]) is str and _HASH.fullmatch(value["retrieval"]))
    objects = value["objects"]
    _require(type(objects) is dict and 0 < len(objects) <= 1024)
    _require(
        all(
            type(k) is str and _HASH.fullmatch(k) and type(v) is int and 0 < v < _LIMIT
            for k, v in objects.items()
        )
    )
    _require(sum(objects.values()) < _LIMIT and canonical_json_bytes(value) == raw)
    return value


def _identity(fd: int, path: Path, old: os.stat_result) -> None:
    now = os.fstat(fd)
    _require(stat.S_ISREG(now.st_mode) and now.st_nlink == 1 and os.path.samestat(now, path.lstat()))
    _require(
        (now.st_size, now.st_mtime_ns, now.st_ctime_ns) == (old.st_size, old.st_mtime_ns, old.st_ctime_ns)
    )


def _scan(
    fd: int,
    size: int,
    name: str,
    deadline: float,
    output: int | None = None,
    check: Callable[[], None] | None = None,
) -> None:
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        _time(deadline)
        data = os.pread(fd, min(1048576, size - offset), offset)
        _require(bool(data))
        digest.update(data)
        if output is not None:
            view = memoryview(data)
            while view:
                count = os.write(output, view)
                _require(count > 0)
                view = view[count:]
                if check is not None:
                    check()
        offset += len(data)
        if output is None and check is not None:
            check()
    _require(not os.pread(fd, 1, size) and digest.hexdigest() == name)


def verify_sources(root: Path, trusted: str, *, deadline: float) -> dict:
    """Independently verify all bytes and the exact private layout against trusted manifest digest."""
    with _verified(root, trusted, deadline) as (manifest, _):
        return manifest


@contextmanager
def _verified(root: Path, trusted: str, deadline: float) -> Iterator[tuple[dict, int]]:
    """Keep the exact descriptors used for hashing through allocation reconciliation."""
    _time(deadline)
    root = Path(root)
    _directory(root)
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        root_info = os.fstat(directory)
        fd = os.open(
            "manifest.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= 1048576
        )
        raw = os.pread(fd, 1048577, 0)
        _require(len(raw) == info.st_size)
        manifest = _manifest(raw, trusted)
        _require(set(os.listdir(directory)) == set(manifest["objects"]) | {"manifest.json"})
        files = [(root / "manifest.json", fd, info)]
        for name, size in manifest["objects"].items():
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, child)
            meta = os.fstat(child)
            _require(
                stat.S_ISREG(meta.st_mode)
                and meta.st_nlink == 1
                and stat.S_IMODE(meta.st_mode) == 0o600
                and meta.st_size == size
            )
            _require(all(not os.path.samestat(meta, prev) for _, _, prev in files))
            files.append((root / name, child, meta))
            _scan(child, size, name, deadline)
        total = _blocks(root_info) + sum(_blocks(meta) for _, _, meta in files)
        yield manifest, total
        _require(os.path.samestat(root_info, root.lstat()))
        current = os.fstat(directory)
        _require(current.st_ctime_ns == root_info.st_ctime_ns and _blocks(current) == _blocks(root_info))
        _require(total == _blocks(current) + sum(_blocks(os.fstat(child)) for _, child, _ in files))
        for path, child, meta in files:
            _require(os.fstat(child).st_blocks == meta.st_blocks)
            _identity(child, path, meta)
        _require(os.pread(fd, len(raw) + 1, 0) == raw)
        _require(set(os.listdir(directory)) == set(manifest["objects"]) | {"manifest.json"})
        _time(deadline)


def export_sources(
    files: dict[str, Path],
    manifest: bytes,
    trusted: str,
    destination: Path,
    *,
    deadline: float,
    reserve: Callable[[int], None],
) -> int:
    """Copy sources under an externally enforced reservation, returning allocated bytes.

    Reservation must cover all other live allocation and remain held throughout this call.
    Failed stages are retained. Existing destinations are accepted only after full verification.
    """
    value = _manifest(manifest, trusted)
    _require(type(files) is dict and set(files) == set(value["objects"]))
    destination = Path(destination)
    parent = destination.parent
    _directory(parent)
    _require(destination.name not in ("", ".", ".."))
    budget = (
        sum(((n + 4095) // 4096) * 4096 for n in [len(manifest), *value["objects"].values()])
        + 65536 * (len(files) + 1)
        + 1048576
        + max(min(64 * 1024 * 1024, n) for n in [len(manifest), *value["objects"].values()])
    )
    _require(budget < _LIMIT)
    _time(deadline)
    with ExitStack() as stack:
        inputs: dict[str, tuple[Path, int, os.stat_result]] = {}
        for name, path in files.items():
            path = Path(path)
            _require(path.is_absolute() and path.resolve(strict=True) == path)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            _require(
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == value["objects"][name]
            )
            _require(all(not os.path.samestat(info, previous[2]) for previous in inputs.values()))
            inputs[name] = (path, fd, info)

        def source_check() -> None:
            for path, fd, info in inputs.values():
                _identity(fd, path, info)

        def allocation(root: Path) -> int:
            with _verified(root, trusted, deadline) as (actual, total):
                _require(actual == value and total <= budget)
                source_check()
                return total

        if os.path.lexists(destination):
            charge = allocation(destination)
            for name, (path, fd, info) in inputs.items():
                _require(destination not in path.parents and path != destination)
                _require(
                    all(
                        not os.path.samestat(info, (destination / n).lstat())
                        for n in ["manifest.json", *files]
                    )
                )
                _scan(
                    fd,
                    info.st_size,
                    name,
                    deadline,
                    check=partial(_identity, fd, path, info),
                )
                _identity(fd, path, info)
            source_check()
            parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            _require(allocation(destination) == charge)
            return charge
        reserve(budget)
        _time(deadline)
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, parent_fd)
        parent_info = os.fstat(parent_fd)
        stage = Path(tempfile.mkdtemp(prefix=".sources-", dir=parent))
        stage_fd = os.open(stage.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        stack.callback(os.close, stage_fd)
        stage_info = os.fstat(stage_fd)
        allocated = 0

        def check(current: int = 0) -> None:
            _time(deadline)
            _require(
                os.path.samestat(parent_info, parent.lstat()) and os.path.samestat(stage_info, stage.lstat())
            )
            _require(allocated + current + _blocks(os.fstat(stage_fd)) <= budget)

        def write(name: str, raw: bytes | None, source: int | None = None, size: int = 0) -> None:
            nonlocal allocated
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=stage_fd,
            )
            try:

                def progress() -> None:
                    check(_blocks(os.fstat(fd)))
                    if source is not None:
                        source_path, _, source_info = inputs[name]
                        _identity(source, source_path, source_info)

                if raw is not None:
                    view = memoryview(raw)
                    while view:
                        count = os.write(fd, view)
                        _require(count > 0)
                        view = view[count:]
                        progress()
                else:
                    if source is None:
                        raise ValueError("Missing source descriptor")
                    _scan(source, size, name, deadline, fd, progress)
                os.fsync(fd)
                written_info = os.fstat(fd)
            finally:
                os.close(fd)
            closed = os.stat(name, dir_fd=stage_fd, follow_symlinks=False)
            _require(
                os.path.samestat(written_info, closed)
                and stat.S_ISREG(closed.st_mode)
                and closed.st_nlink == 1
            )
            allocated += _blocks(closed)
            check()

        write("manifest.json", manifest)
        for name, (path, fd, info) in inputs.items():
            write(name, None, fd, info.st_size)
            _identity(fd, path, info)
        source_check()
        os.fsync(stage_fd)
        check()
        charge = allocation(stage)
        _require(charge == allocated + _blocks(os.fstat(stage_fd)))
        source_check()
        _publish(stage, destination, parent_fd=parent_fd)
        os.fsync(parent_fd)
        _require(
            os.path.samestat(stage_info, destination.lstat())
            and os.path.samestat(parent_info, parent.lstat())
        )
        source_check()
        final_charge = allocation(destination)
        _require(final_charge == charge)
        return final_charge
