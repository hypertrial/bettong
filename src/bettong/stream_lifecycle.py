"""Durable, ordered reader phases. Only one part's private staging exists at a time."""

import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from bettong import native, stream, stream_phase, stream_plan, stream_readers
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.store import Store
from bettong.stream import _require
from bettong.stream_phase import Edition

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


def _stage(store: Store, path: Path, files: dict[str, str], deadline: float) -> None:
    """Never expose the raw store inode or other parts to a reader via its inputs."""
    staged = 0
    for name, sha in files.items():
        _require(name in stream._TABLES and time.monotonic() < deadline)
        raw = _raw(store, sha)
        target = path / (name + ".parquet")
        with os.fdopen(os.open(raw, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
            before = os.fstat(src.fileno())
            _require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1)
            _require(0 < before.st_size < stream._LIMIT)
            staged += before.st_size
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


def run_phase(
    phase: str,
    contract: Mapping[str, Any],
    folder: Path,
    store: Store,
    digests: Mapping[str, str],
    *,
    deadline: float,
) -> tuple[dict[str, str], dict[str, int]]:
    """Check all carried inputs before and after a complete phase, then return ledger outputs."""
    _require(phase in PHASES and 0 < deadline - time.monotonic() <= 3600)
    pins = dict(digests)
    edition = _edition(contract, folder, store, pins)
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

    def process() -> Iterator[bytes]:
        for index, frozen in enumerate(edition.parts):
            part = frozen.part
            sources = part.fields()["sources"]
            _require(time.monotonic() < deadline)
            # The pack may still be a growing temporary file, outside Store._used.
            pending = len(edition.parts) * stream_phase._LINE if phase == "compare_readers" else 0
            work_bytes = 2 * 65536 + stream_phase._LINE
            raw_bytes = sum(_raw(store, sha).lstat().st_size for sha in sources.values())
            store._reserve(pending + work_bytes + raw_bytes)
            with tempfile.TemporaryDirectory(dir=scratch) as temp:
                root = Path(temp)
                stream._private(root)
                if phase != "validate_population":
                    job = _directory(root, "job")
                    source = _directory(job, "input")
                    _stage(store, source, sources, deadline)
                    # Both reader and durable copies can coexist. Charge the four
                    # output paths plus the frame install or restored primary.
                    limit = stream_readers.file_limit(source)
                    role = "primary" if phase == "decode_population" else "second"
                    extra = stream_readers.launch_bytes(
                        contract, folder, role, job / "output", stream_readers._OUTPUTS
                    )
                    store._reserve(pending + work_bytes + extra + 2 * raw_bytes + 5 * limit)
                    reader = stream_readers.execute(
                        contract,
                        folder,
                        source,
                        _directory(job, "output"),
                        role=role,
                        part=part,
                        deadline=deadline,
                    )
                    files = reader.inventory(part)
                    if phase == "decode_population":
                        _require(files == {**sources, "frame": files["frame"]})
                        frame = reader.directory / "frame.parquet"
                        _require(store.ingest_file(frame, max_bytes=stream._LIMIT - 1) == files["frame"])
                        _require(reader.inventory(part) == files)
                        columns.append(files)
                        continue
                retained = columns[index]
                _require(retained == {**sources, "frame": retained["frame"]})
                frame_size = _raw(store, retained["frame"]).lstat().st_size
                if phase == "validate_population":
                    store._reserve(work_bytes + raw_bytes + frame_size)
                else:
                    _require(frame_size <= limit)
                path = _directory(root, "retained")
                _stage(store, path, retained, deadline)
                primary = stream.ReaderOutput(path, sources)
                _require(primary.inventory(part) == retained)
                work = _directory(root, "work")
                if phase == "validate_population":
                    roots, largest = stream.inspect_primary(engine, part, primary, work, deadline=deadline)
                    _require(roots["frame"] == frozen.frame)
                    frames.append(stream._agreement(part, roots, largest))
                    continue
                single = Edition(edition.plan, edition.engine, (frozen,), part.units, part.rows)
                sha = stream_phase.compare(
                    engine, single, single.digest(), [(primary, reader)], work, deadline=deadline
                )
                body = frames[index]
                agreement = {**body, "digest": digest_of(body)}
                stream._bound_agreement(part, agreement)
                _require(agreement["roots"]["frame"] == frozen.frame)
                _require(retained == primary.inventory(part) and files == reader.inventory(part))
                row = {"edition": single.digest(), "agreement": agreement, "readers": [retained, files]}
                expected = canonical_json_bytes(row) + b"\n"
                _require(sha == hashlib.sha256(expected).hexdigest())
                _require(stream._digest(work / "agreement.jsonl", len(expected)) == sha)
                line = canonical_json_bytes({**row, "edition": trusted})
                _require(len(line) + 1 <= stream_phase._LINE)
                yield line

    if phase == "compare_readers":
        outputs = {"stream_agreements": store.put_pack(process())}
    else:
        _require(next(process(), None) is None)
        if phase == "decode_population":
            outputs = {"stream_columns": store.put_asset(_manifest("columns", trusted, columns))}
        else:
            outputs = {"stream_frame": store.put_asset(_manifest("frame", trusted, frames))}
    _require(len(columns) == len(edition.parts))
    for files in columns:
        for sha in files.values():
            _require(stream._digest(_raw(store, sha), stream._LIMIT - 1) == sha)
    for key in ("stream_columns", "stream_frame"):
        if key in pins:
            store.check_asset(pins[key])
    _require(digests == pins and _edition(contract, folder, store, pins).digest() == trusted)
    _require(time.monotonic() < deadline)
    return outputs, {"units": edition.units, "hourly_rows": edition.rows, "parts": len(edition.parts)}


def _manifest(name: str, trusted: str, parts: list[Any]) -> dict[str, Any]:
    return {"schema": f"bettong.hourly-{name}/1", "edition": trusted, "parts": parts}
