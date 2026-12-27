"""First-exposure streaming decisions. Only the pipeline can commit a start or terminal event."""

import hashlib
import os
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from itertools import batched
from pathlib import Path
from typing import Any

from bettong import native, stream, stream_phase, stream_plan
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.store import Store
from bettong.stream import _require
from bettong.stream_lifecycle import _directory, _edition, _manifest, _raw, _stage
from bettong.stream_phase import _LINE, Edition

type Pins = Mapping[str, str]
type Row = dict[str, Any]


def marker_outputs(contract: Mapping[str, Any], pins: Pins, started: str, comparison: str) -> dict[str, str]:
    """Bind the exact comparison event and all of its reader inputs to this exposure."""
    names = {
        "stream_inventory",
        "registry",
        "sources",
        "stream_edition",
        "stream_columns",
        "stream_frame",
        "stream_agreements",
        "example",
        "example_file",
        "second_reader_program",
    }
    _require(pins.keys() == names and all(stream._hash(v) for v in pins.values()))
    _require(stream._hash(started) and stream._hash(comparison))
    return {
        **pins,
        "started": started,
        "comparison": comparison,
        "plan": stream_plan.hourly_plan(contract)["digest"],
    }


def _pack(store: Store, sha: str, edition: Edition, deadline: float) -> Iterator[Row]:
    """Read only authenticated, ordered and size-bounded canonical pack lines."""
    _require(stream._hash(sha))
    path = store._object("assets", sha + ".jsonl")
    _require(stream_phase._complete(path, edition, deadline) == sha)
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        for _ in edition.parts:
            line = source.readline(_LINE + 1)
            _require(0 < len(line) <= _LINE and time.monotonic() < deadline)
            digest.update(line)
            row = loads_strict(line)
            _require(type(row) is dict and line == canonical_json_bytes(row) + b"\n")
            yield row
        _require(not source.read(1) and digest.hexdigest() == sha)
    _require(stream_phase._complete(path, edition, deadline) == sha)


def agreements(store: Store, pins: Pins, edition: Edition, deadline: float) -> Iterator[Row]:
    """Bind every row to both retained manifests, the acquisition and the complete frozen frame."""
    trusted = edition.digest()
    columns = store.get_asset(pins["stream_columns"])
    frames = store.get_asset(pins["stream_frame"])
    for label, saved in (("columns", columns), ("frame", frames)):
        _require(
            saved == _manifest(label, trusted, saved["parts"]) and len(saved["parts"]) == len(edition.parts)
        )
    rows = _pack(store, pins["stream_agreements"], edition, deadline)
    for i, (frozen, row) in enumerate(zip(edition.parts, rows, strict=True)):
        _require(row.keys() == {"edition", "agreement", "readers"} and row["edition"] == trusted)
        body = frames["parts"][i]
        _require(row["agreement"] == {**body, "digest": digest_of(body)})
        stream._bound_agreement(frozen.part, row["agreement"])
        _require(body["roots"]["frame"] == frozen.frame)
        readers = row["readers"]
        _require(
            type(readers) is list
            and len(readers) == 2
            and all(stream._hashes(r, stream._TABLES) for r in readers)
        )
        files = readers[0]
        _require(files == columns["parts"][i] == {**frozen.part.fields()["sources"], "frame": files["frame"]})
        for sha in files.values():
            _require(stream._digest(_raw(store, sha), stream._LIMIT - 1) == sha)
        yield row
    store.check_asset(pins["stream_columns"])
    store.check_asset(pins["stream_frame"])


def decide(
    contract: Mapping[str, Any],
    folder: Path,
    store: Store,
    digests: Pins,
    begin: Callable[[], str],
    *,
    workers: int,
    deadline: float,
) -> tuple[dict[str, str], dict[str, int]]:
    """No staging survives a wave. Only the immutable primary inputs and compressed results are retained."""
    store.require_writer()
    scratch = store.root / "scratch"
    stream._private(scratch)
    pins = dict(digests)
    edition = _edition(contract, folder, store, pins)
    trusted = edition.digest()
    engine = native.binding(contract)
    _require(engine.sha256 == edition.engine)
    width = min(workers, 8, len(edition.parts))
    parallel = stream.Parallelism(width, width * 1_000_000_000)
    # Exhaust this independent first pass, including exact EOF, before syncing a marker.
    for _ in agreements(store, pins, edition, deadline):
        pass
    _require(digests == pins and time.monotonic() < deadline)
    marker = begin()
    _require(stream._hash(marker))
    header = {"edition": trusted, "marker": marker, "agreements": pins["stream_agreements"]}

    def results() -> Iterator[bytes]:
        rows = enumerate(agreements(store, pins, edition, deadline))
        for group in batched(rows, width):
            start = group[0][0]
            with tempfile.TemporaryDirectory(dir=scratch) as temp:
                root = Path(temp)
                work = _directory(root, "work")
                # Charge the growing pack, all staged inputs and both copies of
                # each verdict artifact while installing it in the raw store.
                reserve = len(edition.parts) * _LINE + 131072
                for index, row in group:
                    reserve += sum(_raw(store, sha).lstat().st_size for sha in row["readers"][0].values())
                    reserve += 2 * edition.parts[index].part.units * 2048 + 131072
                store._reserve(reserve)
                jobs = []
                for index, row in group:
                    part = edition.parts[index].part
                    path = _directory(root, f"input-{index}")
                    files = row["readers"][0]
                    _stage(store, path, files, deadline)
                    primary = stream.ReaderOutput(path, part.fields()["sources"])
                    _require(primary.inventory(part) == files)
                    jobs.append(stream.Job(part, primary, agreement=row["agreement"], compression=3))
                replies = stream_phase._dispatch(engine, tuple(jobs), work, start, deadline, parallel)
                for (index, row), job, reply in zip(group, jobs, replies, strict=True):
                    _require(job.primary.inventory(job.part) == row["readers"][0])
                    path = work / f"part-{index:06d}" / "decisions.tsv.zst"
                    artifact = reply["artifact"]
                    _require(path.stat().st_size == artifact["bytes"])
                    _require(store.ingest_file(path, max_bytes=job.part.units * 2048) == artifact["sha256"])
                    line = canonical_json_bytes({**header, "result": reply})
                    _require(len(line) + 1 <= _LINE and time.monotonic() < deadline)
                    yield line

    sha = store.put_pack(results())
    for frozen, record, row in zip(
        edition.parts,
        _pack(store, sha, edition, deadline),
        agreements(store, pins, edition, deadline),
        strict=True,
    ):
        result = record["result"]
        _require(record == {**header, "result": result})
        artifact = result["artifact"]
        body = {k: v for k, v in result.items() if k not in ("artifact", "digest")}
        _require(result["digest"] == digest_of(body))
        expected = {k: v for k, v in row["agreement"].items() if k != "digest"}
        _require(
            body
            == {
                **expected,
                "schema": "bettong.stream-result/1",
                "decisions": body["decisions"],
                "decision_sha256": body["decision_sha256"],
                "counts": body["counts"],
            }
        )
        _require(stream._hash(body["decisions"]) and stream._hash(body["decision_sha256"]))
        stream._counts(body["counts"], frozen.part.units)
        path = _raw(store, artifact["sha256"])
        _require(
            artifact
            == {
                "encoding": "zstd",
                "level": 3,
                "bytes": path.stat().st_size,
                "sha256": stream._digest(path, frozen.part.units * 2048),
            }
        )
    _require(
        digests == pins
        and _edition(contract, folder, store, pins).digest() == trusted
        and time.monotonic() < deadline
    )
    return {"stream_results": sha}, {
        "units": edition.units,
        "pairs": 2 * edition.units,
        "parts": len(edition.parts),
    }
