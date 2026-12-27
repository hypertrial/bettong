"""Durable, ordered reader phases. Private staging is bounded by the admitted wave."""

import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import native, stream, stream_phase, stream_plan, stream_readers
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import PolicyDeniedError
from bettong.store import MAX_PACK_BYTES, Store
from bettong.stream import _require
from bettong.stream_phase import Edition

if TYPE_CHECKING:
    from bettong.stream_sources import Source

type Sources = dict[str, "Source"]

PHASES = ("decode_population", "validate_population", "compare_readers")


def _edition(contract: Mapping[str, Any], folder: Path, store: Store, pins: Mapping[str, str]) -> Edition:
    pin = contract["extensions"]["x_stream_inventory"]
    _require(pins.get("stream_inventory") == pin)
    inventory = store.get_asset(pin)
    _require(stream_plan.configuration(contract, folder) == inventory)
    return retained_edition(contract, store, pins)


def retained_edition(contract: Mapping[str, Any], store: Store, pins: Mapping[str, str]) -> Edition:
    """Rebuild from authenticated store objects only, without access to the source folder."""
    pin = contract["extensions"]["x_stream_inventory"]
    _require(pins.get("stream_inventory") == pin)
    inventory = store.get_asset(pin)
    if "x_stream_truth" in contract["extensions"]:
        _require(pins.get("stream_truth") == contract["extensions"]["x_stream_truth"])
        stream_plan.validate_truth(contract, inventory, store.get_asset(pins["stream_truth"]))
    else:
        _require("stream_truth" not in pins)
    sources = store.get_asset(pins["sources"])
    edition = stream_plan.bind_edition(contract, inventory, sources, inventory_sha=pin)
    receipt = {
        "schema": "bettong.hourly-acquisition/1",
        "edition": edition.digest(),
        "inventory": pin,
        "plan": edition.plan,
        "sources": pins["sources"],
        "engine": edition.engine,
    }
    _require(store.get_asset(pins["stream_edition"]) == receipt)
    return edition


def _directory(root: Path, name: str) -> Path:
    path = root / name
    path.mkdir(mode=0o700)
    stream._private(path)
    return path


def _raw(store: Store, sha: str) -> Path:
    """Locate a raw object. Callers authenticate its content while copying or via _digest."""
    _require(stream._hash(sha))
    return store._object("raw", sha)


def source_map(contract: Mapping[str, Any], store: Store, pins: Mapping[str, str]) -> Sources:
    """Resolve only explicitly frozen synthetic replacements. Never infer a missing file."""
    if not stream_plan.delta_mode(contract):
        _require("stream_delta" not in pins and "stream_selection" not in pins)
        return {}
    from bettong import stream_sources

    for key in ("stream_inventory", "stream_selection", "stream_delta"):
        _require(pins[key] == contract["extensions"]["x_" + key])
    history = store.get_asset(pins["stream_history"])
    previous = history["predecessor"]
    _require(
        history["contract"] == contract["content_sha256"]
        and previous["subject"]["edition"] == pins["supersedes"]
    )
    original = store.get_asset(previous["bindings"]["stream_inventory"])
    return stream_sources.describe(
        original,
        store.get_asset(pins["stream_inventory"]),
        store.get_asset(pins["stream_selection"]),
        store.get_asset(pins["stream_delta"]),
    )


def _size(store: Store, files: dict[str, str], sparse: Sources | None = None) -> int:
    total = 0
    for name, sha in files.items():
        if sparse and name in ("daily", "hourly"):
            _require(sha in sparse and sparse[sha].table == name)
            total += sparse[sha].budget()
        else:
            total += _raw(store, sha).lstat().st_size
    return total


def _stage(
    store: Store,
    path: Path,
    files: dict[str, str],
    deadline: float,
    *,
    maximum: int | None = None,
    sparse: Sources | None = None,
) -> None:
    """Never expose the raw store inode or other parts to a reader via its inputs."""
    staged = 0
    for name, sha in files.items():
        _require(name in stream._TABLES and time.monotonic() < deadline)
        target = path / (name + ".parquet")
        if sparse and name in ("daily", "hourly"):
            _require(sha in sparse and sparse[sha].table == name)
            descriptor = sparse[sha]
            staged += descriptor.budget()
            _require(maximum is None or staged <= maximum)
            # Whole wave has been reserved before dispatch. Recheck the local
            # bound before exposing any reconstructed file to a reader.
            store._reserve(staged)
            descriptor.stage(store, target, deadline, store._reserve)
            continue
        raw = _raw(store, sha)
        with os.fdopen(os.open(raw, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
            before = os.fstat(src.fileno())
            _require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1)
            _require(0 < before.st_size < stream._LIMIT)
            staged += before.st_size
            _require(maximum is None or staged <= maximum)
            store._reserve(staged)
            with target.open("xb") as dst:
                digest = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    chunk = src.read(min(remaining, 1 << 20))
                    _require(chunk and time.monotonic() < deadline)
                    digest.update(chunk)
                    dst.write(chunk)
                    remaining -= len(chunk)
                _require(not src.read(1) and digest.hexdigest() == sha)
            after = raw.lstat()
            _require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns)
        _require(stream._digest(target, before.st_size) == sha)


def _compare_pack(store: Store, pin: str, lines: Iterator[bytes]) -> None:
    """Authenticate the retained pack around an exact, bounded fresh comparison."""
    try:
        _compare_pack_checked(store, pin, lines)
    except OSError:
        _require(False)


def _compare_pack_checked(store: Store, pin: str, lines: Iterator[bytes]) -> None:
    _require(stream._hash(pin))
    path = store._object("assets", pin + ".jsonl")
    _require(stream._digest(path, MAX_PACK_BYTES) == pin)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1)
        _require(0 < before.st_size <= MAX_PACK_BYTES)
        count = 0
        for line in lines:
            _require(type(line) is bytes and 0 < len(line) + 1 <= stream_phase._LINE)
            _require(b"\n" not in line and b"\r" not in line)
            expected = line + b"\n"
            _require(handle.read(len(expected)) == expected)
            count += 1
        _require(count > 0 and not handle.read(1))
        after = path.lstat()
        _require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns)
    _require(stream._digest(path, MAX_PACK_BYTES) == pin)


def run_phase(
    phase: str,
    contract: Mapping[str, Any],
    folder: Path,
    store: Store,
    digests: Mapping[str, str],
    *,
    workers: int = 1,
    deadline: float,
) -> tuple[dict[str, str], dict[str, int]]:
    """Check all carried inputs before and after a complete phase, then return ledger outputs."""
    _require(phase in PHASES and 0 < deadline - time.monotonic() <= 3600)
    pins = dict(digests)
    edition = _edition(contract, folder, store, pins)
    sparse = source_map(contract, store, pins)
    trusted = edition.digest()
    engine = native.binding(contract)
    _require(engine.sha256 == edition.engine)
    scratch = store.root / "scratch"
    store.require_writer()
    stream._private(scratch)
    columns: list[dict[str, str]] = []
    frames: list[dict[str, Any]] = []
    if phase != "decode_population":
        saved = store.get_asset(pins["stream_columns"])
        columns = saved["parts"]
        _require(saved == _manifest("columns", trusted, columns) and len(columns) == len(edition.parts))
    if phase == "compare_readers":
        saved = store.get_asset(pins["stream_frame"])
        frames = saved["parts"]
        _require(saved == _manifest("frame", trusted, frames) and len(frames) == len(edition.parts))

    _require(type(workers) is int and workers > 0)
    width = min(6, workers)
    pending = len(edition.parts) * stream_phase._LINE if phase == "compare_readers" else 0

    role = "primary" if phase == "decode_population" else "second"

    def stage_wave(
        root: Path, indices: range
    ) -> tuple[list[tuple[Path, Path, stream.Part]], list[tuple[stream.Part, stream.ReaderOutput]]]:
        # The writer holds the store lock. Charge the whole wave, including
        # the open pack and batch request/reply, before releasing any work.
        reserve = pending + (len(indices) + 1) * (131072 + stream_phase._LINE)
        jobs = []
        retained_inputs = []
        for i in indices:
            part = edition.parts[i].part
            sources = part.fields()["sources"]
            if phase != "validate_population":
                job = _directory(root, f"job-{i}")
                source = _directory(job, "input")
                output = _directory(job, "output")
                raw = _size(store, sources, sparse)
                reserve += raw
                store._reserve(reserve)
                _stage(store, source, sources, deadline, maximum=raw, sparse=sparse)
                limit = stream_readers.file_limit(source)
                reserve += stream_readers.launch_bytes(
                    contract, folder, role, output, stream_readers._OUTPUTS
                )
                reserve += len(stream_readers._OUTPUTS) * limit
                if phase == "decode_population":
                    reserve += limit  # durable frame installation
                jobs.append((source, output, part))
            if phase != "decode_population":
                retained = columns[i]
                _require(retained == {**sources, "frame": retained["frame"]})
                if phase == "compare_readers":
                    frame_limit = stream_readers.file_limit(jobs[-1][0])
                    _require(_raw(store, retained["frame"]).lstat().st_size <= frame_limit)
                    size = _size(store, sources, sparse) + frame_limit
                else:
                    size = _size(store, retained, sparse)
                reserve += size
                store._reserve(reserve)
                path = _directory(root, f"retained-{i}")
                _stage(store, path, retained, deadline, maximum=size, sparse=sparse)
                primary = stream.ReaderOutput(path, sources)
                _require(primary.inventory(part) == retained)
                retained_inputs.append((part, primary))
        store._reserve(reserve)
        return jobs, retained_inputs

    def process() -> Iterator[bytes]:
        start, capacity = 0, width
        while start < len(edition.parts):
            _require(time.monotonic() < deadline)
            indices = range(start, min(start + capacity, len(edition.parts)))
            with tempfile.TemporaryDirectory(dir=scratch) as temp:
                root = Path(temp)
                stream._private(root)
                work = _directory(root, "work")
                try:
                    jobs, retained_inputs = stage_wave(root, indices)
                except PolicyDeniedError as error:
                    # Only staging is retryable. No reader, ledger or durable write has started.
                    if len(indices) == 1 or error.code != "store_cap_exceeded":
                        raise
                    capacity = len(indices) // 2
                    continue
                start = indices.stop
                group = edition.parts[indices.start : indices.stop]
                n = len(group)
                parallel = stream.Parallelism(n, n * 1_000_000_000)
                if phase == "validate_population":
                    if n == 1:
                        part, primary = retained_inputs[0]
                        inspected = [stream.inspect_primary(engine, part, primary, work, deadline=deadline)]
                    else:
                        inspected = stream.inspect_batch(
                            engine, tuple(retained_inputs), work, deadline=deadline, parallel=parallel
                        )
                    for i, (part, primary), (roots, largest) in zip(
                        indices, retained_inputs, inspected, strict=True
                    ):
                        _require(
                            primary.inventory(part) == columns[i] and roots["frame"] == edition.parts[i].frame
                        )
                        frames.append(stream._agreement(part, roots, largest))
                    continue
                if n == 1:
                    source, output, part = jobs[0]
                    readers = [
                        stream_readers.execute(
                            contract, folder, source, output, role=role, part=part, deadline=deadline
                        )
                    ]
                else:
                    readers = stream_readers.execute_wave(
                        contract, folder, tuple(jobs), role=role, deadline=deadline
                    )
                inventories = [
                    reader.inventory(part) for (_, _, part), reader in zip(jobs, readers, strict=True)
                ]
                if phase == "decode_population":
                    for (source, output, part), reader, files in zip(jobs, readers, inventories, strict=True):
                        _require(
                            reader.directory == output
                            and files == {**part.fields()["sources"], "frame": files["frame"]}
                        )
                        frame = output / "frame.parquet"
                        _require(
                            store.ingest_file(frame, max_bytes=stream_readers.file_limit(source))
                            == files["frame"]
                        )
                        _require(reader.inventory(part) == files)
                        columns.append(files)
                    continue
                window = Edition(
                    edition.plan,
                    edition.engine,
                    group,
                    sum(f.part.units for f in group),
                    sum(f.part.rows for f in group),
                )
                pairs = [
                    (primary, reader) for (_, primary), reader in zip(retained_inputs, readers, strict=True)
                ]
                digest = window.digest()
                if n == 1:
                    sha = stream_phase.compare(engine, window, digest, pairs, work, deadline=deadline)
                else:
                    sha = stream_phase.compare(
                        engine,
                        window,
                        digest,
                        pairs,
                        work,
                        deadline=deadline,
                        batch_size=n,
                        parallel=parallel,
                    )
                expected = hashlib.sha256()
                lines = []
                for i, (_, output, part), (primary, reader), files in zip(
                    indices, jobs, pairs, inventories, strict=True
                ):
                    body = frames[i]
                    agreement = {**body, "digest": digest_of(body)}
                    stream._bound_agreement(part, agreement)
                    _require(agreement["roots"]["frame"] == edition.parts[i].frame)
                    _require(
                        reader.directory == output
                        and columns[i] == primary.inventory(part)
                        and files == reader.inventory(part)
                    )
                    row = {"edition": digest, "agreement": agreement, "readers": [columns[i], files]}
                    expected.update(canonical_json_bytes(row) + b"\n")
                    line = canonical_json_bytes({**row, "edition": trusted})
                    _require(len(line) + 1 <= stream_phase._LINE)
                    lines.append(line)
                _require(
                    sha
                    == expected.hexdigest()
                    == stream._digest(work / "agreement.jsonl", n * stream_phase._LINE)
                )
            _require(time.monotonic() < deadline)
            yield from lines

    if phase == "compare_readers":
        if "stream_agreements" in pins:
            _compare_pack(store, pins["stream_agreements"], process())
            outputs = {"stream_agreements": pins["stream_agreements"]}
        else:
            outputs = {"stream_agreements": store.put_pack(process())}
    else:
        _require(next(process(), None) is None)
        if phase == "decode_population":
            outputs = {"stream_columns": store.put_asset(_manifest("columns", trusted, columns))}
        else:
            outputs = {"stream_frame": store.put_asset(_manifest("frame", trusted, frames))}
    _require(len(columns) == len(edition.parts))
    for files in columns:
        for table, sha in files.items():
            if sparse and table in ("hourly", "daily"):
                _require(sha in sparse and sparse[sha].table == table)
                sparse[sha].check(store, deadline)
            else:
                _require(stream._digest(_raw(store, sha), stream._LIMIT - 1) == sha)
    _require(source_map(contract, store, pins) == sparse)
    for key in ("stream_columns", "stream_frame"):
        if key in pins:
            store.check_asset(pins[key])
    _require(digests == pins and _edition(contract, folder, store, pins).digest() == trusted)
    _require(time.monotonic() < deadline)
    return outputs, {"units": edition.units, "hourly_rows": edition.rows, "parts": len(edition.parts)}


def _manifest(name: str, trusted: str, parts: list[Any]) -> dict[str, Any]:
    return {"schema": f"bettong.hourly-{name}/1", "edition": trusted, "parts": parts}
