"""Compare a fully replayed synthetic predecessor with its corrected results."""

import hashlib
import os
import time
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from bettong import stream, stream_decisions, stream_history, stream_lifecycle
from bettong.canonical import loads_strict
from bettong.store import Store
from bettong.stream_csv import _daily_file
from bettong.stream_pairs import Pairs


def compare(
    store: Store,
    previous: dict[str, Any],
    pins: dict[str, Any],
    contract: dict[str, Any],
    deadline: float,
    *,
    previous_contract: dict[str, Any],
) -> dict[str, dict[str, int]]:
    """Count changes after independent full replay and reconstruction of both editions.

    The caller must complete and authenticate both full recomputations and the
    sparse source reconstruction before invoking this comparison.
    """
    require = stream._require
    require(time.monotonic() < deadline and previous["contract"] == previous_contract["content_sha256"])
    require(previous["schema"] == "bettong.hourly-exposure/1")
    marks = stream_history.common_marks(previous_contract, contract)
    require(set(marks) == set(stream._CLAIMS))
    require(
        all(
            not m["late"] and not m["dropped"] and not m["added"] and m["claim"] == k
            for k, m in marks.items()
        )
    )
    oldpins = previous["bindings"]
    old = stream_lifecycle.retained_edition(previous_contract, store, oldpins)
    new = stream_lifecycle.retained_edition(contract, store, pins)
    sources = stream_lifecycle.source_map(contract, store, pins)
    require(sources and old.units == new.units and old.rows == new.rows and len(old.parts) == len(new.parts))
    # The claim's results field is the logical root. The authenticated bindings
    # identify the separate physical pack whose entries produced that root.
    require(previous["marker"] == oldpins["results_started"])
    before = stream_decisions._records(
        store, oldpins, old, previous["marker"], oldpins["stream_results"], deadline
    )
    after = stream_decisions._records(
        store, pins, new, pins["results_started"], pins["stream_results"], deadline, sparse=sources
    )
    counts = {claim: {"data_changed": 0, "verdict_changed": 0} for claim in stream._CLAIMS}
    total = 0
    for prior, current, (old_row, old_result), (new_row, new_result) in zip(
        old.parts, new.parts, before, after, strict=True
    ):
        a, b = prior.part, current.part
        require(
            a.part == b.part
            and a.units == b.units
            and a.rows == b.rows
            and a.first == b.first
            and a.last == b.last
            and prior.frame == current.frame
        )
        descriptor = sources[b.hourly]
        daily = sources[b.daily]
        require(
            descriptor.base == a.hourly
            and daily.base == a.daily
            and descriptor.part == a.part
            and daily.part == a.part
        )
        patch = loads_strict(descriptor._patch(store, deadline))
        require(not loads_strict(daily._patch(store, deadline))["edits"])
        edits = patch["edits"]
        selected = hashlib.sha256(b"bettong.changed-sites/1\n")
        index = 0
        seen = 0
        daily_sha = old_row["readers"][0]["daily"]
        require(daily_sha == a.daily and new_row["readers"][0]["daily"] == b.daily)
        old_sha, new_sha = old_result["artifact"]["sha256"], new_result["artifact"]["sha256"]
        with (
            _daily_file(stream_lifecycle._raw(store, daily_sha), daily_sha, deadline) as daily_file,
            _daily_file(stream_lifecycle._raw(store, old_sha), old_sha, deadline) as old_file,
            _daily_file(stream_lifecycle._raw(store, new_sha), new_sha, deadline) as new_file,
            pq.ParquetFile(daily_file) as table,
            pa.input_stream(os.fdopen(os.dup(old_file.fileno()), "rb"), compression="zstd") as old_source,
            pa.input_stream(os.fdopen(os.dup(new_file.fileno()), "rb"), compression="zstd") as new_source,
        ):
            require(
                table.schema_arrow.names == ["unit", "mean", "max"] and table.metadata.num_rows == a.units
            )
            p = Pairs(old_source, a.units, old_result["decision_sha256"], deadline)
            q = Pairs(new_source, a.units, new_result["decision_sha256"], deadline)
            for batch in table.iter_batches(batch_size=8192, columns=["unit"], use_threads=False):
                units = batch.column(0)
                left, right = p.take(units), q.take(units)
                # Compare every unchanged pair in spans between successive edits.
                start = 0
                while index < len(edits):
                    ordinal = edits[index][0]
                    require(type(ordinal) is int and seen + start <= ordinal < a.units)
                    if ordinal >= seen + len(units):
                        break
                    i = ordinal - seen
                    require(left.same_rows(right, start, i))
                    unit = units[i].as_py()
                    require(type(unit) is str and "\n" not in unit and "\r" not in unit)
                    selected.update((unit + "\n").encode("ascii"))
                    for j, claim in enumerate(stream._CLAIMS):
                        counts[claim]["data_changed"] += 1
                        x = left.maximum if j == 0 else left.mean
                        y = right.maximum if j == 0 else right.mean
                        counts[claim]["verdict_changed"] += int(x[i].as_py() != y[i].as_py())
                    index += 1
                    start = i + 1
                require(left.same_rows(right, start, len(units)))
                seen += len(units)
            p.finish()
            q.finish()
        require(
            seen == a.units
            and index == len(edits)
            and index * 100 == a.units
            and selected.hexdigest() == descriptor.selected
        )
        total += index
    require(total * 100 == old.units and time.monotonic() < deadline)
    return counts
