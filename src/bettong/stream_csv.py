"""Bounded CSV projection of authenticated private hourly results.

The caller must first fully recompute and authenticate the claim.  The iterator
must be exhausted before its output is accepted: the final checks bind every
row and both passes to their retained inputs and decision bytes.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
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
    store: Store,
    contract: Mapping[str, Any],
    pins: Mapping[str, str],
    *,
    deadline: float,
    work: Path | None = None,
    reserve: Callable[[int], None] | None = None,
) -> Iterator[bytes]:
    """Yield evidence.csv in claim/unit order without retaining an edition in memory."""
    # Keep Arrow optional until this private streaming path is actually used.
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    from bettong.stream_lifecycle import source_map
    from bettong.stream_pairs import Pairs

    stream._require(time.monotonic() < deadline)
    bound = dict(pins)
    edition = retained_edition(contract, store, bound)
    sparse = source_map(contract, store, bound)
    if sparse:
        stream._require(work is not None and reserve is not None)
        assert work is not None and reserve is not None
        stream._private(work)
        budget = max(source.budget() for source in sparse.values() if source.table == "daily")
        reserve(budget)
        stream._require(time.monotonic() < deadline)
    else:
        budget = 0

    @contextmanager
    def daily_location(sha: str, part: Any) -> Iterator[Path]:
        if not sparse:
            yield _raw(store, sha)
            return
        stream._require(sha in sparse and sparse[sha].table == "daily" and sparse[sha].part == part.part)
        assert work is not None
        with tempfile.TemporaryDirectory(prefix=".bettong-csv-", dir=work) as temp:
            folder = Path(temp)
            stream._private(folder)
            path = folder / "daily.parquet"

            def admitted(amount: int) -> None:
                stream._require(type(amount) is int and 0 < amount <= budget)

            sparse[sha].stage(store, path, deadline, admitted)
            yield path

    compiled = documents.rules_of(contract["tables"], contract["claims"])
    stream._require(set(compiled.claims) == set(stream._CLAIMS))
    fields = compiled.tables["daily"].fields
    columns = contract["publication"]["csv_columns"]
    have = {"claim_id", "unit_ref", "verdict", "reported.daily.max", "reported.daily.mean"}

    # The canonical encoder validates the requested column set and writes the header.
    yield from publication._csv_pieces((), columns, have)

    def mapped(array: Any, convert: Any) -> Any:
        encoded = pc.dictionary_encode(array)
        converted = pa.array([convert(value) for value in encoded.dictionary.to_pylist()], type=pa.string())
        return pc.take(converted, encoded.indices)

    for claim in stream._CLAIMS:
        previous = ""
        total = 0
        records = stream_decisions._records(
            store,
            bound,
            edition,
            bound["results_started"],
            bound["stream_results"],
            deadline,
            **({"sparse": sparse} if sparse else {}),
        )
        for frozen, (agreement, result) in zip(edition.parts, records, strict=True):
            part = frozen.part
            daily_sha = agreement["readers"][0]["daily"]
            artifact_sha = result["artifact"]["sha256"]
            artifact_path = _raw(store, artifact_sha)
            seen = 0
            first = ""
            with (
                daily_location(daily_sha, part) as daily_path,
                _daily_file(daily_path, daily_sha, deadline) as daily_file,
                pq.ParquetFile(daily_file) as daily,
                pa.input_stream(str(artifact_path), compression="zstd") as source,
            ):
                stream._require(
                    daily.schema_arrow.names == ["unit", "mean", "max"]
                    and all(pa.types.is_string(field.type) for field in daily.schema_arrow)
                )
                pairs = Pairs(source, part.units, result["decision_sha256"], deadline)
                for batch in daily.iter_batches(batch_size=8192, use_threads=False):
                    stream._require(
                        time.monotonic() < deadline
                        and len(batch) > 0
                        and seen + len(batch) <= part.units
                        and all(column.null_count == 0 for column in batch.columns)
                    )
                    units = batch.column(0)
                    unit_first, unit_last = units[0].as_py(), units[-1].as_py()
                    stream._require(
                        type(unit_first) is str and type(unit_last) is str and previous < unit_first
                    )
                    if not seen:
                        first = unit_first
                    previous = unit_last
                    seen += len(batch)
                    found = pairs.take(units)
                    verdict = found.maximum if claim == "daily-max" else found.mean
                    name = claim.removeprefix("daily-")
                    raw = batch.column(2 if name == "max" else 1)
                    values = mapped(
                        raw,
                        lambda text, field=fields[name]: publication._cell(
                            publication._shown(rules._entry(field, text)["value"])
                        ),
                    )
                    # Normal site/day keys need neither quoting nor spreadsheet escaping.
                    # Keep the canonical handler for every other spelling, including leading '-'.
                    safe = pc.match_substring_regex(units, pattern=r"^[A-Za-z0-9_.][A-Za-z0-9_./-]*\z")
                    unit_cells = units if pc.all(safe).as_py() is True else mapped(units, publication._cell)
                    verdict_cells = mapped(verdict, publication._cell)
                    arrays = []
                    for column in columns:
                        if column == "claim_id":
                            arrays.append(pa.repeat(pa.scalar(publication._cell(claim)), len(batch)))
                        elif column == "unit_ref":
                            arrays.append(unit_cells)
                        elif column == "verdict":
                            arrays.append(verdict_cells)
                        elif column == "reported.daily." + name:
                            arrays.append(values)
                        else:
                            arrays.append(pa.repeat(pa.scalar("not used"), len(batch)))
                    if arrays:
                        joined = pc.binary_join_element_wise(*arrays, pa.scalar(","))
                        rendered = pc.binary_join_element_wise(joined, pa.scalar("\n"), pa.scalar(""))
                        stream._require(rendered.null_count == 0 and len(rendered) == len(batch))
                        offsets, data = rendered.buffers()[1:]
                        stream._require(rendered.offset == 0 and offsets is not None and data is not None)
                        length = memoryview(offsets).cast("i")[len(rendered)]
                        stream._require(0 <= length <= len(data))
                        yield data.slice(0, length).to_pybytes()
                    else:
                        yield b"\n" * len(batch)
                pairs.finish()
            stream._require(
                seen == part.units
                and first == part.first
                and previous == part.last
                and stream._digest(artifact_path, part.units * 2048) == artifact_sha
                and time.monotonic() < deadline
            )
            total += seen
        stream._require(total == edition.units and time.monotonic() < deadline)
    stream._require(
        pins == bound
        and source_map(contract, store, bound) == sparse
        and retained_edition(contract, store, bound) == edition
        and time.monotonic() < deadline
    )


def descriptor(
    store: Store,
    contract: Mapping[str, Any],
    pins: Mapping[str, str],
    *,
    deadline: float,
    work: Path | None = None,
    reserve: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Return the digest and length of a completely checked CSV stream."""
    digest = hashlib.sha256()
    size = 0
    for piece in pieces(store, contract, pins, deadline=deadline, work=work, reserve=reserve):
        digest.update(piece)
        size += len(piece)
    stream._require(time.monotonic() < deadline)
    return {"sha256": digest.hexdigest(), "bytes": size}
