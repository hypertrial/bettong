"""Private immutable delivery of an authenticated edition and its evidence CSV."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from bettong import stream, stream_transfer
from bettong.canonical import canonical_json_bytes, sync_directory


def _spec(manifest: dict[str, Any]) -> tuple[dict[str, Any], bytes, bool]:
    claim = manifest["claim"]
    stream._require("csv_delivery" not in claim or claim["csv_delivery"] == "on-demand-v1")
    on_demand = "csv_delivery" in claim
    item = claim["evidence_csv"]
    stream._require(
        type(item) is dict
        and item.keys() == {"sha256", "bytes"}
        and stream._hash(item["sha256"])
        and type(item["bytes"]) is int
        and 0 <= item["bytes"] < stream_transfer.MAX_BYTES
    )
    body = canonical_json_bytes(manifest)
    stream._require(len(body) < stream_transfer.MAX_BYTES)
    return dict(item), body, on_demand


def _parent(destination: Path) -> tuple[Path, tuple[int, int]]:
    stream._require(destination.is_absolute() and destination.name not in ("", ".", ".."))
    parent = destination.parent
    stream._private(parent)
    return parent, stream_transfer._identity(parent)


def _same(parent: Path, identity: tuple[int, int], deadline: float) -> None:
    stream._require(time.monotonic() < deadline)
    stream._private(parent)
    stream._require(stream_transfer._identity(parent) == identity)


def check(destination: Path, manifest: dict[str, Any], *, deadline: float) -> None:
    """Authenticate the complete private directory layout and its recorded files."""
    destination = Path(destination)
    parent, parent_id = _parent(destination)
    expected, body, on_demand = _spec(manifest)
    stream._private(destination)
    identity = stream_transfer._identity(destination)
    names = {"edition.json"} if on_demand else {"evidence.csv", "edition.json"}
    stream._require({entry.name for entry in os.scandir(destination)} == names)
    edition, edition_id = stream_transfer._read(destination / "edition.json", "ledger.jsonl", deadline)
    stream._require(edition == {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)})
    if not on_demand:
        csv, csv_id = stream_transfer._read(destination / "evidence.csv", "ledger.jsonl", deadline)
        stream._require(csv == expected and csv_id != edition_id)
    stream._private(destination)
    stream._require(stream_transfer._identity(destination) == identity)
    stream._require({entry.name for entry in os.scandir(destination)} == names)
    _same(parent, parent_id, deadline)


def deliver(
    destination: Path,
    manifest: dict[str, Any],
    csv: Iterable[bytes],
    *,
    deadline: float,
    reserve: Callable[[int], None],
) -> None:
    """Publish a private complete directory once, or authenticate an exact existing delivery.

    The caller holds the capacity reservation until staging is gone and owns ledger ordering.
    """
    destination = Path(destination)
    parent, parent_id = _parent(destination)
    expected, body, on_demand = _spec(manifest)
    _same(parent, parent_id, deadline)
    exists = os.path.lexists(destination)
    if exists:
        check(destination, manifest, deadline=deadline)
    budget = (
        sum(
            (n + 4095) // 4096 * 4096 for n in ((len(body),) if on_demand else (expected["bytes"], len(body)))
        )
        + (1 if on_demand else 2) * 65536
        + 1048576
        + 32 * 1024 * 1024
    )
    if not exists:
        stream._require(budget < stream_transfer.MAX_BYTES)
        reserve(budget)
        _same(parent, parent_id, deadline)
    stage = None if exists else Path(tempfile.mkdtemp(prefix=".bettong-delivery-", dir=parent))
    identity = None if stage is None else stream_transfer._identity(stage)
    published = False
    try:
        digest = hashlib.sha256()
        count = 0
        out = None
        if stage is not None and not on_demand:
            fd = os.open(stage / "evidence.csv", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            out = os.fdopen(fd, "wb", buffering=0)
        try:
            if out is not None:
                assert stage is not None
                os.ftruncate(out.fileno(), expected["bytes"])
                info = os.fstat(out.fileno())
                _same(parent, parent_id, deadline)
                stream._require(
                    info.st_size == expected["bytes"]
                    and stream_transfer._identity(stage) == identity
                    and stream_transfer._blocks(info) + stream_transfer._blocks(stage.lstat()) < budget
                )
            for piece in csv:
                _same(parent, parent_id, deadline)
                stream._require(type(piece) is bytes)
                count += len(piece)
                stream._require(count <= expected["bytes"])
                digest.update(piece)
                if out is not None:
                    remaining = memoryview(piece)
                    while remaining:
                        n = out.write(remaining)
                        stream._require(type(n) is int and 0 < n <= len(remaining))
                        remaining = remaining[n:]
                        _same(parent, parent_id, deadline)
                        assert stage is not None
                        stream._require(
                            stream_transfer._identity(stage) == identity
                            and stream_transfer._blocks(os.fstat(out.fileno()))
                            + stream_transfer._blocks(stage.lstat())
                            < budget
                        )
            stream._require(canonical_json_bytes(manifest) == body)
            stream._require(count == expected["bytes"] and digest.hexdigest() == expected["sha256"])
            if out is not None:
                stream._require(os.fstat(out.fileno()).st_size == expected["bytes"])
                os.fsync(out.fileno())
        finally:
            if out is not None:
                out.close()
        if stage is None:
            check(destination, manifest, deadline=deadline)
            return
        stream._require(stream_transfer._identity(stage) == identity)
        fd = os.open(stage / "edition.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        stream._require(
            sum(
                stream_transfer._blocks(path.lstat())
                for path in (
                    (stage, stage / "edition.json")
                    if on_demand
                    else (stage, stage / "evidence.csv", stage / "edition.json")
                )
            )
            < budget
        )
        sync_directory(stage)
        check(stage, manifest, deadline=deadline)
        stream._require(stream_transfer._identity(stage) == identity)
        _same(parent, parent_id, deadline)
        stream_transfer._publish(stage, destination)
        published = True
        sync_directory(parent)
        check(destination, manifest, deadline=deadline)
    finally:
        if not published and stage is not None and os.path.lexists(stage):
            if (
                stream_transfer._identity(stage) == identity
                and stream_transfer._identity(parent) == parent_id
            ):
                shutil.rmtree(stage)
