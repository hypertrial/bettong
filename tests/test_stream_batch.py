"""Batch operations preserve scalar results and fail without publishing partial decisions."""

import hashlib
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_stream_protocol import fixture_rows, stream_engine, write_tables  # noqa: F401

import bettong.stream as stream
from bettong.engine import Engine
from bettong.errors import BettongError


@pytest.fixture
def batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream_engine: Path):  # noqa: F811
    # Exercise the real Rust executable; installation authentication is covered separately.
    engine = Engine(stream_engine, "test", "1" * 64)
    monkeypatch.setattr(stream, "installed_proof", lambda _: None)
    monkeypatch.setattr(stream, "installed_engine", lambda: engine)
    sources = {"daily": "b" * 64, "hourly": "c" * 64}
    readers = {}

    def job(i: int, **kwargs):
        if i not in readers:
            names = {"a": f"u{i:06}a", "b": f"u{i:06}b"}
            rows = {
                name: [(names[row[0]], *row[1:]) for row in values] for name, values in fixture_rows().items()
            }
            first_path, second_path = tmp_path / f"first-{i}", tmp_path / f"second-{i}"
            write_tables(first_path, rows, row_group=1)
            write_tables(second_path, rows, row_group=11)
            first_path.chmod(0o700)
            second_path.chmod(0o700)
            readers[i] = (
                stream.ReaderOutput(first_path, sources.copy()),
                stream.ReaderOutput(second_path, sources.copy()),
            )
        first, second = readers[i]
        if kwargs.get("second") is True:
            kwargs["second"] = second
        part = stream.Part("a" * 64, f"p{i:06}", "hourly", 2, 24, f"u{i:06}a", f"u{i:06}b", **sources)
        return stream.Job(part, first, **kwargs)

    def work(name: str) -> Path:
        path = tmp_path / name
        path.mkdir(mode=0o700)
        return path

    def run(jobs, path, **kwargs):
        return stream.execute_batch(engine, tuple(jobs), path, deadline=time.monotonic() + 120, **kwargs)

    def scalar(item, path):
        return stream.execute_part(
            engine,
            item.part,
            item.primary,
            path,
            deadline=time.monotonic() + 120,
            second=item.second,
            agreement=item.agreement,
            replay=item.replay,
            compression=item.compression,
            trusted_artifact=item.trusted_artifact,
        )

    return job, work, run, scalar


def no_decisions(path: Path) -> None:
    assert not list(path.rglob("decisions.tsv"))
    assert not list(path.rglob("decisions.tsv.zst"))


@pytest.mark.parametrize("size", [1, 3, 100])
def test_compare_batch_preserves_order_and_scalar_bindings(batch, size, tmp_path):
    job, work, run, scalar = batch
    jobs = [job(i, second=True) for i in range(size)]
    actual = run(jobs, work("batch"))
    assert len(actual) == size
    # All identities and roots, not only aggregate counts, must match independently executed calls.
    expected = [scalar(item, work(f"scalar-{i}")) for i, item in enumerate(jobs)]
    assert actual == expected
    assert [x["part"] for x in actual] == [item.part.part for item in jobs]
    no_decisions(tmp_path / "batch")


def test_decide_and_replay_match_scalar_and_physical_bytes(batch):
    job, work, run, scalar = batch
    compare = [job(i, second=True) for i in range(3)]
    agreements = run(compare, work("compare"))
    decisions = [job(i, agreement=a, compression=3) for i, a in enumerate(agreements)]
    folder = work("decide")
    results = run(decisions, folder)
    for i, item in enumerate(decisions):
        scalar_folder = work(f"scalar-decide-{i}")
        assert results[i] == scalar(item, scalar_folder)
        assert (folder / f"part-{i:06}" / "decisions.tsv.zst").read_bytes() == (
            scalar_folder / "decisions.tsv.zst"
        ).read_bytes()
    replay = [
        job(
            i,
            agreement=agreements[i],
            compression=3,
            replay=(folder / f"part-{i:06}" / "decisions.tsv.zst", result["digest"]),
            trusted_artifact=result["artifact"],
        )
        for i, result in enumerate(results)
    ]
    replay_folder = work("replay")
    assert run(replay, replay_folder) == results
    no_decisions(replay_folder)


def test_failed_middle_job_never_exposes_earlier_decisions(batch):
    job, work, run, _ = batch
    agreements = run([job(i, second=True) for i in range(3)], work("compare"))
    bad = dict(agreements[1], digest="0" * 64)
    folder = work("decide")
    with pytest.raises(BettongError):
        run([job(0, agreement=agreements[0]), job(1, agreement=bad), job(2, agreement=agreements[2])], folder)
    no_decisions(folder)


def test_replay_damage_in_middle_refuses_whole_batch(batch):
    job, work, run, _ = batch
    agreements = run([job(i, second=True) for i in range(3)], work("compare"))
    decision_folder = work("decide")
    results = run([job(i, agreement=a, compression=3) for i, a in enumerate(agreements)], decision_folder)
    paths = [decision_folder / f"part-{i:06}" / "decisions.tsv.zst" for i in range(3)]
    paths[1].chmod(0o600)
    paths[1].write_bytes(paths[1].read_bytes()[:-1])
    jobs = [
        job(
            i,
            agreement=agreements[i],
            compression=3,
            replay=(paths[i], result["digest"]),
            trusted_artifact=result["artifact"],
        )
        for i, result in enumerate(results)
    ]
    folder = work("replay")
    with pytest.raises(BettongError):
        run(jobs, folder)
    no_decisions(folder)


@pytest.mark.parametrize("size", [0, 101])
def test_batch_size_outside_protocol_limits_fails_closed(batch, size):
    job, work, run, _ = batch
    folder = work("invalid")
    with pytest.raises(BettongError):
        run([job(i, second=True) for i in range(size)], folder)
    no_decisions(folder)


@pytest.mark.parametrize("damage", ["operation", "plan", "profile", "compression", "reverse", "overlap"])
def test_batch_rejects_mixed_or_unordered_bindings(batch, damage):
    job, work, run, _ = batch
    initial = [job(i, second=True) for i in range(2)]
    if damage == "operation":
        agreement = run([initial[1]], work("agreement"))[0]
        initial[1] = job(1, agreement=agreement)
    elif damage == "plan":
        initial[1] = replace(initial[1], part=replace(initial[1].part, plan="e" * 64))
    elif damage == "profile":
        initial[1] = replace(initial[1], part=replace(initial[1].part, profile="series"))
    elif damage == "compression":
        initial[1] = replace(initial[1], compression=3)
    elif damage == "reverse":
        initial.reverse()
    else:
        initial[1] = replace(initial[1], part=replace(initial[1].part, first=initial[0].part.last))
    folder = work("invalid")
    with pytest.raises(BettongError) as error:
        run(initial, folder)
    assert error.value.code == "stream_mismatch"
    no_decisions(folder)


def test_reader_mutation_during_real_engine_run_refuses_all_outputs(batch, monkeypatch):
    job, work, run, _ = batch
    jobs = [job(i, second=True) for i in range(3)]
    original_run = stream._run

    def mutate(*args):
        result = original_run(*args)
        target = jobs[1].primary.directory / "hourly.parquet"
        target.write_bytes(target.read_bytes() + b"mutation")
        return result

    monkeypatch.setattr(stream, "_run", mutate)
    folder = work("changed")
    with pytest.raises(BettongError) as error:
        run(jobs, folder)
    assert error.value.code == "stream_mismatch"
    no_decisions(folder)


def test_failure_during_publication_removes_every_partial_decision(batch, monkeypatch):
    job, work, run, _ = batch
    agreements = run([job(i, second=True) for i in range(3)], work("compare"))
    jobs = [job(i, agreement=agreement) for i, agreement in enumerate(agreements)]
    original_link = stream.os.link
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected publication failure")
        return original_link(*args, **kwargs)

    monkeypatch.setattr(stream.os, "link", fail_second)
    folder = work("failed")
    with pytest.raises(BettongError) as error:
        run(jobs, folder)
    assert error.value.code == "stream_invalid"
    no_decisions(folder)


def test_reordered_engine_responses_rejected_even_with_matching_envelope_hashes(batch, monkeypatch):
    job, work, run, _ = batch
    original_run = stream._run

    def reorder(engine, stage, data, deadline):
        receipt = original_run(engine, stage, data, deadline)
        paths = [stage / f"job-{i:03d}" / "response.json" for i in range(3)]
        responses = [p.read_bytes() for p in paths]
        responses[0], responses[1] = responses[1], responses[0]
        for path, response in zip(paths, responses, strict=True):
            path.write_bytes(response)
        receipt["responses"] = [hashlib.sha256(response).hexdigest() for response in responses]
        return receipt

    monkeypatch.setattr(stream, "_run", reorder)
    folder = work("reordered")
    with pytest.raises(BettongError) as error:
        run([job(i, second=True) for i in range(3)], folder)
    assert error.value.code == "stream_mismatch"
    no_decisions(folder)


@pytest.mark.parametrize("failure", ["death", "timeout"])
def test_engine_failure_never_exposes_decisions(batch, monkeypatch, failure):
    job, work, run, _ = batch
    agreements = run([job(i, second=True) for i in range(3)], work("compare"))
    jobs = [job(i, agreement=agreement) for i, agreement in enumerate(agreements)]

    def fail(*_args):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("engine", 1)
        stream._require(False)

    monkeypatch.setattr(stream, "_run", fail)
    folder = work("failed")
    with pytest.raises(BettongError) as error:
        run(jobs, folder)
    assert error.value.code == ("engine_timeout" if failure == "timeout" else "stream_mismatch")
    no_decisions(folder)


@pytest.mark.parametrize("failure", ["death", "timeout"])
def test_real_child_death_or_timeout_refuses_and_leaves_no_decisions(batch, monkeypatch, failure):
    job, work, run, _ = batch
    agreements = run([job(i, second=True) for i in range(2)], work("compare"))
    jobs = [job(i, agreement=agreement) for i, agreement in enumerate(agreements)]
    original_popen, original_run = subprocess.Popen, stream._run

    def child(_command, **kwargs):
        command = ["/usr/bin/false"] if failure == "death" else ["/bin/sleep", "5"]
        return original_popen(command, **kwargs)

    def bounded(engine, stage, data, deadline):
        return original_run(engine, stage, data, min(deadline, time.monotonic() + 0.2))

    monkeypatch.setattr(stream.subprocess, "Popen", child)
    monkeypatch.setattr(stream, "_run", bounded)
    folder = work("child-failed")
    with pytest.raises(BettongError) as error:
        run(jobs, folder)
    assert error.value.code == ("engine_timeout" if failure == "timeout" else "stream_mismatch")
    no_decisions(folder)


@pytest.mark.parametrize(
    "workers,budget",
    [
        (0, 1_000_000_000),
        (9, 9_000_000_000),
        (True, 1_000_000_000),
        (1.0, 1_000_000_000),
        (2, 1_999_999_999),
        (1, 16_000_000_000),
        (1, True),
        (1, 1_000_000_000.0),
    ],
)
def test_invalid_parallel_schedule_is_rejected(workers, budget):
    with pytest.raises(BettongError):
        stream.Parallelism(workers, budget)


def test_parallel_partial_wave_matches_sequential_for_all_operations(batch):
    job, work, run, _ = batch
    schedule = stream.Parallelism(2, 2_000_000_000)
    compare = [job(i, second=True) for i in range(5)]
    expected = run(compare, work("serial-compare"))
    actual = run(compare, work("parallel-compare"), parallel=schedule)
    assert actual == expected
    jobs = [job(i, agreement=a, compression=3) for i, a in enumerate(actual)]
    serial_folder, parallel_folder = work("serial-decide"), work("parallel-decide")
    serial = run(jobs, serial_folder)
    parallel = run(jobs, parallel_folder, parallel=schedule)
    assert parallel == serial
    for i in range(5):
        assert (parallel_folder / f"part-{i:06}" / "decisions.tsv.zst").read_bytes() == (
            serial_folder / f"part-{i:06}" / "decisions.tsv.zst"
        ).read_bytes()
    replay = [
        job(
            i,
            agreement=actual[i],
            compression=3,
            replay=(parallel_folder / f"part-{i:06}" / "decisions.tsv.zst", result["digest"]),
            trusted_artifact=result["artifact"],
        )
        for i, result in enumerate(parallel)
    ]
    assert run(replay, work("parallel-replay"), parallel=schedule) == serial


def test_parallel_real_mid_wave_failure_publishes_no_decisions(batch):
    job, work, run, _ = batch
    agreements = run([job(i, second=True) for i in range(5)], work("compare"))
    jobs = [job(i, agreement=a, compression=3) for i, a in enumerate(agreements)]
    # Valid inventories contain invalid Parquet: validation reaches the real engine.
    (jobs[3].primary.directory / "hourly.parquet").write_bytes(b"not parquet")
    folder = work("failed-wave")
    with pytest.raises(BettongError):
        run(jobs, folder, parallel=stream.Parallelism(2, 2_000_000_000))
    no_decisions(folder)
