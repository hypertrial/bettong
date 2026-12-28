"""Versioned compressed transport and independent projection recount."""

import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, cast

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, sync_directory
from bettong.ledger import Actor, Ledger
from bettong.population import Search, _require, _validate
from bettong.population_check import _recheck
from bettong.population_codec import ChunkReader, encode
from bettong.population_replay import _METADATA
from bettong.population_transfer import _NAMES, _budget, _inventory
from bettong.stream_transfer import MAX_BYTES, _blocks, _directory, _identity, _publish, _read_private, _time

_STREAMS = ("candidate-a.tsv", "candidate-b.tsv", "target-a.tsv", "target-b.tsv", "results.jsonl")
_PLAIN = tuple(n for n in _NAMES if n not in _STREAMS)
_ENVELOPE = "envelope.json"
_LAYOUT = set(_PLAIN) | {n + ".z" for n in _STREAMS} | {_ENVELOPE}
_ENVELOPE_LIMIT = 16 * 1024 * 1024
_METADATA_LIMITS = {
    "contract.json": 8192,
    "history.jsonl": 65536,
    "result.json": 8192,
    "verification.jsonl": 65536,
}


def _metadata_limits(original: dict[str, Any]) -> None:
    for name, limit in _METADATA_LIMITS.items():
        item = original[name]
        _require(type(item) is dict and type(item.get("bytes")) is int and 0 <= item["bytes"] <= limit)


def _names(root: Path) -> None:
    remaining = _LAYOUT.copy()
    with os.scandir(root) as entries:
        for entry in entries:
            _require(entry.name in remaining)
            remaining.remove(entry.name)
    _require(not remaining)


def _hold(path: Path, stack: ExitStack, deadline: float) -> tuple[BinaryIO, os.stat_result]:
    _time(deadline)
    f = stack.enter_context(
        open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK))
    )
    old = os.fstat(f.fileno())
    _require(
        stat.S_ISREG(old.st_mode)
        and old.st_uid == os.getuid()
        and old.st_nlink == 1
        and not old.st_mode & 0o077
    )
    _require(os.path.samestat(old, path.lstat()))
    return f, old


def _same(path: Path, f: BinaryIO, old: os.stat_result) -> None:
    now = os.fstat(f.fileno())
    _require(
        os.path.samestat(now, path.lstat())
        and now.st_nlink == 1
        and now.st_uid == os.getuid()
        and not now.st_mode & 0o077
    )
    _require(
        all(
            getattr(now, k) == getattr(old, k)
            for k in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        )
    )


def _open_kit(
    root: Path, expected_digest: str, deadline: float, stack: ExitStack
) -> tuple[
    dict[str, Any], dict[str, tuple[BinaryIO, os.stat_result]], dict[str, ChunkReader], Callable[[], None]
]:
    _directory(root)
    root_stat = root.lstat()
    _names(root)
    held: dict[str, tuple[BinaryIO, os.stat_result]] = {}
    for name in sorted(_LAYOUT):
        f, info = _hold(root / name, stack, deadline)
        _require(all(not os.path.samestat(info, old) for _, old in held.values()))
        held[name] = (f, info)
    envelope_file, envelope_info = held[_ENVELOPE]
    _require(envelope_info.st_size <= _ENVELOPE_LIMIT)
    raw = envelope_file.read(_ENVELOPE_LIMIT + 1)
    _require(hashlib.sha256(raw).hexdigest() == expected_digest)
    env = loads_strict(raw)
    _require(
        type(env) is dict
        and set(env) == {"schema", "original", "streams"}
        and env["schema"] == "bettong.population-compressed/1"
        and canonical_json_bytes(env) == raw
    )
    original, metadata = env["original"], env["streams"]
    _require(
        type(original) is dict
        and set(original) == set(_NAMES)
        and type(metadata) is dict
        and set(metadata) == set(_STREAMS)
    )
    _metadata_limits(original)
    readers: dict[str, ChunkReader] = {}
    for name in _STREAMS:
        item = original[name]
        _require(type(item) is dict and set(item) == {"bytes", "sha256"})
        readers[name] = ChunkReader(
            held[name + ".z"][0], metadata[name], size=item["bytes"], sha256=item["sha256"], deadline=deadline
        )

    def stable() -> None:
        _time(deadline)
        _names(root)
        current = root.lstat()
        _require(
            os.path.samestat(root_stat, current)
            and root_stat.st_ctime_ns == current.st_ctime_ns
            and root_stat.st_mtime_ns == current.st_mtime_ns
        )
        for name, (f, old) in held.items():
            _same(root / name, f, old)
        envelope_file.seek(0)
        _require(envelope_file.read(_ENVELOPE_LIMIT + 1) == raw)
        for name in _PLAIN:
            item = original[name]
            _require(type(item) is dict and set(item) == {"bytes", "sha256"})
            f, info = held[name]
            _require(info.st_size == item["bytes"])
            f.seek(0)
            h = hashlib.sha256()
            left = info.st_size
            while left:
                _time(deadline)
                block = f.read(min(left, 1048576))
                _require(bool(block))
                h.update(block)
                left -= len(block)
            _require(not f.read(1) and h.hexdigest() == item["sha256"])
        for reader in readers.values():
            reader.verify()
        for name, (f, old) in held.items():
            _same(root / name, f, old)
        _names(root)
        final_root = root.lstat()
        _require(
            os.path.samestat(root_stat, final_root)
            and root_stat.st_ctime_ns == final_root.st_ctime_ns
            and root_stat.st_mtime_ns == final_root.st_mtime_ns
        )
        _time(deadline)

    stable()
    return env, held, readers, stable


def export_compressed(
    files: Mapping[str, Path],
    destination: Path,
    *,
    trusted: str,
    deadline: float,
    reserve: Callable[[int], None],
) -> str:
    """Export compressed streams; return the externally pinned envelope digest."""
    sources = dict(files)
    original, identities = _inventory(sources, deadline)
    _require(digest_of(original) == trusted)
    _metadata_limits(original)
    _directory(destination.parent)
    if os.path.lexists(destination):
        _directory(destination)
        envelope_item, _ = _read_private(destination / _ENVELOPE, deadline)
        _require(envelope_item["bytes"] <= _ENVELOPE_LIMIT)
        envelope_digest = cast(str, envelope_item["sha256"])
        with ExitStack() as stack:
            env, held, _, stable = _open_kit(destination, envelope_digest, deadline, stack)
            _require(env["original"] == original)
            _require(all((info.st_dev, info.st_ino) not in identities for _, info in held.values()))
            for name in _STREAMS:
                source, before = _hold(sources[name], stack, deadline)
                _require(
                    (before.st_dev, before.st_ino) in identities and before.st_size == original[name]["bytes"]
                )
                delivered = held[name + ".z"][0]
                delivered.seek(0)

                class CompareSink:
                    def __init__(self, stream: BinaryIO) -> None:
                        self.stream = stream

                    def seek(self, offset: int, whence: int = 0) -> int:
                        _require(offset == 0 and whence == 2)
                        return 0

                    def write(self, data: bytes) -> int:
                        _time(deadline)
                        _require(self.stream.read(len(data)) == data)
                        return len(data)

                    def flush(self) -> None:
                        _require(self.stream.read(1) == b"")

                metadata = encode(
                    source,
                    cast(BinaryIO, CompareSink(delivered)),
                    size=original[name]["bytes"],
                    sha256=original[name]["sha256"],
                    deadline=deadline,
                )
                _require(metadata == env["streams"][name])
                _same(sources[name], source, before)
            _require(_inventory(sources, deadline) == (original, identities))
            stable()
            _require(_inventory(sources, deadline) == (original, identities))
            sync_directory(destination.parent)
        _time(deadline)
        return envelope_digest

    # First pass authenticates each logical source and plans exact zlib bytes.
    class CountingSink:
        def __init__(self) -> None:
            self.size = 0

        def seek(self, offset: int, whence: int = 0) -> int:
            _require(offset == 0 and whence == 2 and self.size == 0)
            return 0

        def write(self, data: bytes) -> int:
            _time(deadline)
            self.size += len(data)
            return len(data)

        def flush(self) -> None:
            _time(deadline)

    planned: dict[str, Any] = {}
    with ExitStack() as stack:
        for name in _STREAMS:
            source, before = _hold(sources[name], stack, deadline)
            _require(
                (before.st_dev, before.st_ino) in identities and before.st_size == original[name]["bytes"]
            )
            counter = CountingSink()
            planned[name] = encode(
                source,
                cast(BinaryIO, counter),
                size=original[name]["bytes"],
                sha256=original[name]["sha256"],
                deadline=deadline,
            )
            _require(counter.size == planned[name]["compressed_size"])
            _same(sources[name], source, before)
    _require(_inventory(sources, deadline) == (original, identities))
    raw = canonical_json_bytes(
        {"schema": "bettong.population-compressed/1", "original": original, "streams": planned}
    )
    _require(len(raw) <= _ENVELOPE_LIMIT)
    budget = _budget(
        [planned[n]["compressed_size"] for n in _STREAMS]
        + [original[n]["bytes"] for n in _PLAIN]
        + [len(raw)]
    )
    _require(budget < MAX_BYTES)
    reserve(budget)
    _time(deadline)
    stage = Path(tempfile.mkdtemp(prefix=".population-compressed-", dir=destination.parent))
    identity = _identity(stage)
    published = False
    try:
        streams: dict[str, Any] = {}

        def allocation() -> None:
            _time(deadline)
            _require(_identity(stage) == identity)
            _require(_blocks(stage.lstat()) + sum(_blocks(p.lstat()) for p in stage.iterdir()) < budget)

        for name in _NAMES:
            outname = name + ".z" if name in _STREAMS else name
            fd = os.open(stage / outname, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w+b", buffering=0) as out:
                if name in _STREAMS:
                    with ExitStack() as stack:
                        source, before = _hold(sources[name], stack, deadline)
                        _require(
                            (before.st_dev, before.st_ino) in identities
                            and before.st_size == original[name]["bytes"]
                        )

                        class Bounded:
                            def __init__(self, plan: dict[str, Any]) -> None:
                                self.plan = plan
                                self.index = 0
                                self.total = 0

                            def write(self, data: bytes) -> int:
                                _time(deadline)
                                chunks = self.plan["chunks"]
                                _require(self.index < len(chunks))
                                entry = chunks[self.index]
                                _require(
                                    entry["offset"] == self.total
                                    and entry["compressed_size"] == len(data)
                                    and entry["compressed_sha256"] == hashlib.sha256(data).hexdigest()
                                )
                                _require(self.total + len(data) <= self.plan["compressed_size"])
                                result = out.write(data)
                                _require(result == len(data))
                                self.index += 1
                                self.total += result
                                allocation()
                                return result

                            def seek(self, offset: int, whence: int = 0) -> int:
                                return out.seek(offset, whence)

                            def flush(self) -> None:
                                _require(
                                    self.index == len(self.plan["chunks"])
                                    and self.total == self.plan["compressed_size"]
                                )
                                out.flush()

                        streams[name] = encode(
                            source,
                            cast(BinaryIO, Bounded(planned[name])),
                            size=original[name]["bytes"],
                            sha256=original[name]["sha256"],
                            deadline=deadline,
                        )
                        _require(streams[name] == planned[name])
                        _same(sources[name], source, before)
                else:
                    item, _ = _read_private(sources[name], deadline, out, allocation, original[name]["bytes"])
                    _require(item == original[name])
                os.fsync(out.fileno())
                allocation()
        _require(streams == planned)
        fd = os.open(stage / _ENVELOPE, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb", buffering=0) as f:
            _require(f.write(raw) == len(raw))
            os.fsync(f.fileno())
        allocation()
        digest = hashlib.sha256(raw).hexdigest()
        with ExitStack() as stack:
            env, _, _, stable = _open_kit(stage, digest, deadline, stack)
            _require(env["original"] == original)
            stable()
        _require(_inventory(sources, deadline) == (original, identities))
        allocation()
        sync_directory(stage)
        _publish(stage, destination)
        published = True
        sync_directory(destination.parent)
        with ExitStack() as stack:
            delivered_env, _, _, stable = _open_kit(destination, digest, deadline, stack)
            _require(delivered_env["original"] == original)
            stable()
        _require(_inventory(sources, deadline) == (original, identities))
        _time(deadline)
        return digest
    finally:
        if not published and stage.exists() and _identity(stage) == identity:
            shutil.rmtree(stage)


def replay_compressed(
    spec: Search,
    root: Path,
    investigation: str,
    candidate_head: str,
    verifier_head: str,
    scratch: Path,
    *,
    envelope_digest: str,
    deadline: float,
    reserve: Callable[[int], None],
    expected_operator: Actor | None = None,
) -> dict[str, Any]:
    """Recount both projections against externally trusted envelope and ledger heads."""
    _validate(spec)
    _directory(root)
    _directory(scratch)
    _require(root.resolve() != scratch.resolve() and root.resolve() not in scratch.resolve().parents)
    reserve(2 * 1024 * 1024)
    _time(deadline)
    with ExitStack() as stack:
        env, held, readers, stable = _open_kit(root, envelope_digest, deadline, stack)
        for name, pin in [
            ("target-a.tsv", spec.targets),
            ("target-b.tsv", spec.targets),
            ("candidate-a.tsv", spec.candidates),
            ("candidate-b.tsv", spec.candidates),
        ]:
            _require(env["original"][name] == {"bytes": pin.size, "sha256": pin.sha256})
        _require(env["original"]["results.jsonl"]["bytes"] <= spec.output_bytes)
        with tempfile.TemporaryDirectory(dir=scratch, prefix="population-compressed-replay-") as tmp:
            work = Path(tmp)
            verification = held["verification.jsonl"][0]
            verification.seek(0)
            raw = verification.read(65537)
            _require(len(raw) <= 65536)
            path = work / "original.jsonl"
            path.write_bytes(raw)
            events = Ledger(path).events()
            _require(
                len(events) == 1
                and events[0]["hash"] == verifier_head
                and raw == canonical_json_bytes(events[0]) + b"\n"
            )
            event = events[0]
            a = event["actor"]
            verifier = Actor(a["role"], a["agent_id"], a["session_id"])
            stable()
            reconstructed = _recheck(
                spec,
                root,
                (root / "target-a.tsv", root / "target-b.tsv"),
                (root / "candidate-a.tsv", root / "candidate-b.tsv"),
                investigation,
                candidate_head,
                verifier,
                work / "recount.jsonl",
                expected_operator=expected_operator,
                _held=readers,
                _stable_extra=stable,
            )
            _require(
                {k: v for k, v in event.items() if k not in _METADATA}
                == {k: v for k, v in reconstructed.items() if k not in _METADATA}
            )
            stable()
    _time(deadline)
    return event
