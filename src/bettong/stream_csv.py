"""Bounded CSV projection of authenticated private hourly results.

The caller must first fully recompute and authenticate the claim.  The iterator
must be exhausted before its output is accepted: the final checks bind every
row and both passes to their retained inputs and decision bytes.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bettong import documents, publication, rules, stream, stream_decisions
from bettong.store import Store
from bettong.stream_lifecycle import _raw, retained_edition


@contextmanager
def _daily_file(path: Path, expected: str, deadline: float) -> Iterator[Any]:
    """Authenticate and decode the same private file, rejecting replacement or mutation."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        stream._require(
            stat.S_ISREG(before.st_mode)
            and before.st_nlink == 1
            and before.st_uid == os.getuid()
            and 0 < before.st_size < stream._LIMIT
            and os.path.samestat(before, path.lstat())
            and time.monotonic() < deadline
        )
        stream._require(hashlib.file_digest(handle, "sha256").hexdigest() == expected)
        handle.seek(0)
        yield handle
        after = os.fstat(handle.fileno())
        path_after = path.lstat()
        stream._require(
            os.path.samestat(before, after)
            and os.path.samestat(before, path_after)
            and before.st_ctime_ns == after.st_ctime_ns == path_after.st_ctime_ns
            and before.st_size == after.st_size == path_after.st_size
            and after.st_nlink == 1
            and time.monotonic() < deadline
        )
        handle.seek(0)
        stream._require(hashlib.file_digest(handle, "sha256").hexdigest() == expected)
        final = os.fstat(handle.fileno())
        path_final = path.lstat()
        stream._require(
            os.path.samestat(before, final)
            and os.path.samestat(before, path_final)
            and before.st_ctime_ns == final.st_ctime_ns == path_final.st_ctime_ns
            and before.st_size == final.st_size == path_final.st_size
            and final.st_nlink == 1
            and time.monotonic() < deadline
        )


def pieces(
    store: Store, contract: Mapping[str, Any], pins: Mapping[str, str], *, deadline: float
) -> Iterator[bytes]:
    """Yield evidence.csv in claim/unit order without retaining an edition in memory."""
    # Keep Arrow optional until this private streaming path is actually used.
    import pyarrow as pa
    import pyarrow.parquet as pq

    stream._require(time.monotonic() < deadline)
    edition = retained_edition(contract, store, pins)
    compiled = documents.rules_of(contract["tables"], contract["claims"])
    stream._require(set(compiled.claims) == set(stream._CLAIMS))
    fields = compiled.tables["daily"].fields
    columns = contract["publication"]["csv_columns"]
    have = {"claim_id", "unit_ref", "verdict", "reported.daily.max", "reported.daily.mean"}

    def lines(source: Any, digest: Any, maximum: int) -> Iterator[bytes]:
        tail = b""
        size = 0
        while True:
            stream._require(time.monotonic() < deadline)
            block = source.read(min(262144, maximum + 1 - size))
            if not block:
                break
            size += len(block)
            stream._require(size <= maximum)
            digest.update(block)
            split = (tail + block).split(b"\n")
            tail = split.pop()
            stream._require(len(tail) < 2048 and max(map(len, split), default=0) < 2048)
            yield from split
        stream._require(not tail and time.monotonic() < deadline)

    def rows() -> Iterator[dict[str, str | None]]:
        for claim in stream._CLAIMS:
            previous = ""
            total = 0
            records = stream_decisions._records(
                store, pins, edition, pins["results_started"], pins["stream_results"], deadline
            )
            for frozen, (agreement, result) in zip(edition.parts, records, strict=True):
                part = frozen.part
                daily_sha = agreement["readers"][0]["daily"]
                daily_path = _raw(store, daily_sha)
                artifact_sha = result["artifact"]["sha256"]
                artifact_path = _raw(store, artifact_sha)
                digest = hashlib.sha256()
                seen = 0
                first = ""
                with (
                    _daily_file(daily_path, daily_sha, deadline) as daily_file,
                    pq.ParquetFile(daily_file) as daily,
                    pa.input_stream(str(artifact_path), compression="zstd") as source,
                ):
                    stream._require(daily.schema_arrow.names == ["unit", "mean", "max"])
                    answers = lines(source, digest, part.units * 2048)
                    for batch in daily.iter_batches(batch_size=8192, use_threads=False):
                        stream._require(time.monotonic() < deadline and seen + len(batch) <= part.units)
                        for unit, mean, maximum in zip(
                            *(col.to_pylist() for col in batch.columns), strict=True
                        ):
                            stream._require(
                                type(unit) is str
                                and type(mean) is str
                                and type(maximum) is str
                                and previous < unit
                            )
                            if not seen:
                                first = unit
                            previous = unit
                            seen += 1
                            selected = None
                            for expected in stream._CLAIMS:
                                line = next(answers, None)
                                stream._require(line is not None)
                                assert line is not None
                                values = line.split(b"\t")
                                stream._require(
                                    len(values) == 10
                                    and values[0] == unit.encode("utf-8")
                                    and values[1] == expected.encode("ascii")
                                    and values[2] in (b"SAT", b"UNSAT", b"UNKNOWN", b"UNAVAILABLE")
                                )
                                if expected == claim:
                                    selected = values[2].decode("ascii")
                            name = claim.removeprefix("daily-")
                            value = maximum if name == "max" else mean
                            yield {
                                "claim_id": claim,
                                "unit_ref": unit,
                                "verdict": selected,
                                "reported.daily.max": rules._entry(fields["max"], value)["value"]
                                if name == "max"
                                else "not used",
                                "reported.daily.mean": rules._entry(fields["mean"], value)["value"]
                                if name == "mean"
                                else "not used",
                            }
                    stream._require(next(answers, None) is None)
                stream._require(
                    seen == part.units
                    and first == part.first
                    and previous == part.last
                    and digest.hexdigest() == result["decision_sha256"]
                    and stream._digest(artifact_path, part.units * 2048) == artifact_sha
                    and time.monotonic() < deadline
                )
                total += seen
            stream._require(total == edition.units and time.monotonic() < deadline)

    yield from publication._csv_pieces(rows(), columns, have)


def descriptor(
    store: Store, contract: Mapping[str, Any], pins: Mapping[str, str], *, deadline: float
) -> dict[str, Any]:
    """Return the digest and length of a completely checked CSV stream."""
    digest = hashlib.sha256()
    size = 0
    for piece in pieces(store, contract, pins, deadline=deadline):
        digest.update(piece)
        size += len(piece)
    stream._require(time.monotonic() < deadline)
    return {"sha256": digest.hexdigest(), "bytes": size}
