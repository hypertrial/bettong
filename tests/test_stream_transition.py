"""Correction transition checks over real compressed decisions and daily rows."""

import hashlib
import json
import time
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong import stream_transition
from bettong.errors import ValidationError


def sha(data):
    return hashlib.sha256(data).hexdigest()


def line(unit, claim, verdict="SAT", gaps=False):
    suffix = {
        "SAT": ("", "fits", "", "", "", "with_gaps" if gaps else "", ""),
        "UNSAT": ("", "fails", "", "fails", "", "", ""),
    }[verdict]
    return ("\t".join((unit, claim, verdict, *suffix)) + "\n").encode()


@pytest.fixture
def transition(tmp_path, monkeypatch):
    units = [f"site-{i:03d}/2023-01-01" for i in range(100)]
    daily = tmp_path / "daily.parquet"
    pq.write_table(pa.table({"unit": units, "mean": ["1"] * 100, "max": ["1"] * 100}), daily)
    daily_sha = sha(daily.read_bytes())
    old_data = b"".join(line(u, c) for u in units for c in ("daily-max", "daily-mean"))
    new_data = b"".join(
        line(u, c, "UNSAT" if i == 19 and c == "daily-max" else "SAT")
        for i, u in enumerate(units)
        for c in ("daily-max", "daily-mean")
    )
    paths = {daily_sha: daily}
    results = []
    for name, data in (("old", old_data), ("new", new_data)):
        path = tmp_path / f"{name}.zst"
        with pa.output_stream(str(path), compression="zstd") as out:
            out.write(data)
        digest = sha(path.read_bytes())
        paths[digest] = path
        results.append({"artifact": {"sha256": digest}, "decision_sha256": sha(data)})
    part_old = SimpleNamespace(
        part="p1", units=100, rows=2400, first=units[0], last=units[-1], hourly="old-hour", daily=daily_sha
    )
    part_new = SimpleNamespace(
        part="p1", units=100, rows=2400, first=units[0], last=units[-1], hourly="new-hour", daily=daily_sha
    )
    old = SimpleNamespace(units=100, rows=2400, parts=[SimpleNamespace(part=part_old, frame="frame")])
    new = SimpleNamespace(units=100, rows=2400, parts=[SimpleNamespace(part=part_new, frame="frame")])
    selected = sha(b"bettong.changed-sites/1\n" + units[19].encode() + b"\n")
    hourly = SimpleNamespace(
        base="old-hour",
        part="p1",
        selected=selected,
        _patch=lambda *_: json.dumps({"edits": [[19, "x"]]}).encode(),
    )
    daily_desc = SimpleNamespace(base=daily_sha, part="p1", _patch=lambda *_: b'{"edits": []}')
    sources = {"new-hour": hourly, daily_sha: daily_desc}
    oldpins = {"results_started": "marker", "stream_results": "physical-old-pack"}
    pins = {"results_started": "start", "stream_results": "results"}
    old_contract = {"content_sha256": "old-contract"}
    contract = {"content_sha256": "new-contract"}
    previous = {
        "contract": "old-contract",
        "schema": "bettong.hourly-exposure/1",
        "bindings": oldpins,
        "marker": "marker",
        "results": "results",
    }
    marks = {
        k: {"claim": k, "late": False, "dropped": False, "added": False} for k in ("daily-max", "daily-mean")
    }
    monkeypatch.setattr(stream_transition.stream_history, "common_marks", lambda *_: marks)
    monkeypatch.setattr(
        stream_transition.stream_lifecycle,
        "retained_edition",
        lambda c, *_: old if c is old_contract else new,
    )
    monkeypatch.setattr(stream_transition.stream_lifecycle, "source_map", lambda *_: sources)
    monkeypatch.setattr(stream_transition.stream_lifecycle, "_raw", lambda store, digest: paths[digest])
    row = {"readers": [{"daily": daily_sha}]}

    def records(store, p, edition, marker, pack, deadline, **kwargs):
        assert marker == p["results_started"]
        assert pack == p["stream_results"]
        return iter([(row, results[0 if p is oldpins else 1])])

    monkeypatch.setattr(stream_transition.stream_decisions, "_records", records)

    def run():
        return stream_transition.compare(
            None, previous, pins, contract, time.monotonic() + 30, previous_contract=old_contract
        )

    return SimpleNamespace(
        run=run,
        hourly=hourly,
        daily=daily_desc,
        paths=paths,
        results=results,
        units=units,
        old=old,
        new=new,
        sources=sources,
    )


def test_counts_data_and_verdict_changes_per_claim(transition):
    assert transition.run() == {
        "daily-max": {"data_changed": 1, "verdict_changed": 1},
        "daily-mean": {"data_changed": 1, "verdict_changed": 0},
    }


def test_rejects_physical_decision_tampering(transition):
    path = transition.paths[transition.results[1]["artifact"]["sha256"]]
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValidationError):
        transition.run()


@pytest.mark.parametrize("fault", ["selection", "daily_edit", "frame", "base"])
def test_rejects_wrong_transition_bindings(transition, fault):
    if fault == "selection":
        transition.hourly.selected = "0" * 64
    elif fault == "daily_edit":
        transition.daily._patch = lambda *_: b'{"edits": [[0, "changed"]]}'
    elif fault == "frame":
        transition.new.parts[0].frame = "substituted"
    else:
        transition.hourly.base = "substituted"
    with pytest.raises(ValidationError):
        transition.run()


@pytest.mark.parametrize("changed", [0, 18, 20, 99])
def test_rejects_unselected_decision_change_even_when_verdict_is_unchanged(transition, tmp_path, changed):
    data = b"".join(
        line(
            u, c, "UNSAT" if i == 19 and c == "daily-max" else "SAT", gaps=i == changed and c == "daily-mean"
        )
        for i, u in enumerate(transition.units)
        for c in ("daily-max", "daily-mean")
    )
    path = tmp_path / "altered.zst"
    with pa.output_stream(str(path), compression="zstd") as out:
        out.write(data)
    digest = sha(path.read_bytes())
    transition.paths[digest] = path
    transition.results[1].update(artifact={"sha256": digest}, decision_sha256=sha(data))
    with pytest.raises(ValidationError):
        transition.run()


def test_rejects_physical_daily_tampering(transition):
    path = next(p for p in transition.paths.values() if p.suffix == ".parquet")
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValidationError):
        transition.run()


def test_sparse_edits_straddle_daily_batch_boundary(transition, tmp_path):
    count = 8300
    units = [f"site-{i:05d}/2023-01-01" for i in range(count)]
    # Exactly one percent, including adjacent edits at both sides of the batch.
    edits = list(range(79)) + [8190, 8191, 8192, 8193]
    daily = tmp_path / "batch-daily.parquet"
    pq.write_table(pa.table({"unit": units, "mean": ["1"] * count, "max": ["1"] * count}), daily)
    daily_sha = sha(daily.read_bytes())
    transition.paths[daily_sha] = daily
    transition.daily.base = daily_sha
    transition.sources[daily_sha] = transition.daily
    transition.hourly._patch = lambda *_: json.dumps({"edits": [[i, "x"] for i in edits]}).encode()
    transition.hourly.selected = sha(
        b"bettong.changed-sites/1\n" + b"".join((units[i] + "\n").encode() for i in edits)
    )
    for edition in (transition.old, transition.new):
        edition.units, edition.rows = count, count * 24
        part = edition.parts[0].part
        part.units, part.rows, part.first, part.last, part.daily = (
            count,
            count * 24,
            units[0],
            units[-1],
            daily_sha,
        )
    # The fixture's reader row is shared with the records stub.
    # Its daily binding is adjusted by replacing the records function in this test.
    row = {"readers": [{"daily": daily_sha}]}

    def records(store, pins, edition, marker, pack, deadline, **kwargs):
        result = transition.results[0 if pins["results_started"] == "marker" else 1]
        return iter([(row, result)])

    from pytest import MonkeyPatch

    with MonkeyPatch.context() as patch:
        patch.setattr(stream_transition.stream_decisions, "_records", records)
        for which in (0, 1):
            data = b"".join(
                line(u, c, "UNSAT" if which and i in edits and c == "daily-max" else "SAT")
                for i, u in enumerate(units)
                for c in ("daily-max", "daily-mean")
            )
            path = tmp_path / f"batch-{which}.zst"
            with pa.output_stream(str(path), compression="zstd") as out:
                out.write(data)
            digest = sha(path.read_bytes())
            transition.paths[digest] = path
            transition.results[which].update(artifact={"sha256": digest}, decision_sha256=sha(data))
        assert transition.run() == {
            "daily-max": {"data_changed": 83, "verdict_changed": 83},
            "daily-mean": {"data_changed": 83, "verdict_changed": 0},
        }


@pytest.mark.parametrize("ordinals", [[True], [19.0], ["19"], [-1], [100], [19, 19], [20, 19]])
def test_rejects_invalid_sparse_ordinals_with_stream_mismatch(transition, ordinals):
    transition.hourly._patch = lambda *_: json.dumps({"edits": [[i, "x"] for i in ordinals]}).encode()
    with pytest.raises(ValidationError) as error:
        transition.run()
    assert error.value.code == "stream_mismatch"
