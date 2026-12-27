"""Bounded reader waves and primary inspection preserve complete ordered bindings."""

import time
from dataclasses import replace

import pytest
from test_stream_batch import batch, no_decisions  # noqa: F401
from test_stream_protocol import stream_engine  # noqa: F401
from test_stream_readers import frozen, sha  # noqa: F401

import bettong.stream as stream
from bettong import stream_readers
from bettong.errors import BettongError, ValidationError


def test_shared_dependency_is_rechecked_each_validation(frozen, monkeypatch):  # noqa: F811
    root, contract, _, _ = frozen
    original = stream_readers._absolute_file
    paths = []

    def observe(path, digest, **kwargs):
        paths.append(path)
        return original(path, digest, **kwargs)

    monkeypatch.setattr(stream_readers, "_absolute_file", observe)
    for _ in range(2):
        stream_readers.validate(contract, root)
    assert paths.count(str(root / "dependency")) == 2
    assert paths.count(str(root / "interpreter")) == 2


def test_conflicting_shared_dependency_pins_fail_closed(frozen):  # noqa: F811
    root, contract, spec, save = frozen
    spec["second"]["dependencies"][0]["sha256"] = "0" * 64
    save()
    with pytest.raises(ValidationError) as error:
        stream_readers.validate(contract, root)
    assert error.value.code == "native_binding_invalid"


def make_jobs(tmp_path, count):
    jobs = []
    for i in range(count):
        folder = tmp_path / f"job-{i}"
        folder.mkdir(mode=0o700)
        source, output = folder / "input", folder / "output"
        source.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        (source / "daily.parquet").write_bytes(b"daily")
        (source / "hourly.parquet").write_bytes(b"hourly")
        part = stream.Part(
            "a" * 64, f"p{i:03}", "hourly", 1, 24, f"u{i:03}", f"u{i:03}", sha(b"daily"), sha(b"hourly")
        )
        jobs.append((source, output, part))
    return tuple(jobs)


@pytest.mark.parametrize(
    "damage", ["empty", "too_many", "list", "reverse", "duplicate", "shared_dir", "wrong_role"]
)
def test_wave_rejects_invalid_jobs_before_launch(frozen, tmp_path, monkeypatch, damage):  # noqa: F811
    root, contract, _, _ = frozen
    jobs = make_jobs(tmp_path, 7)
    role = "primary"
    if damage == "empty":
        jobs = ()
    elif damage == "too_many":
        pass
    elif damage == "list":
        jobs = list(jobs[:2])
    elif damage == "reverse":
        jobs = tuple(reversed(jobs[:2]))
    elif damage == "duplicate":
        jobs = (jobs[0], jobs[0])
    elif damage == "shared_dir":
        jobs = (jobs[0], (jobs[0][0], jobs[0][1], jobs[1][2]))
    else:
        jobs, role = jobs[:2], "other"
    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    monkeypatch.setattr(
        stream_readers.subprocess, "Popen", lambda *a, **kw: pytest.fail("invalid wave launched")
    )
    with pytest.raises(ValidationError) as error:
        stream_readers.execute_wave(contract, root, jobs, role=role, deadline=time.monotonic() + 30)
    assert error.value.code == "native_binding_invalid"


def test_batch_inspection_matches_scalar_and_has_no_decisions(batch, tmp_path):  # noqa: F811
    job, work, _, _ = batch
    jobs = [job(i) for i in range(3)]
    engine = stream.installed_engine()
    actual = stream.inspect_batch(
        engine,
        tuple((x.part, x.primary) for x in jobs),
        work("batch-inspect"),
        deadline=time.monotonic() + 120,
        parallel=stream.Parallelism(2, 2_000_000_000),
    )
    expected = [
        stream.inspect_primary(
            engine, x.part, x.primary, work(f"scalar-{i}"), deadline=time.monotonic() + 120
        )
        for i, x in enumerate(jobs)
    ]
    assert actual == expected
    no_decisions(tmp_path / "batch-inspect")


@pytest.mark.parametrize(
    "damage", ["empty", "list", "reverse", "overlap", "plan", "profile", "malformed", "changed"]
)
def test_batch_inspection_refuses_invalid_inputs(batch, damage):  # noqa: F811
    job, work, _, _ = batch
    jobs = [job(i) for i in range(2)]
    items = tuple((x.part, x.primary) for x in jobs)
    if damage == "empty":
        items = ()
    elif damage == "list":
        items = list(items)
    elif damage == "reverse":
        items = tuple(reversed(items))
    elif damage == "overlap":
        items = (items[0], (replace(items[1][0], first=items[0][0].last), items[1][1]))
    elif damage == "plan":
        items = (items[0], (replace(items[1][0], plan="e" * 64), items[1][1]))
    elif damage == "profile":
        items = (items[0], (replace(items[1][0], profile="series"), items[1][1]))
    elif damage == "malformed":
        items = (items[0], (items[1][0],))
    else:
        (items[1][1].directory / "hourly.parquet").write_bytes(b"invalid parquet")
    folder = work("invalid-inspect")
    with pytest.raises(BettongError) as error:
        stream.inspect_batch(
            stream.installed_engine(),
            items,
            folder,
            deadline=time.monotonic() + 120,
            parallel=stream.Parallelism(2, 2_000_000_000),
        )
    assert error.value.code == "stream_mismatch"
    no_decisions(folder)


def test_batch_inspection_rejects_mutation_during_execution(batch, monkeypatch):  # noqa: F811
    job, work, _, _ = batch
    jobs = [job(i) for i in range(3)]
    original = stream._run

    def mutate(*args):
        result = original(*args)
        path = jobs[1].primary.directory / "hourly.parquet"
        path.write_bytes(path.read_bytes() + b"changed")
        return result

    monkeypatch.setattr(stream, "_run", mutate)
    folder = work("changed-inspect")
    with pytest.raises(BettongError) as error:
        stream.inspect_batch(
            stream.installed_engine(),
            tuple((x.part, x.primary) for x in jobs),
            folder,
            deadline=time.monotonic() + 120,
            parallel=stream.Parallelism(2, 2_000_000_000),
        )
    assert error.value.code == "stream_mismatch"
    no_decisions(folder)


@pytest.mark.parametrize("role", ["primary", "second"])
def test_wave_returns_input_order_and_confines_each_job(frozen, tmp_path, monkeypatch, role):  # noqa: F811
    from bettong.canonical import canonical_json_bytes, digest_of, loads_strict

    root, contract, _, _ = frozen
    jobs = make_jobs(tmp_path, 3)
    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    observed = []

    class Process:
        pid = 12345

        def __init__(self, index):
            self.index = index

        def wait(self, timeout=None):
            time.sleep((2 - self.index) * 0.01)
            return 0

    def launch(command, **kwargs):
        directory = kwargs["cwd"]
        index = int(directory.name.split("-")[-1])
        policy = __import__("pathlib").Path(command[2]).read_text()
        assert str(directory) in policy
        for other, _, _ in jobs:
            if other.parent != directory:
                assert str(other.parent) not in policy
        job = loads_strict((directory / "job.json").read_bytes())
        assert job["part"] == jobs[index][2].fields()
        output = directory / "output"
        for name in ("daily.parquet", "hourly.parquet"):
            (output / name).write_bytes((directory / "input" / name).read_bytes())
        (output / "frame.parquet").write_bytes(b"frame")
        (output / "receipt.json").write_bytes(
            canonical_json_bytes(
                {
                    "schema": "bettong.hourly-output/1",
                    "job": digest_of(job),
                    "sources": job["part"]["sources"],
                }
            )
        )
        observed.append(directory)
        return Process(index)

    monkeypatch.setattr(stream_readers.subprocess, "Popen", launch)
    results = stream_readers.execute_wave(contract, root, jobs, role=role, deadline=time.monotonic() + 30)
    assert {x for x in observed} == {x[0].parent for x in jobs}
    assert [x.directory for x in results] == [x[1] for x in jobs]


def test_wave_cancels_and_reaps_live_processes_on_partial_failure(frozen, tmp_path, monkeypatch):  # noqa: F811
    import threading

    root, contract, _, _ = frozen
    jobs = make_jobs(tmp_path, 2)
    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    started = threading.Barrier(2, timeout=5)
    stopped = threading.Event()
    waited = []
    killed = []

    class Process:
        def __init__(self, index):
            self.index = index
            self.pid = 10000 + index

        def wait(self, timeout=None):
            waited.append(self.pid)
            started.wait()
            if self.index == 0:
                return 1
            assert stopped.wait(5)
            return -9

    def launch(_command, **kwargs):
        return Process(int(kwargs["cwd"].name.split("-")[-1]))

    def kill(pid, _sig):
        killed.append(pid)
        stopped.set()

    monkeypatch.setattr(stream_readers.subprocess, "Popen", launch)
    monkeypatch.setattr(stream_readers.os, "killpg", kill)
    with pytest.raises(ValidationError) as error:
        stream_readers.execute_wave(contract, root, jobs, role="primary", deadline=time.monotonic() + 30)
    assert error.value.code == "native_binding_invalid"
    assert 10001 in killed
    assert set(waited) == {10000, 10001}


@pytest.mark.parametrize("failure", ["stale_pin", "missing_receipt", "wrong_receipt"])
def test_wave_refuses_stale_pins_and_partial_receipts(frozen, tmp_path, monkeypatch, failure):  # noqa: F811
    from bettong.canonical import canonical_json_bytes, digest_of, loads_strict

    root, contract, _, _ = frozen
    jobs = make_jobs(tmp_path, 1)
    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")

    class Process:
        pid = 12345

        def wait(self, timeout=None):
            return 0

    def launch(_command, **kwargs):
        directory = kwargs["cwd"]
        job = loads_strict((directory / "job.json").read_bytes())
        output = directory / "output"
        for name in ("daily.parquet", "hourly.parquet"):
            (output / name).write_bytes((directory / "input" / name).read_bytes())
        (output / "frame.parquet").write_bytes(b"frame")
        receipt = {
            "schema": "bettong.hourly-output/1",
            "job": digest_of(job),
            "sources": job["part"]["sources"],
        }
        if failure == "wrong_receipt":
            receipt["job"] = "0" * 64
        if failure != "missing_receipt":
            (output / "receipt.json").write_bytes(canonical_json_bytes(receipt))
        if failure == "stale_pin":
            (root / "dependency").write_bytes(b"substituted")
        return Process()

    monkeypatch.setattr(stream_readers.subprocess, "Popen", launch)
    with pytest.raises(ValidationError) as error:
        stream_readers.execute_wave(contract, root, jobs, role="primary", deadline=time.monotonic() + 30)
    assert error.value.code == "native_binding_invalid"


def test_wave_deadline_during_stalled_launch_refuses_queued_child(frozen, tmp_path, monkeypatch):  # noqa: F811
    import subprocess
    import threading

    root, contract, _, _ = frozen
    jobs = make_jobs(tmp_path, 2)
    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    both_ready = threading.Barrier(2, timeout=5)
    original_start = stream_readers._Wave.start
    launched = []
    killed = []
    reaped = []
    stopped = threading.Event()

    def synchronized_start(wave, launch):
        both_ready.wait()
        return original_start(wave, launch)

    class Process:
        pid = 19763

        def wait(self, timeout=None):
            if timeout is not None and not stopped.wait(timeout):
                raise subprocess.TimeoutExpired("reader", timeout)
            assert stopped.wait(5)
            reaped.append(self.pid)
            return -9

    def launch(*args, **kwargs):
        launched.append(time.monotonic())
        time.sleep(0.6)
        return Process()

    def kill(pid, _signal):
        killed.append(pid)
        stopped.set()

    monkeypatch.setattr(stream_readers._Wave, "start", synchronized_start)
    monkeypatch.setattr(stream_readers.subprocess, "Popen", launch)
    monkeypatch.setattr(stream_readers.os, "killpg", kill)
    deadline = time.monotonic() + 0.3
    with pytest.raises(ValidationError) as error:
        stream_readers.execute_wave(contract, root, jobs, role="primary", deadline=deadline)
    assert error.value.code == "native_binding_invalid"
    assert len(launched) == 1 and launched[0] < deadline
    assert killed and set(killed) == {Process.pid}
    assert reaped == [Process.pid]
