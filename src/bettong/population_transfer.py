"""Private, byte-exact transport of a projected search and its independent recount.

A transport digest authenticates files. Separate replay checks their meaning.
"""

import os
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sync_directory
from bettong.population import _require
from bettong.stream_transfer import (
    MAX_BYTES,
    _blocks,
    _directory,
    _identity,
    _publish,
    _read_private,
    _time,
)

_NAMES = (
    "candidate-a.tsv",
    "candidate-b.tsv",
    "contract.json",
    "history.jsonl",
    "result.json",
    "results.jsonl",
    "target-a.tsv",
    "target-b.tsv",
    "verification.jsonl",
)


def _inventory(files: Mapping[str, Path], deadline: float) -> tuple[dict[str, Any], set[tuple[int, int]]]:
    _require(set(files) == set(_NAMES))
    seen = set()
    result = {}
    total = 0
    for name in _NAMES:
        item, identity = _read_private(files[name], deadline)
        total += item["bytes"]
        _require(identity not in seen and total < MAX_BYTES)
        seen.add(identity)
        result[name] = item
    return result, seen


def _budget(sizes: list[int]) -> int:
    """Reserve filesystem growth beyond EOF as well as payload and metadata."""
    mib = 1024 * 1024
    return mib + sum(65536 + ((size + 4095) // 4096) * 4096 + min(64 * mib, size) for size in sizes)


def projection_digest(files: Mapping[str, Path], *, deadline: float) -> str:
    """Hash all nine private single-link inputs under fixed names in a trusted session."""
    return digest_of(_inventory(files, deadline)[0])


def export_projection(
    files: Mapping[str, Path],
    destination: Path,
    *,
    trusted: str,
    deadline: float,
    reserve: Callable[[int], None],
) -> None:
    """Copy a private projection kit atomically, accepting an identical prior delivery.

    The caller holds aggregate allocation through cleanup and charges retained output.
    Use a private, exclusively controlled parent and an absolute monotonic deadline.
    After interruption, count abandoned staging until authenticated cleanup.
    """
    sources = dict(files)
    expected, originals = _inventory(sources, deadline)
    _require(digest_of(expected) == trusted and destination.name not in ("", ".", ".."))
    parent = destination.parent
    _directory(parent)

    def verify(path: Path) -> None:
        _directory(path)
        before = path.lstat()
        with os.scandir(path) as entries:
            for entry in entries:
                _require(entry.name in _NAMES)
        inventory, delivered = _inventory({n: path / n for n in _NAMES}, deadline)
        _require(inventory == expected and originals.isdisjoint(delivered))
        after = path.lstat()
        _require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns)

    if os.path.lexists(destination):
        verify(destination)
        sync_directory(parent)
        return
    budget = _budget([item["bytes"] for item in expected.values()])
    _require(budget < MAX_BYTES)
    reserve(budget)
    _time(deadline)
    stage = Path(tempfile.mkdtemp(prefix=".bettong-projection-", dir=parent))
    identity = _identity(stage)
    published = False
    allocated = 0
    try:
        for name in _NAMES:
            _require(_identity(stage) == identity)
            fd = os.open(stage / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb", buffering=0) as out:

                def check(prior: int = allocated) -> None:
                    _require(prior + _blocks(stage.lstat()) + _blocks(os.fstat(out.fileno())) < budget)

                actual, _ = _read_private(sources[name], deadline, out, check, expected[name]["bytes"])
                _require(actual == expected[name])
                os.fsync(out.fileno())
                check()
                allocated += _blocks(os.fstat(out.fileno()))
        sync_directory(stage)
        verify(stage)
        _require(_inventory(sources, deadline) == (expected, originals) and _identity(stage) == identity)
        _require(_blocks(stage.lstat()) + sum(_blocks((stage / n).lstat()) for n in _NAMES) < budget)
        _time(deadline)
        _publish(stage, destination)
        published = True
        sync_directory(parent)
    finally:
        if not published and stage.exists() and _identity(stage) == identity:
            shutil.rmtree(stage)
