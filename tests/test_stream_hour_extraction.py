"""Selected rows and irregular groups must retain their original identities."""

import hashlib
import time

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from test_stream_protocol import write_tables

from bettong.canonical import canonical_json_bytes
from bettong.stream_reference import reference
from bettong.stream_sample import _check_part, _Hours


def make(tmp_path, groups):
    units = sorted(groups)
    rows = {
        "frame": [(u, claim) for u in units for claim in ("daily-max", "daily-mean")],
        "daily": [(u, "1.0", "1.0") for u in units],
        "hourly": [(u, hour, value, flag) for u in units for hour, value, flag in groups[u]],
    }
    folder = tmp_path / "columns"
    write_tables(folder, rows, row_group=4096)
    lines = b"".join(b"".join(reference(u, "1.0", "1.0", groups[u])) for u in units)
    path = tmp_path / "answers.zst"
    with pa.output_stream(str(path), compression="zstd") as out:
        out.write(lines)
    return folder, path, lines


def full():
    return [(f"{i:02}", "1.0", "V") for i in range(24)]


def check(folder, path, total, chosen, *, profile="hourly"):
    selection, answers = hashlib.sha256(), hashlib.sha256()
    count = _check_part(
        folder, path, total, profile, iter(chosen), 17, time.monotonic() + 60, selection, answers
    )
    return count, selection.hexdigest(), answers.hexdigest()


def test_selected_rows_cross_daily_and_hourly_batch_boundaries(tmp_path):
    groups = {f"u{i:05}": full() for i in range(8194)}
    folder, path, _ = make(tmp_path, groups)
    chosen = [0, 2730, 2731, 8191, 8192, 8193]
    result = check(folder, path, len(groups), chosen)
    selected = hashlib.sha256()
    answers = hashlib.sha256()
    for i in chosen:
        unit = f"u{i:05}"
        selected.update(canonical_json_bytes([17 + i, unit]) + b"\n")
        for line in reference(unit, "1.0", "1.0", groups[unit]):
            answers.update(line)
    assert result == (len(chosen), selected.hexdigest(), answers.hexdigest())


@pytest.mark.parametrize("kind", ["none", "missing", "repeat", "unexpected_flag"])
def test_irregular_selected_groups_match_reference(tmp_path, kind):
    hours = full()
    if kind == "none":
        hours = []
    elif kind == "missing":
        hours.pop(9)
    elif kind == "repeat":
        hours[9] = hours[8]
    elif kind == "unexpected_flag":
        hours[9] = ("09", "1.0", "?")
    groups = {"a": full(), "b": hours, "c": full()}
    folder, path, _ = make(tmp_path, groups)
    count, _, digest = check(folder, path, 3, [1])
    assert count == 1
    assert digest == hashlib.sha256(b"".join(reference("b", "1.0", "1.0", hours))).hexdigest()


def test_hours_cursor_preserves_exact_values_across_chunk_boundaries(tmp_path):
    groups = {f"u{i:05}": full() for i in range(2740)}
    folder, _, _ = make(tmp_path, groups)
    with pq.ParquetFile(folder / "hourly.parquet") as parquet:
        cursor = _Hours(parquet, time.monotonic() + 60)
        first = list(cursor.through("u02730", ["u02730"]))
        second = list(cursor.through("u02739", ["u02731", "u02739"]))
        assert first == [("u02730", *x) for x in groups["u02730"]]
        assert second == [(u, *x) for u in ("u02731", "u02739") for x in groups[u]]
        assert cursor.block is None


def test_unselected_orphan_hour_must_be_rejected(tmp_path):
    from bettong.errors import BettongError

    groups = {"a": full(), "c": full()}
    folder, path, _ = make(tmp_path, groups)
    table = pq.read_table(folder / "hourly.parquet")
    orphan = pa.table({"unit": ["b"], "hour": ["00"], "value": ["1.0"], "flag": ["V"]}, schema=table.schema)
    pq.write_table(pa.concat_tables([table.slice(0, 24), orphan, table.slice(24)]), folder / "hourly.parquet")
    with pytest.raises(BettongError):
        check(folder, path, 2, [0])


def test_review_history_captures_exact_rows_for_sat_unit(tmp_path):
    from bettong import review, stream_review

    groups = {"a": full(), "b": full()}
    folder, path, lines = make(tmp_path, groups)
    history = stream_review.HistoricalRows({"b"})
    result = {"units": 2, "pairs": 4, "counts": {}, "decision_sha256": hashlib.sha256(lines).hexdigest()}
    assert list(stream_review.records(folder, path, result, time.monotonic() + 30, history=history)) == []
    expected = {
        "daily": [{"values": {"mean": "1.0", "max": "1.0"}}],
        "hourly": [{"values": {"hour": h, "value": v, "flag": f}} for h, v, f in groups["b"]],
    }
    assert history.complete() == {"b": review.row_hash({"rows": expected})}


def test_series_irregular_fallback_preserves_selected_decision_bytes(tmp_path):
    groups = {u: [(f"{i:012d}", "1.0", "V") for i in range(n)] for u, n in (("a", 3), ("b", 7), ("c", 0))}
    folder, path, _ = make(tmp_path, groups)
    with pa.output_stream(str(path), compression="zstd") as out:
        for unit, hours in groups.items():
            out.write(b"".join(reference(unit, "1.0", "1.0", hours, profile="series")))
    count, _, digest = check(folder, path, 3, [1, 2], profile="series")
    expected = b"".join(
        line for unit in ("b", "c") for line in reference(unit, "1.0", "1.0", groups[unit], profile="series")
    )
    assert count == 2 and digest == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("damage", ["missing", "extra", "partial"])
def test_unselected_decision_stream_requires_exact_eof(tmp_path, damage):
    from bettong.errors import BettongError

    folder, path, lines = make(tmp_path, {"a": full(), "b": full()})
    if damage == "missing":
        lines = b"\n".join(lines.split(b"\n")[:-2]) + b"\n"
    elif damage == "extra":
        lines += b"additional\n"
    else:
        lines = lines[:-1]
    with pa.output_stream(str(path), compression="zstd") as out:
        out.write(lines)
    with pytest.raises(BettongError):
        check(folder, path, 2, [0])


def test_regular_block_with_repeated_last_hour_keeps_lookahead(tmp_path):
    # The first physical batch looks complete until the cursor reads the
    # next row. The first unit in the next daily batch must remain available.
    units = [f"u{i:05}" for i in range(8193)]
    rows = full()
    groups = dict.fromkeys(units, rows)
    groups[units[8191]] = [*rows, ("23", "2.0", "V")]
    folder, path, _ = make(tmp_path, groups)
    selected = [8191, 8192]
    count, _, digest = check(folder, path, len(groups), selected)
    expected = b"".join(
        line for i in selected for line in reference(units[i], "1.0", "1.0", groups[units[i]])
    )
    assert b"repeated_key" in expected
    assert count == 2 and digest == hashlib.sha256(expected).hexdigest()
